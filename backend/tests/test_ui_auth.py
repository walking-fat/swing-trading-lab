import json
import time
from types import SimpleNamespace
from unittest.mock import patch

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from swing_trading_assistant.ui_api.app import app


@pytest.fixture
def identity(tmp_path, monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    policy = tmp_path / "access.json"
    policy.write_text(json.dumps({"emails": ["reader@example.test"]}))
    for name, value in {
        "UI_AUTH_PROVIDER": "cloudflare",
        "UI_LOCAL_DEVELOPMENT": "false",
        "UI_ACCESS_ISSUER": "https://example-team.cloudflareaccess.com",
        "UI_ACCESS_AUDIENCE": "test-audience",
        "UI_PUBLIC_HOST": "notes.example.test",
        "UI_ACCESS_POLICY_FILE": str(policy),
    }.items():
        monkeypatch.setenv(name, value)
    now = int(time.time())
    claims = dict(
        iss="https://example-team.cloudflareaccess.com",
        aud=["test-audience"],
        sub="reader-subject",
        email="reader@example.test",
        iat=now - 10,
        exp=now + 3600,
    )
    with patch("swing_trading_assistant.ui_api.auth.key_client") as client:
        client.return_value.get_signing_key_from_jwt.return_value = SimpleNamespace(
            key=key.public_key()
        )
        yield TestClient(app, base_url="https://notes.example.test"), key, claims, policy


def token(key, claims):
    return {
        "Cf-Access-Jwt-Assertion": jwt.encode(
            claims, key, algorithm="RS256", headers={"kid": "test"}
        )
    }


def test_valid_signed_identity_and_read_only_boundary(identity):
    client, key, claims, _ = identity
    response = client.get("/api/v1/session", headers=token(key, claims))
    assert response.status_code == 200 and response.json()["role"] == "reader"
    assert response.json()["provider"] == "cloudflare"
    assert "email" not in response.json()
    assert response.headers["cache-control"] == "private, no-store"
    assert client.post("/api/v1/guidance", headers=token(key, claims)).status_code == 405
    assert client.get("/review/strategy", headers=token(key, claims)).status_code == 404


@pytest.mark.parametrize(
    "changed",
    [
        {"exp": 1},
        {"iss": "https://attacker.example"},
        {"aud": ["wrong"]},
        {"iat": int(time.time()) + 3600},
        {"email": None},
        {"sub": ""},
        {"exp": int(time.time()) + 172800},
    ],
)
def test_invalid_claims_rejected_before_data_routes(identity, changed):
    client, key, claims, _ = identity
    assert (
        client.get("/api/v1/guidance", headers=token(key, {**claims, **changed})).status_code == 401
    )


def test_missing_token_forged_email_signature_and_host_rejected(identity):
    client, key, claims, _ = identity
    assert (
        client.get(
            "/api/v1/session", headers={"Cf-Access-Authenticated-User-Email": claims["email"]}
        ).status_code
        == 401
    )
    wrong = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert client.get("/api/v1/session", headers=token(wrong, claims)).status_code == 401
    assert (
        client.get(
            "/api/v1/session", headers={**token(key, claims), "Host": "origin.example.test"}
        ).status_code
        == 403
    )
    signed = jwt.encode(claims, "not-an-rsa-key-but-long-enough-for-hmac", algorithm="HS256")
    assert (
        client.get("/api/v1/session", headers={"Cf-Access-Jwt-Assertion": signed}).status_code
        == 401
    )


def test_allowlist_removal_and_revocation_apply_without_restart(identity):
    client, key, claims, policy = identity
    headers = token(key, claims)
    assert client.get("/api/v1/session", headers=headers).status_code == 200
    for value in (
        {"emails": ["another@example.test"]},
        {"emails": [claims["email"]], "revoked_subjects": [claims["sub"]]},
        {"emails": [claims["email"]], "not_before": "2099-01-01T00:00:00Z"},
    ):
        policy.write_text(json.dumps(value))
        assert client.get("/api/v1/session", headers=headers).status_code == 403
    policy.write_text("{}")
    assert client.get("/api/v1/session", headers=headers).status_code == 503


def test_production_cannot_enable_local_bypass(identity, monkeypatch):
    client, _, _, _ = identity
    monkeypatch.setenv("UI_LOCAL_DEVELOPMENT", "true")
    assert client.get("/api/v1/session").status_code == 503


def test_ssh_mode_requires_explicit_opt_in_and_loopback_host(monkeypatch):
    monkeypatch.setenv("UI_AUTH_PROVIDER", "ssh")
    monkeypatch.setenv("UI_LOCAL_DEVELOPMENT", "false")
    monkeypatch.delenv("UI_SSH_ONLY", raising=False)
    client = TestClient(app, base_url="http://127.0.0.1:5175")
    assert client.get("/api/v1/session").status_code == 503
    monkeypatch.setenv("UI_SSH_ONLY", "true")
    response = client.get("/api/v1/session")
    assert response.status_code == 200
    assert response.json()["provider"] == "ssh"
    assert response.json()["role"] == "reader"
    for host in ("localhost:5175", "swingnotes:5175"):
        assert client.get("/api/v1/session", headers={"Host": host}).status_code == 200
    assert client.post("/api/v1/guidance").status_code == 405
    assert client.get("/", headers={"Host": "attacker.example"}).status_code == 403
    assert client.get("/", headers={"Host": "swingnotes.attacker.example"}).status_code == 403
    assert client.get("/", headers={"Host": "203.0.113.10"}).status_code == 403
    monkeypatch.setenv("UI_LOCAL_DEVELOPMENT", "true")
    assert client.get("/api/v1/session").status_code == 503


def test_static_html_assets_and_deep_links_require_same_identity(identity, tmp_path):
    from swing_trading_assistant.ui_api.app import create_app

    _, key, claims, policy = identity
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "app.js").write_text('console.log("public build")')
    (tmp_path / "index.html").write_text("<html>private workspace</html>")
    client = TestClient(create_app(str(tmp_path)), base_url="https://notes.example.test")
    for route in ("/", "/positions", "/daily/2026-09-01", "/assets/app.js"):
        assert client.get(route).status_code == 401
        response = client.get(route, headers=token(key, claims))
        assert response.status_code == 200
        assert response.headers["cache-control"] == "private, no-store"
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    for route in (
        "/review/strategy",
        "/advisor/latest",
        "/docs",
        "/openapi.json",
        "/api/v1/missing",
    ):
        assert client.get(route, headers=token(key, claims)).status_code == 404
    policy.write_text(json.dumps({"emails": ["removed@example.test"]}))
    assert client.get("/", headers=token(key, claims)).status_code == 403
