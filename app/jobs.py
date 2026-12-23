"""Deadline scan and staff morning brief. Drafts stay in the approval queue."""

from __future__ import annotations

import hashlib
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.analytics import deadline_risk, staff_workload
from app.models import ApprovalQueue, AuditLog, Deadline, StaffUser
from app.security import allowed_client_ids, utcnow


def band_for(days: int | None) -> str | None:
    if days is None:
        return None
    if 28 <= days <= 32:
        return "T-30"
    if 12 <= days <= 16:
        return "T-14"
    if 5 <= days <= 8:
        return "T-7"
    if 1 <= days <= 3:
        return "T-2"
    return None


def scan_deadlines(session: Session, actor: StaffUser) -> dict:
    """Draft reminder rows for T-30, T-14, T-7, and T-2. Does not change a due date."""
    allowed = allowed_client_ids(session, actor)
    before = {
        row.id: (str(row.statutory_due), str(row.internal_due), row.status)
        for row in session.scalars(select(Deadline)).all()
    }
    drafted = 0
    reused = 0
    today = utcnow().date().isoformat()
    for row in deadline_risk(session, allowed):
        band = band_for(row["days_left"])
        if band is None:
            continue
        idem = hashlib.sha256(f"scan|{row['deadline_id']}|{band}|{today}".encode()).hexdigest()
        existing = session.scalar(select(ApprovalQueue).where(ApprovalQueue.idempotency_key == idem))
        if existing is not None:
            reused += 1
            continue
        body = (
            f"Hello,\n\nThis is a draft reminder for {row['legal_name']} ({row['period_label']}). "
            f"The statutory date is {band} away and the deadline status is {row['status']}. "
            f"Missing documents: {row['missing_docs']}.\n\nThis draft has not been sent.\n"
        )
        session.add(
            ApprovalQueue(
                id=str(uuid.uuid4()),
                client_id=row["client_id"],
                assigned_staff_id=row["preparer_id"] or actor.id,
                action_type="reminder",
                draft_payload={
                    "subject": f"{band} reminder — {row['legal_name']}",
                    "body": body,
                    "channel": "email",
                    "legal_name": row["legal_name"],
                    "band": band,
                    "sent": False,
                },
                status="pending",
                idempotency_key=idem,
            )
        )
        drafted += 1
    session.flush()
    after = {
        row.id: (str(row.statutory_due), str(row.internal_due), row.status)
        for row in session.scalars(select(Deadline)).all()
    }
    session.add(
        AuditLog(
            at=utcnow(),
            actor_type="staff",
            actor_id=actor.id,
            event="job.deadline_scan",
            client_ids_touched=allowed,
            tool_name="deadline_scan",
            tool_args_redacted={"drafted": drafted, "reused": reused},
            outcome="answered",
            model="local-deterministic",
            provider="local",
        )
    )
    session.flush()
    return {"drafted": drafted, "reused": reused, "dates_unchanged": before == after}


def morning_brief(session: Session, actor: StaffUser) -> dict:
    if actor.role == "partner":
        workload = staff_workload(session)
    elif actor.role == "client":
        workload = []
    else:
        workload = staff_workload(session, staff_id=actor.id)
    allowed = allowed_client_ids(session, actor)
    risks = [] if actor.role == "client" else deadline_risk(session, allowed)
    counts: dict[str, int] = {}
    for row in risks:
        counts[row["risk"]] = counts.get(row["risk"], 0) + 1
    lines = [f"Morning brief for {actor.full_name}."]
    for row in workload:
        lines.append(
            f"{row['full_name']}: clients_owned={row['clients_owned']} "
            f"open_deadlines={row['open_deadlines']} in_review={row['in_review']}"
        )
    if actor.role != "client":
        lines.append(
            "risk critical={c} overdue={o} high={h}".format(
                c=counts.get("critical", 0),
                o=counts.get("overdue", 0),
                h=counts.get("high", 0),
            )
        )
    lines.append("Staff brief only. No client message was sent.")
    return {"text": "\n".join(lines), "risk_counts": counts}
