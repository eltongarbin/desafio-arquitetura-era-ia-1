from __future__ import annotations

import json
import os
import uuid
from datetime import date, datetime, timezone
from typing import Any

from .report_jobs import (
    MAX_ACTIVE_REPORT_JOBS,
    MAX_RETAINED_REPORT_JOBS,
    REPORT_JOB_DEADLINE_SECONDS,
    REPORT_JOB_RETENTION_SECONDS,
    REPORT_STREAM_GROUP,
    REPORT_STREAM_NAME,
    ReportJobCapacityExceeded,
    ReportJobNotFound,
    ReportWorkItem,
    StoredReportJob,
)


class RedisReportJobStore:
    """Redis-backed F3 state and at-least-once work queue."""

    _SUBMIT_LUA = """
    if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[1]) then
      return {0, ''}
    end
    redis.call('HSET', KEYS[2],
      'job_id', ARGV[2], 'status', 'pending',
      'period_start', ARGV[3], 'period_end', ARGV[4],
      'created_at', ARGV[5], 'created_epoch_ms', ARGV[6],
      'completed_batches', '0', 'total_batches', '0')
    redis.call('ZADD', KEYS[1], ARGV[6], ARGV[2])
    local stream_id = redis.call('XADD', KEYS[3], '*', 'job_id', ARGV[2])
    redis.call('HSET', KEYS[2], 'stream_id', stream_id)
    return {1, stream_id}
    """

    _CLAIM_LUA = """
    local status = redis.call('HGET', KEYS[1], 'status')
    if not status or status == 'completed' or status == 'failed' then
      return {}
    end
    local fields = redis.call('HMGET', KEYS[1], 'period_start', 'period_end', 'created_at', 'created_epoch_ms', 'stream_id')
    for index = 1, 5 do
      if not fields[index] then
        return {}
      end
    end
    redis.call('HSET', KEYS[1], 'status', 'running', 'attempt_token', ARGV[1],
      'started_at', ARGV[2], 'heartbeat_at', ARGV[2])
    return fields
    """

    _PROGRESS_LUA = """
    if redis.call('HGET', KEYS[1], 'status') ~= 'running' or
       redis.call('HGET', KEYS[1], 'attempt_token') ~= ARGV[1] then
      return 0
    end
    redis.call('HSET', KEYS[1], 'completed_batches', ARGV[2], 'total_batches', ARGV[3])
    return 1
    """

    _HEARTBEAT_LUA = """
    if redis.call('HGET', KEYS[1], 'status') ~= 'running' or
       redis.call('HGET', KEYS[1], 'attempt_token') ~= ARGV[1] then
      return 0
    end
    local claimed = redis.call('XCLAIM', KEYS[2], ARGV[3], ARGV[4], 0, ARGV[5], 'IDLE', 0, 'JUSTID')
    if #claimed == 0 then
      return 0
    end
    redis.call('HSET', KEYS[1], 'heartbeat_at', ARGV[2])
    return 1
    """

    _TERMINAL_LUA = """
    if redis.call('HGET', KEYS[1], 'status') ~= 'running' or
       redis.call('HGET', KEYS[1], 'attempt_token') ~= ARGV[1] then
      return 0
    end
    local now_ms = tonumber(ARGV[2])
    local retention_seconds = tonumber(ARGV[3])
    local max_retained = tonumber(ARGV[4])
    local status = ARGV[5]
    redis.call('HSET', KEYS[1], 'status', status, 'finished_at', ARGV[2], 'reason', ARGV[6])
    if status == 'completed' then
      redis.call('HSET', KEYS[1], 'result', ARGV[7])
    end
    redis.call('ZREM', KEYS[2], ARGV[8])
    redis.call('ZREMRANGEBYSCORE', KEYS[3], '-inf', now_ms - retention_seconds * 1000)
    redis.call('ZADD', KEYS[3], now_ms, ARGV[8])
    redis.call('EXPIRE', KEYS[1], retention_seconds)
    local excess = redis.call('ZCARD', KEYS[3]) - max_retained
    if excess > 0 then
      local oldest = redis.call('ZRANGE', KEYS[3], 0, excess - 1)
      for _, old_id in ipairs(oldest) do
        redis.call('DEL', ARGV[9] .. old_id)
        redis.call('ZREM', KEYS[3], old_id)
      end
    end
    return 1
    """

    _FAIL_EXPIRED_LUA = """
    local now_ms = tonumber(ARGV[1])
    local deadline_ms = tonumber(ARGV[2])
    local max_retained = tonumber(ARGV[3])
    local retention_seconds = tonumber(ARGV[4])
    local public_reason = ARGV[5]
    local job_prefix = ARGV[6]
    local expired = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', now_ms - deadline_ms)
    for _, job_id in ipairs(expired) do
      local job_key = job_prefix .. job_id
      local status = redis.call('HGET', job_key, 'status')
      if status == 'pending' or status == 'running' then
        redis.call('HSET', job_key, 'status', 'failed', 'reason', public_reason, 'finished_at', now_ms)
        redis.call('HDEL', job_key, 'attempt_token')
        redis.call('ZREM', KEYS[1], job_id)
        redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now_ms - retention_seconds * 1000)
        redis.call('ZADD', KEYS[2], now_ms, job_id)
        redis.call('EXPIRE', job_key, retention_seconds)
      else
        redis.call('ZREM', KEYS[1], job_id)
      end
    end
    local excess = redis.call('ZCARD', KEYS[2]) - max_retained
    if excess > 0 then
      local oldest = redis.call('ZRANGE', KEYS[2], 0, excess - 1)
      for _, old_id in ipairs(oldest) do
        redis.call('DEL', job_prefix .. old_id)
        redis.call('ZREM', KEYS[2], old_id)
      end
    end
    return #expired
    """

    def __init__(
        self,
        redis_url: str,
        *,
        prefix: str = "helpdesk:reports",
        max_active_jobs: int = MAX_ACTIVE_REPORT_JOBS,
        max_retained_jobs: int = MAX_RETAINED_REPORT_JOBS,
        retention_seconds: int = REPORT_JOB_RETENTION_SECONDS,
        deadline_seconds: int = REPORT_JOB_DEADLINE_SECONDS,
    ) -> None:
        try:
            import redis
        except ImportError as error:  # pragma: no cover - deployment misconfiguration
            raise RuntimeError("Redis report-job storage requires the redis package") from error
        self._client = redis.Redis.from_url(redis_url, decode_responses=True)
        self._prefix = prefix.rstrip(":")
        self.max_active_jobs = max_active_jobs
        self.max_retained_jobs = max_retained_jobs
        self.retention_seconds = retention_seconds
        self.deadline_seconds = deadline_seconds
        self._ensure_group()

    @property
    def stream_key(self) -> str:
        return f"{self._prefix}:{REPORT_STREAM_NAME}"

    @property
    def active_key(self) -> str:
        return f"{self._prefix}:active"

    @property
    def terminal_key(self) -> str:
        return f"{self._prefix}:terminal"

    @property
    def job_prefix(self) -> str:
        return f"{self._prefix}:job:"

    def _job_key(self, job_id: str) -> str:
        return f"{self.job_prefix}{job_id}"

    def _ensure_group(self) -> None:
        try:
            self._client.xgroup_create(self.stream_key, REPORT_STREAM_GROUP, id="0-0", mkstream=True)
        except Exception as error:
            if "BUSYGROUP" not in str(error):
                raise

    def ping(self) -> bool:
        return bool(self._client.ping())

    def submit(self, start: date, end: date) -> StoredReportJob:
        if start > end:
            raise ValueError("A data inicial é posterior à data final")
        job_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc)
        created_epoch_ms = int(now.timestamp() * 1000)
        created_at = now.isoformat()
        result = self._client.eval(
            self._SUBMIT_LUA,
            3,
            self.active_key,
            self._job_key(job_id),
            self.stream_key,
            self.max_active_jobs,
            job_id,
            start.isoformat(),
            end.isoformat(),
            created_at,
            created_epoch_ms,
        )
        if int(result[0]) == 0:
            raise ReportJobCapacityExceeded("Report capacity is temporarily exhausted")
        return StoredReportJob(
            job_id=job_id,
            start=start,
            end=end,
            status="pending",
            completed_batches=0,
            total_batches=0,
            result=None,
            reason=None,
            created_at=created_at,
        )

    def fail_expired(self) -> int:
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        return int(
            self._client.eval(
                self._FAIL_EXPIRED_LUA,
                2,
                self.active_key,
                self.terminal_key,
                now_ms,
                self.deadline_seconds * 1000,
                self.max_retained_jobs,
                self.retention_seconds,
                "Não foi possível gerar o relatório dentro do prazo. Tente novamente mais tarde.",
                self.job_prefix,
            )
        )

    def get(self, job_id: str) -> StoredReportJob:
        self.fail_expired()
        fields = self._client.hgetall(self._job_key(job_id))
        if not fields:
            raise ReportJobNotFound("Report job not found")
        return StoredReportJob(
            job_id=fields["job_id"],
            start=date.fromisoformat(fields["period_start"]),
            end=date.fromisoformat(fields["period_end"]),
            status=fields["status"],
            completed_batches=int(fields.get("completed_batches", 0)),
            total_batches=int(fields.get("total_batches", 0)),
            result=json.loads(fields["result"]) if fields.get("result") else None,
            reason=fields.get("reason") or None,
            created_at=fields["created_at"],
        )

    def claim(self, job_id: str, attempt_token: str) -> ReportWorkItem | None:
        now = datetime.now(timezone.utc).isoformat()
        fields = self._client.eval(
            self._CLAIM_LUA,
            1,
            self._job_key(job_id),
            attempt_token,
            now,
        )
        if not fields:
            return None
        start, end, created_at, created_epoch_ms, stream_id = fields
        if not all((start, end, created_at, created_epoch_ms, stream_id)):
            return None
        return ReportWorkItem(
            job_id=job_id,
            start=date.fromisoformat(start),
            end=date.fromisoformat(end),
            created_at=created_at,
            created_epoch_ms=int(created_epoch_ms),
            stream_id=stream_id,
        )

    def progress(self, job_id: str, attempt_token: str, completed: int, total: int) -> bool:
        return bool(
            int(
                self._client.eval(
                    self._PROGRESS_LUA,
                    1,
                    self._job_key(job_id),
                    attempt_token,
                    completed,
                    total,
                )
            )
        )

    def heartbeat(self, item: ReportWorkItem, attempt_token: str, consumer: str) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        updated = self._client.eval(
            self._HEARTBEAT_LUA,
            2,
            self._job_key(item.job_id),
            self.stream_key,
            attempt_token,
            now,
            REPORT_STREAM_GROUP,
            consumer,
            item.stream_id,
        )
        return bool(int(updated))

    def complete(self, item: ReportWorkItem, attempt_token: str, result: dict[str, Any]) -> bool:
        return self._terminal(item, attempt_token, "completed", None, result)

    def fail(self, item: ReportWorkItem, attempt_token: str, reason: str | None = None) -> bool:
        # Public details are deliberately fixed and contain no provider payload.
        public_reason = reason or "Não foi possível gerar o relatório. Tente novamente mais tarde."
        return self._terminal(item, attempt_token, "failed", public_reason, None)

    def _terminal(
        self,
        item: ReportWorkItem,
        attempt_token: str,
        status: str,
        reason: str | None,
        result: dict[str, Any] | None,
    ) -> bool:
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        stored = self._client.eval(
            self._TERMINAL_LUA,
            3,
            self._job_key(item.job_id),
            self.active_key,
            self.terminal_key,
            attempt_token,
            now_ms,
            self.retention_seconds,
            self.max_retained_jobs,
            status,
            reason or "",
            json.dumps(result, ensure_ascii=False, separators=(",", ":")) if result is not None else "",
            item.job_id,
            self.job_prefix,
        )
        return bool(int(stored))

    def claim_stale(self, consumer: str, *, min_idle_ms: int = 15_000) -> tuple[str, str] | None:
        result = self._client.xautoclaim(
            self.stream_key,
            REPORT_STREAM_GROUP,
            consumer,
            min_idle_time=min_idle_ms,
            start_id="0-0",
            count=1,
        )
        messages = result[1]
        if not messages:
            return None
        stream_id, fields = messages[0]
        return stream_id, fields.get("job_id", "")

    def read_new(self, consumer: str, *, block_ms: int = 1000) -> tuple[str, str] | None:
        response = self._client.xreadgroup(
            REPORT_STREAM_GROUP,
            consumer,
            {self.stream_key: ">"},
            count=1,
            block=block_ms,
        )
        if not response:
            return None
        _, messages = response[0]
        if not messages:
            return None
        stream_id, fields = messages[0]
        return stream_id, fields.get("job_id", "")

    def acknowledge(self, stream_id: str) -> None:
        self._client.xack(self.stream_key, REPORT_STREAM_GROUP, stream_id)

    def trim_stream(self, max_length: int = 10_000) -> None:
        self._client.xtrim(self.stream_key, maxlen=max_length, approximate=True)


def store_from_environment() -> RedisReportJobStore:
    redis_url = os.environ.get("REDIS_URL")
    if not redis_url:
        raise RuntimeError("REDIS_URL is required for durable report jobs")
    return RedisReportJobStore(redis_url)
