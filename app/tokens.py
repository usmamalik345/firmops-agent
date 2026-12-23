"""Signed bearer tokens. The HMAC key is random and stored in the database."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import AppSecret


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64d(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def secret_value(db: Session, key: str) -> str:
    env_name = {"session": "FIRMOPS_SESSION_SECRET", "webhook": "FIRMOPS_WEBHOOK_SECRET"}.get(key)
    if env_name:
        configured = os.environ.get(env_name, "").strip()
        if configured:
            return configured
    row = db.get(AppSecret, key)
    if row is not None:
        return row.value
    value = secrets.token_hex(32)
    try:
        with db.begin_nested():
            db.add(AppSecret(key=key, value=value))
            db.flush()
    except IntegrityError:
        row = db.get(AppSecret, key)
        if row is None:
            raise
        return row.value
    return value


def issue_token(db: Session, staff_id: str, *, ttl_seconds: int = 12 * 3600) -> str:
    payload = {"sub": staff_id, "exp": int(time.time()) + ttl_seconds}
    body = _b64e(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
    signature = hmac.new(secret_value(db, "session").encode(), body.encode(), hashlib.sha256).digest()
    return "v1." + body + "." + _b64e(signature)


def read_token(db: Session, token: str) -> str | None:
    try:
        version, body, signature = token.split(".")
        if version != "v1" or not body or not signature:
            return None
        expected = hmac.new(secret_value(db, "session").encode(), body.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(_b64e(expected), signature):
            return None
        payload = json.loads(_b64d(body))
        if int(payload["exp"]) < int(time.time()):
            return None
        return str(payload["sub"])
    except Exception:
        return None
