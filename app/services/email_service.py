import base64
import smtplib
from email.message import EmailMessage
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from app.core.config import settings
from app.core.logging import logger

_templates_dir = Path(__file__).resolve().parent.parent / "templates" / "emails"

_jinja_env = Environment(
    loader=FileSystemLoader(str(_templates_dir)),
    autoescape=select_autoescape(["html", "xml"]),
)


def render_email(template_name: str, context: dict) -> dict:
    """Render both HTML and plain text templates if available."""
    result = {"html": None, "text": None}

    html_template_path = f"{template_name}.html"
    if (_templates_dir / html_template_path).exists():
        result["html"] = _jinja_env.get_template(html_template_path).render(**context)

    text_template_path = f"{template_name}.txt"
    if (_templates_dir / text_template_path).exists():
        result["text"] = _jinja_env.get_template(text_template_path).render(**context)

    return result


class EmailService:
    def send_email(
        self,
        to_email: str,
        subject: str,
        html_body: str,
        plain_body: str | None = None,
        attachments: list[dict] | None = None,
    ) -> None:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = settings.integrations.smtp_from
        msg["To"] = to_email

        plain_body = plain_body or "Please view this email in HTML mode."
        msg.set_content(plain_body)
        msg.add_alternative(html_body, subtype="html")

        for attachment in attachments or []:
            content_type = attachment.get("content_type", "application/octet-stream")
            if "/" in content_type:
                maintype, subtype = content_type.split("/", 1)
            else:
                maintype, subtype = "application", "octet-stream"

            content = base64.b64decode(attachment.get("content_base64", ""))

            msg.add_attachment(
                content,
                maintype=maintype,
                subtype=subtype,
                filename=attachment["filename"],
            )

        try:
            with smtplib.SMTP(settings.integrations.smtp_host, settings.integrations.smtp_port) as smtp:
                smtp.ehlo()
                if settings.integrations.smtp_port == 587:
                    smtp.starttls()
                smtp.login(settings.integrations.smtp_user, settings.integrations.smtp_pass)
                smtp.send_message(msg)
            logger.info("email_sent_successfully", extra={"to": to_email, "subject": subject})
        except Exception as e:
            logger.error("email_send_failed", extra={"to": to_email, "error": str(e)}, exc_info=True)

    def send_email_from_template(
        self,
        to_email: str,
        subject: str,
        template_name: str,
        context: dict,
        attachments: list[dict] | None = None,
    ) -> None:
        rendered = render_email(template_name, context)
        self.send_email(
            to_email=to_email,
            subject=subject,
            html_body=rendered["html"] or "",
            plain_body=rendered["text"],
            attachments=attachments or [],
        )


email_service = EmailService()
