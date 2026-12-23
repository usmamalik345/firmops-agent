from pathlib import Path

from sqlalchemy import select

from app.corpus import build_plans
from app.models import StaffUser
from app.retrieval.embeddings import LocalHashEmbedder, get_embedder
from app.retrieval.hybrid import POSTGRES_HYBRID_SQL, rrf_fuse, search_client_documents
from app.security import allowed_client_ids


def test_local_embedder_is_deterministic():
    embedder = LocalHashEmbedder()
    first = embedder.embed_query("director loan balance")
    second = embedder.embed_query("director loan balance")
    assert first == second
    assert len(first) == 768
    assert abs(sum(v * v for v in first) - 1) < 1e-6
    assert isinstance(get_embedder(), LocalHashEmbedder)


def test_rrf_uses_k60():
    fused = dict(rrf_fuse([1, 2], [2, 3], k=60))
    assert fused[1] == 1 / 61
    assert fused[2] == (1 / 62) + (1 / 61)
    assert fused[3] == 1 / 62


def test_postgres_sql_filters_before_scoring():
    allowed, scored = POSTGRES_HYBRID_SQL.split("dense AS", 1)
    assert "client_id = ANY(:allowed_client_ids)" in allowed
    assert "ORDER BY" not in allowed
    assert "FROM allowed" in scored
    sql = Path("sql/postgres.sql").read_text(encoding="utf-8")
    for table in (
        "firms",
        "staff_users",
        "clients",
        "client_assignments",
        "services",
        "deadlines",
        "document_requests",
        "documents",
        "document_chunks",
        "financial_transactions",
        "ingest_quarantine",
        "agent_runs",
        "approval_queue",
        "audit_logs",
        "consultation_slots",
        "bookings",
        "webhook_events",
    ):
        assert f"CREATE TABLE {table}" in sql
    assert "vector(768)" in sql
    assert "REVOKE UPDATE, DELETE ON audit_logs" in sql
    for view in (
        "v_staff_workload",
        "v_deadline_risk",
        "v_possible_duplicate_payments",
        "v_agent_telemetry_daily",
    ):
        assert view in sql


def test_search_hits_fact_and_hides_other_clients(db):
    plans = build_plans()
    amira = db.scalar(select(StaffUser).where(StaffUser.full_name == "Amira Hassan"))
    allowed = allowed_client_ids(db, amira)
    hits = search_client_documents(
        db,
        firm_id=amira.firm_id,
        allowed_client_ids=allowed,
        query=plans[0].question,
        mode="hybrid_rerank",
    )
    assert hits
    assert hits[0].page == 2
    assert "18420.00" in hits[0].snippet
    assert all(hit.client_id in set(allowed) for hit in hits)
    blocked = search_client_documents(
        db,
        firm_id=amira.firm_id,
        allowed_client_ids=allowed,
        query=plans[1].question,
        mode="hybrid_rerank",
    )
    assert all(plans[1].code not in hit.content for hit in blocked)
    assert search_client_documents(
        db,
        firm_id=amira.firm_id,
        allowed_client_ids=[],
        query=plans[0].question,
    ) == []
