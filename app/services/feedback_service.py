from datetime import datetime

from app.core.config import settings
from app.models.feedback import Feedback
from app.services.email_service import render_email
from app.core.celery.tasks import send_email_task


class FeedbackService:
    @staticmethod
    def get_sentiment_bucket(rating: int) -> str:
        if rating <= 2:
            return "negative"
        if rating == 3:
            return "neutral"
        return "positive"

    @staticmethod
    def build_user_name(first_name: str | None, last_name: str | None, email: str) -> str:
        full_name = " ".join(filter(None, [first_name, last_name])).strip()
        return full_name or email

    async def send_feedback_emails(self, feedback: Feedback) -> None:
        internal_subject = f"New Feedback Received ({feedback.rating}⭐)"

        internal_context = {
            "rating": feedback.rating,
            "feedback_type": feedback.feedback_type,
            "message": feedback.message,
            "user_email": feedback.user_email,
            "user_name": feedback.user_name,
            "stay_in_touch": "Yes" if feedback.stay_in_touch else "No",
            "created_at": feedback.created_at.strftime("%Y-%m-%d %H:%M:%S")
            if feedback.created_at
            else datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
        }

        internal_rendered = render_email("feedback_internal", internal_context)

        # 🚀 Use non-blocking Celery task
        send_email_task.delay(
            settings.integrations.support_feedback_email,
            internal_subject,
            internal_rendered["html"] or "",
            internal_rendered["text"],
        )

        if feedback.user_email:
            ack_subject = "Thank you for your feedback"

            ack_context = {
                "user_name": feedback.user_name,
                "feedback_type": feedback.feedback_type,
                "message": feedback.message,
                "rating": feedback.rating,
                "project_name": settings.app.project_name,
            }

            ack_rendered = render_email("feedback_acknowledgement", ack_context)

            # 🚀 Use non-blocking Celery task
            send_email_task.delay(
                feedback.user_email,
                ack_subject,
                ack_rendered["html"] or "",
                ack_rendered["text"],
            )

        if feedback.rating <= 2:
            urgent_subject = f"URGENT: Low Rating Alert ({feedback.rating}⭐)"

            urgent_context = {
                "rating": feedback.rating,
                "feedback_type": feedback.feedback_type,
                "message": feedback.message,
                "user_email": feedback.user_email,
                "user_name": feedback.user_name,
                "stay_in_touch": "Yes" if feedback.stay_in_touch else "No",
            }

            urgent_rendered = render_email("feedback_internal", urgent_context)

            # 🚀 Use non-blocking Celery task
            send_email_task.delay(
                settings.integrations.support_feedback_email,
                urgent_subject,
                urgent_rendered["html"] or "",
                urgent_rendered["text"],
            )


feedback_service = FeedbackService()