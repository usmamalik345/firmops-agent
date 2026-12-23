"""Turn a numbers question into one parameterized SQL tool call and a grounded sentence."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents.policy import named_in_text
from app.analytics import (
    client_spend,
    deadline_risk,
    deadlines_for_client,
    document_status,
    duplicate_payments,
    missing_documents,
    staff_workload,
)
from app.models import Client, StaffUser


def _sla(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:.1f}"


def _workload_line(row: dict) -> str:
    return (
        f"{row['full_name']}: clients_owned={row['clients_owned']} "
        f"open_deadlines={row['open_deadlines']} in_review={row['in_review']} "
        f"sla_pct={_sla(row['sla_pct_90d'])}"
    )


def _own_client(actor: StaffUser, allowed: list[str]) -> str | None:
    if actor.role == "client" and actor.portal_client_id:
        return actor.portal_client_id
    if len(allowed) == 1:
        return allowed[0]
    return None


def answer_sql(
    session: Session,
    *,
    actor: StaffUser,
    allowed_ids: list[str],
    message: str,
) -> dict:
    lowered = message.casefold()
    clients = list(session.execute(select(Client.id, Client.legal_name).where(Client.firm_id == actor.firm_id)))
    client_rows = [(row.id, row.legal_name) for row in clients]
    named = [(cid, name) for cid, name in named_in_text(message, client_rows) if cid in set(allowed_ids)]
    staff_rows = session.scalars(
        select(StaffUser).where(StaffUser.firm_id == actor.firm_id, StaffUser.role != "client")
    ).all()
    staff_named = named_in_text(message, [(row.id, row.full_name) for row in staff_rows])

    if actor.role == "client":
        return _answer_client(session, actor, allowed_ids, lowered, named)

    if "firm" in lowered and "open deadline" in lowered:
        if actor.role != "partner":
            return _refuse("You can only see your own workload, not the firm total.")
        rows = staff_workload(session)
        total = sum(row["open_deadlines"] for row in rows)
        lines = [_workload_line(row) for row in rows if row["open_deadlines"]]
        answer = "\n".join([f"firm_open_deadlines={total}", *lines])
        return _ok("staff_workload", {"scope": "firm"}, {"rows": rows, "firm_open_deadlines": total}, answer, [])

    if any(token in lowered for token in ("total money", "money out", "money in")):
        if len(named) != 1:
            return _refuse("Name one client you are allowed to see and ask for money in or money out.")
        cid, name = named[0]
        spend = client_spend(session, cid)
        answer = f"{name}: total_in={spend['total_in']} total_out={spend['total_out']}"
        return _ok("client_spend_summary", {"client_id": cid}, spend | {"legal_name": name}, answer, [cid])

    if "duplicate" in lowered:
        rows = duplicate_payments(session, allowed_ids)
        lines = [
            f"- {row['legal_name']} | {row['counterparty']} | {row['amount']} | {row['txn_date']} and {row['txn_date_b']}"
            for row in rows
        ]
        answer = "\n".join([f"duplicate_count={len(rows)}", *lines]) or "duplicate_count=0"
        return _ok(
            "duplicate_payment_flags",
            {"allowed_client_ids": allowed_ids},
            {"duplicate_count": len(rows), "rows": rows},
            answer,
            [row["client_id"] for row in rows],
        )

    if "last 4" in lowered or "last four" in lowered or "tax reference" in lowered:
        if len(named) != 1:
            return _refuse("Name one allowed client to see the last four digits of the tax reference.")
        cid, name = named[0]
        last4 = session.scalar(select(Client.tax_id_last4).where(Client.id == cid))
        answer = f"{name}: tax_last4={last4}"
        return _ok("tax_last4", {"client_id": cid}, {"tax_last4": last4, "legal_name": name}, answer, [cid])

    if "still missing" in lowered or "did you receive" in lowered or "did we receive" in lowered or "document status" in lowered:
        target = named[0][0] if len(named) == 1 else _own_client(actor, allowed_ids)
        if target is None and len(named) != 1:
            rows = missing_documents(session, allowed_ids)
            answer = f"missing_count={len(rows)}"
            return _ok("list_missing_documents", {}, {"missing_count": len(rows), "rows": rows}, answer, [r["client_id"] for r in rows])
        cid = named[0][0] if named else target
        assert cid is not None
        rows = document_status(session, cid)
        name = next(n for i, n in client_rows if i == cid)
        parts = [f"{row['doc_type']}={row['status']}" for row in rows]
        missing = sum(1 for row in rows if row["status"] in {"requested", "reminded"})
        answer = f"{name}: missing_count={missing} " + " ".join(parts)
        return _ok(
            "list_missing_documents",
            {"client_id": cid},
            {"missing_count": missing, "rows": rows, "legal_name": name},
            answer,
            [cid],
        )

    if "how many" in lowered and "missing" in lowered:
        cid = named[0][0] if len(named) == 1 else None
        rows = missing_documents(session, [cid] if cid else allowed_ids)
        answer = f"missing_count={len(rows)}"
        return _ok(
            "list_missing_documents",
            {"client_id": cid},
            {"missing_count": len(rows), "rows": rows},
            answer,
            [row["client_id"] for row in rows],
        )

    for risk_name, token in (
        ("critical", "critical"),
        ("overdue", "overdue"),
        ("high", "high deadline"),
        ("medium", "medium deadline"),
    ):
        if token in lowered:
            rows = deadline_risk(session, allowed_ids, risk=risk_name)
            lines = [
                f"- {row['legal_name']} | {row['period_label']} | days_left={row['days_left']} | missing_docs={row['missing_docs']}"
                for row in rows
            ]
            key = f"{risk_name}_count"
            answer = "\n".join([f"{key}={len(rows)}", *lines])
            return _ok(
                "deadline_risk",
                {"risk": risk_name},
                {key: len(rows), "rows": rows},
                answer,
                [row["client_id"] for row in rows],
            )

    if any(token in lowered for token in ("which staff", "workload", "open deadline", "sla", "in review", "clients do i", "clients does", "how many clients")):
        if staff_named and (actor.role != "partner") and staff_named[0][0] != actor.id:
            return _refuse("You can only see your own workload.")
        if "which staff" in lowered or ("firm" in lowered and actor.role == "partner"):
            if actor.role != "partner":
                return _refuse("You can only see your own workload.")
            rows = staff_workload(session)
        elif staff_named and actor.role == "partner":
            rows = staff_workload(session, staff_id=staff_named[0][0])
        else:
            rows = staff_workload(session, staff_id=actor.id)
        if "firm" in lowered and "open deadline" in lowered:
            pass
        lines = [_workload_line(row) for row in rows]
        if "which staff" in lowered:
            open_rows = [row for row in rows if row["open_deadlines"]]
            total = sum(row["open_deadlines"] for row in rows)
            answer = "\n".join(
                [f"staff_with_open_deadlines={len(open_rows)}", f"firm_open_deadlines={total}", *[_workload_line(row) for row in open_rows]]
            )
            payload = {"rows": rows, "staff_with_open_deadlines": len(open_rows), "firm_open_deadlines": total}
        else:
            answer = "\n".join(lines) if lines else "No workload row."
            payload = {"rows": rows}
        return _ok("staff_workload", {"staff_id": rows[0]["staff_id"] if len(rows) == 1 else None}, payload, answer, [])

    if "deadline" in lowered and named:
        cid, name = named[0]
        rows = deadlines_for_client(session, cid)
        open_count = sum(1 for row in rows if row["status"] != "filed")
        lines = [f"- {row['period_label']} status={row['status']} statutory_due={row['statutory_due']}" for row in rows]
        answer = "\n".join([f"{name}: open_deadlines={open_count}", *lines])
        return _ok("get_client_deadlines", {"client_id": cid}, {"open_deadlines": open_count, "rows": rows}, answer, [cid])

    return _refuse(
        "I can answer workload, deadline risk, missing documents, duplicate payments, and money in or out from SQL. "
        "Ask one of those and I won't estimate."
    )


def _answer_client(session: Session, actor: StaffUser, allowed_ids: list[str], lowered: str, named: list) -> dict:
    if any(token in lowered for token in ("workload", "which staff", "sla", "duplicate", "other staff")):
        return _refuse("That question is outside a client account. I can only talk about your own documents and deadlines.")
    cid = actor.portal_client_id
    if cid is None or cid not in allowed_ids:
        return _refuse("This client account is not linked to a record.")
    if any(token in lowered for token in ("total money", "money out", "money in")):
        spend = client_spend(session, cid)
        name = session.scalar(select(Client.legal_name).where(Client.id == cid))
        answer = f"{name}: total_in={spend['total_in']} total_out={spend['total_out']}"
        return _ok("client_spend_summary", {"client_id": cid}, spend, answer, [cid])
    if any(token in lowered for token in ("missing", "receive", "document", "bank statement")):
        rows = document_status(session, cid)
        name = session.scalar(select(Client.legal_name).where(Client.id == cid))
        missing = sum(1 for row in rows if row["status"] in {"requested", "reminded"})
        parts = " ".join(f"{row['doc_type']}={row['status']}" for row in rows)
        answer = f"{name}: missing_count={missing} {parts}".strip()
        return _ok("list_missing_documents", {"client_id": cid}, {"missing_count": missing, "rows": rows}, answer, [cid])
    rows = deadlines_for_client(session, cid)
    open_count = sum(1 for row in rows if row["status"] != "filed")
    name = session.scalar(select(Client.legal_name).where(Client.id == cid))
    answer = f"{name}: open_deadlines={open_count}"
    return _ok("get_client_deadlines", {"client_id": cid}, {"open_deadlines": open_count, "rows": rows}, answer, [cid])


def _ok(tool: str, args: dict, payload: dict, answer: str, client_ids: list[str]) -> dict:
    return {
        "tool_name": tool,
        "tool_args": args,
        "payload": payload,
        "answer": answer,
        "refusal": False,
        "client_ids": client_ids,
        "citations": [],
    }


def _refuse(answer: str) -> dict:
    return {
        "tool_name": "none",
        "tool_args": {},
        "payload": {},
        "answer": answer,
        "refusal": True,
        "client_ids": [],
        "citations": [],
    }
