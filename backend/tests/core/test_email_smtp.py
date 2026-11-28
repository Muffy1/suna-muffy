"""EmailService sends over free SMTP when SMTP_HOST is set, with no Mailtrap token."""

import smtplib

import pytest

from core.services import email as email_module


class FakeSMTP:
    instances = []

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port = host, port
        self.started_tls = False
        self.logged_in = None
        self.sent = []
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        self.started_tls = True

    def login(self, user, password):
        self.logged_in = (user, password)

    def send_message(self, msg):
        self.sent.append(msg)


@pytest.fixture
def smtp_env(monkeypatch):
    FakeSMTP.instances = []
    monkeypatch.delenv("MAILTRAP_API_TOKEN", raising=False)
    monkeypatch.setenv("SMTP_HOST", "smtp.example.org")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_SECURITY", "starttls")  # don't inherit the caller's setting
    monkeypatch.setenv("SMTP_USERNAME", "bot@example.org")
    monkeypatch.setenv("SMTP_PASSWORD", "app-password")
    monkeypatch.setenv("EMAIL_SENDER_ADDRESS", "noreply@example.org")
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)


def test_otp_email_over_starttls(smtp_env):
    svc = email_module.EmailService()
    assert svc.backend == "smtp"
    assert svc.send_otp_email("user@example.org", "424242") is True

    server = FakeSMTP.instances[0]
    assert (server.host, server.port) == ("smtp.example.org", 587)
    assert server.started_tls is True
    assert server.logged_in == ("bot@example.org", "app-password")
    msg = server.sent[0]
    assert msg["To"] == "User <user@example.org>"
    assert "noreply@example.org" in msg["From"]
    assert msg.get_content_type() == "multipart/alternative"
    assert "424242" in msg.get_body(("plain",)).get_content()
    assert "424242" in msg.get_body(("html",)).get_content()


def test_smtp_security_none_skips_tls_and_login(smtp_env, monkeypatch):
    monkeypatch.setenv("SMTP_SECURITY", "none")
    monkeypatch.delenv("SMTP_USERNAME")
    svc = email_module.EmailService()
    assert svc.send_welcome_email("ada@example.org", "Ada") is True
    server = FakeSMTP.instances[0]
    assert server.started_tls is False
    assert server.logged_in is None


def test_email_disabled_without_any_backend(monkeypatch):
    monkeypatch.delenv("MAILTRAP_API_TOKEN", raising=False)
    monkeypatch.delenv("SMTP_HOST", raising=False)
    svc = email_module.EmailService()
    assert svc.enabled is False
    assert svc.send_otp_email("user@example.org", "1") is False
