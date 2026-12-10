"""
Check GitHub Service Token Expiration

Simple script to check manual expiry date and send email alerts.

Cron: 0 9 * * 1 cd /path/to/ceos-ard-server && pixi run python scripts/check_token_expiry.py

Required:
    GITHUB_SERVICE_TOKEN_EXPIRES_AT - Token expiry date (YYYY-MM-DD)

Optional (for email alerts):
    ALERT_EMAIL_TO    - Email address to send alerts to
    EMAIL_FROM, SMTP_* - Sender and SMTP server, shared with the server (see .env.example)
"""

import argparse
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from app.config import settings
from app.services.email_service import send_email

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger(__name__)


def check_expiry():
    """Check token expiry date and return days remaining."""
    expires_at = os.getenv("GITHUB_SERVICE_TOKEN_EXPIRES_AT")

    if not expires_at:
        logger.error("ERROR: GITHUB_SERVICE_TOKEN_EXPIRES_AT not set")
        logger.error("Add to .env: GITHUB_SERVICE_TOKEN_EXPIRES_AT=YYYY-MM-DD")
        sys.exit(1)

    try:
        expiry_date = datetime.strptime(expires_at.strip(), "%Y-%m-%d").replace(tzinfo=UTC)
        days_remaining = (expiry_date - datetime.now(UTC)).days
        return days_remaining, expires_at
    except ValueError:
        logger.error(f"ERROR: Invalid date format: {expires_at}")
        logger.error("Expected format: YYYY-MM-DD")
        sys.exit(1)


def send_alert(subject, message):
    if not settings.ALERT_EMAIL_TO:
        logger.warning("No ALERT_EMAIL_TO configured - skipping email")
        return False
    return send_email(settings.ALERT_EMAIL_TO, subject, message)


def main():
    parser = argparse.ArgumentParser(description="Check GitHub token expiry")
    parser.add_argument("--no-email", action="store_true", help="Skip email alerts")
    parser.add_argument("--force-email", action="store_true", help="Send test email")
    args = parser.parse_args()

    logger.info("=" * 60)
    logger.info("GitHub Service Token Expiration Check")
    logger.info("=" * 60)

    days_remaining, expires_at = check_expiry()

    if days_remaining < 0:
        logger.error(f"⚠️  Token EXPIRED {abs(days_remaining)} days ago")
        logger.error(f"Expiry date: {expires_at}")

        if not args.no_email:
            send_alert(
                "🚨 URGENT: GitHub Service Token Expired",
                f"""The GitHub service token has EXPIRED.

Expired: {abs(days_remaining)} days ago
Expiry date: {expires_at}

ACTION REQUIRED:
1. Generate new GitHub Personal Access Token
2. Update GITHUB_SERVICE_TOKEN in .env
3. Update GITHUB_SERVICE_TOKEN_EXPIRES_AT in .env

Server: {settings.SERVER_URL}
Time: {datetime.now(UTC).isoformat()}
""",
            )
        sys.exit(1)

    elif days_remaining <= 7:
        logger.warning(f"⚠️  Token expires in {days_remaining} days")
        logger.warning(f"Expiry date: {expires_at}")

        if not args.no_email:
            send_alert(
                f"⚠️  GitHub Service Token Expires in {days_remaining} Days",
                f"""The GitHub service token will expire soon.

Days remaining: {days_remaining}
Expiry date: {expires_at}

ACTION REQUIRED SOON:
1. Generate new GitHub Personal Access Token
2. Update GITHUB_SERVICE_TOKEN in .env
3. Update GITHUB_SERVICE_TOKEN_EXPIRES_AT in .env

Server: {settings.SERVER_URL}
Time: {datetime.now(UTC).isoformat()}
""",
            )

    elif days_remaining <= 14:
        logger.warning(f"Token expires in {days_remaining} days")
        logger.warning(f"Expiry date: {expires_at}")

        if not args.no_email:
            send_alert(
                f"📅 GitHub Service Token Expires in {days_remaining} Days",
                f"""The GitHub service token will expire in {days_remaining} days.

Expiry date: {expires_at}

REMINDER: Plan to renew the token soon.
1. Generate new GitHub Personal Access Token
2. Update GITHUB_SERVICE_TOKEN in .env
3. Update GITHUB_SERVICE_TOKEN_EXPIRES_AT in .env

Server: {settings.SERVER_URL}
Time: {datetime.now(UTC).isoformat()}
""",
            )

    elif args.force_email:
        logger.info(f"Token expires in {days_remaining} days")
        logger.info(f"Expiry date: {expires_at}")
        logger.info("Sending test email...")

        send_alert(
            "✓ GitHub Service Token Status (Test)",
            f"""Test alert - token is valid.

Days remaining: {days_remaining}
Expiry date: {expires_at}

Server: {settings.SERVER_URL}
Time: {datetime.now(UTC).isoformat()}
""",
        )

    else:
        logger.info("✓ Token is healthy")
        logger.info(f"Expires in {days_remaining} days ({expires_at})")

    logger.info("=" * 60)
    logger.info("Check completed")


if __name__ == "__main__":
    main()
