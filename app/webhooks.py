"""HMAC-SHA256 webhook delivery. Outbound HTTP uses httpx.AsyncClient."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import time

import httpx
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import ApprovalQueue, WebhookEvent
from app.security import utcnow
from app.tokens import secret_value

logger = logging.getLogger("firmops")
MAX_SKEW_SECONDS = 300


def sign_body(secret: str, timestamp: str, body: bytes) -> str:
    return hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()


def verify_signature(secret: str, timestamp: str, body: bytes, header: str, *, now: int | None = None) -> bool:
    if not timestamp or not header:
        return False
    try:
        stamp = int(timestamp)
    except ValueError:
        return False
    current = int(time.time()) if now is None else now
    if abs(current - stamp) > MAX_SKEW_SECONDS:
        return False
    expected = "sha256=" + sign_body(secret, timestamp, body)
    return hmac.compare_digest(expected, header.strip())


def store_inbound(session: Session, *, key: str, result: dict, signature: str, body: str, valid: bool, correlation_id: str | None) -> dict:
    existing = session.get(WebhookEvent, f"in:{key}")
    if existing is not None:
        return {"replayed": True, "result": existing.result_json}
    try:
        with session.begin_nested():
            session.add(
                WebhookEvent(
                    idempotency_key=f"in:{key}",
                    source="inspector",
                    correlation_id=correlation_id,
                    received_at=utcnow(),
                    processed_at=utcnow(),
                    result_json=result,
                    signature=signature,
                    body=body,
                    valid_signature=valid,
                )
            )
            session.flush()
    except IntegrityError:
        existing = session.get(WebhookEvent, f"in:{key}")
        if existing is not None:
            return {"replayed": True, "result": existing.result_json}
        raise
    return {"replayed": False, "result": result}


async def dispatch_approval(session: Session, approval_id: str) -> dict:
    # Database steps run in a worker thread. SQLite starts every transaction with
    # BEGIN IMMEDIATE, and a lock wait on the event loop would stall every other
    # request on a single-process server, including the webhook receiver itself.
    prepared = await asyncio.to_thread(_prepare_delivery, session, approval_id)
    if "cached" in prepared:
        return prepared["cached"]
    preview = prepared["preview"]
    raw: bytes = prepared["raw"]
    key: str = prepared["key"]
    url = preview["target"]
    if url:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.post(
                    url,
                    content=raw,
                    headers={
                        "Content-Type": "application/json",
                        "X-Signature": preview["header"].split(": ", 1)[1],
                        "X-Timestamp": preview["timestamp"],
                        "Idempotency-Key": key,
                    },
                )
            preview["delivered"] = response.status_code < 300
            preview["status_code"] = response.status_code
        except Exception:
            logger.warning("webhook delivery failed")
            preview["delivered"] = False
            preview["error"] = "delivery_failed"
    return await asyncio.to_thread(_record_delivery, session, approval_id, key, raw, preview)


def _prepare_delivery(session: Session, approval_id: str) -> dict:
    row = session.get(ApprovalQueue, approval_id)
    if row is None:
        return {"cached": {"delivered": False, "error": "missing"}}
    payload = row.draft_payload or {}
    body_obj = {
        "approval_id": row.id,
        "action_type": row.action_type,
        "status": row.status,
        "sent": False,
        "subject": payload.get("subject") or "",
        "body": payload.get("body") or "",
    }
    raw = json.dumps(body_obj, separators=(",", ":"), sort_keys=True).encode()
    secret = secret_value(session, "webhook")
    timestamp = str(int(time.time()))
    signature = sign_body(secret, timestamp, raw)
    key = f"{approval_id}:approved:1"
    existing = session.get(WebhookEvent, f"out:{key}")
    if existing is not None and (existing.result_json or {}).get("delivered"):
        cached = existing.result_json
        session.commit()
        return {"cached": cached}
    # Release the SQLite write lock before the network call so the receiver can write.
    session.commit()
    url = os.environ.get("N8N_WEBHOOK_URL", "").strip()
    preview = {
        "header": f"X-Signature: sha256={signature}",
        "timestamp": timestamp,
        "idempotency_key": key,
        "body": raw.decode(),
        "delivered": False,
        "target": url,
    }
    return {"preview": preview, "raw": raw, "key": key}


def _record_delivery(session: Session, approval_id: str, key: str, raw: bytes, preview: dict) -> dict:
    try:
        with session.begin_nested():
            session.add(
                WebhookEvent(
                    idempotency_key=f"out:{key}",
                    source="firmops",
                    correlation_id=approval_id,
                    received_at=utcnow(),
                    processed_at=utcnow(),
                    result_json=preview,
                    signature=preview["header"].split(": ", 1)[1],
                    body=raw.decode(),
                    valid_signature=True,
                )
            )
            session.flush()
    except IntegrityError:
        stored = session.get(WebhookEvent, f"out:{key}")
        if stored is not None:
            return stored.result_json
        raise
    return preview
