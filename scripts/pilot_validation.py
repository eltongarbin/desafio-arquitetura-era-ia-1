#!/usr/bin/env python3
"""Opt-in, isolated validation harness for the local helpdesk pilot.

This script uses only immutable Git snapshots plus explicitly allowlisted,
tracked working-tree edits. It never reads .gitignore, .env files, or credentials
from the developer's checkout. All Compose projects and generated credentials
are temporary and loopback-only; the JSON report contains sanitized summaries.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

ROOT = Path(__file__).resolve().parents[1]
# The original comparison is post-decoupling and holds one synchronous runtime
# and infrastructure constant; it does not estimate the original gateway effect.
BASELINE = "e463d22f70efc50f23b0fedd57fab306eb3a3ebb"
CANDIDATE = "aeab125901537a0320a0dabce56d67e8b48e5f58"
# Native synchronous references for the bundled v1-to-v2 architecture transition.
TRANSITION_BASELINE = "40d29e04b1cb4dcb6d7022f18b4db1b12c349349"
TRANSITION_CANDIDATE = "e463d22f70efc50f23b0fedd57fab306eb3a3ebb"
APP_RUNTIME = "helpdesk.sync_runtime:app"
ASGI_RUNTIME = "helpdesk.asgi:app"
SYNTHETIC_OPENAI_KEY = "pilot-fake-openai-key"
SYNTHETIC_ANTHROPIC_KEY = "pilot-fake-anthropic-key"
PUBLIC_REPORT_FAILURE = "Não foi possível gerar o relatório. Tente novamente mais tarde."

# Explicit source allowlist: omit .gitignore, .env*, key/certificate files,
# local dependencies, docs, metrics, and untracked artifacts.
def allowed_source(path: str) -> bool:
    p = PurePosixPath(path)
    parts = p.parts
    if not parts or any(part in {".gitignore", "node_modules", ".venv", "build", "dist"} for part in parts):
        return False
    if any(part.startswith(".env") for part in parts):
        return False
    if p.suffix.lower() in {".key", ".pem", ".p12", ".pfx", ".crt", ".cer"}:
        return False
    if path == "compose.yaml" or path == "edge/nginx.conf":
        return True
    if path in {"app/Dockerfile", "app/requirements.txt", "app/.dockerignore"}:
        return True
    if path.startswith("app/helpdesk/") and p.suffix == ".py":
        return True
    if path in {"gateway/Dockerfile", "gateway/requirements.txt", "gateway/config.yaml", "gateway/service.py", "gateway/.dockerignore"}:
        return True
    if path in {"provider-fake/Dockerfile", "provider-fake/requirements.txt", "provider-fake/.dockerignore"}:
        return True
    if path.startswith("provider-fake/app/") and p.suffix == ".py":
        return True
    if path.startswith("data/") and p.suffix == ".jsonl":
        return True
    return False


def git(*args: str, binary: bool = False) -> bytes | str:
    result = subprocess.run(
        ["git", *args], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        check=False,
    )
    if result.returncode:
        message = result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {message[-500:]}")
    return result.stdout if binary else result.stdout.decode("utf-8", errors="strict")


def git_text(*args: str) -> str:
    value = git(*args)
    assert isinstance(value, str)
    return value.strip()


def commit_and_tree(ref: str) -> tuple[str, str]:
    commit = git_text("rev-parse", "--verify", f"{ref}^{{commit}}")
    tree = git_text("rev-parse", "--verify", f"{commit}^{{tree}}")
    return commit, tree


def allowed_paths_at_ref(ref: str) -> list[str]:
    raw = git("ls-tree", "-r", "-z", "--name-only", ref, "--", "compose.yaml", "edge", "app", "gateway", "provider-fake", "data", binary=True)
    assert isinstance(raw, bytes)
    paths = [item.decode("utf-8") for item in raw.split(b"\0") if item]
    return sorted(path for path in paths if allowed_source(path))


def safe_extract_archive(ref: str, destination: Path) -> None:
    paths = allowed_paths_at_ref(ref)
    if not paths:
        raise RuntimeError(f"No allowlisted source files found at {ref}")
    archive = git("archive", "--format=tar", ref, "--", *paths, binary=True)
    assert isinstance(archive, bytes)
    with tarfile.open(fileobj=BytesIO(archive), mode="r:") as tf:
        for member in tf.getmembers():
            name = member.name
            relative = PurePosixPath(name)
            if relative.is_absolute() or ".." in relative.parts or not allowed_source(name):
                continue
            target = destination.joinpath(*relative.parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                source = tf.extractfile(member)
                if source is None:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(source.read())


def changed_allowlisted_paths(ref: str, prefixes: tuple[str, ...]) -> list[str]:
    raw = git("diff", "--name-only", "--no-renames", "-z", ref, "--", *prefixes, binary=True)
    assert isinstance(raw, bytes)
    paths = [item.decode("utf-8") for item in raw.split(b"\0") if item]
    return sorted(path for path in paths if allowed_source(path))


def overlay_worktree(ref: str, destination: Path, prefixes: tuple[str, ...]) -> list[str]:
    changed = changed_allowlisted_paths(ref, prefixes)
    for relative in changed:
        source = ROOT / relative
        target = destination / relative
        if source.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        elif target.exists() and target.is_file():
            target.unlink()
    return changed


def clone_current_snapshot(parent: Path) -> tuple[Path, dict[str, Any]]:
    commit, tree = commit_and_tree(CANDIDATE)
    destination = parent / "current-candidate"
    destination.mkdir()
    safe_extract_archive(commit, destination)
    changed = overlay_worktree(commit, destination, ("compose.yaml", "edge", "app", "gateway", "provider-fake", "data"))
    return destination, {"base_commit": commit, "base_tree": tree, "tracked_worktree_overlays": changed}


def snapshot_for_comparison(ref: str, shared: Path, parent: Path) -> tuple[Path, dict[str, Any]]:
    commit, tree = commit_and_tree(ref)
    destination = parent / f"snapshot-{commit[:10]}"
    destination.mkdir()
    safe_extract_archive(commit, destination)
    # Hold all infrastructure, runtime command, dataset, edge, gateway policy,
    # and fake provider constant. Only the helpdesk application source differs.
    common_paths = [
        "compose.yaml", "edge", "gateway", "provider-fake", "data",
        "app/Dockerfile", "app/requirements.txt", "app/.dockerignore",
    ]
    for relative in common_paths:
        source = shared / relative
        target = destination / relative
        if source.is_dir():
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(source, target)
        elif source.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
    return destination, {"commit": commit, "tree": tree}


def source_digest(root: Path, *, shared_only: bool = False) -> str:
    digest = hashlib.sha256()
    paths = sorted(p for p in root.rglob("*") if p.is_file())
    for path in paths:
        relative = path.relative_to(root).as_posix()
        if not allowed_source(relative):
            continue
        if shared_only and relative.startswith("app/helpdesk/"):
            continue
        digest.update(relative.encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def scoped_source_digest(root: Path, prefixes: tuple[str, ...]) -> tuple[str, list[str]]:
    digest = hashlib.sha256()
    paths = sorted(
        path for path in root.rglob("*")
        if path.is_file()
        and allowed_source(path.relative_to(root).as_posix())
        and path.relative_to(root).as_posix().startswith(prefixes)
    )
    relative_paths = [path.relative_to(root).as_posix() for path in paths]
    for path, relative in zip(paths, relative_paths):
        digest.update(relative.encode("utf-8") + bytes((0,)))
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest(), relative_paths


def dataset_digest(root: Path) -> tuple[str, int]:
    datasets = sorted((root / "data").glob("*.jsonl"))
    if not datasets:
        raise RuntimeError("No tracked JSONL dataset was present in the isolated source snapshot")
    digest = hashlib.sha256()
    lines = 0
    for path in datasets:
        digest.update(path.name.encode("utf-8") + b"\0")
        content = path.read_bytes()
        digest.update(content)
        lines += sum(1 for line in content.splitlines() if line.strip())
    return digest.hexdigest(), lines


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def replace_once(text: str, old: str, new: str, label: str) -> str:
    count = text.count(old)
    if count != 1:
        raise RuntimeError(f"Expected one {label} marker in isolated compose.yaml; found {count}")
    return text.replace(old, new, 1)


def configure_compose(
    root: Path,
    *,
    runtime: str = APP_RUNTIME,
    app_key: str = "sk-helpdesk-app-0001",
    expose_gateway: bool = False,
    add_gateway2: bool = False,
) -> dict[str, int]:
    ports = {"fake": free_port(), "edge": free_port()}
    text = (root / "compose.yaml").read_text(encoding="utf-8")
    text = replace_once(text, '      - "8090:8090"', f'      - "127.0.0.1:{ports["fake"]}:8090"', "provider-fake host port")
    text = replace_once(text, '      - "8000:80"', f'      - "127.0.0.1:{ports["edge"]}:80"', "edge host port")
    runtime_commands = (
        f'command: ["uvicorn", "{APP_RUNTIME}", "--host", "0.0.0.0", "--port", "8080"]',
        f'command: ["uvicorn", "{ASGI_RUNTIME}", "--host", "0.0.0.0", "--port", "8080"]',
    )
    current_commands = [marker for marker in runtime_commands if text.count(marker) == 1]
    if len(current_commands) != 1:
        raise RuntimeError("Expected one known app runtime marker in isolated compose.yaml")
    text = replace_once(
        text,
        current_commands[0],
        f'command: ["uvicorn", "{runtime}", "--host", "0.0.0.0", "--port", "8080"]',
        "app runtime",
    )
    app_key_marker = "AI_GATEWAY_API_KEY: sk-helpdesk-app-0001"
    if app_key_marker not in text:
        raise RuntimeError("Expected app gateway key marker in isolated compose.yaml")
    text = text.replace(app_key_marker, f"AI_GATEWAY_API_KEY: {app_key}")
    if expose_gateway or add_gateway2:
        ports["gateway"] = free_port()
        marker = "  gateway:\n    build: ./gateway\n"
        text = replace_once(
            text, marker,
            marker + f'    ports:\n      - "127.0.0.1:{ports["gateway"]}:8081"\n',
            "gateway service",
        )
    if add_gateway2:
        ports["gateway2"] = free_port()
        gateway2_service = (
            "  gateway2:\n"
            "    build: ./gateway\n"
            "    env_file: .env\n"
            "    environment:\n"
            "      FAKE_PROVIDER_URL: http://provider-fake:8090\n"
            "      REDIS_URL: redis://redis:6379/0\n"
            "      REDIS_REQUIRED: \"true\"\n"
            "    volumes:\n"
            "      - ./gateway/config.yaml:/srv/config.yaml:ro\n"
            f'    ports:\n      - "127.0.0.1:{ports["gateway2"]}:8081"\n'
            "    healthcheck:\n"
            "      test: [\"CMD\", \"python\", \"-c\", \"import urllib.request; urllib.request.urlopen('http://127.0.0.1:8081/health')\"]\n"
            "      interval: 2s\n      timeout: 3s\n      retries: 20\n"
            "    depends_on:\n"
            "      provider-fake:\n        condition: service_healthy\n"
            "      redis:\n        condition: service_healthy\n"
        )
        text = replace_once(text, "\nvolumes:\n", f"\n{gateway2_service}\nvolumes:\n", "top-level volumes")
    (root / "compose.yaml").write_text(text, encoding="utf-8")
    env = (
        f"FAKE_OPENAI_KEY={SYNTHETIC_OPENAI_KEY}\n"
        f"FAKE_ANTHROPIC_KEY={SYNTHETIC_ANTHROPIC_KEY}\n"
    )
    env_path = root / ".env"
    env_path.write_text(env, encoding="utf-8")
    env_path.chmod(0o600)
    return ports


def configure_f1_sync_healthcheck(root: Path) -> None:
    """Use the sync runtime's health endpoint in the isolated F1 Compose copy."""
    compose_path = root / "compose.yaml"
    text = compose_path.read_text(encoding="utf-8")
    text = replace_once(
        text,
        "http://127.0.0.1:8080/ready",
        "http://127.0.0.1:8080/health",
        "F1 sync app healthcheck",
    )
    compose_path.write_text(text, encoding="utf-8")


def native_sync_runtime(root: Path, arm: str) -> str:
    compose = (root / "compose.yaml").read_text(encoding="utf-8")
    if arm == "v1-coupled":
        dockerfile = (root / "app/Dockerfile").read_text(encoding="utf-8")
        marker = 'CMD ["uvicorn", "helpdesk.main:app", "--host", "0.0.0.0", "--port", "8080"]'
        if marker not in dockerfile or "  gateway:" in compose or "AI_GATEWAY_URL:" in compose:
            raise RuntimeError("v1 snapshot does not expose the expected direct-provider synchronous runtime")
        return "helpdesk.main:app"
    if arm == "v2-decoupled":
        marker = f'command: ["uvicorn", "{APP_RUNTIME}", "--host", "0.0.0.0", "--port", "8080"]'
        if marker not in compose or "  gateway:" not in compose or "AI_GATEWAY_URL: http://gateway:8081" not in compose:
            raise RuntimeError("v2 snapshot does not expose the expected gateway-backed synchronous runtime")
        return APP_RUNTIME
    raise RuntimeError(f"unknown native comparison arm: {arm}")


def verify_local_provider_wiring(root: Path, arm: str) -> None:
    if arm == "v1-coupled":
        config = (root / "app/helpdesk/config.py").read_text(encoding="utf-8")
        required = (
            'OPENAI_BASE_URL = "http://provider-fake:8090/openai/v1"',
            'ANTHROPIC_BASE_URL = "http://provider-fake:8090/anthropic"',
        )
        if not all(marker in config for marker in required):
            raise RuntimeError("v1 provider URLs are not pinned to the local fake; refusing network execution")
    elif arm == "v2-decoupled":
        compose = (root / "compose.yaml").read_text(encoding="utf-8")
        gateway = (root / "gateway/service.py").read_text(encoding="utf-8")
        required = (
            "FAKE_PROVIDER_URL: http://provider-fake:8090",
            "AI_GATEWAY_URL: http://gateway:8081",
            'os.getenv("FAKE_PROVIDER_URL", "http://provider-fake:8090")',
        )
        if not all(marker in compose + gateway for marker in required):
            raise RuntimeError("v2 inference path is not pinned to the local fake; refusing network execution")
    else:
        raise RuntimeError(f"unknown native comparison arm: {arm}")


def configure_transition_compose(root: Path, arm: str) -> dict[str, int]:
    """Isolate refs; disable build egress and pin runtime inference to the fake."""
    native_sync_runtime(root, arm)
    verify_local_provider_wiring(root, arm)
    ports = {"fake": free_port(), "edge": free_port()}
    text = (root / "compose.yaml").read_text(encoding="utf-8")
    if text.count("image: nginx:1.27-alpine") != 1:
        raise RuntimeError(f"{arm} does not use the expected shared edge image")
    text = replace_once(text, '      - "8090:8090"', f'      - "127.0.0.1:{ports["fake"]}:8090"', "provider-fake host port")
    text = replace_once(text, '      - "8000:80"', f'      - "127.0.0.1:{ports["edge"]}:80"', "edge host port")
    for service in ("provider-fake", "gateway", "app"):
        marker = f"    build: ./{service}"
        count = text.count(marker)
        if service == "gateway" and arm == "v1-coupled" and count == 0:
            continue
        if count != 1:
            raise RuntimeError(f"{arm} Compose has {count} build declarations for {service}; refusing an ambiguous offline build")
        replacement = f"    build:\n      context: ./{service}\n      network: none"
        text = text.replace(marker, replacement, 1)
    (root / "compose.yaml").write_text(text, encoding="utf-8")
    env_path = root / ".env"
    env_path.write_text(
        f"FAKE_OPENAI_KEY={SYNTHETIC_OPENAI_KEY}" + chr(10)
        + f"FAKE_ANTHROPIC_KEY={SYNTHETIC_ANTHROPIC_KEY}" + chr(10),
        encoding="utf-8",
    )
    env_path.chmod(0o600)
    return ports


class ComposeStack:
    def __init__(self, root: Path, *, ports: dict[str, int], timeout: int = 150, offline: bool = False):
        self.root = root
        self.ports = ports
        self.timeout = timeout
        self.offline = offline
        self.project = f"helpdesk-pilot-{uuid.uuid4().hex[:10]}"
        self.started = False

    def cmd(self, *args: str, check: bool = True, timeout: int | None = None) -> subprocess.CompletedProcess[bytes]:
        command = [
            "docker", "compose", "--project-directory", str(self.root),
            "--env-file", str(self.root / ".env"), "-p", self.project,
            "-f", str(self.root / "compose.yaml"), *args,
        ]
        result = subprocess.run(command, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, timeout=timeout or self.timeout)
        if check and result.returncode:
            text = (result.stderr + result.stdout).decode("utf-8", errors="replace")
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            detail = " | ".join(lines[-4:])[:700]
            detail = detail.replace(str(self.root), "<isolated-root>").replace(self.project, "<isolated-project>")
            detail = re.sub(r"\bsk-[A-Za-z0-9._-]+\b", "<redacted-key>", detail)
            detail = re.sub(r"(?i)bearer\s+[^\s,;]+", "Bearer <redacted>", detail)
            suffix = f"; diagnostic={detail}" if detail else ""
            raise RuntimeError(
                f"isolated Compose command failed ({args[0]}, exit={result.returncode}){suffix}"
            )
        return result

    def up(self, *, services: tuple[str, ...] = ("provider-fake", "gateway", "app", "edge")) -> None:
        # Compose can partially create services before reporting a failure.
        self.started = True
        arguments = ["up", "-d", "--build", "--force-recreate", "--wait", "--wait-timeout", "120"]
        if self.offline:
            arguments.extend(("--pull", "never"))
        arguments.extend(services)
        self.cmd(*arguments, timeout=240)

    def down(self) -> None:
        if self.started:
            # The project name is unique per harness run, so this removes only
            # its Compose-scoped named volumes and containers.
            self.cmd("down", "--volumes", "--remove-orphans", check=False, timeout=90)
            self.started = False

    def image_ids(self) -> dict[str, str]:
        result = self.cmd("images", "-q", check=False)
        lines = result.stdout.decode("utf-8", errors="replace").splitlines()
        return {f"image_{index}": value.strip() for index, value in enumerate(lines) if value.strip()}

    def logs_matching(self, service: str, expression: re.Pattern[str]) -> list[str]:
        result = self.cmd("logs", "--no-color", "--no-log-prefix", service, check=False, timeout=30)
        text = (result.stdout + result.stderr).decode("utf-8", errors="replace")
        return [line for line in text.splitlines() if expression.search(line)]

    def inspect_service(self, service: str, format_template: str) -> Any | None:
        container_id = self.cmd("ps", "-q", service, timeout=20).stdout.decode("utf-8").strip()
        if not container_id:
            return None
        try:
            inspected = subprocess.run(
                ["docker", "inspect", "--format", format_template, container_id],
                cwd=ROOT,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
                timeout=20,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if inspected.returncode:
            return None
        try:
            return json.loads(inspected.stdout.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None

    def service_state(self, service: str) -> dict[str, Any] | None:
        state = self.inspect_service(service, "{{json .State}}")
        return state if isinstance(state, dict) else None

    def named_volume(self, service: str, destination: str) -> str | None:
        mounts = self.inspect_service(service, "{{json .Mounts}}")
        if not isinstance(mounts, list):
            return None
        matches = [
            mount for mount in mounts
            if isinstance(mount, dict)
            and mount.get("Type") == "volume"
            and mount.get("Destination") == destination
            and isinstance(mount.get("Name"), str)
        ]
        return matches[0]["Name"] if len(matches) == 1 else None


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http_json(
    url: str,
    *,
    method: str = "GET",
    payload: Any = None,
    timeout: float = 10.0,
    extra_headers: dict[str, str] | None = None,
    follow_redirects: bool = True,
) -> tuple[int, Any, dict[str, str]]:
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if extra_headers:
        headers.update(extra_headers)
    request = Request(url, data=body, headers=headers, method=method)
    try:
        response_stream = (
            urlopen(request, timeout=timeout)
            if follow_redirects
            else build_opener(_NoRedirectHandler()).open(request, timeout=timeout)
        )
        with response_stream as response:
            raw = response.read()
            status = response.status
            response_headers = {key.lower(): value for key, value in response.headers.items()}
    except HTTPError as error:
        raw = error.read()
        status = error.code
        response_headers = {key.lower(): value for key, value in error.headers.items()}
    except (URLError, TimeoutError, OSError) as error:
        raise RuntimeError(f"HTTP request to local isolated stack failed: {type(error).__name__}") from error
    try:
        result = json.loads(raw.decode("utf-8")) if raw else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        result = None
    return status, result, response_headers


def wait_health(url: str, timeout: float = 100.0, *, label: str = "service") -> None:
    deadline = time.monotonic() + timeout
    last_status: int | None = None
    last_error: str | None = None
    while time.monotonic() < deadline:
        try:
            status, _, _ = http_json(url, timeout=2)
            last_status = status
            if status == 200:
                return
            last_error = None
        except RuntimeError as error:
            last_error = str(error)
        time.sleep(0.25)
    raise RuntimeError(
        f"local {label} at port {url.rsplit(':', 1)[-1]} did not become healthy before timeout; "
        f"last_status={last_status}; last_error={last_error}"
    )


def wait_compose_healthy(
    stack: ComposeStack,
    service: str,
    *,
    timeout: float = 60.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_state: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        last_state = stack.service_state(service)
        health = last_state.get("Health") if last_state else None
        if (
            last_state
            and last_state.get("Status") == "running"
            and isinstance(health, dict)
            and health.get("Status") == "healthy"
        ):
            return {
                "status": last_state.get("Status"),
                "health": health.get("Status"),
            }
        time.sleep(0.25)
    status = last_state.get("Status") if last_state else None
    health_status = (
        last_state.get("Health", {}).get("Status")
        if last_state and isinstance(last_state.get("Health"), dict)
        else None
    )
    raise RuntimeError(
        f"local Compose service {service} did not become healthy before timeout; "
        f"status={status}; health={health_status}"
    )


def redis_config_value(stack: ComposeStack, setting: str) -> str | None:
    result = stack.cmd(
        "exec", "-T", "redis", "redis-cli", "--raw", "CONFIG", "GET", setting,
        timeout=20,
    )
    values = result.stdout.decode("utf-8", errors="replace").splitlines()
    return values[1].strip() if len(values) == 2 else None


def completed_report_snapshot(stack: ComposeStack, job_id: str) -> dict[str, Any]:
    expected_result_path = f"/reports/topics/{job_id}"
    status_url = edge_url(stack) + f"/reports/topics/status/{job_id}"
    status, _, headers = http_json(status_url, timeout=10, follow_redirects=False)
    location = headers.get("location")
    result_url = (
        location
        if location and location.startswith("http://")
        else edge_url(stack) + (location or expected_result_path)
    )
    result_status, result, _ = http_json(result_url, timeout=20, follow_redirects=False)
    return {
        "status_http_status": status,
        "status_location": location,
        "result_http_status": result_status,
        "result": result,
    }


def observe_pending_report(status_url: str) -> dict[str, Any]:
    status, body, _ = http_json(status_url, timeout=10, follow_redirects=False)
    state = str(body.get("state", "unknown")) if isinstance(body, dict) else "unknown"
    if status != 200 or not isinstance(body, dict) or state != "pending":
        raise RuntimeError(
            f"report job was expected to remain pending (HTTP 200, state=pending); "
            f"observed HTTP {status}, state={state}"
        )
    return {"http_status": status, "state": state}


def poll_report_completion(status_url: str, *, timeout: float = 240) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    pending_http_200_observed = False
    terminal_state = "unknown"
    failure_reason_sanitized = False
    while time.monotonic() < deadline:
        status, body, headers = http_json(status_url, timeout=10, follow_redirects=False)
        if status == 404:
            raise RuntimeError("report job disappeared before reaching a terminal state")
        if status == 303:
            return {
                "terminal_http_status": status,
                "terminal_location": headers.get("location"),
                "terminal_state": "completed",
                "pending_http_200_observed": pending_http_200_observed,
                "failure_reason_sanitized": False,
            }
        if status != 200 or not isinstance(body, dict):
            raise RuntimeError(f"unexpected report-job status response: HTTP {status}")
        terminal_state = str(body.get("state", "unknown"))
        if terminal_state in {"pending", "running"}:
            pending_http_200_observed = True
        if terminal_state == "failed":
            failure_reason_sanitized = body.get("reason") == PUBLIC_REPORT_FAILURE
            break
        time.sleep(0.25)
    return {
        "terminal_http_status": None,
        "terminal_location": None,
        "terminal_state": terminal_state if terminal_state != "unknown" else "timeout",
        "pending_http_200_observed": pending_http_200_observed,
        "failure_reason_sanitized": failure_reason_sanitized,
    }


def edge_url(stack: ComposeStack) -> str:
    return f"http://127.0.0.1:{stack.ports['edge']}"


def fake_url(stack: ComposeStack) -> str:
    return f"http://127.0.0.1:{stack.ports['fake']}"


def fake_reset(stack: ComposeStack) -> None:
    status, _, _ = http_json(fake_url(stack) + "/admin/reset", method="POST", payload={})
    if status != 200:
        raise RuntimeError("provider-fake reset endpoint did not return HTTP 200")


def fake_set_mode(stack: ComposeStack, provider: str, mode: str) -> None:
    status, _, _ = http_json(
        fake_url(stack) + "/admin/failures", method="POST",
        payload={"provider": provider, "mode": mode},
    )
    if status != 200:
        raise RuntimeError("provider-fake failure mode could not be configured")


def fake_calls(stack: ComposeStack) -> list[dict[str, Any]]:
    status, payload, _ = http_json(fake_url(stack) + "/admin/calls?last=5000", timeout=15)
    if status != 200 or not isinstance(payload, list):
        raise RuntimeError("provider-fake call summary was unavailable")
    return payload


def summarize_calls(calls: list[dict[str, Any]]) -> dict[str, Any]:
    counts: collections.Counter[tuple[str, str, str, str]] = collections.Counter()
    durations: list[int] = []
    pending = 0
    for call in calls:
        key = (
            str(call.get("provider", "unknown")), str(call.get("model", "unknown")),
            str(call.get("task") or "unclassified"), str(call.get("status") or "pending"),
        )
        counts[key] += 1
        duration = call.get("duration_ms")
        if isinstance(duration, int):
            durations.append(duration)
        else:
            pending += 1
    return {
        "total": len(calls),
        "by_provider_model_task_status": [
            {"provider": key[0], "model": key[1], "task": key[2], "status": key[3], "count": count}
            for key, count in sorted(counts.items())
        ],
        "duration_ms": {
            "count": len(durations),
            "min": min(durations) if durations else None,
            "median": sorted(durations)[len(durations) // 2] if durations else None,
            "max": max(durations) if durations else None,
        },
        "unfinished_at_observation": pending,
    }


def wait_calls_stable(stack: ComposeStack, expected_minimum: int, timeout: float = 85.0) -> list[dict[str, Any]]:
    deadline = time.monotonic() + timeout
    previous_count = -1
    stable_since = time.monotonic()
    latest: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        latest = fake_calls(stack)
        count = len(latest)
        all_finished = all(call.get("duration_ms") is not None for call in latest)
        if count != previous_count:
            previous_count = count
            stable_since = time.monotonic()
        if count >= expected_minimum and all_finished and time.monotonic() - stable_since >= 2.0:
            break
        time.sleep(0.5)
    return latest


def post_classification(stack: ComposeStack, *, timeout: float = 35.0) -> dict[str, Any]:
    payload = {"ticket_id": "PILOT-SYNTHETIC-001", "text": "Meu pedido de teste chegou atrasado."}
    started = time.monotonic()
    try:
        status, body, headers = http_json(
            edge_url(stack) + "/tickets/classification", method="POST", payload=payload, timeout=timeout,
        )
        elapsed = time.monotonic() - started
    except RuntimeError as error:
        elapsed = time.monotonic() - started
        return {"status": None, "latency_seconds": round(elapsed, 3), "transport_error": str(error)}
    result: dict[str, Any] = {
        "status": status,
        "latency_seconds": round(elapsed, 3),
        "content_type": headers.get("content-type"),
    }
    if status == 200 and isinstance(body, dict):
        result["response_shape_valid"] = isinstance(body.get("category"), str) and isinstance(body.get("priority"), str)
    return result


def runtime_config(stack: ComposeStack) -> dict[str, Any]:
    code = (
        "import json,service; p=service.CONFIG.get('capability_policies',{}).get('ticket.classify',{}); "
        "print(json.dumps({'upstream_timeout_seconds':p.get('upstream_timeout_seconds'),"
        "'max_total_seconds':p.get('max_total_seconds')},sort_keys=True))"
    )
    result = stack.cmd("exec", "-T", "gateway", "python", "-c", code, timeout=20)
    try:
        value = json.loads(result.stdout.decode("utf-8").strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError) as error:
        raise RuntimeError("could not verify classification policy loaded in gateway container") from error
    return value


def run_f1(parent: Path, current: Path, source_meta: dict[str, Any]) -> dict[str, Any]:
    working = parent / "f1-current"
    shutil.copytree(current, working)
    ports = configure_compose(working)
    configure_f1_sync_healthcheck(working)
    source_meta["f1_temporary_validation_overrides"] = [
        (
            "In the isolated F1 copy only, app healthcheck path /ready -> /health; "
            "the harness selects helpdesk.sync_runtime:app, which exposes /health, "
            "while /ready is registered only by helpdesk.asgi:app."
        )
    ]
    stack = ComposeStack(working, ports=ports)
    dataset_hash, ticket_rows = dataset_digest(working)
    result: dict[str, Any] = {
        "source": source_meta,
        "runtime": APP_RUNTIME,
        "source_sha256": source_digest(working),
        "dataset": {"sha256": dataset_hash, "ticket_rows": ticket_rows},
        "measurements": {},
    }
    try:
        stack.up()
        wait_health(edge_url(stack) + "/health", label="edge")
        result["gateway_policy_loaded"] = runtime_config(stack)
        if result["gateway_policy_loaded"] != {"upstream_timeout_seconds": 2, "max_total_seconds": 12}:
            raise RuntimeError("gateway container did not load the intended 2s/12s classification policy")

        fake_reset(stack)
        result["measurements"]["normal"] = post_classification(stack)

        fake_reset(stack)
        fake_set_mode(stack, "openai", "error_429")
        result["measurements"]["provider_429_fallback"] = post_classification(stack)
        result["measurements"]["provider_429_fallback"]["provider_calls"] = summarize_calls(fake_calls(stack))

        fake_reset(stack)
        fake_set_mode(stack, "openai", "slow")
        fake_set_mode(stack, "anthropic", "slow")
        result["measurements"]["slow_stress"] = post_classification(stack)
        result["measurements"]["slow_stress"]["provider_calls"] = summarize_calls(fake_calls(stack))
        result["measurements"]["slow_stress"]["classification"] = "stress_only"
        result["measurements"]["slow_stress"]["evaluation_scope"] = "not_an_acceptance_criterion"

        timeout_runs = []
        fake_reset(stack)
        fake_set_mode(stack, "openai", "timeout")
        fake_set_mode(stack, "anthropic", "timeout")
        for _ in range(2):
            timeout_runs.append(post_classification(stack))
        result["measurements"]["repeated_timeout"] = {
            "runs": timeout_runs,
            "provider_calls": summarize_calls(fake_calls(stack)),
        }

        fake_reset(stack)
        recovery = post_classification(stack)
        result["measurements"]["recovery_after_timeouts"] = recovery
        normal = result["measurements"]["normal"]
        fallback = result["measurements"]["provider_429_fallback"]
        result["criteria"] = {
            "normal_under_3_seconds": criterion_status(normal.get("status") == 200 and normal["latency_seconds"] <= 3.0),
            "provider_429_fallback_succeeded": criterion_status(fallback.get("status") == 200),
            "timeout_responses_before_15_seconds_without_edge_504": criterion_status(all(
                run.get("status") not in {None, 504} and run["latency_seconds"] < 15.0
                for run in timeout_runs
            )),
            "normal_recovery_after_repeated_timeouts": criterion_status(
                recovery.get("status") == 200 and recovery["latency_seconds"] <= 3.0
            ),
        }
    finally:
        stack.down()
    return result


def report_request(stack: ComposeStack, *, start: str, end: str) -> dict[str, Any]:
    started = time.monotonic()
    try:
        status, body, headers = http_json(
            edge_url(stack) + "/reports/topics", method="POST",
            payload={"start": start, "end": end}, timeout=40,
        )
        elapsed = time.monotonic() - started
    except RuntimeError as error:
        return {"status": None, "latency_seconds": round(time.monotonic() - started, 3), "transport_error": str(error)}
    result: dict[str, Any] = {"status": status, "latency_seconds": round(elapsed, 3), "content_type": headers.get("content-type")}
    if status == 200 and isinstance(body, dict):
        result["result_summary"] = {
            "total_tickets": body.get("total_tickets"),
            "topic_count": len(body.get("topics", [])) if isinstance(body.get("topics"), list) else None,
        }
    return result


def run_comparison(
    parent: Path,
    shared: Path,
    shared_meta: dict[str, Any],
    repetitions: int,
    period_start: str,
    period_end: str,
) -> dict[str, Any]:
    snapshots: dict[str, tuple[Path, dict[str, Any]]] = {}
    for label, ref in (("baseline", BASELINE), ("candidate", CANDIDATE)):
        snapshots[label] = snapshot_for_comparison(ref, shared, parent)
    roots = {label: value[0] for label, value in snapshots.items()}
    shared_hashes = {label: source_digest(root, shared_only=True) for label, root in roots.items()}
    if len(set(shared_hashes.values())) != 1:
        raise RuntimeError("comparison arms do not share identical Compose, gateway, fake, edge, and dataset files")
    dataset_meta = {label: dataset_digest(root) for label, root in roots.items()}
    if len({value[0] for value in dataset_meta.values()}) != 1:
        raise RuntimeError("baseline and candidate datasets differ; refusing a non-paired comparison")
    records = []
    expected_batches = (dataset_meta["baseline"][1] + 149) // 150
    for repetition in range(1, repetitions + 1):
        for label in ("baseline", "candidate"):
            run_root = parent / f"compare-{label}-{repetition}"
            shutil.copytree(roots[label], run_root)
            ports = configure_compose(run_root)
            stack = ComposeStack(run_root, ports=ports, timeout=180)
            record: dict[str, Any] = {
                "arm": label,
                "repetition": repetition,
                "source": snapshots[label][1],
                "source_sha256": source_digest(roots[label]),
                "runtime": APP_RUNTIME,
                "period": {"start": period_start, "end": period_end},
                "dataset_sha256": dataset_meta[label][0],
                "dataset_ticket_rows": dataset_meta[label][1],
                "shared_infrastructure_sha256": shared_hashes[label],
            }
            try:
                stack.up()
                wait_health(edge_url(stack) + "/health", label="edge")
                fake_reset(stack)
                record["gateway_policy_loaded"] = runtime_config(stack)
                record["http"] = report_request(stack, start=period_start, end=period_end)
                observed = wait_calls_stable(stack, expected_batches, timeout=85)
                record["provider_calls"] = summarize_calls(observed)
                record["image_ids"] = stack.image_ids()
            finally:
                stack.down()
            records.append(record)
    app_changes = git_text(
        "diff", "--name-only", "--no-renames", BASELINE, CANDIDATE, "--", "app/helpdesk"
    ).splitlines()
    return {
        "baseline_commit": snapshots["baseline"][1],
        "candidate_commit": snapshots["candidate"][1],
        "application_changed_files": app_changes,
        "shared_runtime_infrastructure_from": shared_meta,
        "shared_source_hashes": shared_hashes,
        "expected_report_batches": expected_batches,
        "repetitions": repetitions,
        "paired_runs": records,
        "criteria": {
            "shared_infrastructure_identical": criterion_status(len(set(shared_hashes.values())) == 1),
            "datasets_identical": criterion_status(len({value[0] for value in dataset_meta.values()}) == 1),
            "same_sync_runtime": criterion_status(all(record["runtime"] == APP_RUNTIME for record in records)),
            "all_report_requests_returned_200": criterion_status(bool(records) and all(
                record["http"].get("status") == 200 for record in records
            )),
        },
        "interpretation": "Both arms run helpdesk.sync_runtime:app with byte-identical edge, gateway, provider fake, Compose, and dataset. The two source refs are post-decoupling; only the listed helpdesk application files differ, so this pair does not measure the original gateway-decoupling effect. A 504 is recorded as the synchronous edge response, not as a successful report result.",
    }


def run_transition_comparison(
    parent: Path,
    repetitions: int,
    period_start: str,
    period_end: str,
) -> dict[str, Any]:
    specs = (
        ("v1-coupled", TRANSITION_BASELINE),
        ("v2-decoupled", TRANSITION_CANDIDATE),
    )
    snapshots: dict[str, tuple[Path, dict[str, Any]]] = {}
    for arm, ref in specs:
        commit, tree = commit_and_tree(ref)
        if commit != ref:
            raise RuntimeError(f"{arm} did not resolve to its pinned commit")
        root = parent / f"native-{arm}"
        root.mkdir()
        safe_extract_archive(commit, root)
        runtime = native_sync_runtime(root, arm)
        snapshots[arm] = (root, {
            "commit": commit,
            "tree": tree,
            "runtime": runtime,
            "source_sha256": source_digest(root),
        })

    roots = {arm: item[0] for arm, item in snapshots.items()}
    common = {
        arm: scoped_source_digest(root, ("edge/", "provider-fake/", "data/"))
        for arm, root in roots.items()
    }
    if common["v1-coupled"][1] != common["v2-decoupled"][1]:
        raise RuntimeError("native refs do not have the same allowlisted edge, fake-provider, and dataset files")
    if common["v1-coupled"][0] != common["v2-decoupled"][0]:
        raise RuntimeError("native refs have different shared edge, fake-provider, or dataset contents")
    datasets = {arm: dataset_digest(root) for arm, root in roots.items()}
    if datasets["v1-coupled"] != datasets["v2-decoupled"]:
        raise RuntimeError("native refs do not use an identical synthetic ticket dataset")

    route_hashes: dict[str, str] = {}
    for arm, root in roots.items():
        route_source = (root / "app/helpdesk/main.py").read_bytes()
        if b'@app.post("/reports/topics")' not in route_source or b"def topics_report(period: PeriodInput)" not in route_source:
            raise RuntimeError(f"{arm} does not expose the characterized synchronous report route")
        route_hashes[arm] = hashlib.sha256(route_source).hexdigest()
        edge_config = (root / "edge/nginx.conf").read_text(encoding="utf-8")
        if "proxy_read_timeout 30s;" not in edge_config:
            raise RuntimeError(f"{arm} edge does not retain the characterized 30-second read timeout")
    if route_hashes["v1-coupled"] != route_hashes["v2-decoupled"]:
        raise RuntimeError("native synchronous report route source differs; request/response contract is not safely comparable")

    records: list[dict[str, Any]] = []
    for repetition in range(1, repetitions + 1):
        order = ("v1-coupled", "v2-decoupled") if repetition % 2 else ("v2-decoupled", "v1-coupled")
        for arm in order:
            source_root = roots[arm]
            run_root = parent / f"transition-{arm}-{repetition}"
            shutil.copytree(source_root, run_root)
            source_sha = source_digest(source_root)
            ports = configure_transition_compose(run_root, arm)
            stack = ComposeStack(run_root, ports=ports, timeout=180, offline=True)
            services = (
                ("provider-fake", "app", "edge")
                if arm == "v1-coupled"
                else ("provider-fake", "gateway", "app", "edge")
            )
            record: dict[str, Any] = {
                "arm": arm,
                "repetition": repetition,
                "order_in_pair": 1 if arm == order[0] else 2,
                "source": snapshots[arm][1],
                "source_sha256": source_sha,
                "runtime": snapshots[arm][1]["runtime"],
                "period": {"start": period_start, "end": period_end},
                "dataset_sha256": datasets[arm][0],
                "dataset_ticket_rows": datasets[arm][1],
                "shared_edge_fake_dataset_sha256": common[arm][0],
            }
            try:
                stack.cmd("config", "--quiet", timeout=30)
                stack.up(services=services)
                wait_health(edge_url(stack) + "/health", label=f"{arm} edge")
                fake_reset(stack)
                record["http"] = report_request(stack, start=period_start, end=period_end)
                record["provider_calls_at_edge_response"] = summarize_calls(fake_calls(stack))
                time.sleep(11)
                record["provider_calls_11s_after_edge_response"] = summarize_calls(fake_calls(stack))
                record["image_ids"] = stack.image_ids()
            finally:
                stack.down()
            records.append(record)

    return {
        "baseline": snapshots["v1-coupled"][1],
        "candidate": snapshots["v2-decoupled"][1],
        "shared_inputs": {
            "sha256": common["v1-coupled"][0],
            "files": common["v1-coupled"][1],
            "dataset_sha256": datasets["v1-coupled"][0],
            "dataset_ticket_rows": datasets["v1-coupled"][1],
            "synchronous_report_route_source_sha256": route_hashes["v1-coupled"],
            "edge_read_timeout_seconds": 30,
        },
        "repetitions": repetitions,
        "paired_runs": records,
        "criteria": {
            "shared_edge_fake_dataset_identical": criterion_status(common["v1-coupled"][0] == common["v2-decoupled"][0]),
            "datasets_identical": criterion_status(datasets["v1-coupled"] == datasets["v2-decoupled"]),
            "synchronous_report_route_identical": criterion_status(route_hashes["v1-coupled"] == route_hashes["v2-decoupled"]),
            "all_report_requests_returned_200": criterion_status(bool(records) and all(
                record["http"].get("status") == 200 for record in records
            )),
        },
        "interpretation": (
            "This comparison estimates the bundled native synchronous v1-to-v2 transition on the same synthetic local workload. "
            "The app topology and inference path differ by design, so the result cannot isolate gateway causality. "
            "HTTP 504 remains a failed synchronous response even if provider-fake calls finish afterward. "
            "Image builds run without network access, inference URLs are checked against the local fake-provider, and only loopback ports are published."
        ),
    }


def safe_log_event(
    stack: ComposeStack,
    service: str,
    marker: str,
    *,
    job_id: str | None = None,
) -> list[dict[str, str]]:
    if marker == "gateway":
        pattern = re.compile(r"gateway_admission_rejected status_code=(\d+) diagnostic_code=([a-z_]+) correlation_id=([0-9a-f]{32})")
        fields = ("status_code", "diagnostic_code", "correlation_id")
    else:
        job_pattern = f"job_id={re.escape(job_id)}" if job_id else r"job_id=[^ ]+"
        pattern = re.compile(
            rf"report_job_failed {job_pattern} status_code=(\d+) diagnostic_code=([a-z_]+) correlation_id=([0-9a-f]{{32}})"
        )
        fields = ("status_code", "diagnostic_code", "correlation_id")
    events = []
    for line in stack.logs_matching(service, pattern):
        match = pattern.search(line)
        if match:
            events.append(dict(zip(fields, match.groups())))
    return events


def run_admission_case(parent: Path, current: Path, key: str, expected_code: str, label: str) -> dict[str, Any]:
    working = parent / f"admission-{label}"
    shutil.copytree(current, working)
    ports = configure_compose(working, runtime=ASGI_RUNTIME, app_key=key)
    stack = ComposeStack(working, ports=ports)
    record: dict[str, Any] = {"case": label, "expected_diagnostic_code": expected_code, "runtime": ASGI_RUNTIME}
    try:
        stack.up()
        wait_health(edge_url(stack) + "/health", label="edge")
        fake_reset(stack)
        status, accepted, _ = http_json(
            edge_url(stack) + "/reports/topics", method="POST",
            payload={"start": "2026-08-01", "end": "2026-08-31"}, timeout=10,
        )
        record["accepted_http_status"] = status
        if status != 202 or not isinstance(accepted, dict) or not isinstance(accepted.get("status_url"), str):
            raise RuntimeError(f"ASGI report submission did not return the expected 202 contract in {label}")
        status_url = edge_url(stack) + accepted["status_url"]
        deadline = time.monotonic() + 60
        job_state = "unknown"
        public_reason_sanitized = False
        while time.monotonic() < deadline:
            response_status, status_body, _ = http_json(status_url, timeout=5)
            if response_status == 404:
                raise RuntimeError("report job disappeared before completion while application was not restarted")
            if isinstance(status_body, dict):
                job_state = str(status_body.get("state", "unknown"))
                if job_state == "failed":
                    public_reason_sanitized = status_body.get("reason") == PUBLIC_REPORT_FAILURE
                    break
                if job_state == "completed":
                    break
            time.sleep(0.25)
        record["job_state"] = job_state
        record["public_reason_sanitized"] = public_reason_sanitized
        record["provider_calls"] = summarize_calls(fake_calls(stack))
        record["gateway_diagnostics"] = safe_log_event(stack, "gateway", "gateway")
        record["application_diagnostics"] = safe_log_event(stack, "app", "app")
        gateway_ids = {event["correlation_id"] for event in record["gateway_diagnostics"] if event["diagnostic_code"] == expected_code}
        app_ids = {event["correlation_id"] for event in record["application_diagnostics"] if event["diagnostic_code"] == expected_code}
        record["expected_reason_observed_at_gateway"] = bool(gateway_ids)
        record["expected_reason_observed_at_application"] = bool(app_ids)
        record["matching_correlation_id"] = bool(gateway_ids & app_ids)
        record["provider_calls_absent_for_budget_rejection"] = (
            criterion_status(record["provider_calls"]["total"] == 0)
            if expected_code == "admission_budget_limit" else "not_applicable"
        )
        record["criteria"] = {
            "job_failed_with_expected_admission_reason": criterion_status(
                job_state == "failed" and bool(gateway_ids) and bool(app_ids)
            ),
            "public_reason_sanitized": criterion_status(public_reason_sanitized),
            "matching_correlation_id": criterion_status(record["matching_correlation_id"]),
            "budget_rejection_prevented_provider_calls": record["provider_calls_absent_for_budget_rejection"],
        }
    finally:
        stack.down()
    return record


def run_admission(parent: Path, current: Path) -> dict[str, Any]:
    return {
        "cases": [
            run_admission_case(parent, current, "sk-helpdesk-budget-demo-0001", "admission_budget_limit", "budget"),
            run_admission_case(parent, current, "sk-helpdesk-rate-demo-0001", "admission_request_limit", "request_rate"),
        ],
        "provider_429_is_separate": "The F1 provider_429_fallback case exercises provider response 429 and records fake-provider calls; gateway admission diagnostics are collected separately here.",
    }


def gateway_request(base_url: str, key: str) -> int:
    payload = {"capability": "ticket.classify", "task": "classify", "content": "synthetic delayed order", "max_output_tokens": 100, "stream": False}
    status, _, _ = http_json(
        base_url + "/v1/completions", method="POST", payload=payload,
        timeout=20, extra_headers={"Authorization": f"Bearer {key}"},
    )
    return status


def run_state(
    parent: Path,
    current: Path,
    period_start: str,
    period_end: str,
) -> dict[str, Any]:
    working = parent / "state-current"
    shutil.copytree(current, working)
    ports = configure_compose(working, runtime=ASGI_RUNTIME, add_gateway2=True)
    stack = ComposeStack(working, ports=ports, timeout=300)
    dataset_hash, dataset_rows = dataset_digest(working)
    recovery_period = {"start": period_start, "end": period_start}
    record: dict[str, Any] = {
        "runtime": ASGI_RUNTIME,
        "period": {"start": period_start, "end": period_end},
        "restart_test_period": recovery_period,
        "dataset": {"sha256": dataset_hash, "ticket_rows": dataset_rows},
        "report_workload": {"batch_size": 150, "max_parallel_batches": 8},
        "gateway_key_policy": "sk-helpdesk-rate-demo-0001 is limited to one request/minute",
    }
    try:
        stack.up(services=("provider-fake", "gateway", "gateway2", "app", "report-worker", "edge"))
        wait_health(edge_url(stack) + "/health", label="edge")
        wait_health(f"http://127.0.0.1:{ports['gateway']}/health", label="gateway-1")
        wait_health(f"http://127.0.0.1:{ports['gateway2']}/health", label="gateway-2")
        record["report_worker_healthy"] = True  # Compose --wait requires its Redis-backed healthcheck.

        key = "sk-helpdesk-rate-demo-0001"
        gateway1 = f"http://127.0.0.1:{ports['gateway']}"
        gateway2 = f"http://127.0.0.1:{ports['gateway2']}"
        record["gateway1_first_request"] = gateway_request(gateway1, key)
        record["gateway2_request_with_shared_quota"] = gateway_request(gateway2, key)
        stack.cmd("restart", "gateway", timeout=60)
        wait_health(gateway1 + "/health", timeout=40, label="gateway-1-after-restart")
        record["gateway1_request_after_restart"] = gateway_request(gateway1, key)

        fake_reset(stack)
        accepted_status, accepted, accepted_headers = http_json(
            edge_url(stack) + "/reports/topics", method="POST",
            payload={"start": period_start, "end": period_end}, timeout=15,
        )
        if accepted_status != 202 or not isinstance(accepted, dict) or not isinstance(accepted.get("status_url"), str):
            raise RuntimeError("ASGI report submission did not return the expected 202 contract")
        job_id = str(accepted.get("job_id", ""))
        if not job_id:
            raise RuntimeError("ASGI report submission omitted its job id")
        status_url = edge_url(stack) + accepted["status_url"]
        accepted_location = accepted_headers.get("location")
        record["submission"] = {
            "http_status": accepted_status,
            "location": accepted_location,
            "retry_after": accepted_headers.get("retry-after"),
            "job_id": job_id,
            "status_url": accepted["status_url"],
        }

        deadline = time.monotonic() + 240
        pending_observed = False
        max_completed_batches = 0
        observed_total_batches = 0
        terminal_status = None
        terminal_headers: dict[str, str] = {}
        terminal_state = "unknown"
        while time.monotonic() < deadline:
            status, body, headers = http_json(status_url, timeout=10, follow_redirects=False)
            if status == 404:
                raise RuntimeError("Redis-backed report job disappeared before app restart")
            if status == 303:
                terminal_status = status
                terminal_headers = headers
                terminal_state = "completed"
                break
            if status != 200 or not isinstance(body, dict):
                raise RuntimeError(f"unexpected report-job status response: HTTP {status}")
            terminal_state = str(body.get("state", "unknown"))
            if terminal_state in {"pending", "running"}:
                pending_observed = True
                max_completed_batches = max(max_completed_batches, int(body.get("completed_batches", 0)))
                observed_total_batches = max(observed_total_batches, int(body.get("total_batches", 0)))
            if terminal_state == "failed":
                break
            time.sleep(0.25)

        record["polling"] = {
            "pending_http_200_observed": pending_observed,
            "terminal_http_status": terminal_status,
            "terminal_state": terminal_state,
            "completed_batches_observed": max_completed_batches,
            "total_batches_observed": observed_total_batches,
            "location": terminal_headers.get("location"),
        }
        result_location = terminal_headers.get("location")
        expected_result_path = f"/reports/topics/{job_id}"
        result_url = (
            result_location
            if result_location and result_location.startswith("http://")
            else edge_url(stack) + (result_location or expected_result_path)
        )
        result_status, result_body, _ = http_json(result_url, timeout=20, follow_redirects=False)
        result_summary: dict[str, Any] = {
            "http_status": result_status,
            "total_tickets": result_body.get("total_tickets") if isinstance(result_body, dict) else None,
            "topic_count": len(result_body.get("topics", []))
            if isinstance(result_body, dict) and isinstance(result_body.get("topics"), list)
            else None,
        }
        record["result"] = result_summary
        record["observed_report_batches"] = observed_total_batches

        # The job and result are checked after only the application process is
        # restarted; Redis and report-worker remain running throughout.
        stack.cmd("restart", "app", timeout=60)
        wait_health(edge_url(stack) + "/ready", timeout=40, label="app-after-restart")
        persisted_status, _, persisted_headers = http_json(status_url, timeout=10, follow_redirects=False)
        persisted_location = persisted_headers.get("location")
        persisted_url = (
            persisted_location
            if persisted_location and persisted_location.startswith("http://")
            else edge_url(stack) + (persisted_location or expected_result_path)
        )
        persisted_result_status, persisted_result, _ = http_json(
            persisted_url, timeout=20, follow_redirects=False
        )
        record["after_app_restart"] = {
            "status_http_status": persisted_status,
            "status_location": persisted_location,
            "result_http_status": persisted_result_status,
            "total_tickets": persisted_result.get("total_tickets")
            if isinstance(persisted_result, dict)
            else None,
            "topic_count": len(persisted_result.get("topics", []))
            if isinstance(persisted_result, dict) and isinstance(persisted_result.get("topics"), list)
            else None,
        }

        worker_before_state = stack.service_state("report-worker")
        stack.cmd("stop", "--timeout", "30", "report-worker", timeout=60)
        fake_reset(stack)
        worker_submission_status, worker_accepted, worker_headers = http_json(
            edge_url(stack) + "/reports/topics", method="POST",
            payload=recovery_period, timeout=15,
        )
        worker_job_id = (
            str(worker_accepted.get("job_id", ""))
            if isinstance(worker_accepted, dict)
            else ""
        )
        worker_status_url = (
            edge_url(stack) + str(worker_accepted.get("status_url", ""))
            if isinstance(worker_accepted, dict)
            else ""
        )
        if worker_submission_status != 202 or not worker_job_id or not worker_status_url:
            raise RuntimeError("report submission while report-worker was stopped did not return HTTP 202")
        worker_pending_before_start = observe_pending_report(worker_status_url)
        stack.cmd("start", "report-worker", timeout=60)
        worker_after_health = wait_compose_healthy(stack, "report-worker", timeout=60)
        worker_terminal = poll_report_completion(worker_status_url)
        worker_snapshot = completed_report_snapshot(stack, worker_job_id)
        worker_result = worker_snapshot["result"]
        worker_failure_diagnostics = safe_log_event(
            stack, "report-worker", "worker", job_id=worker_job_id,
        )
        worker_expected_location = f"/reports/topics/{worker_job_id}"
        worker_topics = worker_result.get("topics") if isinstance(worker_result, dict) else None
        record["after_worker_restart"] = {
            "restart_mode": "graceful worker stop, queue a report while stopped, then start the same Compose service",
            "worker_before_restart": {
                "status": worker_before_state.get("Status") if worker_before_state else None,
                "health": worker_before_state.get("Health", {}).get("Status")
                if worker_before_state and isinstance(worker_before_state.get("Health"), dict)
                else None,
            },
            "worker_after_restart": worker_after_health,
            "submission_http_status": worker_submission_status,
            "job_id": worker_job_id,
            "pending_before_worker_start_http_status": worker_pending_before_start["http_status"],
            "pending_before_worker_start_state": worker_pending_before_start["state"],
            "pending_http_200_observed_after_start": worker_terminal["pending_http_200_observed"],
            "terminal_state": worker_terminal["terminal_state"],
            "terminal_http_status": worker_terminal["terminal_http_status"],
            "terminal_location": worker_terminal["terminal_location"],
            "failure_reason_sanitized": worker_terminal["failure_reason_sanitized"],
            "failure_diagnostics": worker_failure_diagnostics,
            "status_http_status": worker_snapshot["status_http_status"],
            "status_location": worker_snapshot["status_location"],
            "result_http_status": worker_snapshot["result_http_status"],
            "total_tickets": worker_result.get("total_tickets")
            if isinstance(worker_result, dict)
            else None,
            "topic_count": len(worker_topics) if isinstance(worker_topics, list) else None,
            "retry_after": worker_headers.get("retry-after"),
        }

        redis_volume_before = stack.named_volume("redis", "/data")
        stack.cmd("stop", "--timeout", "30", "report-worker", timeout=60)
        fake_reset(stack)
        redis_submission_status, redis_accepted, redis_headers = http_json(
            edge_url(stack) + "/reports/topics", method="POST",
            payload=recovery_period, timeout=15,
        )
        redis_job_id = (
            str(redis_accepted.get("job_id", ""))
            if isinstance(redis_accepted, dict)
            else ""
        )
        redis_status_url = (
            edge_url(stack) + str(redis_accepted.get("status_url", ""))
            if isinstance(redis_accepted, dict)
            else ""
        )
        if redis_submission_status != 202 or not redis_job_id or not redis_status_url:
            raise RuntimeError("report submission while report-worker was stopped did not return HTTP 202")
        redis_pending_before_restart = observe_pending_report(redis_status_url)
        stack.cmd("stop", "--timeout", "30", "redis", timeout=45)
        stack.cmd(
            "up", "-d", "--wait", "--wait-timeout", "90", "redis", timeout=120,
        )
        redis_health = wait_compose_healthy(stack, "redis", timeout=90)
        redis_volume_after = stack.named_volume("redis", "/data")
        redis_appendonly = redis_config_value(stack, "appendonly")
        redis_appendfsync = redis_config_value(stack, "appendfsync")
        wait_health(edge_url(stack) + "/health", timeout=60, label="edge-after-redis-restart")
        wait_health(gateway1 + "/health", timeout=60, label="gateway-1-after-redis-restart")
        wait_health(gateway2 + "/health", timeout=60, label="gateway-2-after-redis-restart")
        wait_health(edge_url(stack) + "/ready", timeout=60, label="app-after-redis-restart")
        stack.cmd("start", "report-worker", timeout=60)
        worker_health_after_redis = wait_compose_healthy(
            stack, "report-worker", timeout=60,
        )
        redis_terminal = poll_report_completion(redis_status_url)
        redis_pending_snapshot = completed_report_snapshot(stack, redis_job_id)
        redis_pending_result = redis_pending_snapshot["result"]
        redis_pending_topics = (
            redis_pending_result.get("topics")
            if isinstance(redis_pending_result, dict)
            else None
        )
        redis_failure_diagnostics = safe_log_event(
            stack, "report-worker", "worker", job_id=redis_job_id,
        )
        redis_control_snapshot = completed_report_snapshot(stack, job_id)
        redis_control_result = redis_control_snapshot["result"]
        record["after_redis_restart"] = {
            "restart_mode": "graceful Redis stop/start with the same named volume while a second report remains pending and the worker is stopped",
            "data_volume_before": redis_volume_before,
            "data_volume_after": redis_volume_after,
            "data_volume_identity_unchanged": bool(
                redis_volume_before and redis_volume_before == redis_volume_after
            ),
            "appendonly": redis_appendonly,
            "appendfsync": redis_appendfsync,
            "redis_health": redis_health,
            "edge_health_http_status": 200,
            "gateway1_health_http_status": 200,
            "gateway2_health_http_status": 200,
            "app_ready_http_status": 200,
            "report_worker_health": worker_health_after_redis,
            "control_job_id": job_id,
            "control_status_http_status": redis_control_snapshot["status_http_status"],
            "control_result_http_status": redis_control_snapshot["result_http_status"],
            "control_result_matches_pre_restart": (
                result_status == 200
                and isinstance(result_body, dict)
                and persisted_status == 303
                and persisted_result_status == 200
                and isinstance(persisted_result, dict)
                and redis_control_snapshot["status_http_status"] == 303
                and redis_control_snapshot["result_http_status"] == 200
                and isinstance(redis_control_result, dict)
                and redis_control_result == persisted_result
            ),
            "pending_job_id": redis_job_id,
            "pending_before_restart_http_status": redis_pending_before_restart["http_status"],
            "pending_before_restart_state": redis_pending_before_restart["state"],
            "pending_terminal_state": redis_terminal["terminal_state"],
            "pending_terminal_http_status": redis_terminal["terminal_http_status"],
            "pending_terminal_location": redis_terminal["terminal_location"],
            "pending_failure_reason_sanitized": redis_terminal["failure_reason_sanitized"],
            "pending_failure_diagnostics": redis_failure_diagnostics,
            "pending_status_http_status": redis_pending_snapshot["status_http_status"],
            "pending_status_location": redis_pending_snapshot["status_location"],
            "pending_result_http_status": redis_pending_snapshot["result_http_status"],
            "pending_total_tickets": redis_pending_result.get("total_tickets")
            if isinstance(redis_pending_result, dict)
            else None,
            "pending_topic_count": len(redis_pending_topics)
            if isinstance(redis_pending_topics, list)
            else None,
        }

        record["criteria"] = {
            "report_worker_healthy_before_submission": criterion_status(record["report_worker_healthy"]),
            "gateway_quota_is_shared_between_instances": criterion_status(
                record["gateway1_first_request"] == 200
                and record["gateway2_request_with_shared_quota"] == 429
            ),
            "gateway_restart_preserves_shared_quota": criterion_status(
                record["gateway1_request_after_restart"] == 429
            ),
            "submission_returns_202_location_and_retry_after": criterion_status(
                accepted_status == 202
                and accepted_location == accepted["status_url"]
                and accepted_headers.get("retry-after") == "1"
            ),
            "pending_poll_returns_200": criterion_status(pending_observed),
            "completed_status_returns_303_with_result_location": criterion_status(
                terminal_status == 303 and result_location == expected_result_path
            ),
            "separate_result_request_returns_200": criterion_status(
                result_status == 200 and isinstance(result_body, dict)
            ),
            "target_workload_has_5000_tickets_34_batches_15_topics": criterion_status(
                result_status == 200
                and result_summary["total_tickets"] == 5000
                and observed_total_batches == 34
                and result_summary["topic_count"] == 15
            ),
            "completed_job_survives_app_restart": criterion_status(
                persisted_status == 303
                and persisted_location == expected_result_path
                and persisted_result_status == 200
                and isinstance(persisted_result, dict)
            ),
            "report_result_survives_app_restart": criterion_status(
                isinstance(result_body, dict)
                and isinstance(persisted_result, dict)
                and persisted_result == result_body
            ),
            "report_worker_restart_returns_healthy": criterion_status(
                worker_after_health.get("status") == "running"
                and worker_after_health.get("health") == "healthy"
            ),
            "report_worker_restart_recovers_preexisting_pending_job": criterion_status(
                worker_submission_status == 202
                and worker_headers.get("retry-after") == "1"
                and worker_pending_before_start["http_status"] == 200
                and worker_pending_before_start["state"] == "pending"
                and worker_terminal["terminal_state"] == "completed"
                and worker_terminal["terminal_http_status"] == 303
                and worker_terminal["terminal_location"] == worker_expected_location
                and worker_snapshot["status_http_status"] == 303
                and worker_snapshot["status_location"] == worker_expected_location
                and worker_snapshot["result_http_status"] == 200
                and isinstance(worker_result, dict)
                and isinstance(worker_result.get("total_tickets"), int)
                and 0 < worker_result["total_tickets"] <= dataset_rows
                and isinstance(worker_topics, list)
                and len(worker_topics) == 15
            ),
            "graceful_redis_restart_reuses_same_named_volume": criterion_status(
                bool(redis_volume_before)
                and redis_volume_before == redis_volume_after
            ),
            "redis_aof_configuration_matches_compose": criterion_status(
                redis_appendonly == "yes" and redis_appendfsync == "everysec"
            ),
            "services_recover_healthy_after_redis_restart": criterion_status(
                redis_health.get("status") == "running"
                and redis_health.get("health") == "healthy"
                and worker_health_after_redis.get("status") == "running"
                and worker_health_after_redis.get("health") == "healthy"
                and record["after_redis_restart"]["edge_health_http_status"] == 200
                and record["after_redis_restart"]["gateway1_health_http_status"] == 200
                and record["after_redis_restart"]["gateway2_health_http_status"] == 200
                and record["after_redis_restart"]["app_ready_http_status"] == 200
            ),
            "completed_control_job_and_result_survive_redis_restart": criterion_status(
                result_status == 200
                and isinstance(result_body, dict)
                and persisted_status == 303
                and persisted_result_status == 200
                and isinstance(persisted_result, dict)
                and redis_control_snapshot["status_http_status"] == 303
                and redis_control_snapshot["result_http_status"] == 200
                and isinstance(redis_control_result, dict)
                and redis_control_result == persisted_result
            ),
            "pending_report_survives_graceful_redis_restart": criterion_status(
                redis_submission_status == 202
                and redis_headers.get("retry-after") == "1"
                and redis_pending_before_restart["http_status"] == 200
                and redis_pending_before_restart["state"] == "pending"
                and redis_terminal["terminal_state"] == "completed"
                and redis_terminal["terminal_http_status"] == 303
                and redis_terminal["terminal_location"] == f"/reports/topics/{redis_job_id}"
                and redis_pending_snapshot["status_http_status"] == 303
                and redis_pending_snapshot["status_location"] == f"/reports/topics/{redis_job_id}"
                and redis_pending_snapshot["result_http_status"] == 200
                and isinstance(redis_pending_result, dict)
                and isinstance(redis_pending_result.get("total_tickets"), int)
                and 0 < redis_pending_result["total_tickets"] <= dataset_rows
                and isinstance(redis_pending_topics, list)
                and len(redis_pending_topics) == 15
            ),
        }
        worker_recovery_passed = (
            record["criteria"]["report_worker_restart_recovers_preexisting_pending_job"] == "pass"
        )
        redis_recovery_passed = (
            record["criteria"]["pending_report_survives_graceful_redis_restart"] == "pass"
        )
        control_survived = (
            record["criteria"]["completed_control_job_and_result_survive_redis_restart"] == "pass"
        )
        if worker_recovery_passed and redis_recovery_passed and control_survived:
            restart_summary = (
                "Both pending-job restart checks passed, and the completed control result matched "
                "its pre-Redis-restart snapshot."
            )
        else:
            restart_summary = (
                "Restart acceptance was not fully met: "
                f"worker pending job={worker_terminal['terminal_state']}, "
                f"Redis pending job={redis_terminal['terminal_state']}, "
                f"completed control survived={control_survived}."
            )
        record["interpretation"] = (
            "Gateway quota sharing was exercised across two Gateway processes. The full requested report workload "
            "was exercised separately; restart recovery probes used the first day of the requested period to avoid "
            "re-running the full workload. "
            f"{restart_summary} "
            "This local synthetic test does not cover abrupt Redis/host failure, the appendfsync everysec loss window, "
            "or establish zero-loss durability or production coordination."
        )
    finally:
        stack.down()
    return record


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", required=True, choices=("comparison", "native-transition", "f1", "admission", "state", "all"))
    parser.add_argument("--output", type=Path, help="New JSON output path; never overwrites an existing file")
    parser.add_argument("--repetitions", type=int, default=2, help="Paired report runs per arm (comparison suite only)")
    parser.add_argument("--report-start", default="2026-08-01")
    parser.add_argument("--report-end", default="2026-08-31")
    return parser.parse_args()


def write_report(path: Path, report: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    descriptor = os.open(path, flags, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        json.dump(report, output, ensure_ascii=False, indent=2, sort_keys=True)
        output.write("\n")


def criterion_status(observed: bool | None) -> str:
    if observed is None:
        return "not_applicable"
    return "pass" if observed else "fail"


def normalize_criterion_status(value: Any) -> str | None:
    if value is True or value == "pass":
        return "pass"
    if value is False or value == "fail":
        return "fail"
    if value is None or value == "not_applicable":
        return "not_applicable"
    if isinstance(value, dict) and value.get("status") in {"pass", "fail", "not_applicable"}:
        return str(value["status"])
    return None


def summarize_criteria(value: Any) -> dict[str, int]:
    counts = {"pass": 0, "fail": 0, "not_applicable": 0}

    def visit(item: Any) -> None:
        if isinstance(item, dict):
            for key, child in item.items():
                if key == "criteria" and isinstance(child, dict):
                    for status_value in child.values():
                        status = normalize_criterion_status(status_value)
                        if status is not None:
                            counts[status] += 1
                else:
                    visit(child)
        elif isinstance(item, list):
            for child in item:
                visit(child)

    visit(value)
    return counts


def failed_criteria(value: Any, path: str = "") -> list[str]:
    failures: list[str] = []
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = f"{path}.{key}" if path else key
            if key == "criteria" and isinstance(child, dict):
                failures.extend(
                    f"{child_path}.{name}"
                    for name, status_value in child.items()
                    if normalize_criterion_status(status_value) == "fail"
                )
            else:
                failures.extend(failed_criteria(child, child_path))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            failures.extend(failed_criteria(child, f"{path}[{index}]"))
    return failures


def main() -> int:
    args = parse_args()
    if args.repetitions < 1 or args.repetitions > 10:
        raise SystemExit("--repetitions must be between 1 and 10")
    try:
        period_start = dt.date.fromisoformat(args.report_start)
        period_end = dt.date.fromisoformat(args.report_end)
    except ValueError:
        raise SystemExit("--report-start and --report-end must be ISO dates (YYYY-MM-DD)")
    if period_start > period_end:
        raise SystemExit("--report-start must be on or before --report-end")
    start_commit = git_text("rev-parse", "HEAD")
    started = dt.datetime.now(dt.timezone.utc).isoformat()
    output = args.output or (Path(tempfile.gettempdir()) / f"helpdesk-pilot-{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}.json")
    if output.exists():
        raise SystemExit(f"Refusing to overwrite existing validation output: {output}")
    suites = ("comparison", "native-transition", "f1", "admission", "state") if args.suite == "all" else (args.suite,)
    results: dict[str, Any] = {}
    error_text = None
    current: Path | None = None
    current_meta: dict[str, Any] = {}
    candidate_source_sha256: str | None = None
    with tempfile.TemporaryDirectory(
        prefix="helpdesk-pilot-validation-", dir=ROOT.parent
    ) as temp_name:
        parent = Path(temp_name)
        if any(suite != "native-transition" for suite in suites):
            current, current_meta = clone_current_snapshot(parent)
            candidate_source_sha256 = source_digest(current)
        try:
            for suite in suites:
                if suite == "native-transition":
                    results[suite] = run_transition_comparison(
                        parent, args.repetitions, args.report_start, args.report_end,
                    )
                elif suite == "comparison":
                    assert current is not None
                    results[suite] = run_comparison(
                        parent, current, current_meta, args.repetitions,
                        args.report_start, args.report_end,
                    )
                elif suite == "f1":
                    assert current is not None
                    results[suite] = run_f1(parent, current, current_meta)
                elif suite == "admission":
                    assert current is not None
                    results[suite] = run_admission(parent, current)
                elif suite == "state":
                    assert current is not None
                    results[suite] = run_state(
                        parent, current, args.report_start, args.report_end,
                    )
        except Exception as error:
            error_text = f"{type(error).__name__}: {error}"
    final_head = git_text("rev-parse", "HEAD")
    criteria_failures = failed_criteria(results)
    limitations = [
        "All requests use the local provider fake and synthetic test requests; no real provider or staging was contacted.",
        "Fake-provider outputs do not establish semantic quality against an approved ground-truth set.",
        "Local process restart and two-instance observations do not establish production durability or coordination.",
        "The Redis check uses a graceful stop/start with the named volume retained; it does not test abrupt failure or prove zero-loss durability under appendfsync everysec.",
        "The report comparison measures only the local synthetic dataset.",
    ]
    if "comparison" in suites:
        limitations.append("The comparison suite pairs two post-decoupling refs under one synchronous runtime; it does not estimate the original gateway transition.")
    if "native-transition" in suites:
        limitations.append("The native-transition suite estimates the bundled synchronous v1-to-v2 change and cannot isolate gateway causality.")
    report = {
        "schema_version": 2,
        "suite": args.suite,
        "started_at": started,
        "finished_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "git_head_start": start_commit,
        "git_head_end": final_head,
        "git_head_unchanged": start_commit == final_head,
        "candidate_source": current_meta,
        "candidate_source_sha256": candidate_source_sha256,
        "results": results,
        "criteria_summary": summarize_criteria(results),
        "criteria_failures": criteria_failures,
        "error": error_text,
        "limitations": limitations,
    }
    try:
        write_report(output, report)
    except FileExistsError:
        raise SystemExit(f"Refusing to overwrite existing validation output: {output}")
    print(json.dumps({
        "output": str(output),
        "git_head_unchanged": report["git_head_unchanged"],
        "error": error_text,
        "criteria_failures": criteria_failures,
        "result_sections": list(results),
    }, ensure_ascii=False))
    return 1 if error_text or criteria_failures else 0


if __name__ == "__main__":
    sys.exit(main())
