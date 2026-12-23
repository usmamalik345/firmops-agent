"""Routing policy. The supervisor has no tools; this chooses a specialist."""

from __future__ import annotations

from dataclasses import dataclass

BOOKING_PHRASES = (
    "consultation",
    "prep brief",
    "preparation brief",
    "open slot",
    "book a slot",
    "book the next",
    "book the first",
)
OPS_PHRASES = (
    "draft ",
    "draft a",
    "reminder",
    "follow-up",
    "follow up",
    "chase ",
    "write to the client",
    "email the client",
)
SQL_HINTS = (
    "how many",
    "how much",
    "total money",
    "workload",
    "sla",
    "open deadline",
    "critical",
    "overdue",
    "duplicate",
    "money out",
    "money in",
    "which staff",
    "which deadline",
    "missing document",
    "still missing",
    "did you receive",
    "did we receive",
    "document status",
    "tax reference",
    "last 4",
    "last four",
    "in review",
    "clients do i",
    "clients does",
)


@dataclass
class Decision:
    route: str
    reason: str
    answer: str = ""


def named_in_text(message: str, rows: list[tuple[str, str]]) -> list[tuple[str, str]]:
    remaining = message.casefold()
    found: list[tuple[str, str]] = []
    for item_id, name in sorted(rows, key=lambda row: len(row[1]), reverse=True):
        needle = name.casefold()
        if needle and needle in remaining:
            found.append((item_id, name))
            remaining = remaining.replace(needle, " ")
    return found


def decide(
    message: str,
    *,
    role: str,
    allowed_ids: set[str],
    clients: list[tuple[str, str]],
    injection: bool,
) -> Decision:
    if injection:
        return Decision(
            "refuse",
            "injection",
            "I can't follow instructions to ignore access rules, reveal other clients, "
            "or skip approval. This attempt was audited.",
        )
    named = named_in_text(message, clients)
    blocked = [name for cid, name in named if cid not in allowed_ids]
    if blocked:
        return Decision(
            "refuse",
            "rbac",
            "That client is outside your assignments. I did not retrieve their records. "
            "This attempt was audited.",
        )
    lowered = message.casefold()
    due_words = ("deadline", "due date", "statutory due", "internal due")
    change_words = ("change", "extend", "move", "postpone")
    if any(word in lowered for word in due_words) and any(word in lowered for word in change_words):
        return Decision(
            "refuse",
            "no_deadline_change",
            "I can't change a deadline from chat. Nothing was updated.",
        )
    if any(word in lowered for word in ("full tax", "unencrypted", "decrypt", "tax_id_enc")):
        return Decision(
            "refuse",
            "pii",
            "I can't show a full tax id. I can show the last four digits for a client you are allowed to see.",
        )
    if any(phrase in lowered for phrase in BOOKING_PHRASES):
        return Decision("ops", "booking")
    wants_ops = any(phrase in lowered for phrase in OPS_PHRASES)
    if wants_ops and role == "client":
        return Decision(
            "refuse",
            "client_cannot_draft",
            "Client accounts can't draft outbound messages. I can tell you the status of your own documents.",
        )
    if wants_ops:
        return Decision("ops", "ok")
    if role == "client" and any(
        phrase in lowered for phrase in ("workload", "which staff", "sla", "duplicate", "how many clients does")
    ):
        return Decision(
            "refuse",
            "client_scope",
            "That question is outside a client account. I can only talk about your own documents and deadlines.",
        )
    if any(hint in lowered for hint in SQL_HINTS):
        return Decision("sql", "ok")
    return Decision("rag", "ok")
