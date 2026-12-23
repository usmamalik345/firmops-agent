"""Parameterized read-only queries over the analytics views. No string-built SQL values."""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.orm import Session


def _in_clause(ids: list[str], prefix: str = "p") -> tuple[str, dict]:
    if not ids:
        return "NULL", {}
    params = {f"{prefix}{i}": value for i, value in enumerate(ids)}
    clause = ", ".join(f":{key}" for key in params)
    return clause, params


def _num(value: object) -> float | None:
    if value is None:
        return None
    return float(Decimal(str(value)))


def _int(value: object) -> int:
    return int(value or 0)


def staff_workload(session: Session, *, staff_id: str | None = None, staff_only: bool = True) -> list[dict]:
    sql = """
        SELECT staff_id, full_name, role, clients_owned, open_deadlines, in_review, sla_pct_90d
        FROM v_staff_workload
        WHERE 1=1
    """
    params: dict = {}
    if staff_only:
        sql += " AND role IN ('partner','senior','staff')"
    if staff_id:
        sql += " AND staff_id = :staff_id"
        params["staff_id"] = staff_id
    sql += " ORDER BY full_name"
    rows = []
    for row in session.execute(text(sql), params):
        sla = _num(row.sla_pct_90d)
        rows.append(
            {
                "staff_id": row.staff_id,
                "full_name": row.full_name,
                "role": row.role,
                "clients_owned": _int(row.clients_owned),
                "open_deadlines": _int(row.open_deadlines),
                "in_review": _int(row.in_review),
                "sla_pct_90d": None if sla is None else round(sla, 1),
            }
        )
    return rows


def deadline_risk(session: Session, allowed_client_ids: list[str], *, risk: str | None = None) -> list[dict]:
    clause, params = _in_clause(allowed_client_ids)
    sql = f"""
        SELECT r.deadline_id, r.client_id, c.legal_name, r.preparer_id, r.period_label,
               r.status, r.days_left, r.missing_docs, r.total_docs, r.risk
        FROM v_deadline_risk r
        JOIN clients c ON c.id = r.client_id
        WHERE r.client_id IN ({clause})
    """
    if risk:
        sql += " AND r.risk = :risk"
        params["risk"] = risk
    sql += " ORDER BY r.days_left, c.legal_name"
    if not allowed_client_ids:
        return []
    found = []
    for row in session.execute(text(sql), params):
        found.append(
            {
                "deadline_id": row.deadline_id,
                "client_id": row.client_id,
                "legal_name": row.legal_name,
                "preparer_id": row.preparer_id,
                "period_label": row.period_label,
                "status": row.status,
                "days_left": _int(row.days_left),
                "missing_docs": _int(row.missing_docs),
                "total_docs": _int(row.total_docs),
                "risk": row.risk,
            }
        )
    return found


def duplicate_payments(session: Session, allowed_client_ids: list[str]) -> list[dict]:
    if not allowed_client_ids:
        return []
    clause, params = _in_clause(allowed_client_ids)
    sql = f"""
        SELECT d.client_id, c.legal_name, d.txn_a, d.txn_b, d.amount, d.counterparty,
               d.txn_date, d.txn_date_b
        FROM v_possible_duplicate_payments d
        JOIN clients c ON c.id = d.client_id
        WHERE d.client_id IN ({clause})
        ORDER BY c.legal_name, d.txn_date
    """
    found = []
    for row in session.execute(text(sql), params):
        found.append(
            {
                "client_id": row.client_id,
                "legal_name": row.legal_name,
                "txn_a": int(row.txn_a),
                "txn_b": int(row.txn_b),
                "amount": f"{_num(row.amount):.2f}",
                "counterparty": row.counterparty,
                "txn_date": str(row.txn_date),
                "txn_date_b": str(row.txn_date_b),
            }
        )
    return found


def missing_documents(
    session: Session,
    allowed_client_ids: list[str],
    *,
    client_id: str | None = None,
) -> list[dict]:
    if not allowed_client_ids:
        return []
    clause, params = _in_clause(allowed_client_ids)
    sql = f"""
        SELECT dr.id, dr.client_id, c.legal_name, dr.doc_type, dr.status,
               d.period_label, d.status AS deadline_status
        FROM document_requests dr
        JOIN clients c ON c.id = dr.client_id
        JOIN deadlines d ON d.id = dr.deadline_id
        WHERE dr.client_id IN ({clause})
          AND dr.status IN ('requested', 'reminded')
    """
    if client_id:
        sql += " AND dr.client_id = :client_id"
        params["client_id"] = client_id
    sql += " ORDER BY c.legal_name, dr.doc_type"
    found = []
    for row in session.execute(text(sql), params):
        found.append(
            {
                "id": row.id,
                "client_id": row.client_id,
                "legal_name": row.legal_name,
                "doc_type": row.doc_type,
                "status": row.status,
                "period_label": row.period_label,
                "deadline_status": row.deadline_status,
            }
        )
    return found


def document_status(session: Session, client_id: str) -> list[dict]:
    rows = session.execute(
        text(
            """
            SELECT dr.doc_type, dr.status, d.period_label
            FROM document_requests dr
            JOIN deadlines d ON d.id = dr.deadline_id
            WHERE dr.client_id = :client_id
            ORDER BY dr.doc_type
            """
        ),
        {"client_id": client_id},
    )
    return [
        {"doc_type": row.doc_type, "status": row.status, "period_label": row.period_label}
        for row in rows
    ]


def client_spend(session: Session, client_id: str) -> dict:
    rows = session.execute(
        text(
            """
            SELECT direction, COALESCE(SUM(amount), 0) AS total
            FROM financial_transactions
            WHERE client_id = :client_id
            GROUP BY direction
            """
        ),
        {"client_id": client_id},
    )
    totals = {"in": Decimal("0.00"), "out": Decimal("0.00")}
    for row in rows:
        totals[row.direction] = Decimal(str(row.total)).quantize(Decimal("0.01"))
    return {"total_in": f"{totals['in']:.2f}", "total_out": f"{totals['out']:.2f}"}


def deadlines_for_client(session: Session, client_id: str) -> list[dict]:
    rows = session.execute(
        text(
            """
            SELECT id, period_label, status, statutory_due, internal_due
            FROM deadlines
            WHERE client_id = :client_id
            ORDER BY statutory_due
            """
        ),
        {"client_id": client_id},
    )
    return [
        {
            "id": row.id,
            "period_label": row.period_label,
            "status": row.status,
            "statutory_due": str(row.statutory_due),
            "internal_due": str(row.internal_due),
        }
        for row in rows
    ]


def telemetry(session: Session) -> dict:
    rows = session.execute(
        text(
            """
            SELECT day, provider, model, calls, avg_latency_ms, cost_usd, fallback_pct
            FROM v_agent_telemetry_daily
            ORDER BY day DESC
            """
        )
    ).mappings().all()
    latencies = [
        int(row.latency_ms)
        for row in session.execute(
            text("SELECT latency_ms FROM audit_logs WHERE latency_ms IS NOT NULL AND model IS NOT NULL")
        )
        if row.latency_ms is not None
    ]
    latencies.sort()
    p95 = None
    if latencies:
        index = min(len(latencies) - 1, max(0, round(0.95 * (len(latencies) - 1))))
        p95 = latencies[index]
    return {
        "daily": [
            {
                "day": str(row["day"]),
                "provider": row["provider"],
                "model": row["model"],
                "calls": int(row["calls"]),
                "avg_latency_ms": None if row["avg_latency_ms"] is None else round(float(row["avg_latency_ms"]), 1),
                "cost_usd": None if row["cost_usd"] is None else float(row["cost_usd"]),
                "fallback_pct": None if row["fallback_pct"] is None else float(row["fallback_pct"]),
            }
            for row in rows
        ],
        "p95_latency_ms": p95,
    }


def quarantine_open(session: Session, allowed_client_ids: list[str]) -> list[dict]:
    if not allowed_client_ids:
        return []
    clause, params = _in_clause(allowed_client_ids)
    rows = session.execute(
        text(
            f"""
            SELECT q.id, q.client_id, c.legal_name, q.reason, q.status, q.source_row
            FROM ingest_quarantine q
            JOIN clients c ON c.id = q.client_id
            WHERE q.status = 'open' AND q.client_id IN ({clause})
            ORDER BY q.id
            """
        ),
        params,
    )
    return [
        {
            "id": int(row.id),
            "client_id": row.client_id,
            "legal_name": row.legal_name,
            "reason": row.reason,
            "status": row.status,
            "source_row": row.source_row,
        }
        for row in rows
    ]
