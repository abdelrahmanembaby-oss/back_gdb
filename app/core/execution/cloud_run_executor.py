"""CloudRunExecutor - Google Cloud Run Jobs execution backend.

This executor sends payloads to Cloud Run Jobs via container overrides.
It does NOT handle DB entries or SSE — that's done by the dispatcher.
"""

import asyncio
import logging

from .base import BaseGCPExecutor, DispatchError
from app.core.logging import logger
from app.core.config import settings
from app.core.execution.payload import TaskPayload
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type, before_sleep_log
from google.api_core import exceptions as gcp_exceptions

_CLOUD_RUN_RETRYABLE_EXCEPTIONS = (
    gcp_exceptions.InternalServerError,
    gcp_exceptions.ServiceUnavailable,
    gcp_exceptions.TooManyRequests,
    gcp_exceptions.DeadlineExceeded,
    gcp_exceptions.GatewayTimeout,
    ConnectionError,
    TimeoutError,
)


class CloudRunExecutor(BaseGCPExecutor):
    """Cloud Run Jobs-based executor. Triggers a job execution with payload as env var."""

    def __init__(
        self, project_id: str | None = None, location: str = "us-central1"
    ):
        super().__init__(project_id=project_id, location=location)
        from google.cloud import run_v2

        self.client = run_v2.JobsClient(credentials=self.credentials)
        self.executions_client = run_v2.ExecutionsClient(credentials=self.credentials)

    @retry(
        stop=stop_after_attempt(2),
        wait=wait_exponential(multiplier=1, min=1, max=2),
        retry=retry_if_exception_type(_CLOUD_RUN_RETRYABLE_EXCEPTIONS),
        before_sleep=before_sleep_log(logger, logging.WARNING),
        reraise=True,
    )
    def _run_job_with_retry(self, request):
        return self.client.run_job(request=request)

    async def send(self, payload_json: str) -> str:
        """Trigger a Cloud Run Job execution with the payload."""
        if not self.project_id:
            raise DispatchError("GCP Project ID not found (not provided and auto-detection failed).")

        from google.cloud import run_v2

        payload = TaskPayload.from_json(payload_json)
        payload_dict = payload.model_dump()
        task_name = payload.tool_name or "unknown"

        # 1. Resolve Dynamic Job Name: {PREFIX}-{TIER}
        # e.g. griidai-job-production-cloudrun_m
        tier_name = payload.config.tier_name or "cloudrun_m"

        # Use prefix from settings (e.g. griidai-job-development or griidai-job-production)
        prefix = settings.execution.cloud_run_job_prefix
        job_identifier = f"{prefix}-{tier_name.lower().replace('_', '-')}"

        # 2. Build Unified Environment
        standard_env = self._get_standard_env_vars(payload_dict)
        env_overrides = [{"name": "TASK_PAYLOAD_JSON", "value": payload_json}]
        for k, v in standard_env.items():
            env_overrides.append({"name": k, "value": v})

        try:
            job_path = self.client.job_path(self.project_id, self.location, job_identifier)

            logger.info(f"CloudRunExecutor: Targeting job '{job_identifier}' for task '{task_name}'")

            # Create the request using RunJobRequest with proper overrides structure
            request = run_v2.RunJobRequest(
                name=job_path,
                overrides={
                    "container_overrides": [
                        {
                            "env": env_overrides
                        }
                    ]
                },
            )

            # run_job() is a synchronous gRPC call — run off the event loop.
            operation = await asyncio.to_thread(self._run_job_with_retry, request)

            # Extract the execution name from the LRO initial response metadata.
            # The Cloud Run v2 run_job LRO returns an Execution proto in metadata
            # immediately — no polling required.
            execution_name = "unknown"
            try:
                meta = operation.metadata
                if meta and hasattr(meta, "name") and meta.name:
                    execution_name = meta.name
            except Exception as meta_err:
                logger.warning(f"CloudRunExecutor: Could not extract execution name from LRO metadata: {meta_err}")

            if execution_name == "unknown":
                logger.warning(
                    f"CloudRunExecutor: execution name unavailable for job '{job_identifier}'. "
                    "Zombie verification will rely solely on heartbeat timeout."
                )

            logger.info("cloud_run_executor_sent", extra={"job_name": job_identifier, "execution": execution_name})
            return execution_name
        except Exception as e:
            logger.error(f"CloudRunExecutor send failed for '{job_identifier}': {e}")
            raise DispatchError(f"Failed to trigger Cloud Run job '{job_identifier}': {e}") from e

    async def revoke(self, external_id: str) -> None:
        """Cancel a running Cloud Run Job execution without deleting the record."""
        if not external_id or external_id == "unknown":
            logger.warning(f"CloudRunExecutor: Cannot cancel task with invalid ID: {external_id}")
            return

        try:
            from google.cloud import run_v2

            # external_id here is the full execution name:
            # projects/{project}/locations/{location}/executions/{execution}
            request = run_v2.CancelExecutionRequest(name=external_id)
            # cancel_execution() is synchronous gRPC — run off the event loop.
            await asyncio.to_thread(self.executions_client.cancel_execution, request=request)
            logger.info(f"cloud_run_executor_cancelled: {external_id}")
        except Exception as e:
            logger.error(f"CloudRunExecutor cancel failed for {external_id}: {e}")

    async def get_runtime_status(self, external_id: str) -> str | None:
        """Check whether Cloud Run already considers the execution terminal."""
        if not external_id or external_id == "unknown":
            return None
        try:
            from google.cloud import run_v2

            request = run_v2.GetExecutionRequest(name=external_id)
            execution = await asyncio.to_thread(
                self.executions_client.get_execution, request=request
            )

            completion_time = getattr(execution, "completion_time", None)
            if completion_time:
                failed_count = getattr(execution, "failed_count", 0) or 0
                cancelled_count = getattr(execution, "cancelled_count", 0) or 0
                if failed_count > 0:
                    return "FAILURE"
                if cancelled_count > 0:
                    return "CANCELLED"
                return "SUCCESS"

            for condition in (execution.conditions or []):
                state = getattr(condition, "state", None)
                state_name = getattr(state, "name", "") or str(state)
                if state_name == "CONDITION_SUCCEEDED":
                    return "SUCCESS"
                if state_name == "CONDITION_FAILED":
                    return "FAILURE"

            return None
        except Exception as e:
            logger.debug(f"CloudRunExecutor: runtime status probe failed for {external_id}: {e}")
            return None

    async def get_failure_code(self, external_id: str) -> str | None:
        """Query Cloud Run execution status to detect terminal resource failures.

        When Cloud Run OOM-kills an entire container, the runner process dies
        without calling state.finalize(), so no failure_code ever reaches the
        API. This method lets the zombie reaper recover that signal so
        resource-failure escalation can still trigger.
        """
        if not external_id or external_id == "unknown":
            return None
        try:
            from google.cloud import run_v2

            request = run_v2.GetExecutionRequest(name=external_id)
            execution = await asyncio.to_thread(
                self.executions_client.get_execution, request=request
            )
            for condition in (execution.conditions or []):
                reason = (getattr(condition, "reason", "") or "").lower()
                message = (getattr(condition, "message", "") or "").lower()
                if (
                    "oom" in reason
                    or "oomkilled" in reason
                    or "out of memory" in message
                    or "exit code 137" in message
                ):
                    return "OOM"
                if (
                    "no space left on device" in message
                    or "enospc" in message
                    or "errno 28" in message
                    or "disk quota exceeded" in message
                ):
                    return "DISK_SPACE"
            return None
        except Exception as e:
            logger.debug(f"CloudRunExecutor: get_failure_code probe failed for {external_id}: {e}")
            return None
