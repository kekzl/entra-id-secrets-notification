"""Regression tests for the security hardening."""

from __future__ import annotations

import asyncio
import logging
import ssl
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
import pytest

import src.main  # noqa: F401  (sets the httpx log level)
from src.application.use_cases.check_expiring_credentials import CheckResult
from src.domain.entities import Credential
from src.domain.services import ExpirationAnalyzer
from src.domain.value_objects import CredentialType, ExpirationThresholds
from src.infrastructure.adapters.api import create_app
from src.infrastructure.adapters.entra_id.graph_client import GraphClient, GraphClientConfig
from src.infrastructure.adapters.notifications import email as email_module
from src.infrastructure.adapters.notifications.email import EmailConfig, EmailNotificationSender
from src.infrastructure.adapters.notifications.graph_email import (
    GraphEmailConfig,
    GraphEmailNotificationSender,
)
from src.infrastructure.adapters.notifications.slack import SlackConfig, SlackNotificationSender
from src.infrastructure.adapters.notifications.teams import TeamsConfig, TeamsNotificationSender
from src.infrastructure.adapters.notifications.webhook import (
    WebhookConfig,
    WebhookNotificationSender,
)
from src.infrastructure.config import Settings
from src.main import Application

KEY = "k" * 32
EVIL = "<https://evil.example|x>[x](https://evil.example)<img src=x>"


@pytest.fixture
def report() -> Any:
    credential = Credential(
        id=uuid4(),
        credential_type=CredentialType.PASSWORD,
        display_name=EVIL,
        expiry_date=datetime.now(UTC) + timedelta(days=3),
        application_id=uuid4(),
        application_name=EVIL,
    )
    return ExpirationAnalyzer(ExpirationThresholds(critical=7, warning=30, info=90)).analyze(
        [credential]
    )


def _client(check: Any) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=create_app(check, KEY))
    return httpx.AsyncClient(transport=transport, base_url="http://test")


async def test_api_requires_key(report: Any) -> None:
    async def check() -> CheckResult:
        return CheckResult(report, 0, 0, dry_run=True)

    async with _client(check) as client:
        assert (await client.get("/health")).status_code == 200
        for headers in ({}, {"X-API-Key": "wrong"}):
            assert (await client.get("/api/v1/report", headers=headers)).status_code == 401
            assert (await client.post("/api/v1/check", headers=headers)).status_code == 401
        auth = {"X-API-Key": KEY}
        assert (await client.post("/api/v1/check", headers=auth)).status_code == 200
        assert (await client.get("/api/v1/report", headers=auth)).status_code == 200


async def test_api_hides_exception_text() -> None:
    async def check() -> CheckResult:
        raise RuntimeError("internal-detail")

    async with _client(check) as client:
        response = await client.post("/api/v1/check", headers={"X-API-Key": KEY})
    assert response.status_code == 500
    assert "internal-detail" not in response.text


async def test_api_rejects_parallel_checks(report: Any) -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def check() -> CheckResult:
        started.set()
        await release.wait()
        return CheckResult(report, 0, 0, dry_run=True)

    async with _client(check) as client:
        first = asyncio.create_task(client.post("/api/v1/check", headers={"X-API-Key": KEY}))
        await started.wait()
        assert (await client.post("/api/v1/check", headers={"X-API-Key": KEY})).status_code == 409
        release.set()
        assert (await first).status_code == 200


async def test_api_mode_serves_inside_running_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    served = []

    async def serve(self: Any) -> None:
        served.append(self.config.port)

    monkeypatch.setattr("uvicorn.Server.serve", serve)
    settings = Settings(api_enabled=True, api_key=KEY, api_port=18080)
    assert await Application(settings).run() == 0
    assert served == [18080]


@pytest.mark.parametrize(
    "overrides",
    [
        {"api_enabled": True, "api_key": ""},
        {"api_enabled": True, "api_key": "short"},
        {"slack_enabled": True, "slack_webhook_url": "http://hooks.example/x"},
        {"teams_enabled": True, "teams_webhook_url": "http://hooks.example/x"},
    ],
)
def test_insecure_settings_rejected(overrides: dict[str, Any]) -> None:
    settings = Settings(
        azure_tenant_id="t", azure_client_id="c", azure_client_secret="s", **overrides
    )
    with pytest.raises(ValueError, match="API_KEY|https://"):
        settings.validate()


def test_settings_repr_hides_secrets() -> None:
    settings = Settings(
        azure_client_secret="TOPSECRET",
        smtp_password="TOPSECRET",
        slack_webhook_url="TOPSECRET",
        teams_webhook_url="TOPSECRET",
        webhook_url="TOPSECRET",
        graph_email_client_secret="TOPSECRET",
        api_key="TOPSECRET",
    )
    configs = (
        settings,
        settings.graph_config,
        settings.email_config,
        settings.slack_config,
        settings.teams_config,
        settings.webhook_config,
        settings.graph_email_config,
    )
    assert "TOPSECRET" not in repr(configs)


async def test_token_not_sent_to_foreign_next_link(monkeypatch: pytest.MonkeyPatch) -> None:
    hosts = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return httpx.Response(
            200, json={"value": [], "@odata.nextLink": "https://evil.example/v1.0/applications"}
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **_: real_client(transport=httpx.MockTransport(handler))
    )
    client = GraphClient(GraphClientConfig("t", "c", "s"))
    client._access_token = "token"
    client._token_expiry = datetime.now(UTC) + timedelta(hours=1)
    with pytest.raises(RuntimeError, match="unexpected host"):
        await client.get_applications()
    assert hosts == ["graph.microsoft.com"]


@pytest.mark.parametrize("status", [200, 500])
@pytest.mark.parametrize(
    "sender",
    [
        SlackNotificationSender(SlackConfig(True, "https://hook.example/SECRETPATH")),
        TeamsNotificationSender(TeamsConfig(True, "https://hook.example/SECRETPATH")),
        WebhookNotificationSender(WebhookConfig(True, "https://hook.example/SECRETPATH")),
    ],
)
async def test_webhook_url_not_logged(
    sender: Any,
    status: int,
    report: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda _: httpx.Response(status))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **_: real_client(transport=transport))
    with caplog.at_level(logging.DEBUG):
        assert await sender.send(report) is (status == 200)
    assert caplog.text
    assert "SECRETPATH" not in caplog.text


def test_names_are_escaped(report: Any) -> None:
    for html in (
        EmailNotificationSender(EmailConfig())._format_html_body(report),
        GraphEmailNotificationSender(GraphEmailConfig())._format_html_body(report),
    ):
        assert "<img" not in html
        assert "&lt;img" in html
    assert "<https://evil" not in str(
        SlackNotificationSender(SlackConfig())._build_slack_message(report)
    )
    assert "[x](https://evil" not in str(
        TeamsNotificationSender(TeamsConfig())._build_adaptive_card(report)
    )


async def test_smtp_starttls_verifies_certificate(
    report: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    contexts: list[ssl.SSLContext] = []

    class FakeSMTP:
        def __init__(self, *_: Any, **__: Any) -> None: ...
        def __enter__(self) -> FakeSMTP:
            return self

        def __exit__(self, *_: object) -> None: ...
        def sendmail(self, *_: Any) -> None: ...
        def starttls(self, *, context: ssl.SSLContext) -> None:
            contexts.append(context)

    monkeypatch.setattr(email_module.smtplib, "SMTP", FakeSMTP)
    config = EmailConfig(True, "smtp.example", from_address="a@b.c", to_addresses="d@e.f")
    assert await EmailNotificationSender(config).send(report)
    assert contexts[0].verify_mode is ssl.CERT_REQUIRED
    assert contexts[0].check_hostname
