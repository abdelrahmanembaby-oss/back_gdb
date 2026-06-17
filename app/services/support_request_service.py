import base64
from datetime import datetime, timezone
from typing import List

from fastapi import UploadFile
from sqlalchemy import func, select

from app.core.config import settings
from app.models.support_request import SupportRequest
from app.services.email_service import render_email
from app.core.celery.tasks import send_email_task


class SupportRequestService:
    async def generate_ticket_id(self, session) -> str:
        year = datetime.now(timezone.utc).year

        stmt = select(func.count()).select_from(SupportRequest).where(
            func.extract("year", SupportRequest.created_at) == year
        )
        result = await session.execute(stmt)
        count = result.scalar() or 0

        sequence = count + 1
        return f"GA-{year}-{sequence:04d}"

    async def _prepare_attachments(self, attachments: List[UploadFile]) -> list[dict]:
        prepared = []

        for attachment in attachments:
            content = await attachment.read()
            prepared.append(
                {
                    "filename": attachment.filename or "attachment",
                    "content_base64": base64.b64encode(content).decode("utf-8"),
                    "content_type": attachment.content_type or "application/octet-stream",
                }
            )

        return prepared

    async def send_support_request_emails(
        self,
        support_request: SupportRequest,
        attachments: List[UploadFile],
    ) -> None:
        internal_subject = (
            f"[Support Ticket] - {support_request.category} - "
            f"{support_request.priority or 'Not Specified'} - {support_request.subject}"
        )

        internal_context = {
            "ticket_id": support_request.ticket_id,
            "user_name": support_request.full_name,
            "user_email": support_request.email,
            "category": support_request.category,
            "priority": support_request.priority or "Not specified",
            "user_subject": support_request.subject,
            "user_message": support_request.message,
            "source": support_request.source,
            "status": support_request.status,
            "timestamp": support_request.created_at.strftime("%Y-%m-%d %H:%M:%S")
            if support_request.created_at
            else datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
        }

        internal_rendered = render_email("support_request_internal", internal_context)
        prepared_attachments = await self._prepare_attachments(attachments)

        # 🚀 Use non-blocking Celery task
        send_email_task.delay(
            to_email=settings.integrations.support_request_email,
            subject=internal_subject,
            html_body=internal_rendered["html"] or "",
            plain_body=internal_rendered["text"],
            attachments=prepared_attachments,
        )

        ack_subject = (
            f"We’ve received your request ({support_request.ticket_id}) - GriidAi Support"
        )

        ack_context = {
            "ticket_id": support_request.ticket_id,
            "user_name": support_request.full_name,
            "category": support_request.category,
            "priority": support_request.priority or "Not specified",
            "user_subject": support_request.subject,
            "user_message": support_request.message,
            "status": support_request.status,
            "timestamp": support_request.created_at.strftime("%Y-%m-%d %H:%M:%S")
            if support_request.created_at
            else datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
        }

        ack_rendered = render_email("support_request_acknowledgement", ack_context)

        # 🚀 Use non-blocking Celery task
        send_email_task.delay(
            to_email=support_request.email,
            subject=ack_subject,
            html_body=ack_rendered["html"] or "",
            plain_body=ack_rendered["text"],
            attachments=[],
        )


support_request_service = SupportRequestService()
