"""Consultation slots and a five-bullet meeting brief. Not tax advice."""

from __future__ import annotations

import hashlib
import uuid
from datetime import date

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.analytics import client_spend, deadlines_for_client, duplicate_payments, missing_documents
from app.models import AuditLog, Booking, Client, ClientAssignment, ConsultationSlot, StaffUser
from app.security import utcnow


def _owner_id(session: Session, client_id: str) -> str | None:
    return session.scalar(
        select(ClientAssignment.staff_id).where(
            ClientAssignment.client_id == client_id,
            ClientAssignment.assignment_role == "owner",
        )
    )


def list_slots(session: Session, client_id: str) -> list[dict]:
    owner_id = _owner_id(session, client_id)
    if owner_id is None:
        return []
    rows = session.scalars(
        select(ConsultationSlot)
        .where(ConsultationSlot.staff_id == owner_id)
        .order_by(ConsultationSlot.starts_at)
    ).all()
    visible = []
    for slot in rows:
        booking = session.scalar(select(Booking).where(Booking.slot_id == slot.id))
        if slot.status != "open" and (booking is None or booking.client_id != client_id):
            continue
        visible.append(
            {
                "id": slot.id,
                "staff_id": slot.staff_id,
                "starts_at": slot.starts_at.isoformat(),
                "ends_at": slot.ends_at.isoformat(),
                "status": "booked" if booking and booking.client_id == client_id else slot.status,
                "booking_id": booking.id if booking and booking.client_id == client_id else None,
            }
        )
    return visible


def prep_brief(session: Session, client_id: str) -> dict:
    deadlines = deadlines_for_client(session, client_id)
    open_rows = [row for row in deadlines if row["status"] != "filed"]
    missing = missing_documents(session, [client_id], client_id=client_id)
    spend = client_spend(session, client_id)
    dupes = duplicate_payments(session, [client_id])
    if open_rows:
        nearest = open_rows[0]
        due = date.fromisoformat(str(nearest["statutory_due"])[:10])
        days = (due - date.today()).days
        nearest_line = (
            f"Nearest statutory date is {nearest['statutory_due']} "
            f"({nearest['period_label']}, {nearest['status']}, {days} days)."
        )
    else:
        nearest_line = "No open statutory date is on file."
    missing_types = ", ".join(row["doc_type"] for row in missing[:4])
    missing_line = f"Missing documents still requested: {len(missing)}"
    if missing_types:
        missing_line += f" ({missing_types})."
    else:
        missing_line += "."
    bullets = [
        f"Open deadlines on file: {len(open_rows)}.",
        missing_line,
        nearest_line,
        f"Ledger totals on file: money in {spend['total_in']}, money out {spend['total_out']}.",
        f"Possible duplicate payments on file: {len(dupes)}.",
    ]
    return {
        "bullets": bullets,
        "disclaimer": "Meeting checklist from records on file. This is not tax advice or a filing position.",
    }


def _view(booking: Booking, *, reused: bool) -> dict:
    return {
        "booking_id": booking.id,
        "slot_id": booking.slot_id,
        "client_id": booking.client_id,
        "staff_id": booking.staff_id,
        "reused": reused,
        "brief": booking.brief_json,
    }


def book_slot(session: Session, *, client_id: str, slot_id: str, actor_id: str) -> dict:
    key = hashlib.sha256(f"{client_id}|{slot_id}".encode()).hexdigest()
    existing = session.scalar(select(Booking).where(Booking.idempotency_key == key))
    if existing is not None:
        _audit(session, actor_id, client_id, slot_id, "booking.reused")
        return _view(existing, reused=True)
    owner_id = _owner_id(session, client_id)
    slot = session.get(ConsultationSlot, slot_id)
    if slot is None or owner_id is None or slot.staff_id != owner_id:
        return {"error": "That slot is not open for the assigned accountant."}
    if slot.status != "open":
        return {"error": "That slot is no longer open."}
    client = session.get(Client, client_id)
    brief = prep_brief(session, client_id)
    booking = Booking(
        id=str(uuid.uuid4()),
        firm_id=client.firm_id if client else slot.firm_id,
        slot_id=slot.id,
        client_id=client_id,
        staff_id=slot.staff_id,
        actor_id=actor_id,
        idempotency_key=key,
        brief_json=brief,
        created_at=utcnow(),
    )
    try:
        with session.begin_nested():
            slot.status = "booked"
            session.add(booking)
            session.flush()
    except IntegrityError:
        raced = session.scalar(select(Booking).where(Booking.idempotency_key == key))
        if raced is not None:
            _audit(session, actor_id, client_id, slot_id, "booking.reused")
            return _view(raced, reused=True)
        return {"error": "That slot is no longer open."}
    _audit(session, actor_id, client_id, slot_id, "booking.created")
    return _view(booking, reused=False)


def _audit(session: Session, actor_id: str, client_id: str, slot_id: str, event: str) -> None:
    actor = session.get(StaffUser, actor_id)
    session.add(
        AuditLog(
            at=utcnow(),
            actor_type="client" if actor and actor.role == "client" else "staff",
            actor_id=actor_id,
            event=event,
            client_ids_touched=[client_id],
            tool_name="book_consultation",
            tool_args_redacted={"slot_id": slot_id, "client_id": client_id},
            outcome="answered",
            model="local-deterministic",
            provider="local",
        )
    )
    session.flush()


def _format_brief(name: str, brief: dict) -> str:
    lines = [f"Meeting prep for {name}.", brief["disclaimer"], ""]
    lines.extend(f"{index}. {bullet}" for index, bullet in enumerate(brief["bullets"], start=1))
    return "\n".join(lines)


def booking_turn(session: Session, *, actor: StaffUser, allowed_ids: set[str], message: str, clients: list[tuple[str, str]]) -> dict:
    from app.agents.policy import named_in_text

    if actor.role == "client" and actor.portal_client_id:
        client_id = actor.portal_client_id
        name = next((label for cid, label in clients if cid == client_id), "your client")
    else:
        named = [(cid, label) for cid, label in named_in_text(message, clients) if cid in allowed_ids]
        if len(named) != 1:
            answer = "Name the one client whose consultation you want. I have not booked anything."
            return _pack(answer, refusal=True, tool="list_consultation_slots", args={}, client_ids=[])
        client_id, name = named[0]
    if client_id not in allowed_ids:
        answer = "That client is outside your assignments. I did not retrieve their records."
        return _pack(answer, refusal=True, tool="list_consultation_slots", args={}, client_ids=[])
    lowered = message.casefold()
    if "book" in lowered:
        open_slots = [slot for slot in list_slots(session, client_id) if slot["status"] == "open"]
        if not open_slots:
            answer = "No open consultation slots are on file for the assigned accountant."
            return _pack(answer, refusal=False, tool="list_consultation_slots", args={"client_id": client_id}, client_ids=[client_id])
        booked = book_slot(session, client_id=client_id, slot_id=open_slots[0]["id"], actor_id=actor.id)
        if booked.get("error"):
            return _pack(booked["error"], refusal=False, tool="book_consultation", args={"client_id": client_id}, client_ids=[client_id])
        when = open_slots[0]["starts_at"]
        reused = "This is the existing booking." if booked["reused"] else "The slot is now booked."
        answer = f"Consultation for {name} at {when}. {reused} Booking {booked['booking_id']}.\n\n" + _format_brief(name, booked["brief"])
        return _pack(
            answer,
            refusal=False,
            tool="book_consultation",
            args={"client_id": client_id, "slot_id": booked["slot_id"]},
            client_ids=[client_id],
            payload=booked["brief"],
        )
    if "brief" in lowered or "prep" in lowered:
        brief = prep_brief(session, client_id)
        return _pack(
            _format_brief(name, brief),
            refusal=False,
            tool="prep_brief",
            args={"client_id": client_id},
            client_ids=[client_id],
            payload=brief,
        )
    slots = list_slots(session, client_id)
    if not slots:
        answer = f"No consultation slots are on file for {name}."
    else:
        lines = [f"Open consultation slots for {name}:"]
        for slot in slots:
            lines.append(f"- {slot['starts_at']} to {slot['ends_at']} ({slot['status']}) id {slot['id']}")
        answer = "\n".join(lines)
    return _pack(answer, refusal=False, tool="list_consultation_slots", args={"client_id": client_id}, client_ids=[client_id])


def _pack(answer: str, *, refusal: bool, tool: str, args: dict, client_ids: list[str], payload: dict | None = None) -> dict:
    return {
        "answer": answer,
        "deterministic_answer": answer,
        "refusal": refusal,
        "tool_name": tool,
        "tool_args": args,
        "tool_payload": payload or {},
        "client_ids": client_ids,
        "citations": [],
        "draft": {},
    }
