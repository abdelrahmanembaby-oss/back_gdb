from app.core.celery.celery_app import celery_app
from app.core.execution import execute_tool_logic
from app.core.execution.payload import TaskPayload
from app.core.context import set_trace_id
from app.core.logging import logger

@celery_app.task(bind=True, name="execute_tool_task")
def execute_tool_task(self, payload_json: str):
    """Celery task wrapper for tool execution."""
    try:
        payload = TaskPayload.from_json(payload_json)
        if payload.context.trace_id:
            set_trace_id(payload.context.trace_id)
    except Exception:
        pass
    logger.info(f"Celery task started: {self.request.id}")
    return execute_tool_logic(payload_json)
