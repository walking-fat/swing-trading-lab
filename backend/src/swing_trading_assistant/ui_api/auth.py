"""Read-only identities for Cloudflare, SSH-only delivery and local development."""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Literal

import jwt
from fastapi import HTTPException, Request
from jwt import PyJWKClient
from pydantic import AwareDatetime, Field

from swing_trading_assistant.ui_api.contracts import UiContract


class Principal(UiContract):
    provider: Literal["cloudflare", "ssh", "local"]
    subject: str = Field(min_length=1, max_length=256)
    role: Literal["reader"] = "reader"
    expires_at: AwareDatetime | None = None


class AccessPolicy(UiContract):
    emails: tuple[str, ...] = Field(min_length=1, max_length=5)
    revoked_subjects: tuple[str, ...] = Field(default=(), max_length=100)
    not_before: AwareDatetime | None = None


@lru_cache(maxsize=1)
def key_client(issuer: str) -> PyJWKClient:
    return PyJWKClient(issuer + "/cdn-cgi/access/certs", cache_keys=False, lifespan=300, timeout=5)


def authenticate(request: Request) -> Principal:
    provider = os.environ.get("UI_AUTH_PROVIDER", "")
    if provider == "ssh":
        # SSH authenticates the transport; deploy this mode only on host loopback.
        if (
            os.environ.get("UI_SSH_ONLY") != "true"
            or os.environ.get("UI_LOCAL_DEVELOPMENT") == "true"
        ):
            raise HTTPException(status_code=503, detail="SSH-only configuration unavailable")
        if request.url.hostname not in {"127.0.0.1", "localhost", "swingnotes"}:
            raise HTTPException(status_code=403, detail="Private preview host required")
        return Principal(provider="ssh", subject="ssh-owner")
    if provider != "cloudflare":
        if not provider and os.environ.get("UI_LOCAL_DEVELOPMENT") == "true":
            return Principal(provider="local", subject="local-developer")
        raise HTTPException(status_code=503, detail="UI service is not enabled")
    issuer = os.environ.get("UI_ACCESS_ISSUER", "")
    audience = os.environ.get("UI_ACCESS_AUDIENCE", "")
    host = os.environ.get("UI_PUBLIC_HOST", "")
    if (
        not re.fullmatch(r"https://[a-z0-9-]+\.cloudflareaccess\.com", issuer)
        or not audience
        or not host
        or os.environ.get("UI_LOCAL_DEVELOPMENT") == "true"
    ):
        raise HTTPException(status_code=503, detail="Access configuration unavailable")
    if request.url.hostname != host:
        raise HTTPException(status_code=403, detail="Host not allowed")
    token = request.headers.get("Cf-Access-Jwt-Assertion", "")
    if not token or len(token) > 16384:
        raise HTTPException(status_code=401, detail="Access verification required")
    try:
        policy_path = Path(os.environ["UI_ACCESS_POLICY_FILE"])
        if policy_path.stat().st_size > 16384:
            raise ValueError("Oversized access policy")
        policy = AccessPolicy.model_validate(json.loads(policy_path.read_text()))
    except (OSError, ValueError, KeyError):
        raise HTTPException(status_code=503, detail="Access policy unavailable") from None
    try:
        key = key_client(issuer).get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            key.key,
            algorithms=["RS256"],
            issuer=issuer,
            audience=audience,
            options={"require": ["exp", "iat", "iss", "aud", "sub", "email"]},
        )
        if (
            not isinstance(claims["email"], str)
            or not isinstance(claims["sub"], str)
            or not claims["sub"]
            or len(claims["sub"]) > 256
            or type(claims["iat"]) is not int
            or type(claims["exp"]) is not int
            or claims["exp"] <= claims["iat"]
            or claims["exp"] - claims["iat"] > 86400
        ):
            raise ValueError("Invalid identity claims")
    except jwt.PyJWKClientConnectionError:
        raise HTTPException(status_code=503, detail="Identity verification unavailable") from None
    except (jwt.PyJWTError, ValueError, TypeError, KeyError):
        raise HTTPException(status_code=401, detail="Access verification required") from None
    if (
        claims["email"].casefold() not in {email.casefold() for email in policy.emails}
        or claims["sub"] in policy.revoked_subjects
        or policy.not_before
        and claims["iat"] < policy.not_before.timestamp()
    ):
        raise HTTPException(status_code=403, detail="Access not allowed")
    return Principal(
        provider="cloudflare",
        subject=claims["sub"],
        expires_at=datetime.fromtimestamp(claims["exp"], UTC),
    )
