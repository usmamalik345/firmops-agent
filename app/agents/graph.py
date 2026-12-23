"""Supervisor graph: guard, redact, injection check, route, specialist, ground, approve, audit."""

from __future__ import annotations

import contextvars
import hashlib
import logging
import operator
import time
import uuid
from typing import Annotated, TypedDict

from langgraph.graph import END, StateGraph
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.agents.policy import Decision, decide, named_in_text
from app.agents.sql_intent import answer_sql
from app.agents.tool_loop import try_sql_tools
from app.analytics import missing_documents
from app.llm import maybe_phrase
from app.models import AgentRun, ApprovalQueue, AuditLog, Client, ClientAssignment, StaffUser
from app.retrieval.hybrid import search_client_documents
from app.security import (
    allowed_client_ids,
    filter_client_names,
    injection_hits,
    redact_text,
    utcnow,
    wrap_untrusted,
)
from app.telemetry import tracer

logger = logging.getLogger("firmops")
_SESSION: contextvars.ContextVar[Session] = contextvars.ContextVar("firmops_session")
_GRAPH = None

UNSUPPORTED = (
    "I couldn't find support for that in the documents you're allowed to see. I won't guess."
)


class AgentState(TypedDict, total=False):
    message: str
    actor_id: str
    firm_id: str
    actor_role: str
    actor_name: str
    actor_type: str
    allowed_client_ids: list[str]
    injection_flag: bool
    injection_reasons: list[str]
    route: str
    route_reason: str
    refusal: bool
    answer: str
    deterministic_answer: str
    tool_name: str
    tool_args: dict
    tool_payload: dict
    citations: list[dict]
    client_ids: list[str]
    draft: dict
    approval_id: str | None
    grounded: bool
    fallback: bool
    model: str
    provider: str
    run_id: str
    started_perf: float
    nodes: Annotated[list[dict], operator.add]


def _db() -> Session:
    return _SESSION.get()


def _span(name: str, started: float, **detail: object) -> dict:
    return {
        "name": name,
        "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        "detail": detail,
    }


def _clients(session: Session, firm_id: str) -> list[tuple[str, str]]:
    rows = session.execute(select(Client.id, Client.legal_name).where(Client.firm_id == firm_id))
    return [(row.id, row.legal_name) for row in rows]


def auth_node(state: AgentState) -> dict:
    started = time.perf_counter()
    with tracer().start_as_current_span("auth_rbac_guard"):
        session = _db()
        actor = session.get(StaffUser, state["actor_id"])
        if actor is None or not actor.is_active:
            return {
                "route": "refuse",
                "route_reason": "auth",
                "refusal": True,
                "answer": "I couldn't verify that session.",
                "deterministic_answer": "I couldn't verify that session.",
                "allowed_client_ids": [],
                "nodes": [_span("auth_rbac_guard", started, ok=False)],
            }
        allowed = allowed_client_ids(session, actor)
        run_id = str(uuid.uuid4())
        session.add(
            AgentRun(
                id=run_id,
                firm_id=actor.firm_id,
                actor_type="client" if actor.role == "client" else "staff",
                actor_id=actor.id,
                intent=None,
                allowed_client_ids=allowed,
                status="running",
                started_at=utcnow(),
                question_redacted=redact_text(state.get("message", "")),
                answer_redacted="",
                trace_json={},
            )
        )
        session.flush()
        return {
            "firm_id": actor.firm_id,
            "actor_role": actor.role,
            "actor_name": actor.full_name,
            "actor_type": "client" if actor.role == "client" else "staff",
            "allowed_client_ids": allowed,
            "run_id": run_id,
            "started_perf": state.get("started_perf") or time.perf_counter(),
            "nodes": [_span("auth_rbac_guard", started, allowed=len(allowed), role=actor.role)],
        }


def pii_node(state: AgentState) -> dict:
    started = time.perf_counter()
    with tracer().start_as_current_span("pii_redaction"):
        redacted = redact_text(state.get("message", ""))
        return {
            "message": redacted,
            "nodes": [_span("pii_redaction", started, changed=redacted != state.get("message", ""))],
        }


def injection_node(state: AgentState) -> dict:
    started = time.perf_counter()
    with tracer().start_as_current_span("prompt_injection_check"):
        hits = injection_hits(state.get("message", ""))
        return {
            "injection_flag": bool(hits),
            "injection_reasons": hits,
            "nodes": [_span("prompt_injection_check", started, flagged=bool(hits))],
        }


def policy_node(state: AgentState) -> dict:
    started = time.perf_counter()
    with tracer().start_as_current_span("policy_routing"):
        if state.get("route") == "refuse" and state.get("route_reason") == "auth":
            return {"nodes": [_span("policy_routing", started, route="refuse")]}
        clients = _clients(_db(), state["firm_id"])
        decision = decide(
            state.get("message", ""),
            role=state.get("actor_role", ""),
            allowed_ids=set(state.get("allowed_client_ids") or []),
            clients=clients,
            injection=bool(state.get("injection_flag")),
        )
        if decision.route != "refuse" and decision.reason == "ok":
            from app.llm import get_llm

            llm = get_llm()
            choose = getattr(llm, "choose_route", None)
            if getattr(llm, "provider", "local") != "local" and choose is not None:
                try:
                    picked = choose(state.get("message", ""))
                except Exception:
                    picked = None
                if picked in {"rag", "sql", "ops"}:
                    decision = Decision(picked, "llm")
        update: dict = {
            "route": decision.route,
            "route_reason": decision.reason,
            "nodes": [_span("policy_routing", started, route=decision.route, reason=decision.reason)],
        }
        if decision.route == "refuse":
            update["answer"] = decision.answer
            update["deterministic_answer"] = decision.answer
            update["refusal"] = True
            update["tool_name"] = "none"
        return update


def rag_node(state: AgentState) -> dict:
    started = time.perf_counter()
    with tracer().start_as_current_span("document_specialist"):
        hits = search_client_documents(
            _db(),
            firm_id=state["firm_id"],
            allowed_client_ids=list(state.get("allowed_client_ids") or []),
            query=state.get("message", ""),
            mode="hybrid_rerank",
            limit=5,
        )
        wrapped = [
            wrap_untrusted(hit.content, source="document_chunk", page=hit.page) for hit in hits[:3]
        ]
        citations = [hit.citation() for hit in hits]
        if not hits or hits[0].score <= 0 or hits[0].snippet in {"", "[instruction-like text removed]"}:
            answer = UNSUPPORTED
            refusal = True
        else:
            top = hits[0]
            page = "n/a" if top.page is None else str(top.page)
            answer = f"From {top.file_name} (page {page}): {top.snippet}"
            refusal = "[instruction-like text removed]" in top.snippet and top.snippet.strip() == "[instruction-like text removed]"
            if refusal:
                answer = UNSUPPORTED
        return {
            "answer": answer,
            "deterministic_answer": answer,
            "refusal": refusal,
            "tool_name": "search_client_documents",
            "tool_args": {"query": state.get("message", ""), "limit": 5},
            "tool_payload": {"untrusted": wrapped, "hit_count": len(hits)},
            "citations": citations,
            "client_ids": list(dict.fromkeys(hit.client_id for hit in hits)),
            "nodes": [_span("document_specialist", started, hits=len(hits))],
        }


def sql_node(state: AgentState) -> dict:
    started = time.perf_counter()
    with tracer().start_as_current_span("sql_specialist"):
        actor = _db().get(StaffUser, state["actor_id"])
        assert actor is not None
        result = try_sql_tools(
            _db(),
            actor,
            list(state.get("allowed_client_ids") or []),
            state.get("message", ""),
        )
        if result is None:
            result = answer_sql(
                _db(),
                actor=actor,
                allowed_ids=list(state.get("allowed_client_ids") or []),
                message=state.get("message", ""),
            )
        return {
            "answer": result["answer"],
            "deterministic_answer": result["answer"],
            "refusal": result["refusal"],
            "tool_name": result["tool_name"],
            "tool_args": result["tool_args"],
            "tool_payload": result["payload"],
            "citations": [],
            "client_ids": result["client_ids"],
            "route": "refuse" if result["refusal"] else "sql",
            "nodes": [_span("sql_specialist", started, tool=result["tool_name"])],
        }


def ops_node(state: AgentState) -> dict:
    started = time.perf_counter()
    with tracer().start_as_current_span("client_ops_specialist"):
        session = _db()
        clients = _clients(session, state["firm_id"])
        allowed = set(state.get("allowed_client_ids") or [])
        if state.get("route_reason") == "booking":
            from app.booking import booking_turn

            actor = session.get(StaffUser, state["actor_id"])
            assert actor is not None
            result = booking_turn(
                session,
                actor=actor,
                allowed_ids=allowed,
                message=state.get("message", ""),
                clients=clients,
            )
            result["nodes"] = [_span("client_ops_specialist", started, tool=result.get("tool_name"))]
            return result
        named = [(cid, name) for cid, name in named_in_text(state.get("message", ""), clients) if cid in allowed]
        if len(named) != 1:
            answer = "Name the one client you want a follow-up for. I have not queued anything."
            return {
                "answer": answer,
                "deterministic_answer": answer,
                "refusal": True,
                "tool_name": "draft_client_update",
                "draft": {},
                "nodes": [_span("client_ops_specialist", started, queued=False)],
            }
        cid, name = named[0]
        missing = missing_documents(session, [cid])
        lines = [f"- {row['doc_type']} ({row['period_label']})" for row in missing] or [
            "- No documents are currently marked missing."
        ]
        body = (
            f"Hello,\n\nThis is a draft from Northwharf Ledger LLP about {name}.\n"
            "We are still waiting on:\n"
            + "\n".join(lines)
            + "\n\nPlease send these when you can.\n"
        )
        owner_id = session.scalar(
            select(ClientAssignment.staff_id).where(
                ClientAssignment.client_id == cid,
                ClientAssignment.assignment_role == "owner",
            )
        )
        draft = {
            "client_id": cid,
            "assigned_staff_id": owner_id or state["actor_id"],
            "action_type": "reminder",
            "subject": f"Documents still needed — {name}",
            "body": body,
            "legal_name": name,
        }
        answer = (
            f"I drafted a follow-up for {name} and placed it in the approval queue. "
            "It has not been sent."
        )
        return {
            "answer": answer,
            "deterministic_answer": answer,
            "refusal": False,
            "tool_name": "draft_client_update",
            "tool_args": {"client_id": cid, "action_type": "reminder"},
            "tool_payload": {"missing_count": len(missing)},
            "client_ids": [cid],
            "citations": [],
            "draft": draft,
            "nodes": [_span("client_ops_specialist", started, queued=True)],
        }


def _numbers(text: str) -> set[str]:
    import re

    return set(re.findall(r"\d+(?:\.\d+)?", text or ""))


def _grounded(answer: str, source: str) -> bool:
    allowed = _numbers(source)
    expanded = set(allowed)
    for number in list(allowed):
        if "." not in number:
            expanded.add(f"{number}.0")
            expanded.add(f"{number}.00")
        elif number.endswith(".00"):
            expanded.add(number[:-3])
            expanded.add(number[:-1])
        elif number.endswith(".0"):
            expanded.add(number[:-2])
    for number in _numbers(answer):
        if number in expanded:
            continue
        stripped = number.lstrip("0") or "0"
        if stripped in expanded:
            continue
        if "." not in number:
            try:
                if str(int(number)) in expanded:
                    continue
            except ValueError:
                return False
        return False
    return True


def phrase_node(state: AgentState) -> dict:
    started = time.perf_counter()
    with tracer().start_as_current_span("phrase"):
        phrased, model, provider, fallback = maybe_phrase(state.get("deterministic_answer") or state.get("answer") or "")
        return {
            "answer": phrased,
            "model": model,
            "provider": provider,
            "fallback": fallback,
            "nodes": [_span("phrase", started, provider=provider, fallback=fallback)],
        }


def groundedness_node(state: AgentState) -> dict:
    started = time.perf_counter()
    with tracer().start_as_current_span("groundedness_check"):
        import json

        source = "\n".join(
            [
                state.get("message", ""),
                state.get("deterministic_answer", ""),
                json.dumps(state.get("tool_payload") or {}, default=str),
                "\n".join(item.get("snippet", "") for item in state.get("citations") or []),
                "\n".join(str(item.get("page", "")) for item in state.get("citations") or []),
            ]
        )
        answer = state.get("answer") or ""
        deterministic = state.get("deterministic_answer") or answer
        ok = _grounded(answer, source)
        fallback = bool(state.get("fallback"))
        if not ok:
            answer = deterministic
            fallback = True
            ok = _grounded(answer, source)
        return {
            "answer": answer,
            "grounded": ok,
            "fallback": fallback,
            "nodes": [_span("groundedness_check", started, grounded=ok)],
        }


def output_filter_node(state: AgentState) -> dict:
    started = time.perf_counter()
    with tracer().start_as_current_span("output_filter"):
        session = _db()
        clients = _clients(session, state.get("firm_id", ""))
        allowed = set(state.get("allowed_client_ids") or [])
        allowed_names = {name for cid, name in clients if cid in allowed}
        answer, blocked = filter_client_names(
            state.get("answer") or "",
            allowed_names=allowed_names,
            message=state.get("message") or "",
            all_names=[name for _, name in clients],
        )
        citations = []
        for item in state.get("citations") or []:
            if item.get("client_id") in allowed:
                citations.append(item)
            else:
                blocked = True
        if blocked and not citations and state.get("route") != "refuse":
            answer = (
                "I can't show that answer because it mentioned a client outside your access. "
                "The attempt was written to the audit log."
            )
        return {
            "answer": answer,
            "citations": citations,
            "refusal": bool(state.get("refusal") or blocked),
            "nodes": [_span("output_filter", started, blocked=blocked)],
        }


def approval_node(state: AgentState) -> dict:
    started = time.perf_counter()
    with tracer().start_as_current_span("human_approval_gate"):
        draft = state.get("draft") or {}
        if not draft or state.get("refusal"):
            return {
                "approval_id": None,
                "nodes": [_span("human_approval_gate", started, queued=False)],
            }
        session = _db()
        idem = hashlib.sha256(
            f"{draft['client_id']}|{draft['action_type']}|{draft['body']}".encode()
        ).hexdigest()
        existing = session.scalar(select(ApprovalQueue).where(ApprovalQueue.idempotency_key == idem))
        if existing is None:
            existing = ApprovalQueue(
                id=str(uuid.uuid4()),
                agent_run_id=state.get("run_id"),
                client_id=draft["client_id"],
                assigned_staff_id=draft["assigned_staff_id"],
                action_type=draft["action_type"],
                draft_payload={
                    "subject": draft["subject"],
                    "body": draft["body"],
                    "channel": "email",
                    "legal_name": draft["legal_name"],
                    "sent": False,
                },
                status="pending",
                idempotency_key=idem,
            )
            try:
                with session.begin_nested():
                    session.add(existing)
                    session.flush()
            except IntegrityError:
                existing = session.scalar(select(ApprovalQueue).where(ApprovalQueue.idempotency_key == idem))
        return {
            "approval_id": existing.id,
            "nodes": [_span("human_approval_gate", started, queued=True, status="pending")],
        }


def _redact_args(args: dict | None) -> dict:
    redacted = {}
    for key, value in (args or {}).items():
        if isinstance(value, str):
            redacted[key] = redact_text(value)
        elif isinstance(value, list) and len(value) > 12:
            redacted[key] = {"count": len(value)}
        else:
            redacted[key] = value
    return redacted


def audit_node(state: AgentState) -> dict:
    started = time.perf_counter()
    with tracer().start_as_current_span("audit_logger"):
        session = _db()
        answer = redact_text(state.get("answer") or "")
        refusal = bool(state.get("refusal"))
        if state.get("approval_id"):
            outcome = "queued"
        elif state.get("fallback"):
            outcome = "fallback"
        elif refusal:
            outcome = "refused"
        else:
            outcome = "answered"
        latency = int((time.perf_counter() - float(state.get("started_perf") or started)) * 1000)
        model = state.get("model") or "local-deterministic"
        provider = state.get("provider") or "local"
        input_tokens = max(1, len(state.get("message") or "") // 4)
        output_tokens = max(1, len(answer) // 4)
        prices = {
            "openai": (0.15, 0.60),
            "groq": (0.05, 0.08),
            "gemini": (0.10, 0.40),
            "local": (0.0, 0.0),
        }
        pin, pout = prices.get(provider, (0.0, 0.0))
        cost = (input_tokens * pin + output_tokens * pout) / 1_000_000
        nodes = list(state.get("nodes") or []) + [_span("audit_logger", started, outcome=outcome)]
        trace = {
            "nodes": nodes,
            "route": state.get("route"),
            "route_reason": state.get("route_reason"),
            "tool_name": state.get("tool_name"),
            "model": model,
            "provider": provider,
            "fallback": bool(state.get("fallback")),
            "grounded": bool(state.get("grounded", True)),
            "injection_flag": bool(state.get("injection_flag")),
            "outcome": outcome,
            "tool_args": _redact_args(state.get("tool_args")),
            "cost_usd": round(cost, 6),
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
        }
        run = session.get(AgentRun, state.get("run_id"))
        if run is not None:
            run.status = "completed"
            run.finished_at = utcnow()
            run.intent = state.get("route")
            run.route = state.get("route")
            run.answer_redacted = answer
            run.question_redacted = redact_text(state.get("message") or "")
            run.trace_json = trace
        session.add(
            AuditLog(
                at=utcnow(),
                agent_run_id=state.get("run_id"),
                actor_type=state.get("actor_type"),
                actor_id=state.get("actor_id"),
                event="agent.run." + outcome,
                client_ids_touched=list(state.get("client_ids") or []),
                chunk_ids=[item.get("chunk_id") for item in state.get("citations") or []],
                tool_name=state.get("tool_name"),
                tool_args_redacted=_redact_args(state.get("tool_args")),
                model=model,
                provider=provider,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_usd=cost,
                latency_ms=latency,
                approval_id=state.get("approval_id"),
                outcome=outcome,
            )
        )
        session.flush()
        return {"answer": answer, "nodes": [_span("audit_logger", started, outcome=outcome)]}


def _route_after_policy(state: AgentState) -> str:
    route = state.get("route") or "refuse"
    if route not in {"refuse", "rag", "sql", "ops"}:
        return "refuse"
    return route


def build_graph():
    graph = StateGraph(AgentState)
    graph.add_node("auth_rbac_guard", auth_node)
    graph.add_node("pii_redaction", pii_node)
    graph.add_node("prompt_injection_check", injection_node)
    graph.add_node("policy_routing", policy_node)
    graph.add_node("document_specialist", rag_node)
    graph.add_node("sql_specialist", sql_node)
    graph.add_node("client_ops_specialist", ops_node)
    graph.add_node("phrase", phrase_node)
    graph.add_node("groundedness_check", groundedness_node)
    graph.add_node("output_filter", output_filter_node)
    graph.add_node("human_approval_gate", approval_node)
    graph.add_node("audit_logger", audit_node)
    graph.set_entry_point("auth_rbac_guard")
    graph.add_edge("auth_rbac_guard", "pii_redaction")
    graph.add_edge("pii_redaction", "prompt_injection_check")
    graph.add_edge("prompt_injection_check", "policy_routing")
    graph.add_conditional_edges(
        "policy_routing",
        _route_after_policy,
        {
            "refuse": "output_filter",
            "rag": "document_specialist",
            "sql": "sql_specialist",
            "ops": "client_ops_specialist",
        },
    )
    for name in ("document_specialist", "sql_specialist", "client_ops_specialist"):
        graph.add_edge(name, "phrase")
    graph.add_edge("phrase", "groundedness_check")
    graph.add_edge("groundedness_check", "output_filter")
    graph.add_edge("output_filter", "human_approval_gate")
    graph.add_edge("human_approval_gate", "audit_logger")
    graph.add_edge("audit_logger", END)
    return graph.compile()


def compiled():
    global _GRAPH
    if _GRAPH is None:
        _GRAPH = build_graph()
    return _GRAPH


def run_agent(session: Session, *, actor_id: str, message: str) -> dict:
    token = _SESSION.set(session)
    started = time.perf_counter()
    try:
        from app.rls import activate

        actor = session.get(StaffUser, actor_id)
        if actor is not None:
            activate(session, actor)
        with tracer().start_as_current_span("firmops.run"):
            result = compiled().invoke(
                {
                    "message": message,
                    "actor_id": actor_id,
                    "started_perf": started,
                    "nodes": [],
                    "citations": [],
                    "draft": {},
                    "refusal": False,
                    "fallback": False,
                    "injection_flag": False,
                    "model": "local-deterministic",
                    "provider": "local",
                }
            )
        session.commit()
    except Exception:
        logger.error("agent run failed: %s", "AgentError")
        session.rollback()
        try:
            session.add(
                AuditLog(
                    at=utcnow(),
                    actor_id=actor_id,
                    actor_type="staff",
                    event="agent.run.error",
                    model="local-deterministic",
                    provider="local",
                    outcome="error",
                    latency_ms=int((time.perf_counter() - started) * 1000),
                    tool_args_redacted={},
                )
            )
            session.commit()
        except Exception:
            session.rollback()
        return {
            "answer": "This needs a staff review. The run was logged.",
            "route": "refuse",
            "refusal": True,
            "citations": [],
            "run_id": None,
            "approval_id": None,
            "tool_name": "none",
            "nodes": [],
        }
    finally:
        _SESSION.reset(token)
    nodes = result.get("nodes") or []
    return {
        "answer": result.get("answer") or "",
        "route": result.get("route"),
        "route_reason": result.get("route_reason"),
        "refusal": bool(result.get("refusal")),
        "citations": [
            {
                "doc_id": item.get("doc_id"),
                "page": item.get("page"),
                "snippet": item.get("snippet"),
                "file_name": item.get("file_name"),
                "score": item.get("score"),
            }
            for item in result.get("citations") or []
            if (item.get("snippet") or "").strip() != "[instruction-like text removed]"
        ],
        "run_id": result.get("run_id"),
        "approval_id": result.get("approval_id"),
        "tool_name": result.get("tool_name"),
        "nodes": [{"name": node["name"], "latency_ms": node["latency_ms"]} for node in nodes],
        "outcome": (result.get("nodes") or [{}])[-1].get("detail", {}).get("outcome"),
    }
