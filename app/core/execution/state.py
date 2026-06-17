"""Unified Task Execution State and Reporting.

This module combines the 'Journalist' (ExecutionCollector) and the 'Messenger' (TaskReporter)
into a single 'Manager' (TaskExecutionState). It tracks internal execution state,
accumulates results/errors, and handles live progress updates to the API.
"""

import time
import logging
import httpx
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type, retry_if_exception, before_sleep_log

from app.core.config import settings
from app.constants.task_status import TaskStatus
from app.utils.serialization import sanitize_json_payload
from app.core.execution.contracts import (
    ProgressEvent,
    LogEvent,
    ResultEvent,
    ErrorEvent,
    TaskExecutionResult,
    ResourceUsage,
)
from app.core.execution.payload import TaskPayload

logger = logging.getLogger(__name__)


class TaskExecutionState:
    """Unified manager for task state and API communication."""

    def __init__(self, payload: TaskPayload):
        """Initialize task state tracking for a payload."""
        self.payload = payload
        ctx = payload.context

        # Identity
        self.task_id = str(ctx.task_id)
        self.session_id = str(ctx.session_id)
        self.external_id = ctx.external_id
        self.name = payload.tool_name or payload.function_name or "unknown_task"
        self.toolcall_id = ctx.toolcall_id

        # Lifecycle
        self.started_at = datetime.now(timezone.utc)
        self.finished_at: Optional[datetime] = None

        # Internal State
        self.status = TaskStatus.PENDING.value
        self.message = "Started"
        self.progress_message: Optional[str] = None
        self.progress_percent: Optional[float] = None
        self.errors: List[Dict[str, Any]] = []
        self.resources: Optional[ResourceUsage] = None
        self.io_metrics: Optional[Dict[str, Any]] = None
        self._result: Optional[TaskExecutionResult] = None
        self._finalized: bool = False

        # Throttling Logic
        self.last_pct = -1.0
        self.last_time = 0.0
        self.min_delta = 1.0
        self.min_interval = 1.0

        # API Client
        self._client = httpx.Client(
            timeout=10.0,
            headers={"X-Internal-Token": settings.auth.internal_task_update_token}
        )
        self._heartbeat_client = httpx.Client(
            timeout=1.5,
            headers={"X-Internal-Token": settings.auth.internal_task_update_token}
        )
        self._base_url = f"{settings.app.internal_api_base_url}{settings.app.api_v1_str}"

    # --- API Communication (The "Messenger" logic) ---

    @retry(
        stop=stop_after_attempt(6),
        wait=wait_exponential(multiplier=0.5, min=0.5, max=8),
        retry=(
            retry_if_exception_type(httpx.RequestError)
            | retry_if_exception(lambda e: isinstance(e, httpx.HTTPStatusError) and e.response.status_code >= 500)
        ),
        before_sleep=before_sleep_log(logger, logging.WARNING),
        reraise=True,
    )
    def _post(self, endpoint: str, payload: Dict[str, Any]):
        """Send a POST request with exponential backoff retries."""
        url = f"{self._base_url}/{endpoint.lstrip('/')}"
        resp = self._client.post(url, json=payload)
        if resp.status_code >= 400:
            logger.error(
                "task_report_post_failed",
                extra={
                    "endpoint": endpoint,
                    "status_code": resp.status_code,
                    "response_text": resp.text[:1000],
                    "task_id": self.task_id,
                },
            )
        resp.raise_for_status()

    def _post_heartbeat(self, endpoint: str, payload: Dict[str, Any]) -> None:
        """Send a best-effort heartbeat without long blocking retries."""
        url = f"{self._base_url}/{endpoint.lstrip('/')}"
        resp = self._heartbeat_client.post(url, json=payload)
        if resp.status_code >= 400:
            logger.warning(
                "heartbeat_post_failed",
                extra={
                    "endpoint": endpoint,
                    "status_code": resp.status_code,
                    "task_id": self.task_id,
                },
            )
        resp.raise_for_status()

    def report_progress(self, message: str, percent: float, data: Optional[Dict[str, Any]] = None):
        """Report root-level task progress with industrial throttling."""
        self.progress_message = message
        self.progress_percent = percent

        now = time.time()
        delta = abs(percent - self.last_pct)
        interval = now - self.last_time

        # Always report 0, 100, or significant changes
        if percent <= 0 or percent >= 100 or delta >= self.min_delta or interval >= self.min_interval:
            self.last_pct = percent
            self.last_time = now
            try:
                self._post("tasks/task-progress", {
                    "task_id": self.task_id,
                    "external_id": self.external_id,
                    "message": message,
                    "percent": percent,
                    "data": sanitize_json_payload(data) if data else None
                })
            except Exception as e:
                logger.warning(f"[State] progress report failed (non-critical): {e}")

    def heartbeat(self):
        """Send a lightweight pulse to extend the task's life in the zombie reaper."""
        try:
            self._post_heartbeat("tasks/task-progress", {
                "task_id": self.task_id,
                "external_id": self.external_id,
                "heartbeat": True
            })
        except Exception as e:
            logger.warning(f"[State] heartbeat failed (non-critical): {e}")

    def close(self) -> None:
        """Release per-task HTTP resources."""
        for client in (self._client, self._heartbeat_client):
            try:
                client.close()
            except Exception as e:
                logger.debug(f"[State] client close failed (non-critical): {e}")

    # --- Event Handling (The "Journalist" logic) ---

    def handle_event(self, event: Any) -> None:
        """Process an incoming task event and update internal state/reporter."""
        if isinstance(event, ProgressEvent):
            self.report_progress(event.message, event.percent, event.data)

        elif isinstance(event, LogEvent):
            # Logs are only handled by the engine/runner for now (to stdout)
            pass

        elif isinstance(event, ResultEvent):
            self.status = event.payload.get("status", "SUCCESS")
            self.message = event.payload.get("message", "Success")
            self.resources = event.resources
            self.io_metrics = event.io_metrics

            self._result = TaskExecutionResult.model_validate({
                **event.payload,
                "name": self.name,
                "task_id": self.task_id,
                "external_id": self.external_id,
                "session_id": self.session_id,
                "toolcall_id": self.toolcall_id,
                "resources": event.resources,
                "io_metrics": event.io_metrics,
            })

        elif isinstance(event, ErrorEvent):
            self.status = TaskStatus.FAILURE.value
            self.message = event.error
            self.errors.append({
                "error": event.error,
                "failure_code": event.failure_code,
                "error_details": event.error_details,
            })

            self._result = TaskExecutionResult(
                name=self.name,
                task_id=self.task_id,
                external_id=self.external_id,
                session_id=self.session_id,
                status=TaskStatus.FAILURE.value,
                message=event.error,
                failure_code=event.failure_code,
                toolcall_id=self.toolcall_id,
                error_details=event.error_details or (
                    {"traceback": event.traceback} if event.traceback else None
                ),
            )

    def finalize(self, override_result: Optional[Dict[str, Any]] = None) -> TaskExecutionResult:
        """Finalize the state and report the final terminal payload to the API."""
        try:
            if override_result:
                # Used for abnormal error handling where a result dict is pre-constructed
                self.status = override_result.get("status", TaskStatus.FAILURE.value)
                self.message = override_result.get("message", "Error")
                self._result = TaskExecutionResult.model_validate(override_result)

            if not self._result:
                # Abnormal exit (e.g. process crash without emitting error event)
                self.status = TaskStatus.FAILURE.value
                self.message = "Execution finished without emitting results (unexpected exit)"
                self._result = TaskExecutionResult(
                    name=self.name,
                    task_id=self.task_id,
                    external_id=self.external_id,
                    session_id=self.session_id,
                    status=TaskStatus.FAILURE.value,
                    message=self.message,
                    failure_code="ABNORMAL_EXIT",
                    toolcall_id=self.toolcall_id,
                    error_details={"phase": "runner", "error_type": "SilentExit"},
                )

            self.finished_at = datetime.now(timezone.utc)

            self._post("agent/task-update", {
                "task_id": self.task_id,
                "session_id": self.session_id,
                "result": sanitize_json_payload(self._result.model_dump())
            })
            return self._result
        except Exception as e:
            logger.critical(f"[State] Critical failure: Final report could not be delivered: {e}")
            raise
        finally:
            self._finalized = True
            self.close()
