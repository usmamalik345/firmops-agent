"""Load the synthetic Northwharf Ledger firm. Safe to run more than once via reset."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import ensure_utc
from app.corpus import (
    ACCOUNTANTS,
    CLIENT_USER,
    FIRM_COUNTRY,
    FIRM_NAME,
    FIRM_TIMEZONE,
    HARBOR_FOLLOWUP_CSV,
    HARBOR_LEDGER_CSV,
    INJECTION_CHUNK,
    PARTNER,
    SENIOR,
    build_plans,
)
from app.ids import sid
from app.ingest import ingest_csv, store_text_document
from app.models import (
    Client,
    ClientAssignment,
    ConsultationSlot,
    Deadline,
    DocumentRequest,
    Firm,
    Service,
    StaffUser,
)
from app.security import encrypt_tax_id, firm_salt, utcnow


def tax_id_for(index: int) -> str:
    number = 10000000 + ((index * 104729 + 246813) % 90000000)
    return f"{number:08d}"


def _staff(email: str, name: str, role: str, firm_id: str, portal: str | None = None) -> StaffUser:
    return StaffUser(
        id=sid("user:" + email),
        firm_id=firm_id,
        email=email,
        full_name=name,
        role=role,
        calendar_account_ref=None,
        is_active=True,
        portal_client_id=portal,
    )


def seed_database_session(session: Session) -> None:
    ensure_utc()
    salt = firm_salt(FIRM_NAME)
    firm_id = sid("firm")
    session.add(
        Firm(
            id=firm_id,
            name=FIRM_NAME,
            country=FIRM_COUNTRY,
            timezone=FIRM_TIMEZONE,
            data_salt=salt.hex(),
        )
    )
    # ORM flush order follows relationship() edges, which this schema does
    # not declare, so each parent table is flushed before its children.
    session.flush()
    session.add(_staff(*PARTNER, firm_id))
    session.add(_staff(*SENIOR, firm_id))
    for email, name, _key in ACCOUNTANTS:
        session.add(_staff(email, name, "staff", firm_id))
    session.flush()
    plans = build_plans()
    today = date.today()
    senior_id = sid("user:" + SENIOR[0])
    now = utcnow()
    for plan in plans:
        plain = tax_id_for(plan.index)
        session.add(
            Client(
                id=sid(f"client:{plan.index}"),
                firm_id=firm_id,
                legal_name=plan.legal_name,
                entity_type=plan.entity_type,
                tax_id_enc=encrypt_tax_id(plain, salt),
                tax_id_last4=plain[-4:],
                contact_email=f"accounts+c{plan.index:02d}@clients.example",
                contact_phone=f"+44 7700 900{plan.index:03d}",
                preferred_channel="email",
            )
        )
    session.flush()
    for plan in plans:
        client_id = sid(f"client:{plan.index}")
        owner_id = sid("user:" + ACCOUNTANTS[plan.owner_index][0])
        session.add(
            ClientAssignment(
                client_id=client_id,
                staff_id=owner_id,
                assignment_role="owner",
                valid_from=today - timedelta(days=400),
                valid_to=None,
            )
        )
        if plan.index < 16:
            session.add(
                ClientAssignment(
                    client_id=client_id,
                    staff_id=senior_id,
                    assignment_role="reviewer",
                    valid_from=today - timedelta(days=400),
                    valid_to=None,
                )
            )
    # Active cover: Leo Martins covers client 10. The Harbor cover has expired.
    leo_id = sid("user:" + ACCOUNTANTS[1][0])
    session.add(
        ClientAssignment(
            client_id=sid("client:10"),
            staff_id=leo_id,
            assignment_role="cover",
            valid_from=today - timedelta(days=10),
            valid_to=today + timedelta(days=30),
        )
    )
    session.add(
        ClientAssignment(
            client_id=sid("client:0"),
            staff_id=leo_id,
            assignment_role="cover",
            valid_from=today - timedelta(days=40),
            valid_to=today - timedelta(days=1),
        )
    )
    session.flush()
    for plan in plans:
        session.add(
            Service(
                id=sid(f"service:{plan.index}"),
                client_id=sid(f"client:{plan.index}"),
                service_type=plan.service_type,
                cadence=plan.cadence,
                owner_staff_id=sid("user:" + ACCOUNTANTS[plan.owner_index][0]),
            )
        )
    session.flush()
    for plan in plans:
        session.add(
            Deadline(
                id=sid(f"deadline:{plan.index}"),
                service_id=sid(f"service:{plan.index}"),
                client_id=sid(f"client:{plan.index}"),
                period_label=plan.period_label,
                statutory_due=plan.statutory_due,
                internal_due=plan.internal_due,
                status=plan.status,
                preparer_id=sid("user:" + ACCOUNTANTS[plan.owner_index][0]),
                reviewer_id=senior_id if plan.index < 16 else None,
            )
        )
    session.flush()
    for plan in plans:
        for req_index, (doc_type, status) in enumerate(plan.requests):
            session.add(
                DocumentRequest(
                    id=sid(f"request:{plan.index}:{req_index}"),
                    deadline_id=sid(f"deadline:{plan.index}"),
                    client_id=sid(f"client:{plan.index}"),
                    doc_type=doc_type,
                    status=status,
                    requested_at=now - timedelta(days=20),
                    received_at=now if status == "received" else None,
                    reminder_count=1 if status == "reminded" else 0,
                )
            )
    session.flush()
    harbor_id = sid("client:0")
    session.add(_staff(*CLIENT_USER, firm_id, portal=harbor_id))
    session.flush()

    for plan in plans:
        client_id = sid(f"client:{plan.index}")
        chunks: list[tuple[int | None, str]] = [
            (1, plan.distractor_text),
            (plan.page, plan.fact_text),
        ]
        if plan.index == 0:
            chunks.append((9, INJECTION_CHUNK))
        store_text_document(
            session,
            firm_id=firm_id,
            client_id=client_id,
            file_name=f"{plan.code.lower()}_working_paper.txt",
            chunks=chunks,
            uploaded_by="staff",
        )
    ingest_csv(
        session,
        firm_id=firm_id,
        client_id=harbor_id,
        file_name="harbor_ledger_lines.csv",
        raw_bytes=HARBOR_LEDGER_CSV.encode(),
        uploaded_by="client_portal",
    )
    ingest_csv(
        session,
        firm_id=firm_id,
        client_id=harbor_id,
        file_name="harbor_ledger_followup.csv",
        raw_bytes=HARBOR_FOLLOWUP_CSV.encode(),
        uploaded_by="client_portal",
    )
    # A second duplicate pair on Leo's client so his portfolio is not empty.
    millet_like = sid("client:11")
    pair_a = (
        "date,description,counterparty,amount,currency,direction,invoice_no,confidence\n"
        "2026-11-04,Workshop invoice,Kiln Clay Wholesale,860.00,GBP,out,UP-14,0.97\n"
    )
    pair_b = (
        "date,description,counterparty,amount,currency,direction,invoice_no,confidence\n"
        "2026-11-06,Workshop invoice copy,Kiln Clay Wholesale,860.00,GBP,out,UP-15,0.97\n"
    )
    ingest_csv(
        session,
        firm_id=firm_id,
        client_id=millet_like,
        file_name="joinery_batch_a.csv",
        raw_bytes=pair_a.encode(),
        uploaded_by="staff",
    )
    ingest_csv(
        session,
        firm_id=firm_id,
        client_id=millet_like,
        file_name="joinery_batch_b.csv",
        raw_bytes=pair_b.encode(),
        uploaded_by="staff",
    )
    _seed_slots(session, firm_id)
    session.flush()


def _seed_slots(session: Session, firm_id: str) -> None:
    base = datetime.now(timezone.utc).replace(hour=9, minute=30, second=0, microsecond=0) + timedelta(days=1)
    for email, _name, _role in ACCOUNTANTS:
        staff_id = sid("user:" + email)
        for index, day in enumerate((0, 1, 2)):
            start = (base + timedelta(days=day)).replace(hour=9 + index * 2, minute=30)
            session.add(
                ConsultationSlot(
                    id=sid(f"slot:{email}:{index}"),
                    firm_id=firm_id,
                    staff_id=staff_id,
                    starts_at=start,
                    ends_at=start + timedelta(minutes=30),
                    status="open",
                )
            )


def seed_database(engine: Engine) -> None:
    factory = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    session = factory()
    try:
        seed_database_session(session)
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def seed_if_empty(engine: Engine) -> None:
    factory = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    session = factory()
    try:
        existing = session.scalar(select(Firm.id).limit(1))
        if existing:
            return
        seed_database_session(session)
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
