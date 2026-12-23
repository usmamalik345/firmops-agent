"""v2: email login, MCP scope, booking, PDF text, HMAC delivery, RLS predicate."""

from __future__ import annotations

import io
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
from sqlalchemy import select

from app.agents.tool_loop import try_sql_tools
from app.api import _TOKENS
from app.ids import sid
from app.jobs import scan_deadlines
from app.llm import GROQ_FALLBACK, GROQ_PRIMARY, get_llm
from app.mcp_stdio import read_message, write_message
from app.models import Deadline, StaffUser
from app.rls import rls_allows
from app.security import allowed_client_ids


def _auth(api, persona: str) -> dict:
    token = api.post("/api/session", json={"persona": persona}).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def _pdf(text: str) -> bytes:
    stream = f"BT /F1 12 Tf 36 80 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 144] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>"
        ),
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{index} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode()
    )
    return bytes(out)


def test_email_login_and_signed_token(api):
    denied = api.post("/api/login", json={"email": "nobody@northwharf.example"})
    assert denied.status_code == 401
    body = api.post("/api/login", json={"email": "Amira.Hassan@northwharf.example"}).json()
    assert body["email"] == "amira.hassan@northwharf.example"
    _TOKENS.clear()
    me = api.get("/api/me", headers={"Authorization": "Bearer " + body["token"]})
    assert me.status_code == 200
    assert me.json()["name"] == "Amira Hassan"


def test_explicit_deterministic_beats_a_groq_key(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "deterministic")
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    assert get_llm().provider == "local"


def test_groq_selected_when_no_provider_and_key_present(monkeypatch):
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("FIRMOPS_LLM_PROVIDER", raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    llm = get_llm()
    assert llm.provider == "groq"
    assert llm.name == GROQ_PRIMARY


def test_groq_model_falls_back(monkeypatch):
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("FIRMOPS_LLM_PROVIDER", raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    seen: list[str] = []

    def fake_post(url, json=None, headers=None, timeout=None):
        seen.append(json["model"])
        if len(seen) == 1:
            raise httpx.HTTPError("primary failed")

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"choices": [{"message": {"content": "kept"}}]}

        return Response()

    monkeypatch.setattr(httpx, "post", fake_post)
    assert get_llm().phrase("kept", "kept") == "kept"
    assert seen == [GROQ_PRIMARY, GROQ_FALLBACK]


def test_tool_call_cannot_widen_scope(db, monkeypatch):
    class Fake:
        provider = "groq"
        name = "fake"

        def complete_tools(self, system, user, tools):
            return {"name": "client_spend", "arguments": {"client_id": sid("client:0")}}

    monkeypatch.setattr("app.agents.tool_loop.get_llm", lambda: Fake())
    actor = db.scalar(select(StaffUser).where(StaffUser.email == "leo.martins@northwharf.example"))
    result = try_sql_tools(db, actor, allowed_client_ids(db, actor), "money out")
    assert result["refusal"] is True
    assert "2869.50" not in result["answer"]
    assert "18420" not in result["answer"]


def test_repeat_draft_after_approval_is_reused(api):
    headers = _auth(api, "staff_a")
    message = {"message": "Draft a reminder to Harbor & Pine Ltd about the missing documents"}
    first = api.post("/api/chat", json=message, headers=headers).json()
    assert first["approval_id"]
    approved = api.post(f"/api/approvals/{first['approval_id']}/approve", headers=headers)
    assert approved.status_code == 200
    second = api.post("/api/chat", json=message, headers=headers)
    assert second.status_code == 200
    assert second.json()["approval_id"] == first["approval_id"]
    assert second.json()["answer"].endswith("It has not been sent.") or "not been sent" in second.json()["answer"]


def test_booking_is_idempotent_and_brief_has_five_bullets(api):
    headers = _auth(api, "client")
    me = api.get("/api/me", headers=headers).json()
    client_id = me["allowed_client_ids"][0]
    slots = api.get("/api/slots", params={"client_id": client_id}, headers=headers).json()["slots"]
    open_slots = [slot for slot in slots if slot["status"] == "open"]
    assert open_slots
    first = api.post("/api/bookings", json={"client_id": client_id, "slot_id": open_slots[0]["id"]}, headers=headers)
    second = api.post("/api/bookings", json={"client_id": client_id, "slot_id": open_slots[0]["id"]}, headers=headers)
    assert first.status_code == 200
    assert second.json()["booking_id"] == first.json()["booking_id"]
    assert second.json()["reused"] is True
    assert len(first.json()["brief"]["bullets"]) == 5
    chat = api.post("/api/chat", json={"message": "Prepare a 5-bullet prep brief"}, headers=headers)
    assert chat.status_code == 200
    assert "not tax advice" in chat.json()["answer"].lower()
    outsider = _auth(api, "staff_b")
    denied = api.get("/api/slots", params={"client_id": client_id}, headers=outsider)
    assert denied.status_code == 403


def test_mcp_blocks_cross_staff_reads(api):
    harbor = sid("client:0")
    staff_b = _auth(api, "staff_b")
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "client_deadlines", "arguments": {"client_id": harbor}},
    }
    denied = api.post("/mcp", json=call, headers={**staff_b, "Accept": "application/json"})
    body = denied.json()["result"]
    text = body["content"][0]["text"]
    assert body["isError"] is True
    assert "Harbor" not in text
    assert "18420" not in text
    assert "WP-0000" not in text
    staff_a = _auth(api, "staff_a")
    allowed = api.post("/mcp", json=call, headers=staff_a)
    assert allowed.json()["result"]["isError"] is False
    assert "waiting_on_client" in allowed.json()["result"]["content"][0]["text"]
    anonymous = api.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert anonymous.status_code == 401


def test_pdf_text_is_indexed_and_garbage_still_fails(api):
    headers = _auth(api, "staff_a")
    me = api.get("/api/me", headers=headers).json()
    harbor = next(item["id"] for item in me["clients"] if item["name"] == "Harbor & Pine Ltd")
    good = api.post(
        "/api/documents",
        data={"client_id": harbor},
        files={"file": ("harbor_note.pdf", _pdf("Harbor note page one. Reference only."), "application/pdf")},
        headers=headers,
    )
    assert good.status_code == 200
    assert good.json()["ingest_status"] == "indexed"
    assert good.json()["chunks_indexed"] >= 1
    bad = api.post(
        "/api/documents",
        data={"client_id": harbor},
        files={"file": ("notes.pdf", b"%PDF-1.4 not a real file", "application/pdf")},
        headers=headers,
    )
    assert bad.status_code == 200
    assert bad.json()["ingest_status"] == "failed"


def test_quarantine_resolve_and_deadline_scan(api, db):
    headers = _auth(api, "staff_a")
    overview = api.get("/api/overview", headers=headers).json()
    item = overview["quarantine"][0]
    resolved = api.post(
        f"/api/quarantine/{item['id']}/resolve",
        json={"resolution": "resolved"},
        headers=headers,
    )
    assert resolved.status_code == 200
    assert resolved.json()["status"] == "resolved"
    again = api.post(
        f"/api/quarantine/{item['id']}/resolve",
        json={"resolution": "dismissed"},
        headers=headers,
    )
    assert again.status_code == 409
    partner = db.scalar(select(StaffUser).where(StaffUser.email == "helen.ward@northwharf.example"))
    before = [(row.id, str(row.statutory_due)) for row in db.scalars(select(Deadline)).all()]
    first = scan_deadlines(db, partner)
    second = scan_deadlines(db, partner)
    after = [(row.id, str(row.statutory_due)) for row in db.scalars(select(Deadline)).all()]
    assert first["dates_unchanged"] is True
    assert before == after
    assert first["drafted"] >= 1
    assert second["drafted"] == 0
    assert second["reused"] >= 1


def test_approve_posts_a_signed_webhook(api, monkeypatch):
    received: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            received["body"] = self.rfile.read(length)
            received["signature"] = self.headers.get("X-Signature")
            received["timestamp"] = self.headers.get("X-Timestamp")
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, fmt, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("N8N_WEBHOOK_URL", f"http://127.0.0.1:{server.server_address[1]}/hook")
    monkeypatch.setenv("FIRMOPS_WEBHOOK_SECRET", "unit-test-hmac")
    try:
        headers = _auth(api, "staff_a")
        chat = api.post(
            "/api/chat",
            json={"message": "Draft a reminder to Harbor & Pine Ltd about the missing documents"},
            headers=headers,
        )
        approval_id = chat.json()["approval_id"]
        assert approval_id
        decision = api.post(f"/api/approvals/{approval_id}/approve", headers=headers)
        assert decision.status_code == 200
        body = decision.json()
        assert body["sent"] is False
        assert body["status"] == "approved"
        assert body["webhook"]["delivered"] is True
        assert body["webhook"]["header"].startswith("X-Signature: sha256=")
        assert received["body"]
        from app.webhooks import verify_signature

        assert verify_signature(
            "unit-test-hmac",
            received["timestamp"],
            received["body"],
            received["signature"],
        )
    finally:
        server.shutdown()


def test_stdio_framing_round_trip():
    buffer = io.BytesIO()
    write_message(buffer, {"jsonrpc": "2.0", "id": 7, "method": "tools/list"})
    buffer.seek(0)
    message = read_message(buffer)
    assert message["id"] == 7
    assert message["method"] == "tools/list"


def test_rls_policy_matches_the_sql_file():
    from pathlib import Path

    sql = Path("sql/rls.sql").read_text(encoding="utf-8")
    assert "ENABLE ROW LEVEL SECURITY" in sql
    assert "FORCE ROW LEVEL SECURITY" in sql
    assert "firmops.allowed_client_ids" in sql
    harbor = sid("client:0")
    other = sid("client:1")
    assert rls_allows(role="staff", allowed_client_ids=[harbor], client_id=harbor)
    assert not rls_allows(role="staff", allowed_client_ids=[other], client_id=harbor)
    assert rls_allows(role="partner", allowed_client_ids=[], client_id=harbor)
    assert rls_allows(role="bypass", allowed_client_ids=[], client_id=other)
