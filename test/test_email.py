import smtplib
import ssl

import pytest

from app.config import settings
from app.services import email_service
from app.services.email_service import send_email


class FakeSMTP:
    instances = []

    def __init__(self, host, port, timeout, context=None):
        self.host, self.port, self.timeout = host, port, timeout
        self.context = context
        self.calls = []
        self.sent = []
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.calls.append("quit")

    def starttls(self, context=None):
        self.context = context
        self.calls.append("starttls")

    def login(self, user, password):
        self.calls.append(("login", user, password))

    def send_message(self, msg):
        self.sent.append(msg)


class FailingSMTP(FakeSMTP):
    def send_message(self, msg):
        raise smtplib.SMTPRecipientsRefused({msg["To"]: (550, b"no such user")})


@pytest.fixture
def smtp(monkeypatch):
    FakeSMTP.instances = []
    monkeypatch.setattr(email_service.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(email_service.smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setattr(settings, "EMAIL_FROM", "server@example.com")
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(settings, "SMTP_PORT", 587)
    monkeypatch.setattr(settings, "SMTP_MODE", "tls")
    monkeypatch.setattr(settings, "SMTP_USER", "user")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "secret")
    return FakeSMTP


def test_sends_with_configured_sender(smtp):
    assert send_email("someone@example.com", "Subject", "Body") is True

    (server,) = smtp.instances
    assert (server.host, server.port) == ("smtp.example.com", 587)
    assert server.calls == ["starttls", ("login", "user", "secret"), "quit"]
    assert_verifies(server.context)
    (msg,) = server.sent
    assert msg["From"] == "server@example.com"
    assert msg["To"] == "someone@example.com"
    assert msg["Subject"] == "Subject"
    assert msg.get_content().strip() == "Body"


def assert_verifies(context):
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_ssl_mode_skips_starttls(smtp, monkeypatch):
    # The All-Inkl setup: implicit TLS on port 465, the address as login
    monkeypatch.setattr(settings, "SMTP_MODE", "ssl")
    monkeypatch.setattr(settings, "SMTP_PORT", 465)
    monkeypatch.setattr(settings, "SMTP_USER", "no-reply@example.com")
    monkeypatch.setattr(email_service.smtplib, "SMTP", None)

    assert send_email("someone@example.com", "Subject", "Body") is True
    (server,) = smtp.instances
    assert server.port == 465
    assert server.calls == [("login", "no-reply@example.com", "secret"), "quit"]
    assert_verifies(server.context)


@pytest.mark.parametrize("missing", ["EMAIL_FROM", "SMTP_HOST"])
def test_skips_without_sender_or_host(smtp, monkeypatch, missing):
    monkeypatch.setattr(settings, missing, None)

    assert send_email("someone@example.com", "Subject", "Body") is False
    assert smtp.instances == []


def test_refuses_unknown_mode(smtp, monkeypatch):
    monkeypatch.setattr(settings, "SMTP_MODE", "starttls")

    assert send_email("someone@example.com", "Subject", "Body") is False
    assert smtp.instances == []


def test_reports_smtp_errors(smtp, monkeypatch):
    monkeypatch.setattr(email_service.smtplib, "SMTP", FailingSMTP)

    assert send_email("someone@example.com", "Subject", "Body") is False
