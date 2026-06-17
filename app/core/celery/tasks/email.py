"""Celery tasks for sending emails."""

from typing import Optional

from app.core.celery.celery_app import celery_app
from app.core.logging import logger
from app.services.email_service import email_service


@celery_app.task(
    name="send_email_task",
    bind=True,
    autoretry_for=(Exception,),
    retry_backoff=True,
    max_retries=5,
)
def send_email_task(
    self,
    to_email: str,
    subject: str,
    html_body: str,
    plain_body: str = None,
    attachments: Optional[list[dict]] = None,
):
    """Background task to send an email with automatic retries."""
    logger.info(f"Task received: Sending email to {to_email} (Subject: {subject})")
    try:
        email_service.send_email(to_email, subject, html_body, plain_body, attachments=attachments or [])
    except Exception as e:
        logger.error(f"Failed to send email to {to_email}: {e}")
        # Task will automatically retry based on autoretry_for
        raise e
