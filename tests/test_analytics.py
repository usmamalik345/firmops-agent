from decimal import Decimal

from sqlalchemy import select, text

from app.analytics import client_spend, deadline_risk, duplicate_payments, staff_workload
from app.ids import sid
from app.models import StaffUser
from app.security import allowed_client_ids


def test_seed_counts_and_views(db):
    assert db.scalar(text("SELECT COUNT(*) FROM staff_users WHERE role != 'client'")) == 12
    assert db.scalar(text("SELECT COUNT(*) FROM clients")) == 40
    amira = db.scalar(select(StaffUser).where(StaffUser.full_name == "Amira Hassan"))
    row = staff_workload(db, staff_id=amira.id)[0]
    assert row["clients_owned"] == 4
    assert row["open_deadlines"] == 4
    assert row["in_review"] == 0
    assert row["sla_pct_90d"] == 0.0
    firm_open = sum(item["open_deadlines"] for item in staff_workload(db))
    assert firm_open == 35
    partner = db.scalar(select(StaffUser).where(StaffUser.role == "partner"))
    risks = deadline_risk(db, allowed_client_ids(db, partner))
    counts = {}
    for item in risks:
        counts[item["risk"]] = counts.get(item["risk"], 0) + 1
    assert counts["critical"] == 5
    assert counts["overdue"] == 5
    assert counts["high"] == 5
    assert counts["medium"] == 5
    spend = client_spend(db, sid("client:0"))
    assert Decimal(spend["total_out"]) == Decimal("2869.50")
    assert Decimal(spend["total_in"]) == Decimal("5000.00")
    assert len(duplicate_payments(db, allowed_client_ids(db, partner))) == 2
    assert len(duplicate_payments(db, allowed_client_ids(db, amira))) == 1


def test_statuses_cover_the_eight(db):
    rows = db.execute(text("SELECT DISTINCT status FROM deadlines")).scalars().all()
    assert set(rows) == {
        "not_started",
        "waiting_on_client",
        "ready_for_prep",
        "in_review",
        "partner_signoff",
        "filed",
        "overdue",
        "extended",
    }
