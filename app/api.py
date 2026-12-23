"""HTTP API. Email login and the role switcher both issue signed bearer tokens."""

from __future__ import annotations

import asyncio
import json
import time
from collections import defaultdict
from collections.abc import Iterator

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import __version__
from app.agents.graph import run_agent
from app.analytics import deadline_risk, duplicate_payments, quarantine_open, staff_workload, telemetry
from app.booking import book_slot, list_slots
from app.config import ROOT
from app.corpus import FIRM_NAME, PERSONA_EMAIL, build_plans, suggested_prompts
from app.db import reset_database, session_factory
from app.ingest import ingest_upload
from app.jobs import morning_brief, scan_deadlines
from app.mcp_server import handle_rpc
from app.models import AgentRun, ApprovalQueue, AuditLog, Client, IngestQuarantine, StaffUser, WebhookEvent
from app.rls import activate
from app.security import allowed_client_ids, utcnow
from app.tokens import issue_token, read_token, secret_value
from app.webhooks import dispatch_approval, store_inbound, verify_signature

router = APIRouter()
_TOKENS: dict[str, str] = {}
_HITS: dict[str, list[float]] = defaultdict(list)


class SessionIn(BaseModel):
    persona: str = Field(min_length=1, max_length=32)


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)


class LoginIn(BaseModel):
    email: str = Field(min_length=3, max_length=200)


class BookIn(BaseModel):
    client_id: str = Field(min_length=8, max_length=64)
    slot_id: str = Field(min_length=8, max_length=64)


class ResolveIn(BaseModel):
    resolution: str = Field(pattern="^(resolved|dismissed)$")


def get_session(request: Request) -> Iterator[Session]:
    factory = request.app.state.Session
    db = factory()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _limit(request: Request, token: str) -> None:
    cap = int(request.app.state.settings.request_limit_per_minute)
    now = time.time()
    bucket = _HITS[token]
    _HITS[token] = [stamp for stamp in bucket if now - stamp < 60]
    if len(_HITS[token]) >= cap:
        raise HTTPException(status_code=429, detail="Too many requests.")
    _HITS[token].append(now)


def require_actor(
    request: Request,
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_session),
) -> tuple[StaffUser, Session]:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Choose a role first.")
    token = authorization.split(" ", 1)[1].strip()
    _limit(request, token)
    staff_id = read_token(db, token) or _TOKENS.get(token)
    if not staff_id:
        raise HTTPException(status_code=401, detail="Choose a role first.")
    actor = db.get(StaffUser, staff_id)
    if actor is None or not actor.is_active:
        raise HTTPException(status_code=401, detail="Choose a role first.")
    activate(db, actor)
    return actor, db


def _persona_payload(actor: StaffUser, db: Session) -> dict:
    allowed = allowed_client_ids(db, actor)
    pairs = []
    if allowed:
        rows = list(db.execute(select(Client.id, Client.legal_name).where(Client.id.in_(allowed))))
        order = {cid: i for i, cid in enumerate(allowed)}
        pairs = sorted(rows, key=lambda row: order.get(row.id, 999))
    names = [row.legal_name for row in pairs]
    ids = [row.id for row in pairs]
    key = next((k for k, email in PERSONA_EMAIL.items() if email == actor.email), actor.role)
    prompts = suggested_prompts(build_plans()).get(key, [])
    return {
        "name": actor.full_name,
        "role": actor.role,
        "email": actor.email,
        "persona": key,
        "allowed_clients": names,
        "allowed_client_ids": ids,
        "clients": [{"id": row.id, "name": row.legal_name} for row in pairs],
        "prompts": prompts,
        "firm": FIRM_NAME,
    }


@router.get("/api/health")
def health() -> dict:
    return {"status": "ok", "firm": FIRM_NAME, "version": __version__}


@router.post("/api/session")
def start_session(body: SessionIn, db: Session = Depends(get_session)) -> dict:
    email = PERSONA_EMAIL.get(body.persona)
    if email is None:
        raise HTTPException(status_code=400, detail="Unknown persona.")
    actor = db.scalar(select(StaffUser).where(StaffUser.email == email))
    if actor is None:
        raise HTTPException(status_code=500, detail="Demo data is not loaded.")
    token = issue_token(db, actor.id)
    _TOKENS[token] = actor.id
    payload = _persona_payload(actor, db)
    payload["token"] = token
    return payload


@router.post("/api/login")
def login(body: LoginIn, db: Session = Depends(get_session)) -> dict:
    email = body.email.strip().lower()
    actor = db.scalar(select(StaffUser).where(func.lower(StaffUser.email) == email))
    if actor is None or not actor.is_active:
        raise HTTPException(status_code=401, detail="Unknown email.")
    token = issue_token(db, actor.id)
    _TOKENS[token] = actor.id
    payload = _persona_payload(actor, db)
    payload["token"] = token
    return payload


@router.post("/api/keys")
def create_key(ctx: tuple[StaffUser, Session] = Depends(require_actor)) -> dict:
    actor, db = ctx
    if actor.role == "client":
        raise HTTPException(status_code=403, detail="Client accounts don't mint API keys.")
    token = issue_token(db, actor.id, ttl_seconds=90 * 24 * 3600)
    return {"token": token, "token_type": "bearer", "expires_in_days": 90}


@router.get("/api/me")
def me(ctx: tuple[StaffUser, Session] = Depends(require_actor)) -> dict:
    actor, db = ctx
    return _persona_payload(actor, db)


@router.post("/api/chat")
def chat(body: ChatIn, ctx: tuple[StaffUser, Session] = Depends(require_actor)) -> dict:
    actor, db = ctx
    return run_agent(db, actor_id=actor.id, message=body.message.strip())


@router.get("/api/overview")
def overview(ctx: tuple[StaffUser, Session] = Depends(require_actor)) -> dict:
    actor, db = ctx
    allowed = allowed_client_ids(db, actor)
    risks = deadline_risk(db, allowed) if actor.role != "client" else deadline_risk(db, allowed)
    counts: dict[str, int] = {}
    for row in risks:
        counts[row["risk"]] = counts.get(row["risk"], 0) + 1
    workload = []
    if actor.role == "partner":
        workload = staff_workload(db)
    elif actor.role in {"staff", "senior"}:
        workload = staff_workload(db, staff_id=actor.id)
    dupes = [] if actor.role == "client" else duplicate_payments(db, allowed)
    quarantine = quarantine_open(db, allowed)
    return {
        "risk_counts": counts,
        "workload": workload,
        "duplicate_count": len(dupes),
        "quarantine_open": len(quarantine),
        "quarantine": quarantine[:8],
        "telemetry": telemetry(db) if actor.role == "partner" else {"daily": [], "p95_latency_ms": None},
    }


@router.get("/api/approvals")
def list_approvals(ctx: tuple[StaffUser, Session] = Depends(require_actor)) -> dict:
    actor, db = ctx
    if actor.role == "client":
        return {"approvals": []}
    allowed = set(allowed_client_ids(db, actor))
    rows = db.scalars(select(ApprovalQueue).order_by(ApprovalQueue.decided_at.desc(), ApprovalQueue.id.desc())).all()
    visible = []
    for row in rows:
        if actor.role != "partner" and row.client_id not in allowed:
            continue
        client = db.get(Client, row.client_id)
        visible.append(
            {
                "id": row.id,
                "client": client.legal_name if client else "",
                "action_type": row.action_type,
                "status": row.status,
                "subject": (row.draft_payload or {}).get("subject"),
                "body": (row.draft_payload or {}).get("body"),
                "webhook_preview": (row.draft_payload or {}).get("webhook_preview"),
                "sent": False,
            }
        )
    visible.sort(key=lambda item: (item["status"] != "pending", item["client"]))
    return {"approvals": visible}


def _decide(approval_id: str, status: str, ctx: tuple[StaffUser, Session]) -> dict:
    actor, db = ctx
    if actor.role == "client":
        raise HTTPException(status_code=403, detail="Clients can't decide approvals.")
    row = db.get(ApprovalQueue, approval_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Approval not found.")
    allowed = set(allowed_client_ids(db, actor))
    if actor.role != "partner" and row.client_id not in allowed:
        raise HTTPException(status_code=403, detail="That draft is outside your assignments.")
    if row.status != "pending":
        raise HTTPException(status_code=409, detail="That draft was already decided.")
    row.status = status
    row.decided_by = actor.id
    row.decided_at = utcnow()
    payload = dict(row.draft_payload or {})
    payload["sent"] = False
    row.draft_payload = payload
    db.add(
        AuditLog(
            at=utcnow(),
            actor_type="staff",
            actor_id=actor.id,
            event=f"approval.{status}",
            client_ids_touched=[row.client_id],
            tool_name="approval_decision",
            tool_args_redacted={"approval_id": row.id, "status": status},
            approval_id=row.id,
            outcome=status,
            model="local-deterministic",
            provider="local",
        )
    )
    db.flush()
    return {"id": row.id, "status": row.status, "sent": False}


@router.post("/api/approvals/{approval_id}/approve")
async def approve(approval_id: str, ctx: tuple[StaffUser, Session] = Depends(require_actor)) -> dict:
    # Every SQLite transaction starts with BEGIN IMMEDIATE, so a lock wait blocks
    # the calling thread. The database steps run in a worker thread: on the event
    # loop, waiting for a lock held by another request would freeze the loop, and a
    # request that needs the loop to finish (and release that lock) never could.
    def decide() -> tuple[dict, bool]:
        result = _decide(approval_id, "approved", ctx)
        _actor, db = ctx
        row = db.get(ApprovalQueue, result["id"])
        dispatch = row is not None and row.action_type in {"reminder", "client_email"}
        if dispatch:
            db.commit()
        return result, dispatch

    result, dispatch = await asyncio.to_thread(decide)
    _actor, db = ctx
    if dispatch:
        preview = await dispatch_approval(db, result["id"])

        def record() -> None:
            fresh = db.get(ApprovalQueue, result["id"])
            if fresh is not None:
                payload = dict(fresh.draft_payload or {})
                payload["sent"] = False
                payload["webhook_preview"] = {
                    "header": preview.get("header"),
                    "timestamp": preview.get("timestamp"),
                    "body": preview.get("body"),
                    "delivered": preview.get("delivered", False),
                    "target": preview.get("target") or "",
                }
                fresh.draft_payload = payload
                result["webhook"] = payload["webhook_preview"]

        await asyncio.to_thread(record)
    return result


@router.post("/api/approvals/{approval_id}/reject")
def reject(approval_id: str, ctx: tuple[StaffUser, Session] = Depends(require_actor)) -> dict:
    return _decide(approval_id, "rejected", ctx)


@router.get("/api/runs")
def list_runs(ctx: tuple[StaffUser, Session] = Depends(require_actor)) -> dict:
    actor, db = ctx
    stmt = select(AgentRun).where(AgentRun.firm_id == actor.firm_id).order_by(AgentRun.started_at.desc()).limit(40)
    if actor.role != "partner":
        stmt = stmt.where(AgentRun.actor_id == actor.id)
    rows = db.scalars(stmt).all()
    return {
        "runs": [
            {
                "id": row.id,
                "route": row.route,
                "status": row.status,
                "question": row.question_redacted,
                "answer": row.answer_redacted,
                "started_at": row.started_at.isoformat() if row.started_at else None,
                "trace": row.trace_json or {},
            }
            for row in rows
        ]
    }


@router.get("/api/audit")
def audit(ctx: tuple[StaffUser, Session] = Depends(require_actor)) -> dict:
    actor, db = ctx
    stmt = select(AuditLog).order_by(AuditLog.id.desc()).limit(40)
    if actor.role != "partner":
        stmt = stmt.where(AuditLog.actor_id == actor.id)
    rows = db.scalars(stmt).all()
    return {
        "audit": [
            {
                "id": row.id,
                "at": row.at.isoformat() if row.at else None,
                "event": row.event,
                "tool_name": row.tool_name,
                "outcome": row.outcome,
                "latency_ms": row.latency_ms,
                "model": row.model,
                "provider": row.provider,
                "approval_id": row.approval_id,
            }
            for row in rows
        ]
    }


@router.get("/api/evals")
def evals(ctx: tuple[StaffUser, Session] = Depends(require_actor)) -> dict:
    del ctx
    path = ROOT / "evals" / "latest_report.json"
    if not path.exists():
        return {"available": False}
    return {"available": True, "report": json.loads(path.read_text(encoding="utf-8"))}


@router.post("/api/demo/reset")
def demo_reset(request: Request, ctx: tuple[StaffUser, Session] = Depends(require_actor)) -> dict:
    _actor, db = ctx
    db.commit()
    reset_database(request.app.state.engine)
    return {"ok": True, "firm": FIRM_NAME}


@router.post("/api/documents")
async def upload_document(
    client_id: str = Form(...),
    file: UploadFile = File(...),
    ctx: tuple[StaffUser, Session] = Depends(require_actor),
) -> dict:
    actor, db = ctx
    allowed = set(allowed_client_ids(db, actor))
    if client_id not in allowed:
        raise HTTPException(status_code=403, detail="That client is outside your assignments.")
    raw = await file.read()
    if len(raw) > 8_000_000:
        raise HTTPException(status_code=413, detail="File is too large.")
    name = (file.filename or "upload.txt").replace("/", "").replace("\\", "")[-180:]

    def work() -> dict:
        # Ingest writes chunks and embeddings; keep that SQLite work off the event loop.
        result = ingest_upload(
            db,
            firm_id=actor.firm_id,
            client_id=client_id,
            file_name=name or "upload.txt",
            raw_bytes=raw,
            uploaded_by="client_portal" if actor.role == "client" else "staff",
        )
        db.add(
            AuditLog(
                at=utcnow(),
                actor_type="client" if actor.role == "client" else "staff",
                actor_id=actor.id,
                event="document.uploaded",
                client_ids_touched=[client_id],
                tool_name="ingest_upload",
                tool_args_redacted={"file_name": name, "client_id": client_id},
                outcome=result.get("ingest_status") or "answered",
                model="local-deterministic",
                provider="local",
            )
        )
        db.flush()
        return result

    return await asyncio.to_thread(work)


def _in_scope(actor: StaffUser, db: Session, client_id: str) -> bool:
    if actor.role == "partner":
        return True
    return client_id in set(allowed_client_ids(db, actor))


@router.get("/api/slots")
def slots(client_id: str, ctx: tuple[StaffUser, Session] = Depends(require_actor)) -> dict:
    actor, db = ctx
    if not _in_scope(actor, db, client_id):
        raise HTTPException(status_code=403, detail="That client is outside your assignments.")
    return {"slots": list_slots(db, client_id)}


@router.post("/api/bookings")
def book(body: BookIn, ctx: tuple[StaffUser, Session] = Depends(require_actor)) -> dict:
    actor, db = ctx
    if not _in_scope(actor, db, body.client_id):
        raise HTTPException(status_code=403, detail="That client is outside your assignments.")
    result = book_slot(db, client_id=body.client_id, slot_id=body.slot_id, actor_id=actor.id)
    if result.get("error"):
        raise HTTPException(status_code=409, detail=result["error"])
    return result


@router.post("/api/quarantine/{item_id}/resolve")
def resolve_quarantine(
    item_id: int,
    body: ResolveIn,
    ctx: tuple[StaffUser, Session] = Depends(require_actor),
) -> dict:
    actor, db = ctx
    if actor.role == "client":
        raise HTTPException(status_code=403, detail="Clients can't resolve quarantine.")
    row = db.get(IngestQuarantine, item_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Quarantine item not found.")
    if not _in_scope(actor, db, row.client_id):
        raise HTTPException(status_code=403, detail="That item is outside your assignments.")
    if row.status != "open":
        raise HTTPException(status_code=409, detail="That item was already resolved.")
    row.status = body.resolution
    row.resolved_by = actor.id
    row.resolved_at = utcnow()
    db.add(
        AuditLog(
            at=utcnow(),
            actor_type="staff",
            actor_id=actor.id,
            event="quarantine." + body.resolution,
            client_ids_touched=[row.client_id],
            tool_name="resolve_quarantine",
            tool_args_redacted={"id": item_id, "resolution": body.resolution},
            outcome=body.resolution,
            model="local-deterministic",
            provider="local",
        )
    )
    db.flush()
    return {"id": row.id, "status": row.status}


@router.post("/api/jobs/deadline-scan")
def deadline_scan(ctx: tuple[StaffUser, Session] = Depends(require_actor)) -> dict:
    actor, db = ctx
    if actor.role == "client":
        raise HTTPException(status_code=403, detail="Client accounts can't run a deadline scan.")
    return scan_deadlines(db, actor)


@router.get("/api/jobs/morning-brief")
def brief(ctx: tuple[StaffUser, Session] = Depends(require_actor)) -> dict:
    actor, db = ctx
    return morning_brief(db, actor)


@router.get("/api/webhooks")
def webhooks(ctx: tuple[StaffUser, Session] = Depends(require_actor)) -> dict:
    actor, db = ctx
    if actor.role == "client":
        return {"events": []}
    allowed = set(allowed_client_ids(db, actor))
    rows = db.scalars(select(WebhookEvent).order_by(WebhookEvent.received_at.desc()).limit(20)).all()
    visible = []
    for row in rows:
        if row.correlation_id and actor.role != "partner":
            approval = db.get(ApprovalQueue, row.correlation_id)
            if approval is not None and approval.client_id not in allowed:
                continue
        visible.append(
            {
                "idempotency_key": row.idempotency_key,
                "source": row.source,
                "valid_signature": row.valid_signature,
                "result": row.result_json,
            }
        )
    return {"events": visible}


@router.post("/webhooks/inspector")
async def inspector(request: Request, db: Session = Depends(get_session)) -> dict:
    raw = await request.body()
    timestamp = request.headers.get("x-timestamp", "")
    signature = request.headers.get("x-signature", "")
    key = request.headers.get("idempotency-key", "") or "anon"

    def work() -> dict:
        # Runs off the event loop so a SQLite lock wait cannot stall other requests.
        secret = secret_value(db, "webhook")
        valid = verify_signature(secret, timestamp, raw, signature)
        if not valid:
            raise HTTPException(status_code=401, detail="Invalid signature.")
        try:
            payload = json.loads(raw.decode() or "{}")
        except json.JSONDecodeError:
            payload = {}
        result = {"ok": True, "idempotency_key": key}
        stored = store_inbound(
            db,
            key=key,
            result=result,
            signature=signature,
            body=raw.decode(errors="replace"),
            valid=True,
            correlation_id=str(payload.get("approval_id") or "") or None,
        )
        return stored["result"]

    return await asyncio.to_thread(work)


@router.post("/mcp")
async def mcp(request: Request, ctx: tuple[StaffUser, Session] = Depends(require_actor)):
    actor, db = ctx
    payload = await request.json()
    db.commit()
    accept = request.headers.get("accept", "")
    staff_id = actor.id
    url = request.app.state.database_url

    def work():
        session = session_factory(url)()
        try:
            bound = session.get(StaffUser, staff_id)
            if bound is None or not bound.is_active:
                return {"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "Unauthorized"}}
            if isinstance(payload, list):
                replies = [handle_rpc(session, bound, item) for item in payload]
                outcome = [item for item in replies if item is not None]
            else:
                outcome = handle_rpc(session, bound, payload)
            session.commit()
            return outcome
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    # The tool call waits on SQLite in a worker thread so the event loop can
    # still accept the other bots and the webhook callback.
    body = await asyncio.to_thread(work)
    if body is None:
        return Response(status_code=202)
    raw = json.dumps(body)
    if "text/event-stream" in accept:
        return Response(content=f"event: message\ndata: {raw}\n\n", media_type="text/event-stream")
    return JSONResponse(body)
