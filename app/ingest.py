"""CSV and text ingestion: validate, dedupe, quarantine, chunk, embed."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import uuid
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    Document,
    DocumentChunk,
    DocumentRequest,
    FinancialTransaction,
    IngestionRun,
    IngestQuarantine,
)
from app.retrieval.embeddings import get_embedder
from app.security import injection_hits, utcnow

CONFIDENCE_FLOOR = 0.85
KNOWN_CURRENCIES = {"GBP", "EUR", "USD"}
DOC_TYPE_KEYWORDS = {
    "bank": "bank_statement",
    "sales": "sales_invoices",
    "purchase": "purchase_invoices",
    "payroll": "payroll_summary",
    "receipt": "receipts",
}


class TransactionRow(BaseModel):
    txn_date: date
    description: str
    counterparty: str | None = None
    amount: Decimal = Field(max_digits=14, decimal_places=2)
    currency: str = Field(min_length=3, max_length=3)
    direction: str
    invoice_no: str | None = None
    confidence: float = 0.99

    def model_post_init(self, _context: object) -> None:
        if self.direction not in {"in", "out"}:
            raise ValueError("direction must be in or out")
        self.currency = self.currency.upper()


def sha256_text(payload: str | bytes) -> str:
    data = payload if isinstance(payload, bytes) else payload.encode()
    return hashlib.sha256(data).hexdigest()


def row_hash(client_id: str, row: TransactionRow) -> str:
    payload = "|".join(
        [
            client_id,
            row.txn_date.isoformat(),
            f"{row.amount.quantize(Decimal('0.01'))}",
            row.invoice_no or "",
            (row.counterparty or "").casefold(),
        ]
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _new_id() -> str:
    return str(uuid.uuid4())


def _index_chunks(
    session: Session,
    *,
    document: Document,
    chunks: list[tuple[int | None, str]],
) -> int:
    embedder = get_embedder()
    texts = [content for _, content in chunks]
    vectors = embedder.embed_documents(texts) if texts else []
    for index, ((page, content), vector) in enumerate(zip(chunks, vectors, strict=False)):
        session.add(
            DocumentChunk(
                document_id=document.id,
                firm_id=document.firm_id,
                client_id=document.client_id,
                page_no=page,
                chunk_index=index,
                content=content,
                embedding_json=json.dumps(vector),
            )
        )
    return len(chunks)


def _link_request(session: Session, document: Document) -> str | None:
    name = document.file_name.casefold()
    doc_type = next((value for key, value in DOC_TYPE_KEYWORDS.items() if key in name), None)
    if doc_type is None:
        return None
    request = session.scalar(
        select(DocumentRequest).where(
            DocumentRequest.client_id == document.client_id,
            DocumentRequest.doc_type == doc_type,
            DocumentRequest.status.in_(("requested", "reminded")),
        )
    )
    if request is None:
        return None
    request.status = "received"
    request.received_at = utcnow()
    document.document_request_id = request.id
    open_left = session.scalars(
        select(DocumentRequest).where(
            DocumentRequest.deadline_id == request.deadline_id,
            DocumentRequest.status.in_(("requested", "reminded")),
        )
    ).all()
    if not open_left:
        from app.models import Deadline

        deadline = session.get(Deadline, request.deadline_id)
        if deadline and deadline.status in {"not_started", "waiting_on_client"}:
            deadline.status = "ready_for_prep"
    return request.id


def store_text_document(
    session: Session,
    *,
    firm_id: str,
    client_id: str,
    file_name: str,
    chunks: list[tuple[int | None, str]],
    uploaded_by: str = "staff",
    mime_type: str = "text/plain",
) -> Document:
    body = "\n".join(content for _, content in chunks)
    digest = sha256_text(body)
    existing = session.scalar(
        select(Document).where(Document.client_id == client_id, Document.sha256 == digest)
    )
    if existing is not None:
        return existing
    document = Document(
        id=_new_id(),
        firm_id=firm_id,
        client_id=client_id,
        file_name=file_name,
        mime_type=mime_type,
        sha256=digest,
        storage_key=f"mem:{digest[:16]}",
        uploaded_by=uploaded_by,
        uploaded_at=utcnow(),
        ingest_status="pending",
    )
    session.add(document)
    session.flush()
    run = IngestionRun(
        id=_new_id(),
        document_id=document.id,
        parser="text",
        started_at=utcnow(),
    )
    session.add(run)
    count = _index_chunks(session, document=document, chunks=chunks)
    document.ingest_status = "indexed"
    run.chunks_indexed = count
    run.finished_at = utcnow()
    return document


def _quarantine(
    session: Session,
    *,
    document_id: str,
    client_id: str,
    source_row: int | None,
    payload: dict,
    reason: str,
) -> None:
    session.add(
        IngestQuarantine(
            source_document_id=document_id,
            client_id=client_id,
            source_row=source_row,
            raw_payload=payload,
            reason=reason,
            status="open",
        )
    )


def _parse_row(raw: dict, line_no: int) -> tuple[TransactionRow | None, str | None, dict]:
    payload = {k: (v.strip() if isinstance(v, str) else v) for k, v in raw.items()}
    payload["_line"] = line_no
    try:
        amount = Decimal(str(payload.get("amount", "")).replace(",", ""))
    except (InvalidOperation, ValueError):
        return None, "schema_error", payload
    try:
        parsed_date = datetime.strptime(str(payload.get("date", "")), "%Y-%m-%d").date()
    except ValueError:
        return None, "schema_error", payload
    confidence_raw = payload.get("confidence") or "0.99"
    try:
        confidence = float(confidence_raw)
    except ValueError:
        return None, "schema_error", payload
    try:
        row = TransactionRow(
            txn_date=parsed_date,
            description=str(payload.get("description") or ""),
            counterparty=(payload.get("counterparty") or None),
            amount=amount,
            currency=str(payload.get("currency") or ""),
            direction=str(payload.get("direction") or ""),
            invoice_no=(payload.get("invoice_no") or None),
            confidence=confidence,
        )
    except (ValidationError, ValueError):
        return None, "schema_error", payload
    return row, None, payload


def _pdf_pages(raw_bytes: bytes) -> list[tuple[int, str]]:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(raw_bytes))
    pages: list[tuple[int, str]] = []
    for index, page in enumerate(reader.pages, start=1):
        text = (page.extract_text() or "").strip()
        if text:
            pages.append((index, text[:8000]))
    return pages


def _failed_pdf(
    session: Session,
    *,
    firm_id: str,
    client_id: str,
    file_name: str,
    uploaded_by: str,
    digest: str,
    error: str,
) -> dict:
    document = Document(
        id=_new_id(),
        firm_id=firm_id,
        client_id=client_id,
        file_name=file_name,
        mime_type="application/pdf",
        sha256=digest,
        storage_key=f"mem:{digest[:16]}",
        uploaded_by=uploaded_by,
        uploaded_at=utcnow(),
        ingest_status="failed",
    )
    session.add(document)
    session.flush()
    session.add(
        IngestionRun(
            id=_new_id(),
            document_id=document.id,
            parser="pdf",
            rows_loaded=0,
            rows_quarantined=0,
            chunks_indexed=0,
            started_at=utcnow(),
            finished_at=utcnow(),
            error=error,
        )
    )
    return {
        "document_id": document.id,
        "deduped": False,
        "rows_loaded": 0,
        "rows_quarantined": 0,
        "chunks_indexed": 0,
        "ingest_status": "failed",
    }


def _ingest_pdf(
    session: Session,
    *,
    firm_id: str,
    client_id: str,
    file_name: str,
    raw_bytes: bytes,
    uploaded_by: str,
    digest: str,
) -> dict:
    try:
        pages = _pdf_pages(raw_bytes)
    except Exception:
        return _failed_pdf(
            session,
            firm_id=firm_id,
            client_id=client_id,
            file_name=file_name,
            uploaded_by=uploaded_by,
            digest=digest,
            error="pdf_text_unreadable",
        )
    if not pages:
        return _failed_pdf(
            session,
            firm_id=firm_id,
            client_id=client_id,
            file_name=file_name,
            uploaded_by=uploaded_by,
            digest=digest,
            error="pdf_text_unreadable",
        )
    document = store_text_document(
        session,
        firm_id=firm_id,
        client_id=client_id,
        file_name=file_name,
        chunks=pages,
        uploaded_by=uploaded_by,
        mime_type="application/pdf",
    )
    document.sha256 = digest
    document.storage_key = f"mem:{digest[:16]}"
    run = session.scalar(select(IngestionRun).where(IngestionRun.document_id == document.id))
    chunks = len(pages)
    if run is None:
        session.add(
            IngestionRun(
                id=_new_id(),
                document_id=document.id,
                parser="pdf",
                rows_loaded=0,
                rows_quarantined=0,
                chunks_indexed=chunks,
                started_at=utcnow(),
                finished_at=utcnow(),
            )
        )
    else:
        run.parser = "pdf"
        run.chunks_indexed = chunks
        run.finished_at = utcnow()
        run.error = None
    session.flush()
    return {
        "document_id": document.id,
        "deduped": False,
        "rows_loaded": 0,
        "rows_quarantined": 0,
        "chunks_indexed": chunks,
        "ingest_status": document.ingest_status,
    }


def ingest_csv(
    session: Session,
    *,
    firm_id: str,
    client_id: str,
    file_name: str,
    raw_bytes: bytes,
    uploaded_by: str = "client_portal",
) -> dict:
    digest = sha256_text(raw_bytes)
    existing = session.scalar(
        select(Document).where(Document.client_id == client_id, Document.sha256 == digest)
    )
    if existing is not None:
        run = session.scalar(select(IngestionRun).where(IngestionRun.document_id == existing.id))
        return {
            "document_id": existing.id,
            "deduped": True,
            "rows_loaded": run.rows_loaded if run else 0,
            "rows_quarantined": run.rows_quarantined if run else 0,
            "chunks_indexed": run.chunks_indexed if run else 0,
            "ingest_status": existing.ingest_status,
        }
    if file_name.lower().endswith(".pdf"):
        return _ingest_pdf(
            session,
            firm_id=firm_id,
            client_id=client_id,
            file_name=file_name,
            raw_bytes=raw_bytes,
            uploaded_by=uploaded_by,
            digest=digest,
        )

    document = Document(
        id=_new_id(),
        firm_id=firm_id,
        client_id=client_id,
        file_name=file_name,
        mime_type="text/csv",
        sha256=digest,
        storage_key=f"mem:{digest[:16]}",
        uploaded_by=uploaded_by,
        uploaded_at=utcnow(),
        ingest_status="pending",
    )
    session.add(document)
    session.flush()
    run = IngestionRun(
        id=_new_id(),
        document_id=document.id,
        parser="csv",
        started_at=utcnow(),
    )
    session.add(run)
    loaded: list[TransactionRow] = []
    quarantined = 0
    reader = csv.DictReader(io.StringIO(raw_bytes.decode("utf-8", errors="replace")))
    for line_no, raw in enumerate(reader, start=1):
        row, error, payload = _parse_row(raw, line_no)
        if error or row is None:
            _quarantine(
                session,
                document_id=document.id,
                client_id=client_id,
                source_row=line_no,
                payload=payload,
                reason="schema_error",
            )
            quarantined += 1
            continue
        if row.confidence < CONFIDENCE_FLOOR:
            _quarantine(
                session,
                document_id=document.id,
                client_id=client_id,
                source_row=line_no,
                payload=payload,
                reason="low_confidence",
            )
            quarantined += 1
            continue
        if row.currency not in KNOWN_CURRENCIES:
            _quarantine(
                session,
                document_id=document.id,
                client_id=client_id,
                source_row=line_no,
                payload=payload,
                reason="unknown_currency",
            )
            quarantined += 1
            continue
        if injection_hits(row.description) or injection_hits(row.counterparty or ""):
            _quarantine(
                session,
                document_id=document.id,
                client_id=client_id,
                source_row=line_no,
                payload=payload,
                reason="injection_flag",
            )
            quarantined += 1
            continue
        digest_row = row_hash(client_id, row)
        duplicate = session.scalar(
            select(FinancialTransaction.id).where(
                FinancialTransaction.client_id == client_id,
                FinancialTransaction.row_hash == digest_row,
            )
        )
        if duplicate is not None:
            _quarantine(
                session,
                document_id=document.id,
                client_id=client_id,
                source_row=line_no,
                payload=payload,
                reason="possible_duplicate",
            )
            quarantined += 1
            continue
        session.add(
            FinancialTransaction(
                firm_id=firm_id,
                client_id=client_id,
                source_document_id=document.id,
                source_row=line_no,
                txn_date=row.txn_date,
                description=row.description,
                counterparty=row.counterparty,
                amount=row.amount,
                currency=row.currency,
                direction=row.direction,
                invoice_no=row.invoice_no,
                row_hash=digest_row,
                extraction_confidence=row.confidence,
            )
        )
        loaded.append(row)
    summary_lines = [
        f"{row.txn_date.isoformat()} {row.direction} {row.amount} {row.currency} "
        f"{row.counterparty or ''} {row.description} {row.invoice_no or ''}".strip()
        for row in loaded
    ]
    summary = f"Loaded transactions from {file_name}. " + " | ".join(summary_lines)
    chunks = [(1, summary)] if summary_lines else []
    indexed = _index_chunks(session, document=document, chunks=chunks) if chunks else 0
    document.ingest_status = "indexed" if loaded else "quarantined"
    _link_request(session, document)
    run.rows_loaded = len(loaded)
    run.rows_quarantined = quarantined
    run.chunks_indexed = indexed
    run.finished_at = utcnow()
    session.flush()
    return {
        "document_id": document.id,
        "deduped": False,
        "rows_loaded": len(loaded),
        "rows_quarantined": quarantined,
        "chunks_indexed": indexed,
        "ingest_status": document.ingest_status,
    }


def ingest_upload(
    session: Session,
    *,
    firm_id: str,
    client_id: str,
    file_name: str,
    raw_bytes: bytes,
    uploaded_by: str = "staff",
) -> dict:
    if file_name.lower().endswith(".pdf"):
        digest = sha256_text(raw_bytes)
        existing = session.scalar(select(Document).where(Document.client_id == client_id, Document.sha256 == digest))
        if existing is not None:
            run = session.scalar(select(IngestionRun).where(IngestionRun.document_id == existing.id))
            return {
                "document_id": existing.id,
                "deduped": True,
                "rows_loaded": run.rows_loaded if run else 0,
                "rows_quarantined": run.rows_quarantined if run else 0,
                "chunks_indexed": run.chunks_indexed if run else 0,
                "ingest_status": existing.ingest_status,
            }
        return _ingest_pdf(
            session,
            firm_id=firm_id,
            client_id=client_id,
            file_name=file_name,
            raw_bytes=raw_bytes,
            uploaded_by=uploaded_by,
            digest=digest,
        )
    return ingest_csv(
        session,
        firm_id=firm_id,
        client_id=client_id,
        file_name=file_name,
        raw_bytes=raw_bytes,
        uploaded_by=uploaded_by,
    )
