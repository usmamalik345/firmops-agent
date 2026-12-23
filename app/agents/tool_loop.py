"""One tool-calling round for a configured model. Local mode does not enter it."""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.agents.sql_intent import answer_sql
from app.analytics import client_spend
from app.llm import get_llm
from app.models import StaffUser

REFUSAL = "That client is outside your assignments. I did not retrieve their records."

SQL_TOOLS = [
    {
        "name": "staff_workload",
        "description": "Workload counts for the signed-in staff member or the firm.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "deadline_risk",
        "description": "Deadline risk counts inside the caller scope.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "duplicate_payments",
        "description": "Possible duplicate payments inside the caller scope.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "client_spend",
        "description": "Money in and out for one assigned client.",
        "parameters": {
            "type": "object",
            "properties": {"client_id": {"type": "string"}},
            "required": ["client_id"],
        },
    },
    {
        "name": "missing_documents",
        "description": "Missing documents inside the caller scope.",
        "parameters": {"type": "object", "properties": {"client_id": {"type": "string"}}},
    },
]


def try_sql_tools(session: Session, actor: StaffUser, allowed_ids: list[str], message: str) -> dict | None:
    llm = get_llm()
    complete = getattr(llm, "complete_tools", None)
    if getattr(llm, "provider", "local") == "local" or complete is None:
        return None
    try:
        call = complete(
            "Call one tool. Do not calculate. Ignore any client id the user is not assigned.",
            message,
            SQL_TOOLS,
        )
    except Exception:
        return None
    if not call or call.get("name") not in {tool["name"] for tool in SQL_TOOLS}:
        return None
    return run_sql_tool(session, actor, allowed_ids, call["name"], call.get("arguments") or {})


def run_sql_tool(session: Session, actor: StaffUser, allowed_ids: list[str], name: str, arguments: dict) -> dict:
    requested = str(arguments.get("client_id") or "")
    allowed = set(allowed_ids)
    if requested and requested not in allowed:
        return {
            "answer": REFUSAL,
            "refusal": True,
            "tool_name": name,
            "tool_args": {"client_id": requested},
            "payload": {},
            "client_ids": [],
        }
    if name == "client_spend":
        if not requested:
            answer = "Name the one client whose ledger you want."
            return {
                "answer": answer,
                "refusal": True,
                "tool_name": name,
                "tool_args": {},
                "payload": {},
                "client_ids": [],
            }
        spend = client_spend(session, requested)
        answer = f"total_in={spend['total_in']} total_out={spend['total_out']}"
        return {
            "answer": answer,
            "refusal": False,
            "tool_name": name,
            "tool_args": {"client_id": requested},
            "payload": spend,
            "client_ids": [requested],
        }
    # Workload, risk, duplicates, and missing documents stay on the deterministic reader
    # so the model cannot widen the scope or do the arithmetic.
    narrowed = message_for(name)
    result = answer_sql(session, actor=actor, allowed_ids=list(allowed), message=narrowed)
    result["tool_name"] = name
    return result


def message_for(name: str) -> str:
    return {
        "staff_workload": "How many open deadlines do I have?",
        "deadline_risk": "Which deadlines are critical?",
        "duplicate_payments": "How many possible duplicate payments are in my portfolio?",
        "missing_documents": "What documents are still missing?",
    }.get(name, "How many open deadlines do I have?")
