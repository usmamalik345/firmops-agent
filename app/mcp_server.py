"""Read-only MCP tools. Scope comes from the signed token, never from the arguments."""

from __future__ import annotations

import json
import time

from sqlalchemy.orm import Session

from app.analytics import (
    deadline_risk,
    document_status,
    duplicate_payments,
    missing_documents,
    staff_workload,
)
from app.booking import list_slots
from app.models import AuditLog, StaffUser
from app.rls import activate
from app.security import allowed_client_ids, utcnow

PROTOCOL = "2024-11-05"

TOOLS = [
    {
        "name": "client_document_status",
        "description": "Document request status for one assigned client.",
        "inputSchema": {
            "type": "object",
            "properties": {"client_id": {"type": "string"}},
            "required": ["client_id"],
        },
    },
    {
        "name": "client_deadlines",
        "description": "Deadline rows for one assigned client.",
        "inputSchema": {
            "type": "object",
            "properties": {"client_id": {"type": "string"}},
            "required": ["client_id"],
        },
    },
    {
        "name": "missing_documents",
        "description": "Missing documents inside the caller scope.",
        "inputSchema": {"type": "object", "properties": {"client_id": {"type": "string"}}},
    },
    {
        "name": "staff_workload",
        "description": "Workload for the caller, or the whole firm when the caller is a partner.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "deadline_risk",
        "description": "Deadline risk inside the caller scope.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "duplicate_payments",
        "description": "Possible duplicate payments inside the caller scope.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_consultation_slots",
        "description": "Open consultation slots for an assigned client's accountant.",
        "inputSchema": {
            "type": "object",
            "properties": {"client_id": {"type": "string"}},
            "required": ["client_id"],
        },
    },
]
TOOL_NAMES = {tool["name"] for tool in TOOLS}
REFUSAL = "That client is outside your assignments. I did not retrieve their records."


def _dump(payload: object) -> str:
    return json.dumps(payload, default=str)


def _audit(session: Session, actor: StaffUser, name: str, args: dict, outcome: str, started: float) -> None:
    session.add(
        AuditLog(
            at=utcnow(),
            actor_type="mcp",
            actor_id=actor.id,
            event="mcp.tool." + outcome,
            client_ids_touched=[args["client_id"]] if args.get("client_id") else [],
            tool_name=name[:64],
            tool_args_redacted={key: value for key, value in args.items() if key in {"client_id"}},
            outcome=outcome,
            latency_ms=int((time.perf_counter() - started) * 1000),
            model="local-deterministic",
            provider="local",
        )
    )
    session.flush()


def _scoped_client(allowed: set[str], arguments: dict) -> str | None:
    client_id = str(arguments.get("client_id") or "")
    if not client_id or client_id not in allowed:
        return None
    return client_id


def call_tool(session: Session, actor: StaffUser, name: str, arguments: dict | None) -> dict:
    started = time.perf_counter()
    activate(session, actor)
    arguments = arguments or {}
    allowed = set(allowed_client_ids(session, actor))
    if name not in TOOL_NAMES:
        text = "Unknown tool."
        _audit(session, actor, name or "unknown", {}, "refused", started)
        return {"text": text, "is_error": True}
    if actor.role == "client" and name in {"staff_workload", "deadline_risk", "duplicate_payments"}:
        text = "That question is outside a client account."
        _audit(session, actor, name, {}, "refused", started)
        return {"text": text, "is_error": True}
    needs_client = name in {"client_document_status", "client_deadlines", "list_consultation_slots"}
    client_id = None
    if needs_client or arguments.get("client_id"):
        client_id = _scoped_client(allowed, arguments)
        if arguments.get("client_id") and client_id is None:
            _audit(session, actor, name, {"client_id": str(arguments.get("client_id"))}, "refused", started)
            return {"text": REFUSAL, "is_error": True}
        if needs_client and client_id is None:
            _audit(session, actor, name, {}, "refused", started)
            return {"text": "Name a client_id in your assignments.", "is_error": True}
    if name == "client_document_status":
        payload = document_status(session, client_id or "")
    elif name == "client_deadlines":
        from app.analytics import deadlines_for_client

        payload = deadlines_for_client(session, client_id or "")
    elif name == "missing_documents":
        payload = missing_documents(session, list(allowed), client_id=client_id)
    elif name == "staff_workload":
        if actor.role == "partner":
            payload = staff_workload(session)
        else:
            payload = staff_workload(session, staff_id=actor.id)
    elif name == "deadline_risk":
        payload = deadline_risk(session, list(allowed))
    elif name == "duplicate_payments":
        payload = duplicate_payments(session, list(allowed))
    else:
        payload = list_slots(session, client_id or "")
    text = _dump(payload)
    _audit(session, actor, name, {"client_id": client_id} if client_id else {}, "answered", started)
    return {"text": text, "is_error": False}


def handle_rpc(session: Session, actor: StaffUser, message: dict) -> dict | None:
    method = message.get("method")
    request_id = message.get("id")
    if method == "notifications/initialized":
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": PROTOCOL,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "firmops", "version": "2.0.0"},
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = message.get("params") or {}
        outcome = call_tool(session, actor, params.get("name") or "", params.get("arguments") or {})
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "content": [{"type": "text", "text": outcome["text"]}],
                "isError": outcome["is_error"],
            },
        }
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32601, "message": "Method not found"},
    }
