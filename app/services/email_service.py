import logging
import smtplib
import ssl
from email.message import EmailMessage

from app.config import settings

logger = logging.getLogger(__name__)

SMTP_MODES = ("ssl", "tls", "none")
SMTP_TIMEOUT_SECONDS = 10


def send_email(to: str, subject: str, body: str) -> bool:
    """Send a plain-text email with the configured sender and SMTP server. Returns whether it was sent."""
    if not settings.SMTP_HOST or not settings.EMAIL_FROM:
        logger.warning("No SMTP_HOST or EMAIL_FROM configured - skipping email")
        return False
    if settings.SMTP_MODE not in SMTP_MODES:
        logger.error(f"Invalid SMTP_MODE {settings.SMTP_MODE!r}, expected one of: {', '.join(SMTP_MODES)}")
        return False

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = settings.EMAIL_FROM
    msg["To"] = to
    msg.set_content(body)

    # Port 0 picks the library default of the mode
    port = settings.SMTP_PORT or 0
    # smtplib doesn't verify the server's certificate without a context
    context = ssl.create_default_context()
    try:
        if settings.SMTP_MODE == "ssl":
            server = smtplib.SMTP_SSL(settings.SMTP_HOST, port, timeout=SMTP_TIMEOUT_SECONDS, context=context)
        else:
            server = smtplib.SMTP(settings.SMTP_HOST, port, timeout=SMTP_TIMEOUT_SECONDS)
        with server:
            if settings.SMTP_MODE == "tls":
                server.starttls(context=context)
            if settings.SMTP_USER and settings.SMTP_PASSWORD:
                server.login(settings.SMTP_USER, settings.SMTP_PASSWORD)
            server.send_message(msg)
    except (OSError, smtplib.SMTPException) as e:
        logger.error(f"Failed to send email to {to} via {settings.SMTP_HOST}: {e}")
        return False

    logger.info(f"Email sent to {to}")
    return True
