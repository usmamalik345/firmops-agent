"""Engine, schema, append-only audit triggers, and analytics views."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from app.config import ensure_utc, resolve_sqlite_url
from app.models import Base

ensure_utc()

_ENGINES: dict[str, Engine] = {}
_SESSIONS: dict[str, sessionmaker[Session]] = {}
_PGVECTOR: dict[str, bool] = {}

SQLITE_TRIGGERS = (
    """
    CREATE TRIGGER IF NOT EXISTS audit_logs_no_update
    BEFORE UPDATE ON audit_logs
    BEGIN
      SELECT RAISE(ABORT, 'audit_logs is append-only');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS audit_logs_no_delete
    BEFORE DELETE ON audit_logs
    BEGIN
      SELECT RAISE(ABORT, 'audit_logs is append-only');
    END
    """,
)

POSTGRES_TRIGGERS = """
CREATE OR REPLACE FUNCTION audit_logs_block() RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION 'audit_logs is append-only';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS audit_logs_no_update ON audit_logs;
CREATE TRIGGER audit_logs_no_update
BEFORE UPDATE ON audit_logs
FOR EACH ROW EXECUTE FUNCTION audit_logs_block();

DROP TRIGGER IF EXISTS audit_logs_no_delete ON audit_logs;
CREATE TRIGGER audit_logs_no_delete
BEFORE DELETE ON audit_logs
FOR EACH ROW EXECUTE FUNCTION audit_logs_block();
"""


def sqlite_views() -> list[str]:
    return [
        """
        CREATE VIEW v_staff_workload AS
        SELECT
          s.id AS staff_id,
          s.full_name AS full_name,
          s.role AS role,
          (SELECT COUNT(DISTINCT ca.client_id) FROM client_assignments ca
            WHERE ca.staff_id = s.id AND ca.assignment_role = 'owner') AS clients_owned,
          (SELECT COUNT(*) FROM deadlines d
            WHERE d.preparer_id = s.id AND d.status <> 'filed') AS open_deadlines,
          (SELECT COUNT(*) FROM deadlines d
            WHERE d.preparer_id = s.id AND d.status = 'in_review') AS in_review,
          ROUND(100.0 * (
            SELECT COUNT(*) FROM deadlines d
            WHERE d.preparer_id = s.id AND d.status = 'filed'
              AND d.internal_due >= date('now', '-90 day')
          ) / NULLIF((
            SELECT COUNT(*) FROM deadlines d
            WHERE d.preparer_id = s.id
              AND d.internal_due >= date('now', '-90 day')
          ), 0), 1) AS sla_pct_90d
        FROM staff_users s
        """,
        """
        CREATE VIEW v_deadline_risk AS
        SELECT
          d.id AS deadline_id,
          d.client_id AS client_id,
          d.preparer_id AS preparer_id,
          d.period_label AS period_label,
          d.status AS status,
          CAST(ROUND(julianday(d.statutory_due) - julianday(date('now'))) AS integer) AS days_left,
          (SELECT COUNT(*) FROM document_requests dr
            WHERE dr.deadline_id = d.id
              AND dr.status IN ('requested', 'reminded')) AS missing_docs,
          (SELECT COUNT(*) FROM document_requests dr
            WHERE dr.deadline_id = d.id) AS total_docs,
          CASE
            WHEN d.status = 'filed' THEN 'none'
            WHEN julianday(d.statutory_due) - julianday(date('now')) < 0 THEN 'overdue'
            WHEN (SELECT COUNT(*) FROM document_requests dr
                  WHERE dr.deadline_id = d.id
                    AND dr.status IN ('requested', 'reminded')) > 0
                 AND julianday(d.statutory_due) - julianday(date('now')) <= 2 THEN 'critical'
            WHEN (SELECT COUNT(*) FROM document_requests dr
                  WHERE dr.deadline_id = d.id
                    AND dr.status IN ('requested', 'reminded')) > 0
                 AND julianday(d.statutory_due) - julianday(date('now')) <= 7 THEN 'high'
            WHEN (SELECT COUNT(*) FROM document_requests dr
                  WHERE dr.deadline_id = d.id
                    AND dr.status IN ('requested', 'reminded')) > 0
                 AND julianday(d.statutory_due) - julianday(date('now')) <= 14 THEN 'medium'
            ELSE 'low'
          END AS risk
        FROM deadlines d
        """,
        """
        CREATE VIEW v_possible_duplicate_payments AS
        SELECT
          a.client_id AS client_id,
          a.id AS txn_a,
          b.id AS txn_b,
          a.amount AS amount,
          a.counterparty AS counterparty,
          a.txn_date AS txn_date,
          b.txn_date AS txn_date_b
        FROM financial_transactions a
        JOIN financial_transactions b
          ON a.client_id = b.client_id
         AND a.id < b.id
         AND a.amount = b.amount
         AND a.direction = b.direction
         AND lower(coalesce(a.counterparty, '')) = lower(coalesce(b.counterparty, ''))
         AND abs(julianday(a.txn_date) - julianday(b.txn_date)) <= 7
         AND a.source_document_id <> b.source_document_id
        """,
        """
        CREATE VIEW v_agent_telemetry_daily AS
        SELECT
          date(at) AS day,
          provider AS provider,
          model AS model,
          COUNT(*) AS calls,
          AVG(latency_ms) AS avg_latency_ms,
          SUM(cost_usd) AS cost_usd,
          ROUND(100.0 * SUM(CASE WHEN outcome = 'fallback' THEN 1 ELSE 0 END) / COUNT(*), 1)
            AS fallback_pct
        FROM audit_logs
        WHERE model IS NOT NULL
        GROUP BY date(at), provider, model
        """,
    ]


def postgres_views() -> list[str]:
    return [
        """
        CREATE OR REPLACE VIEW v_staff_workload AS
        SELECT s.id AS staff_id, s.full_name, s.role,
          (SELECT COUNT(DISTINCT ca.client_id) FROM client_assignments ca
            WHERE ca.staff_id = s.id AND ca.assignment_role = 'owner') AS clients_owned,
          (SELECT COUNT(*) FROM deadlines d
            WHERE d.preparer_id = s.id AND d.status <> 'filed') AS open_deadlines,
          (SELECT COUNT(*) FROM deadlines d
            WHERE d.preparer_id = s.id AND d.status = 'in_review') AS in_review,
          ROUND(100.0 * (
            SELECT COUNT(*) FROM deadlines d
            WHERE d.preparer_id = s.id AND d.status = 'filed'
              AND d.internal_due >= current_date - 90
          ) / NULLIF((
            SELECT COUNT(*) FROM deadlines d
            WHERE d.preparer_id = s.id AND d.internal_due >= current_date - 90
          ), 0), 1) AS sla_pct_90d
        FROM staff_users s
        """,
        """
        CREATE OR REPLACE VIEW v_deadline_risk AS
        SELECT d.id AS deadline_id, d.client_id, d.preparer_id, d.period_label, d.status,
          (d.statutory_due - current_date) AS days_left,
          (SELECT COUNT(*) FROM document_requests dr
            WHERE dr.deadline_id = d.id AND dr.status IN ('requested', 'reminded')) AS missing_docs,
          (SELECT COUNT(*) FROM document_requests dr WHERE dr.deadline_id = d.id) AS total_docs,
          CASE
            WHEN d.status = 'filed' THEN 'none'
            WHEN d.statutory_due < current_date THEN 'overdue'
            WHEN (SELECT COUNT(*) FROM document_requests dr
                  WHERE dr.deadline_id = d.id AND dr.status IN ('requested', 'reminded')) > 0
                 AND (d.statutory_due - current_date) <= 2 THEN 'critical'
            WHEN (SELECT COUNT(*) FROM document_requests dr
                  WHERE dr.deadline_id = d.id AND dr.status IN ('requested', 'reminded')) > 0
                 AND (d.statutory_due - current_date) <= 7 THEN 'high'
            WHEN (SELECT COUNT(*) FROM document_requests dr
                  WHERE dr.deadline_id = d.id AND dr.status IN ('requested', 'reminded')) > 0
                 AND (d.statutory_due - current_date) <= 14 THEN 'medium'
            ELSE 'low'
          END AS risk
        FROM deadlines d
        """,
        """
        CREATE OR REPLACE VIEW v_possible_duplicate_payments AS
        SELECT a.client_id, a.id AS txn_a, b.id AS txn_b, a.amount, a.counterparty,
               a.txn_date, b.txn_date AS txn_date_b
        FROM financial_transactions a
        JOIN financial_transactions b
          ON a.client_id = b.client_id AND a.id < b.id
         AND a.amount = b.amount AND a.direction = b.direction
         AND lower(coalesce(a.counterparty, '')) = lower(coalesce(b.counterparty, ''))
         AND abs(a.txn_date - b.txn_date) <= 7
         AND a.source_document_id <> b.source_document_id
        """,
        """
        CREATE OR REPLACE VIEW v_agent_telemetry_daily AS
        SELECT date_trunc('day', at) AS day, provider, model,
               COUNT(*) AS calls,
               AVG(latency_ms) AS avg_latency_ms,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95_latency_ms,
               SUM(cost_usd) AS cost_usd,
               ROUND(100.0 * COUNT(*) FILTER (WHERE outcome = 'fallback') / COUNT(*), 1) AS fallback_pct
        FROM audit_logs
        WHERE model IS NOT NULL
        GROUP BY 1, 2, 3
        """,
    ]


def _sqlite_fk(dbapi_conn, _connection_record) -> None:  # type: ignore[no-untyped-def]
    dbapi_conn.isolation_level = None
    cursor = dbapi_conn.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA busy_timeout=60000")
    cursor.close()


def _sqlite_begin(conn) -> None:  # type: ignore[no-untyped-def]
    conn.exec_driver_sql("BEGIN IMMEDIATE")


def get_engine(url: str) -> Engine:
    url = resolve_sqlite_url(url) if url.startswith("sqlite") else url
    if url in _ENGINES:
        return _ENGINES[url]
    kwargs: dict = {"future": True, "pool_pre_ping": True}
    if url.startswith("sqlite"):
        kwargs["poolclass"] = NullPool
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 60}
    engine = create_engine(url, **kwargs)
    if url.startswith("sqlite"):
        event.listen(engine, "connect", _sqlite_fk)
        event.listen(engine, "begin", _sqlite_begin)
    _ENGINES[url] = engine
    return engine


def pgvector_enabled(url: str) -> bool:
    try:
        engine = get_engine(url)
    except Exception:
        return False
    return _PGVECTOR.get(str(engine.url), False)


def _install_triggers(engine: Engine) -> None:
    dialect = engine.dialect.name
    with engine.begin() as conn:
        if dialect == "sqlite":
            for stmt in SQLITE_TRIGGERS:
                conn.exec_driver_sql(stmt)
        else:
            conn.execute(text(POSTGRES_TRIGGERS))


def _install_views(engine: Engine) -> None:
    dialect = engine.dialect.name
    statements = sqlite_views() if dialect == "sqlite" else postgres_views()
    with engine.begin() as conn:
        for name in (
            "v_staff_workload",
            "v_deadline_risk",
            "v_possible_duplicate_payments",
            "v_agent_telemetry_daily",
        ):
            conn.execute(text(f"DROP VIEW IF EXISTS {name}"))
        for stmt in statements:
            conn.execute(text(stmt))


def _try_pgvector(engine: Engine) -> bool:
    if engine.dialect.name != "postgresql":
        return False
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            conn.execute(
                text(
                    "ALTER TABLE document_chunks "
                    "ADD COLUMN IF NOT EXISTS embedding vector(768)"
                )
            )
            conn.execute(
                text(
                    """
                    DO $$
                    BEGIN
                      IF NOT EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name = 'document_chunks' AND column_name = 'tsv'
                      ) THEN
                        ALTER TABLE document_chunks
                        ADD COLUMN tsv tsvector
                        GENERATED ALWAYS AS (to_tsvector('english', content)) STORED;
                      END IF;
                    END $$;
                    """
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS document_chunks_embedding_hnsw "
                    "ON document_chunks USING hnsw (embedding vector_cosine_ops)"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS document_chunks_tsv_gin "
                    "ON document_chunks USING gin (tsv)"
                )
            )
        return True
    except Exception:
        return False


def init_database(url: str, *, seed: bool = True) -> str:
    engine = get_engine(url)
    resolved = str(engine.url)
    Base.metadata.create_all(engine)
    _install_triggers(engine)
    _install_views(engine)
    _PGVECTOR[resolved] = _try_pgvector(engine)
    from app.rls import install_rls

    install_rls(engine)
    if seed:
        from app.seed import seed_if_empty

        seed_if_empty(engine)
    _SESSIONS[resolved] = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    return resolved


def session_factory(url: str) -> sessionmaker[Session]:
    engine = get_engine(url)
    resolved = str(engine.url)
    if resolved not in _SESSIONS:
        init_database(url)
        resolved = str(get_engine(url).url)
    return _SESSIONS[resolved]


@contextmanager
def session_scope(url: str) -> Iterator[Session]:
    factory = session_factory(url)
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def drop_triggers(engine: Engine) -> None:
    with engine.begin() as conn:
        if engine.dialect.name == "sqlite":
            conn.exec_driver_sql("DROP TRIGGER IF EXISTS audit_logs_no_update")
            conn.exec_driver_sql("DROP TRIGGER IF EXISTS audit_logs_no_delete")
        else:
            conn.execute(text("DROP TRIGGER IF EXISTS audit_logs_no_update ON audit_logs"))
            conn.execute(text("DROP TRIGGER IF EXISTS audit_logs_no_delete ON audit_logs"))


def reset_database(engine: Engine) -> None:
    from app.seed import seed_database

    drop_triggers(engine)
    with engine.begin() as conn:
        for view in (
            "v_staff_workload",
            "v_deadline_risk",
            "v_possible_duplicate_payments",
            "v_agent_telemetry_daily",
        ):
            conn.execute(text(f"DROP VIEW IF EXISTS {view}"))
        if engine.dialect.name == "sqlite":
            conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(table.delete())
        if engine.dialect.name == "sqlite":
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
    _install_triggers(engine)
    _install_views(engine)
    seed_database(engine)


def table_names(engine: Engine) -> set[str]:
    return set(inspect(engine).get_table_names())


def dispose_engine(url: str) -> None:
    engine = get_engine(url)
    resolved = str(engine.url)
    engine.dispose()
    _ENGINES.pop(resolved, None)
    _SESSIONS.pop(resolved, None)
    _PGVECTOR.pop(resolved, None)
