from __future__ import annotations

import json
from datetime import date
from typing import Any, Callable, Optional

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import classification, extraction, suggestion
from .ports import GatewayFailure, InferencePort, InvalidInferenceOutput
from .report_jobs import (
    ReportJobCapacityExceeded,
    ReportJobNotFound,
    ReportJobStore,
)


class TicketInput(BaseModel):
    ticket_id: str = Field(min_length=1)
    text: str = Field(min_length=1)


class Classification(BaseModel):
    ticket_id: str
    category: str
    priority: str


class ReplySuggestion(BaseModel):
    ticket_id: str
    suggestion: str


class OrderData(BaseModel):
    ticket_id: str
    order_number: Optional[str]
    product: Optional[str]


class PeriodInput(BaseModel):
    start: date
    end: date


class Topic(BaseModel):
    topic: str
    count: int
    examples: list[str]


class TopicsReport(BaseModel):
    start: date
    end: date
    total_tickets: int
    topics: list[Topic]


class ReportJobAccepted(BaseModel):
    job_id: str
    state: str
    status_url: str


class ReportJobStatus(BaseModel):
    job_id: str
    state: str
    reason: Optional[str] = None
    completed_batches: int = 0
    total_batches: int = 0
    created_at: str


def register_inference_exception_handlers(application: FastAPI) -> None:
    """Translate application inference failures at an HTTP composition root."""

    async def inference_unavailable_handler(_: Request, error: GatewayFailure) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": "Inference unavailable"})

    async def invalid_inference_output_handler(_: Request, error: InvalidInferenceOutput) -> JSONResponse:
        return JSONResponse(status_code=502, content={"detail": str(error)})

    application.add_exception_handler(GatewayFailure, inference_unavailable_handler)
    application.add_exception_handler(InvalidInferenceOutput, invalid_inference_output_handler)


def _suggestion_events(ticket_id: str, text: str, inference: Any):
    async def events():
        try:
            async for chunk in suggestion.stream(text, inference=inference):
                data = json.dumps({"chunk": chunk}, ensure_ascii=False)
                yield f"data: {data}\n\n".encode("utf-8")
            event = json.dumps({"ticket_id": ticket_id}, ensure_ascii=False)
            yield f"event: end\ndata: {event}\n\n".encode("utf-8")
        except GatewayFailure:
            event = json.dumps(
                {"ticket_id": ticket_id, "message": "A geração foi interrompida"},
                ensure_ascii=False,
            )
            yield f"event: error\ndata: {event}\n\n".encode("utf-8")

    return events()


def create_app(
    *,
    inference: InferencePort | None = None,
    report_topics: Callable[..., dict[str, Any]] | None = None,
    report_jobs: ReportJobStore | None = None,
    asynchronous_reports: bool = False,
    include_streaming: bool = True,
) -> FastAPI:
    """Build an independent FastAPI app from explicit runtime dependencies."""
    application = FastAPI(title="Helpdesk")
    application.state.inference = inference
    application.state.report_topics = report_topics
    application.state.report_jobs = report_jobs
    register_inference_exception_handlers(application)

    @application.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @application.post("/tickets/classification", response_model=Classification)
    def classify_ticket(ticket: TicketInput, request: Request) -> dict[str, str]:
        if request.app.state.inference is None:
            raise HTTPException(status_code=503, detail="Inference unavailable")
        return classification.classify(
            ticket.ticket_id,
            ticket.text,
            inference=request.app.state.inference,
        )

    @application.post("/tickets/reply-suggestion", response_model=ReplySuggestion)
    def suggest_reply(
        ticket: TicketInput,
        request: Request,
        accept: Optional[str] = Header(default=None),
    ):
        inference_port = request.app.state.inference
        if inference_port is None:
            raise HTTPException(status_code=503, detail="Inference unavailable")
        if include_streaming and accept and "text/event-stream" in accept:
            return StreamingResponse(
                _suggestion_events(ticket.ticket_id, ticket.text, inference_port),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        return suggestion.suggest(ticket.ticket_id, ticket.text, inference=inference_port)

    @application.post("/tickets/extraction", response_model=OrderData)
    def extract_ticket(ticket: TicketInput, request: Request) -> dict[str, str | None]:
        if request.app.state.inference is None:
            raise HTTPException(status_code=503, detail="Inference unavailable")
        return extraction.extract(
            ticket.ticket_id,
            ticket.text,
            inference=request.app.state.inference,
        )

    if asynchronous_reports:
        @application.get("/ready")
        def readiness(request: Request) -> dict[str, str]:
            try:
                if request.app.state.report_jobs is None or not request.app.state.report_jobs.ping():
                    raise RuntimeError("Report store is unavailable")
            except Exception as error:
                return JSONResponse(status_code=503, content={"detail": {"status": "unavailable"}})
            return {"status": "ok"}

        @application.post(
            "/reports/topics",
            status_code=202,
            response_model=ReportJobAccepted,
        )
        def create_topics_report_job(period: PeriodInput, response: Response, request: Request):
            jobs = request.app.state.report_jobs
            if jobs is None:
                raise HTTPException(status_code=503, detail="Report generation unavailable")
            try:
                job = jobs.submit(period.start, period.end)
            except ValueError as error:
                raise HTTPException(status_code=422, detail=str(error)) from error
            except ReportJobCapacityExceeded as error:
                raise HTTPException(
                    status_code=503,
                    detail=str(error),
                    headers={"Retry-After": "5"},
                ) from error
            status_url = f"/reports/topics/status/{job.job_id}"
            response.headers["Location"] = status_url
            response.headers["Retry-After"] = "1"
            return {"job_id": job.job_id, "state": job.status, "status_url": status_url}

        def get_report_job(request: Request, job_id: str):
            jobs = request.app.state.report_jobs
            if jobs is None:
                raise HTTPException(status_code=503, detail="Report generation unavailable")
            try:
                return jobs.get(job_id)
            except ReportJobNotFound as error:
                raise HTTPException(status_code=404, detail=str(error)) from error

        @application.get(
            "/reports/topics/status/{job_id}",
            response_model=ReportJobStatus,
            responses={303: {"description": "The completed report is available at the Location URL."}},
        )
        def get_topics_report_job(job_id: str, request: Request):
            job = get_report_job(request, job_id)
            if job.status == "completed":
                return RedirectResponse(url=f"/reports/topics/{job_id}", status_code=303)
            return {
                "job_id": job.job_id,
                "state": job.status,
                "reason": job.reason,
                "completed_batches": job.completed_batches,
                "total_batches": job.total_batches,
                "created_at": job.created_at,
            }

        @application.get(
            "/reports/topics/{job_id}",
            response_model=TopicsReport,
            responses={409: {"description": "The report failed or is not complete."}},
        )
        def get_topics_report_result(job_id: str, request: Request):
            job = get_report_job(request, job_id)
            if job.status == "failed":
                raise HTTPException(status_code=409, detail={"status": "failed", "reason": job.reason})
            if job.status != "completed" or job.result is None:
                raise HTTPException(status_code=409, detail={"status": job.status, "reason": "Report is not complete"})
            return JSONResponse(content=job.result)
    else:
        @application.post("/reports/topics", response_model=TopicsReport)
        def topics_report(period: PeriodInput, request: Request) -> dict[str, Any]:
            if period.start > period.end:
                raise HTTPException(status_code=422, detail="A data inicial é posterior à data final")
            if request.app.state.report_topics is None or request.app.state.inference is None:
                raise HTTPException(status_code=503, detail="Report generation unavailable")
            return request.app.state.report_topics(
                period.start,
                period.end,
                inference=request.app.state.inference,
            )

    return application


# A non-composed app remains available for direct imports and test clients.
# Production entrypoints use create_app through application composition.
app = create_app(include_streaming=False)
