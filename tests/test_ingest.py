from sqlalchemy import func, select

from app.ids import sid
from app.ingest import ingest_csv
from app.models import DocumentRequest, FinancialTransaction, IngestQuarantine


def test_harbor_ingest_quarantine_and_dedupe(db):
    reasons = set(
        db.scalars(
            select(IngestQuarantine.reason).where(IngestQuarantine.client_id == sid("client:0"))
        )
    )
    assert reasons == {
        "possible_duplicate",
        "low_confidence",
        "unknown_currency",
        "schema_error",
        "injection_flag",
    }
    loaded = db.scalar(
        select(func.count()).select_from(FinancialTransaction).where(
            FinancialTransaction.client_id == sid("client:0")
        )
    )
    assert loaded == 5
    raw = b"date,description,counterparty,amount,currency,direction,invoice_no\n2026-11-01,Sales receipt,Northglass Retail,5000.00,GBP,in,NG-1\n"
    # Different bytes than the seeded file, so this is a new document with a duplicate hash.
    first = ingest_csv(
        db,
        firm_id=sid("firm"),
        client_id=sid("client:0"),
        file_name="again.csv",
        raw_bytes=raw,
    )
    assert first["rows_quarantined"] == 1
    second = ingest_csv(
        db,
        firm_id=sid("firm"),
        client_id=sid("client:0"),
        file_name="again.csv",
        raw_bytes=raw,
    )
    assert second["deduped"] is True


def test_bank_filename_marks_request_received(db):
    before = db.scalar(
        select(DocumentRequest).where(
            DocumentRequest.client_id == sid("client:0"),
            DocumentRequest.doc_type == "bank_statement",
        )
    )
    assert before.status == "requested"
    ingest_csv(
        db,
        firm_id=sid("firm"),
        client_id=sid("client:0"),
        file_name="harbor_bank_statement.csv",
        raw_bytes=b"date,description,counterparty,amount,currency,direction,invoice_no\n2026-12-01,Rent,Landlord,10.00,GBP,out,R-1\n",
    )
    db.refresh(before)
    assert before.status == "received"
    failed = ingest_csv(
        db,
        firm_id=sid("firm"),
        client_id=sid("client:0"),
        file_name="scan.pdf",
        raw_bytes=b"%PDF-1.4",
    )
    assert failed["ingest_status"] == "failed"
