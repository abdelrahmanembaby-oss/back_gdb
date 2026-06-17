"""BatchExecutor - Google Cloud Batch execution backend.

This executor sends payloads to GCP Batch Jobs.
It leverages specialized hardware for heavy GIS tasks.
"""

import asyncio
import logging
from .base import BaseGCPExecutor, DispatchError
from .workspace import BATCH_SSD_ROOT
from app.core.logging import logger
from app.core.config import settings
from app.core.execution.payload import TaskPayload
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type, before_sleep_log
from google.api_core import exceptions as gcp_exceptions

# GCP local SSDs are physically allocated in 375GB units
GCP_LOCAL_SSD_UNIT_GB = 375
BATCH_CREATE_RETRYABLE_EXCEPTIONS = (
    gcp_exceptions.InternalServerError,
    gcp_exceptions.ServiceUnavailable,
    gcp_exceptions.TooManyRequests,
    gcp_exceptions.DeadlineExceeded,
    gcp_exceptions.GatewayTimeout,
    ConnectionError,
    TimeoutError,
)


class BatchExecutor(BaseGCPExecutor):
    """GCP Batch-based executor. Triggers a job execution with payload as env var."""

    def __init__(
        self,
        project_id: str | None = None,
        location: str = "us-east1",
        image_uri: str = None
    ):
        super().__init__(project_id=project_id, location=location)
        from google.cloud import batch_v1

        # Prefer the environment-provided runner image so preprod/prod can use
        # their own Artifact Registry repo instead of the legacy hardcoded path.
        self.image_uri = (
            image_uri
            or settings.execution.batch_runner_image_uri
            or f"{self.location}-docker.pkg.dev/{self.project_id}/griidai-docker/griidai-runner:latest"
        )
        self.client = batch_v1.BatchServiceClient(credentials=self.credentials)

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=4),
        retry=retry_if_exception_type(BATCH_CREATE_RETRYABLE_EXCEPTIONS),
        before_sleep=before_sleep_log(logger, logging.WARNING),
        reraise=True,
    )
    def _create_job_with_retry(self, request):
        return self.client.create_job(request=request)

    def _get_existing_job_name(self, *, parent: str, job_id: str) -> str | None:
        from google.cloud import batch_v1

        job_name = f"{parent}/jobs/{job_id}"
        try:
            existing = self.client.get_job(request=batch_v1.GetJobRequest(name=job_name))
            return existing.name
        except Exception as lookup_err:
            logger.error(f"BatchExecutor: get_job after AlreadyExists failed for {job_name}: {lookup_err}")
            return None

    async def send(self, payload_json: str) -> str:
        """Trigger a GCP Batch Job execution with the payload."""
        if not self.project_id:
            raise DispatchError("GCP Project ID not found for BatchExecutor.")

        from google.cloud import batch_v1

        # 1. Parse payload to extract task metadata for machine sizing
        try:
            payload = TaskPayload.from_json(payload_json)
            payload_dict = payload.model_dump()
            task_id = payload.context.task_id or "unknown"
            config = payload.config.model_dump()

            machine_type = config.get("machine_type") or settings.execution.default_batch_machine
            provisioning_model = config.get("provisioning_model", "STANDARD")
            ssd_count = config.get("ssd_count", 0)

            # Physical capacity — now lives in config, not compute
            requested_cpu = config.get("cpu_count", 2)
            requested_mem = config.get("memory_mib", 4096)

        except Exception as e:
            logger.warning(f"BatchExecutor: Failed to parse payload for sizing: {e}")
            task_id = "unknown"
            machine_type = settings.execution.default_batch_machine
            provisioning_model = "STANDARD"
            ssd_count = 0
            requested_cpu = 2
            requested_mem = 4096

        job_id = f"griidai-batch-{task_id}"

        runnables = []

        # 🚀 SSD Integration: Step 1 - Permission Setup
        # Local SSDs are mounted as root. We must open permissions for the container user.
        if ssd_count > 0:
            setup_runnable = batch_v1.Runnable()
            setup_runnable.script = batch_v1.Runnable.Script()
            setup_runnable.script.text = f"#!/bin/bash\nmkdir -p {BATCH_SSD_ROOT} && chmod 777 {BATCH_SSD_ROOT}"
            runnables.append(setup_runnable)

        # 🚀 SSD Integration: Step 2 - Main Container Runnable
        runnable = batch_v1.Runnable()
        runnable.container = batch_v1.Runnable.Container()
        runnable.container.image_uri = self.image_uri
        runnable.container.entrypoint = "python3"
        runnable.container.commands = ["scripts/deploy/cloud_run_runner.py"]

        if ssd_count > 0:
            # 🔹 Correct GCP Batch Volume Mount Pattern:
            # The format MUST be "device_name:mount_path" to link to the task_spec volumes
            runnable.container.volumes = [f"ssd0:{BATCH_SSD_ROOT}"]

        # Unified Environment Construction
        env_vars = self._get_standard_env_vars(payload_dict)
        env_vars["TASK_PAYLOAD_JSON"] = payload_json

        # 🚀 SSD Integration: Set workspace to SSD mount if available
        if ssd_count > 0:
            env_vars["GRIIDAI_WORKSPACE"] = str(BATCH_SSD_ROOT)
            env_vars["GDAL_TMPDIR"] = str(BATCH_SSD_ROOT)
            env_vars["CPL_TMPDIR"] = str(BATCH_SSD_ROOT)

        runnable.environment = batch_v1.Environment()
        runnable.environment.variables = env_vars
        runnables.append(runnable)

        # 3. Define Task Spec
        task_spec = batch_v1.TaskSpec()
        task_spec.runnables = runnables

        # 🚀 SSD Integration: Define Job Volume (Host VM level)
        if ssd_count > 0:
            volume = batch_v1.Volume()
            volume.device_name = "ssd0"
            volume.mount_path = str(BATCH_SSD_ROOT)
            task_spec.volumes = [volume]

        # Explicitly set compute resources to match the machine capacity
        task_spec.compute_resource = batch_v1.ComputeResource()
        task_spec.compute_resource.cpu_milli = int(requested_cpu) * 1000
        task_spec.compute_resource.memory_mib = int(requested_mem)

        task_spec.max_run_duration = f"{settings.execution.code_execution_timeout}s"

        # 4. Define Task Group
        group = batch_v1.TaskGroup()
        group.task_count = 1
        group.task_spec = task_spec

        # 5. Define Allocation Policy (Machine Type + Service Account)
        policy = batch_v1.AllocationPolicy()

        sa_email = (
            settings.execution.batch_job_service_account_email
            or getattr(self.credentials, "service_account_email", None)
        )
        if sa_email:
            policy.service_account = batch_v1.ServiceAccount(email=sa_email)

        instance_policy = batch_v1.AllocationPolicy.InstancePolicy()
        instance_policy.machine_type = machine_type
        instance_policy.provisioning_model = provisioning_model

        # 🚀 SSD Integration: Attach Local SSDs to the VM policy
        if ssd_count > 0:
            lssd_disk = batch_v1.AllocationPolicy.Disk()
            lssd_disk.type_ = "local-ssd"
            lssd_disk.size_gb = GCP_LOCAL_SSD_UNIT_GB * ssd_count

            attached_disk = batch_v1.AllocationPolicy.AttachedDisk()
            attached_disk.new_disk = lssd_disk
            attached_disk.device_name = "ssd0"
            instance_policy.disks = [attached_disk]

        # Standard boot disk for Batch
        boot_disk = batch_v1.AllocationPolicy.Disk()
        boot_disk.size_gb = 100
        boot_disk.type_ = "pd-balanced"
        instance_policy.boot_disk = boot_disk

        logger.info(f"BatchExecutor: Provisioning {machine_type} ({requested_cpu}c / {requested_mem}MB / {ssd_count}x SSD)")

        instance_policy_orn = batch_v1.AllocationPolicy.InstancePolicyOrTemplate()
        instance_policy_orn.policy = instance_policy
        policy.instances = [instance_policy_orn]

        # 6. Build the Job
        job = batch_v1.Job()
        job.task_groups = [group]
        job.allocation_policy = policy
        job.logs_policy = batch_v1.LogsPolicy()
        job.logs_policy.destination = batch_v1.LogsPolicy.Destination.CLOUD_LOGGING

        # 7. Submit Job
        try:
            parent = f"projects/{self.project_id}/locations/{self.location}"
            request = batch_v1.CreateJobRequest(
                parent=parent,
                job_id=job_id,
                job=job,
            )
            response = self._create_job_with_retry(request)

            logger.info("batch_executor_sent", extra={"job_id": job_id, "name": response.name})
            return response.name
        except gcp_exceptions.AlreadyExists:
            existing_name = self._get_existing_job_name(parent=parent, job_id=job_id)
            if existing_name:
                logger.warning(
                    "batch_executor_job_already_exists",
                    extra={"job_id": job_id, "name": existing_name},
                )
                return existing_name
            raise DispatchError(
                f"Failed to trigger GCP Batch job: job '{job_id}' already exists but could not be resolved."
            )
        except Exception as e:
            logger.error(f"BatchExecutor send failed: {e}")
            raise DispatchError(f"Failed to trigger GCP Batch job: {e}") from e

    async def revoke(self, external_id: str) -> None:
        """Cancel a running GCP Batch Job."""
        if not external_id or external_id == "unknown":
            return

        try:
            from google.cloud import batch_v1
            request = batch_v1.CancelJobRequest(name=external_id)
            self.client.cancel_job(request=request)
            logger.info(f"batch_executor_cancelled: {external_id}")
        except Exception as e:
            logger.error(f"BatchExecutor cancel failed for {external_id}: {e}")

    async def get_runtime_status(self, external_id: str) -> str | None:
        """Check whether Cloud Batch already considers the job terminal."""
        if not external_id or external_id == "unknown":
            return None
        try:
            from google.cloud import batch_v1

            request = batch_v1.GetJobRequest(name=external_id)
            job = await asyncio.to_thread(self.client.get_job, request=request)

            state = getattr(getattr(job, "status", None), "state", None)
            state_name = getattr(state, "name", "") or str(state)
            if state_name == "SUCCEEDED":
                return "SUCCESS"
            if state_name == "FAILED":
                return "FAILURE"
            if state_name in {"CANCELLED", "DELETION_IN_PROGRESS"}:
                return "CANCELLED"
            return None
        except Exception as e:
            logger.debug(f"BatchExecutor: runtime status probe failed for {external_id}: {e}")
            return None

    async def get_failure_code(self, external_id: str) -> str | None:
        """Query the Batch Jobs API to detect terminal resource failures.

        GCP Batch exit 125 with 'unexpected EOF' means the Docker daemon was
        SIGKILL'd while waiting for the container — the canonical signal for a
        VM-level cgroup OOM kill. Exit 137 is the direct OOM kill code.
        Neither reaches state.finalize() because the entire VM dies; the zombie
        reaper calls this to recover the signal so resource-failure escalation can trigger.
        """
        if not external_id or external_id == "unknown":
            return None
        try:
            from google.cloud import batch_v1

            request = batch_v1.GetJobRequest(name=external_id)
            job = await asyncio.to_thread(self.client.get_job, request=request)

            # The Job-level status has a list of status events with descriptions.
            for event in (job.status.status_events or []):
                description = (getattr(event, "description", "") or "").lower()
                if (
                    "exit code 137" in description
                    or "exit status 137" in description
                    or "oom" in description
                    or "out of memory" in description
                    or "exit code 125" in description   # Docker daemon killed = VM OOM
                    or "exit status 125" in description
                ):
                    return "OOM"
                if (
                    "no space left on device" in description
                    or "enospc" in description
                    or "errno 28" in description
                    or "disk quota exceeded" in description
                ):
                    return "DISK_SPACE"

            return None
        except Exception as e:
            logger.debug(f"BatchExecutor: get_failure_code probe failed for {external_id}: {e}")
            return None
