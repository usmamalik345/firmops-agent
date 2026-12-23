-- FirmOps Postgres 16 + pgvector reference schema.
-- The app creates the live schema through SQLAlchemy so SQLite and Postgres
-- stay aligned. Apply this file when provisioning Postgres directly.
-- Append-only audit is enforced with a trigger. REVOKE applies when app_role exists.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE firms (
  id uuid PRIMARY KEY,
  name text NOT NULL,
  country text NOT NULL,
  timezone text NOT NULL,
  data_salt text NOT NULL
);

CREATE TABLE clients (
  id uuid PRIMARY KEY,
  firm_id uuid NOT NULL REFERENCES firms(id),
  legal_name text NOT NULL,
  entity_type text NOT NULL CHECK (entity_type IN ('sole_trader','ltd','partnership','individual')),
  tax_id_enc text NOT NULL,
  tax_id_last4 text NOT NULL,
  contact_email text NOT NULL,
  contact_phone text NOT NULL,
  preferred_channel text NOT NULL DEFAULT 'email'
);

CREATE TABLE staff_users (
  id uuid PRIMARY KEY,
  firm_id uuid NOT NULL REFERENCES firms(id),
  email text UNIQUE NOT NULL,
  full_name text NOT NULL,
  role text NOT NULL CHECK (role IN ('partner','senior','staff','client')),
  calendar_account_ref text,
  is_active boolean NOT NULL DEFAULT true,
  portal_client_id uuid REFERENCES clients(id)
);

CREATE TABLE client_assignments (
  client_id uuid REFERENCES clients(id),
  staff_id uuid REFERENCES staff_users(id),
  assignment_role text NOT NULL CHECK (assignment_role IN ('owner','reviewer','cover')),
  valid_from date NOT NULL DEFAULT current_date,
  valid_to date,
  PRIMARY KEY (client_id, staff_id, assignment_role)
);

CREATE TABLE services (
  id uuid PRIMARY KEY,
  client_id uuid NOT NULL REFERENCES clients(id),
  service_type text NOT NULL CHECK (service_type IN
    ('annual_tax_return','quarterly_vat','monthly_bookkeeping','payroll','notice_audit_response')),
  cadence text NOT NULL,
  owner_staff_id uuid NOT NULL REFERENCES staff_users(id)
);

CREATE TABLE deadlines (
  id uuid PRIMARY KEY,
  service_id uuid NOT NULL REFERENCES services(id),
  client_id uuid NOT NULL REFERENCES clients(id),
  period_label text NOT NULL,
  statutory_due date NOT NULL,
  internal_due date NOT NULL,
  status text NOT NULL CHECK (status IN
    ('not_started','waiting_on_client','ready_for_prep','in_review','partner_signoff','filed','overdue','extended')),
  preparer_id uuid NOT NULL REFERENCES staff_users(id),
  reviewer_id uuid REFERENCES staff_users(id)
);

CREATE TABLE document_requests (
  id uuid PRIMARY KEY,
  deadline_id uuid NOT NULL REFERENCES deadlines(id),
  client_id uuid NOT NULL REFERENCES clients(id),
  doc_type text NOT NULL,
  status text NOT NULL CHECK (status IN ('requested','reminded','received','rejected_unreadable','waived')),
  requested_at timestamptz,
  received_at timestamptz,
  reminder_count int NOT NULL DEFAULT 0
);

CREATE TABLE documents (
  id uuid PRIMARY KEY,
  firm_id uuid NOT NULL,
  client_id uuid NOT NULL REFERENCES clients(id),
  document_request_id uuid REFERENCES document_requests(id),
  file_name text NOT NULL,
  mime_type text NOT NULL,
  sha256 text NOT NULL,
  storage_key text NOT NULL,
  uploaded_by text NOT NULL,
  uploaded_at timestamptz NOT NULL DEFAULT now(),
  ingest_status text NOT NULL DEFAULT 'pending',
  UNIQUE (client_id, sha256)
);

CREATE TABLE document_chunks (
  id bigserial PRIMARY KEY,
  document_id uuid NOT NULL REFERENCES documents(id),
  firm_id uuid NOT NULL,
  client_id uuid NOT NULL,
  page_no int,
  chunk_index int NOT NULL,
  content text NOT NULL,
  embedding_json text NOT NULL,
  embedding vector(768),
  tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', content)) STORED
);

CREATE INDEX document_chunks_embedding_hnsw ON document_chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX document_chunks_tsv_gin ON document_chunks USING gin (tsv);
CREATE INDEX document_chunks_firm_client ON document_chunks (firm_id, client_id);

CREATE TABLE financial_transactions (
  id bigserial PRIMARY KEY,
  firm_id uuid NOT NULL,
  client_id uuid NOT NULL REFERENCES clients(id),
  source_document_id uuid NOT NULL REFERENCES documents(id),
  source_row int NOT NULL,
  txn_date date NOT NULL,
  description text NOT NULL,
  counterparty text,
  amount numeric(14,2) NOT NULL,
  currency char(3) NOT NULL,
  direction text CHECK (direction IN ('in','out')),
  category text,
  invoice_no text,
  row_hash text NOT NULL,
  extraction_confidence numeric(4,3) NOT NULL,
  UNIQUE (client_id, source_document_id, source_row),
  UNIQUE (client_id, row_hash)
);

CREATE TABLE ingest_quarantine (
  id bigserial PRIMARY KEY,
  source_document_id uuid NOT NULL REFERENCES documents(id),
  client_id uuid NOT NULL,
  source_row int,
  raw_payload jsonb NOT NULL,
  reason text NOT NULL CHECK (reason IN
    ('low_confidence','schema_error','unknown_currency','possible_duplicate','injection_flag')),
  status text NOT NULL DEFAULT 'open',
  resolved_by uuid REFERENCES staff_users(id),
  resolved_at timestamptz
);

CREATE TABLE ingestion_runs (
  id uuid PRIMARY KEY,
  document_id uuid NOT NULL REFERENCES documents(id),
  parser text NOT NULL,
  rows_loaded int,
  rows_quarantined int,
  chunks_indexed int,
  started_at timestamptz,
  finished_at timestamptz,
  error text
);

CREATE TABLE agent_runs (
  id uuid PRIMARY KEY,
  firm_id uuid NOT NULL,
  actor_type text NOT NULL,
  actor_id uuid,
  intent text,
  allowed_client_ids jsonb NOT NULL,
  status text NOT NULL,
  started_at timestamptz,
  finished_at timestamptz,
  question_redacted text,
  answer_redacted text,
  route text,
  trace_json jsonb
);

CREATE TABLE approval_queue (
  id uuid PRIMARY KEY,
  agent_run_id uuid REFERENCES agent_runs(id),
  client_id uuid NOT NULL,
  assigned_staff_id uuid NOT NULL REFERENCES staff_users(id),
  action_type text NOT NULL,
  draft_payload jsonb NOT NULL,
  status text NOT NULL DEFAULT 'pending',
  decided_by uuid REFERENCES staff_users(id),
  decided_at timestamptz,
  idempotency_key text UNIQUE
);

CREATE TABLE audit_logs (
  id bigserial PRIMARY KEY,
  at timestamptz NOT NULL DEFAULT now(),
  agent_run_id uuid,
  actor_type text,
  actor_id uuid,
  event text NOT NULL,
  client_ids_touched jsonb,
  chunk_ids jsonb,
  tool_name text,
  tool_args_redacted jsonb,
  model text,
  provider text,
  input_tokens int,
  output_tokens int,
  cost_usd numeric(10,6),
  latency_ms int,
  approval_id uuid,
  outcome text
);

CREATE OR REPLACE FUNCTION audit_logs_block() RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION 'audit_logs is append-only';
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER audit_logs_no_update
BEFORE UPDATE ON audit_logs
FOR EACH ROW EXECUTE FUNCTION audit_logs_block();

CREATE TRIGGER audit_logs_no_delete
BEFORE DELETE ON audit_logs
FOR EACH ROW EXECUTE FUNCTION audit_logs_block();

-- REVOKE UPDATE, DELETE ON audit_logs FROM app_role;

CREATE VIEW v_staff_workload AS
SELECT s.id AS staff_id, s.full_name, s.role,
  count(DISTINCT ca.client_id) AS clients_owned,
  count(d.id) FILTER (WHERE d.status <> 'filed') AS open_deadlines,
  count(d.id) FILTER (WHERE d.status = 'in_review') AS in_review,
  round(100.0 * count(d.id) FILTER (WHERE d.status = 'filed' AND d.internal_due >= current_date - 90)
    / NULLIF(count(d.id) FILTER (WHERE d.internal_due >= current_date - 90), 0), 1) AS sla_pct_90d
FROM staff_users s
LEFT JOIN client_assignments ca ON ca.staff_id = s.id AND ca.assignment_role = 'owner'
LEFT JOIN deadlines d ON d.preparer_id = s.id
GROUP BY s.id, s.full_name, s.role;

CREATE VIEW v_deadline_risk AS
SELECT d.id AS deadline_id, d.client_id, d.preparer_id, d.period_label, d.status,
  (d.statutory_due - current_date) AS days_left,
  count(dr.id) FILTER (WHERE dr.status IN ('requested','reminded')) AS missing_docs,
  count(dr.id) AS total_docs,
  CASE
    WHEN d.status = 'filed' THEN 'none'
    WHEN d.statutory_due < current_date THEN 'overdue'
    WHEN count(dr.id) FILTER (WHERE dr.status IN ('requested','reminded')) > 0
         AND d.statutory_due - current_date <= 2 THEN 'critical'
    WHEN count(dr.id) FILTER (WHERE dr.status IN ('requested','reminded')) > 0
         AND d.statutory_due - current_date <= 7 THEN 'high'
    WHEN count(dr.id) FILTER (WHERE dr.status IN ('requested','reminded')) > 0
         AND d.statutory_due - current_date <= 14 THEN 'medium'
    ELSE 'low'
  END AS risk
FROM deadlines d
LEFT JOIN document_requests dr ON dr.deadline_id = d.id
GROUP BY d.id;

CREATE VIEW v_possible_duplicate_payments AS
SELECT a.client_id, a.id AS txn_a, b.id AS txn_b, a.amount, a.counterparty, a.txn_date, b.txn_date AS txn_date_b
FROM financial_transactions a
JOIN financial_transactions b
  ON a.client_id = b.client_id AND a.id < b.id
 AND a.amount = b.amount AND a.direction = b.direction
 AND lower(coalesce(a.counterparty,'')) = lower(coalesce(b.counterparty,''))
 AND abs(a.txn_date - b.txn_date) <= 7
 AND a.source_document_id <> b.source_document_id;

CREATE VIEW v_agent_telemetry_daily AS
SELECT date_trunc('day', at) AS day, provider, model,
  count(*) AS calls,
  avg(latency_ms) AS avg_latency_ms,
  percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95_latency_ms,
  sum(cost_usd) AS cost_usd,
  round(100.0 * count(*) FILTER (WHERE outcome = 'fallback') / count(*), 1) AS fallback_pct
FROM audit_logs
WHERE model IS NOT NULL
GROUP BY 1, 2, 3;

CREATE TABLE app_secrets (
  key text PRIMARY KEY,
  value text NOT NULL
);

CREATE TABLE consultation_slots (
  id uuid PRIMARY KEY,
  firm_id uuid NOT NULL REFERENCES firms(id),
  staff_id uuid NOT NULL REFERENCES staff_users(id),
  starts_at timestamptz NOT NULL,
  ends_at timestamptz NOT NULL,
  status text NOT NULL DEFAULT 'open'
);

CREATE TABLE bookings (
  id uuid PRIMARY KEY,
  firm_id uuid NOT NULL REFERENCES firms(id),
  slot_id uuid NOT NULL UNIQUE REFERENCES consultation_slots(id),
  client_id uuid NOT NULL REFERENCES clients(id),
  staff_id uuid NOT NULL REFERENCES staff_users(id),
  actor_id uuid NOT NULL REFERENCES staff_users(id),
  idempotency_key text NOT NULL UNIQUE,
  brief_json jsonb NOT NULL,
  created_at timestamptz NOT NULL
);

CREATE TABLE webhook_events (
  idempotency_key text PRIMARY KEY,
  source text NOT NULL,
  correlation_id text,
  received_at timestamptz NOT NULL,
  processed_at timestamptz,
  result_json jsonb NOT NULL,
  signature text,
  body text,
  valid_signature boolean NOT NULL DEFAULT false
);
