-- Second isolation wall for Postgres. The app still filters before every query.
-- firmops.role = bypass is used by seed and by the lookup that computes the allow-list.
-- firmops.role = partner sees every client row. Everyone else is limited to the GUC list.

ALTER TABLE clients ENABLE ROW LEVEL SECURITY;
ALTER TABLE clients FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS firmops_clients ON clients;
CREATE POLICY firmops_clients ON clients
USING (
  current_setting('firmops.role', true) IN ('bypass', 'partner')
  OR id = ANY (string_to_array(COALESCE(current_setting('firmops.allowed_client_ids', true), ''), ','))
);

ALTER TABLE client_assignments ENABLE ROW LEVEL SECURITY;
ALTER TABLE client_assignments FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS firmops_assignments ON client_assignments;
CREATE POLICY firmops_assignments ON client_assignments
USING (
  current_setting('firmops.role', true) IN ('bypass', 'partner')
  OR client_id = ANY (string_to_array(COALESCE(current_setting('firmops.allowed_client_ids', true), ''), ','))
);

ALTER TABLE deadlines ENABLE ROW LEVEL SECURITY;
ALTER TABLE deadlines FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS firmops_deadlines ON deadlines;
CREATE POLICY firmops_deadlines ON deadlines
USING (
  current_setting('firmops.role', true) IN ('bypass', 'partner')
  OR client_id = ANY (string_to_array(COALESCE(current_setting('firmops.allowed_client_ids', true), ''), ','))
);

ALTER TABLE document_requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE document_requests FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS firmops_requests ON document_requests;
CREATE POLICY firmops_requests ON document_requests
USING (
  current_setting('firmops.role', true) IN ('bypass', 'partner')
  OR client_id = ANY (string_to_array(COALESCE(current_setting('firmops.allowed_client_ids', true), ''), ','))
);

ALTER TABLE documents ENABLE ROW LEVEL SECURITY;
ALTER TABLE documents FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS firmops_documents ON documents;
CREATE POLICY firmops_documents ON documents
USING (
  current_setting('firmops.role', true) IN ('bypass', 'partner')
  OR client_id = ANY (string_to_array(COALESCE(current_setting('firmops.allowed_client_ids', true), ''), ','))
);

ALTER TABLE document_chunks ENABLE ROW LEVEL SECURITY;
ALTER TABLE document_chunks FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS firmops_chunks ON document_chunks;
CREATE POLICY firmops_chunks ON document_chunks
USING (
  current_setting('firmops.role', true) IN ('bypass', 'partner')
  OR client_id = ANY (string_to_array(COALESCE(current_setting('firmops.allowed_client_ids', true), ''), ','))
);

ALTER TABLE financial_transactions ENABLE ROW LEVEL SECURITY;
ALTER TABLE financial_transactions FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS firmops_transactions ON financial_transactions;
CREATE POLICY firmops_transactions ON financial_transactions
USING (
  current_setting('firmops.role', true) IN ('bypass', 'partner')
  OR client_id = ANY (string_to_array(COALESCE(current_setting('firmops.allowed_client_ids', true), ''), ','))
);

ALTER TABLE approval_queue ENABLE ROW LEVEL SECURITY;
ALTER TABLE approval_queue FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS firmops_approvals ON approval_queue;
CREATE POLICY firmops_approvals ON approval_queue
USING (
  current_setting('firmops.role', true) IN ('bypass', 'partner')
  OR client_id = ANY (string_to_array(COALESCE(current_setting('firmops.allowed_client_ids', true), ''), ','))
);

ALTER TABLE bookings ENABLE ROW LEVEL SECURITY;
ALTER TABLE bookings FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS firmops_bookings ON bookings;
CREATE POLICY firmops_bookings ON bookings
USING (
  current_setting('firmops.role', true) IN ('bypass', 'partner')
  OR client_id = ANY (string_to_array(COALESCE(current_setting('firmops.allowed_client_ids', true), ''), ','))
);

ALTER TABLE ingest_quarantine ENABLE ROW LEVEL SECURITY;
ALTER TABLE ingest_quarantine FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS firmops_quarantine ON ingest_quarantine;
CREATE POLICY firmops_quarantine ON ingest_quarantine
USING (
  current_setting('firmops.role', true) IN ('bypass', 'partner')
  OR client_id = ANY (string_to_array(COALESCE(current_setting('firmops.allowed_client_ids', true), ''), ','))
);
