import asyncio
from time import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException

from ai_agent.core.service_auth import IncidentsAuthorization


def test_accepts_only_incidents_service_token_with_correct_audience_and_scope():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    verifier = IncidentsAuthorization("http://auth")
    verifier.keys = SimpleNamespace(
        get_signing_key_from_jwt=lambda _: SimpleNamespace(key=private_key.public_key())
    )
    claims = {
        "iss": "auth",
        "aud": "ai-backend",
        "sub": "incidents",
        "iat": int(time()),
        "exp": int(time()) + 60,
        "jti": "test",
        "token_use": "service",
        "scope": "ai.investigations.start",
    }

    def check(action, **overrides):
        token = jwt.encode({**claims, **overrides}, private_key, algorithm="RS256")
        asyncio.run(verifier(f"Bearer {token}", action))

    check("start")
    for action, status, overrides in (
        ("cancel", 403, {}),
        ("start", 403, {"sub": "other-service"}),
        ("start", 401, {"aud": "other-service"}),
        ("start", 401, {"token_use": "user"}),
    ):
        with pytest.raises(HTTPException) as error:
            check(action, **overrides)
        assert error.value.status_code == status


@pytest.mark.parametrize(
    ("kind", "reply", "expected"),
    [
        ("result", 202, "acknowledged"),
        ("event", 503, "retry"),
        ("event", 422, "rejected"),
        ("event", 202, "acknowledged"),
        ("event", 0, "retry"),
    ],
)
def test_callbacks_classify_receiver_outcomes(monkeypatch, kind, reply, expected):
    import httpx

    from ai_agent.core.service_auth import CallbackDelivery

    resource = {"event": "events", "result": "results"}[kind]

    def handler(request):
        if request.url.host == "auth":
            assert request.method == "POST"
            assert request.url.path == "/internal/v1/oauth/token"
            assert request.headers["Authorization"].startswith("Basic ")
            assert b"audience=main-ai-sink" in request.content
            assert f"scope=incidents.ai.{resource}".encode() in request.content
            return httpx.Response(200, json={"access_token": "test-token"})
        assert request.url.path == f"/internal/v1/ai/{resource}"
        assert request.headers["Authorization"] == "Bearer test-token"
        assert b"same-event" in request.content
        if reply == 0:
            raise httpx.ReadTimeout("Receiver took too long")
        return httpx.Response(reply, json={"accepted": False, "deduplicated": True})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **_: client)
    delivery = CallbackDelivery("http://auth", "http://incidents", "test-secret")
    assert asyncio.run(delivery(kind, {"event_id": "same-event"})) == expected
