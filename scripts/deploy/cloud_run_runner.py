"""Entrypoint script for Cloud Run Jobs.

This script allows the same tool execution logic used in Celery
to run inside a serverless Cloud Run Job.
"""

import os
import sys
import json

# Add project root to path (robustness for Cloud Run execution)
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

# Pre-set PYTHONPATH for any spawned subprocesses
os.environ["PYTHONPATH"] = f"{PROJECT_ROOT}:{os.environ.get('PYTHONPATH', '')}".strip(":")

from app.core.execution.runner import execute_tool_logic


def run_job():
    payload_json = os.environ.get("TASK_PAYLOAD_JSON")
    if not payload_json:
        print("CLOUD_RUN_ERROR: No TASK_PAYLOAD_JSON found in environment")
        sys.exit(1)

    api_url = os.environ.get("API_BASE_URL")
    workspace = os.environ.get("GRIIDAI_WORKSPACE", "DEFAULT (Boot Disk)")
    payload = {}
    try:
        payload = json.loads(payload_json)
    except Exception:
        pass

    ctx = payload.get("context", {})
    config = payload.get("config", {})
    print(
        json.dumps(
            {
                "event": "cloud_run_job_start",
                "task_id": ctx.get("task_id"),
                "tool_name": payload.get("tool_name") or payload.get("function_name"),
                "session_id": ctx.get("session_id"),
                "tier": config.get("tier_name"),
                "api_url": api_url,
                "workspace": workspace,
            }
        ),
        flush=True,
    )

    try:
        # Execute the unified tool logic and automatically report completion via webhook
        result = execute_tool_logic(payload_json)
        final_status = result.get("status", "UNKNOWN") if isinstance(result, dict) else "UNKNOWN"
        print(
            json.dumps(
                {
                    "event": "cloud_run_job_finished",
                    "status": final_status,
                    "task_id": ctx.get("task_id"),
                    "tool_name": payload.get("tool_name") or payload.get("function_name"),
                    "failure_code": result.get("failure_code") if isinstance(result, dict) else None,
                    "message": result.get("message") if isinstance(result, dict) else None,
                    "error_details": result.get("error_details") if isinstance(result, dict) else None,
                }
            ),
            flush=True,
        )
        if final_status != "SUCCESS":
            sys.exit(1)

    except Exception as e:
        import traceback
        print(
            json.dumps(
                {
                    "event": "cloud_run_job_crash",
                    "status": "FAILURE",
                    "error_type": e.__class__.__name__,
                    "error": str(e),
                    "traceback": traceback.format_exc(),
                }
            ),
            flush=True,
        )
        sys.exit(1)


if __name__ == "__main__":
    run_job()
