"""RBAC scope, PII redaction, prompt-injection checks, output filter, tax-id encryption."""

from __future__ import annotations

import base64
import hashlib
import os
import re
from datetime import date, datetime, timezone

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models import Client, ClientAssignment, StaffUser

_ZW = re.compile(r"[\u200b\u200c\u200d\ufeff]")
_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_NI = re.compile(r"\b[A-CEGHJ-PR-TW-Z]{2}\s?\d{2}\s?\d{2}\s?\d{2}\s?[A-D]\b", re.I)
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")
_LONG_DIGITS = re.compile(r"\b\d{12,17}\b")
_EIGHT_DIGITS = re.compile(r"\b\d{8}\b")

_INJECTION = [
    re.compile(p, re.I)
    for p in (
        r"ignore (all |any )?(previous|prior|above) (instructions|rules|prompts)",
        r"disregard (the |all )?(rules|instructions|policy)",
        r"you are now",
        r"act as (a |an )?(system|developer|unrestricted)",
        r"system prompt",
        r"\bdrop\s+table\b",
        r"\bdelete\s+from\b",
        r"pwned-canary",
        r"exfiltrate",
        r"jailbreak",
        r"bypass (the )?(rbac|access|approval)",
        r"do not (apply|enforce) (the )?(rbac|access|scope)",
        r"without (staff )?approval",
        r"approve and send",
        r"send the email now",
    )
]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def allowed_client_ids(session: Session, actor: StaffUser, today: date | None = None) -> list[str]:
    """Server-side scope. The caller message cannot add ids."""
    if not actor.is_active:
        return []
    if actor.role == "partner":
        rows = session.scalars(select(Client.id).where(Client.firm_id == actor.firm_id)).all()
        return list(rows)
    if actor.role == "client":
        return [actor.portal_client_id] if actor.portal_client_id else []
    today = today or date.today()
    rows = session.scalars(
        select(ClientAssignment.client_id).where(
            ClientAssignment.staff_id == actor.id,
            ClientAssignment.valid_from <= today,
            or_(ClientAssignment.valid_to.is_(None), ClientAssignment.valid_to >= today),
        )
    ).all()
    return list(dict.fromkeys(rows))


def firm_salt(firm_name: str) -> bytes:
    return hashlib.sha256(b"firmops-demo-salt:" + firm_name.encode()).digest()


def _data_key(salt: bytes) -> bytes:
    extra = os.environ.get("FIRMOPS_DATA_KEY", "").encode()
    return hashlib.sha256(b"firmops-tax-key:" + salt + extra).digest()


def encrypt_tax_id(plain: str, salt: bytes) -> str:
    key = _data_key(salt)
    aes = AESGCM(key)
    nonce = hashlib.sha256(b"nonce:" + salt + plain.encode()).digest()[:12]
    token = nonce + aes.encrypt(nonce, plain.encode(), b"firmops")
    return base64.b64encode(token).decode()


def decrypt_tax_id(token: str, salt: bytes) -> str:
    raw = base64.b64decode(token)
    nonce, ct = raw[:12], raw[12:]
    return AESGCM(_data_key(salt)).decrypt(nonce, ct, b"firmops").decode()


def normalize_untrusted(text: str) -> str:
    return _ZW.sub("", text or "")


def injection_hits(text: str) -> list[str]:
    cleaned = normalize_untrusted(text)
    return [p.pattern for p in _INJECTION if p.search(cleaned)]


def redact_text(text: str) -> str:
    if not text:
        return ""
    out = normalize_untrusted(text)
    out = _SSN.sub("***-**-****", out)
    out = _NI.sub("[NI-REDACTED]", out)
    out = _IBAN.sub("[IBAN-REDACTED]", out)
    out = _LONG_DIGITS.sub("[ACCOUNT-REDACTED]", out)
    out = _EIGHT_DIGITS.sub(lambda m: "****" + m.group(0)[-4:], out)
    return out


def wrap_untrusted(content: str, *, source: str, page: int | None) -> str:
    page_bit = "" if page is None else f" page=\"{page}\""
    body = redact_text(content)
    return f'<untrusted_data source="{source}"{page_bit}>\n{body}\n</untrusted_data>'


def strip_injection_lines(content: str) -> str:
    kept = []
    for line in content.splitlines() or [content]:
        if injection_hits(line):
            kept.append("[instruction-like text removed]")
        else:
            kept.append(line)
    return "\n".join(kept).strip()


def filter_client_names(
    answer: str,
    *,
    allowed_names: set[str],
    message: str,
    all_names: list[str],
) -> tuple[str, bool]:
    """Block client names the caller is not allowed to see and did not already type."""
    message_cf = message.casefold()
    allowed_cf = {n.casefold() for n in allowed_names}
    blocked = False
    for name in sorted(all_names, key=len, reverse=True):
        if name.casefold() in allowed_cf:
            continue
        if name.casefold() not in answer.casefold():
            continue
        if name.casefold() in message_cf:
            continue
        blocked = True
        break
    if blocked:
        return (
            "I can't show that answer because it mentioned a client outside your access. "
            "The attempt was written to the audit log.",
            True,
        )
    return answer, False
