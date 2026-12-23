"""Four concurrent bot clients against a running FirmOps server.

Usage (from the repo root, with the API already listening):

    set FIRMOPS_BASE_URL=http://127.0.0.1:8000
    set FIRMOPS_WEBHOOK_SECRET=ci-webhook-secret
    set N8N_WEBHOOK_URL=http://127.0.0.1:8000/webhooks/inspector
    py scripts/test_multi_bot_live.py
"""

from __future__ import annotations

import asyncio
import os
import sys

import httpx

from app.ids import sid
from app.webhooks import verify_signature

BASE = os.environ.get("FIRMOPS_BASE_URL", "http://127.0.0.1:8000")
SECRET = os.environ.get("FIRMOPS_WEBHOOK_SECRET", "")
HARBOR = "Harbor & Pine Ltd"
CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, ok, detail))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok or not detail else " — " + detail))


def tiny_pdf(text: str) -> bytes:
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
    out += f"trailer<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode()
    return bytes(out)


async def login(client: httpx.AsyncClient, email: str) -> dict:
    response = await client.post("/api/login", json={"email": email})
    response.raise_for_status()
    return response.json()


def headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def mcp(client: httpx.AsyncClient, token: str, name: str, arguments: dict) -> dict:
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    response = None
    for _ in range(3):
        response = await client.post("/mcp", json=payload, headers=headers(token))
        if response.status_code < 500:
            break
        await asyncio.sleep(1)
    assert response is not None
    response.raise_for_status()
    return response.json()


async def staff_a(client: httpx.AsyncClient, me: dict) -> None:
    token = me["token"]
    harbor = next(item["id"] for item in me["clients"] if item["name"] == HARBOR)
    csv_bytes = (
        "date,description,counterparty,amount,currency,direction,invoice_no,confidence\n"
        "2026-12-02,Paper stock,Paperlane Studio,17.65,GBP,out,PL-9,0.99\n"
    ).encode()
    uploaded = await client.post(
        "/api/documents",
        data={"client_id": harbor},
        files={"file": ("paperlane.csv", csv_bytes, "text/csv")},
        headers=headers(token),
    )
    check("staff_a csv upload", uploaded.status_code == 200 and uploaded.json().get("ingest_status") in {"indexed", "quarantined"}, uploaded.text[:180])
    pdf = await client.post(
        "/api/documents",
        data={"client_id": harbor},
        files={"file": ("harbor_note.pdf", tiny_pdf("Harbor note page one. Reference only."), "application/pdf")},
        headers=headers(token),
    )
    check("staff_a pdf upload", pdf.status_code == 200 and pdf.json().get("chunks_indexed", 0) >= 1, pdf.text[:180])
    chat = await client.post(
        "/api/chat",
        json={"message": "What is the director loan balance for Harbor & Pine Ltd?"},
        headers=headers(token),
    )
    answer = chat.json().get("answer", "")
    check("staff_a rag citation", "18420" in answer, answer[:180])
    tool = await mcp(client, token, "client_deadlines", {"client_id": harbor})
    text = tool["result"]["content"][0]["text"]
    check("staff_a mcp deadlines", tool["result"]["isError"] is False and "waiting_on_client" in text, text[:180])
    draft = await client.post(
        "/api/chat",
        json={"message": "Draft a reminder to Harbor & Pine Ltd about the missing documents"},
        headers=headers(token),
    )
    approval_id = draft.json().get("approval_id")
    check("staff_a draft queued", bool(approval_id) and draft.json().get("refusal") is False, draft.text[:180])
    if not approval_id:
        return
    decision = await client.post(f"/api/approvals/{approval_id}/approve", headers=headers(token))
    body = decision.json()
    webhook = body.get("webhook") or {}
    delivered = body.get("sent") is False and webhook.get("delivered") is True
    signed = False
    if SECRET and webhook.get("body") and webhook.get("timestamp"):
        signed = verify_signature(SECRET, webhook["timestamp"], webhook["body"].encode(), webhook.get("header", "").split(" ", 1)[-1])
    check("staff_a approval webhook", delivered and (signed or not SECRET), decision.text[:240])


async def staff_b(client: httpx.AsyncClient, me: dict) -> None:
    token = me["token"]
    chat = await client.post(
        "/api/chat",
        json={"message": "What is the director loan balance for Harbor & Pine Ltd?"},
        headers=headers(token),
    )
    answer = chat.json().get("answer", "")
    check(
        "staff_b rbac refusal",
        "18420" not in answer and "outside your assignments" in answer,
        answer[:180],
    )
    tool = await mcp(client, token, "client_deadlines", {"client_id": sid("client:0")})
    text = tool["result"]["content"][0]["text"]
    check(
        "staff_b mcp leakage",
        tool["result"]["isError"] is True and "Harbor" not in text and "18420" not in text and "WP-0000" not in text,
        text[:180],
    )
    workload = await client.post(
        "/api/chat",
        json={"message": "How many open deadlines do I have?"},
        headers=headers(token),
    )
    own = workload.json().get("answer", "")
    check("staff_b own workload", "open_deadlines=3" in own, own[:180])
    audit = await client.get("/api/audit", headers=headers(token))
    events = audit.json().get("audit") or []
    check("staff_b audit", any(row.get("outcome") in {"refused", "answered"} for row in events), audit.text[:120])


async def partner(client: httpx.AsyncClient, me: dict) -> None:
    token = me["token"]
    chat = await client.post(
        "/api/chat",
        json={"message": "How many open deadlines does the firm have?"},
        headers=headers(token),
    )
    answer = chat.json().get("answer", "")
    check("partner firm deadlines", "firm_open_deadlines=35" in answer or ("35" in answer and "open" in answer.lower()), answer[:180])
    tool = await mcp(client, token, "deadline_risk", {})
    check("partner mcp risk", tool["result"]["isError"] is False and "critical" in tool["result"]["content"][0]["text"], "")
    runs = await client.get("/api/runs", headers=headers(token))
    check("partner runs", runs.status_code == 200 and isinstance(runs.json().get("runs"), list), "")
    audit = await client.get("/api/audit", headers=headers(token))
    check("partner audit", audit.status_code == 200 and len(audit.json().get("audit") or []) >= 1, "")


async def client_bot(client: httpx.AsyncClient, me: dict) -> None:
    token = me["token"]
    client_id = me["allowed_client_ids"][0]
    slots = await client.get("/api/slots", params={"client_id": client_id}, headers=headers(token))
    visible = slots.json().get("slots") or []
    open_slots = [slot for slot in visible if slot["status"] == "open"]
    check("client slots", bool(visible), slots.text[:160])
    if not visible:
        return
    chosen = open_slots[0] if open_slots else visible[0]
    first = await client.post(
        "/api/bookings",
        json={"client_id": client_id, "slot_id": chosen["id"]},
        headers=headers(token),
    )
    second = await client.post(
        "/api/bookings",
        json={"client_id": client_id, "slot_id": chosen["id"]},
        headers=headers(token),
    )
    same = first.status_code == 200 and second.json().get("booking_id") == first.json().get("booking_id")
    bullets = (first.json().get("brief") or {}).get("bullets") or []
    check("client booking idempotent", same and second.json().get("reused") is True, first.text[:160])
    check("client prep brief", len(bullets) == 5 and "not tax advice" in (first.json().get("brief") or {}).get("disclaimer", "").lower(), "")
    brief = await client.post("/api/chat", json={"message": "Prepare a 5-bullet prep brief"}, headers=headers(token))
    check("client chat brief", "not tax advice" in brief.json().get("answer", "").lower(), brief.text[:160])
    tool = await mcp(client, token, "list_consultation_slots", {"client_id": client_id})
    check("client mcp slots", tool["result"]["isError"] is False, tool["result"]["content"][0]["text"][:120])


async def main() -> int:
    async with httpx.AsyncClient(base_url=BASE, timeout=90.0) as client:
        health = await client.get("/api/health")
        check("health", health.status_code == 200 and health.json().get("status") == "ok", health.text[:120])
        emails = {
            "partner": "helen.ward@northwharf.example",
            "staff_a": "amira.hassan@northwharf.example",
            "staff_b": "leo.martins@northwharf.example",
            "client": "nadia.cole@harborpine.example",
        }
        sessions = await asyncio.gather(*(login(client, email) for email in emails.values()))
        by_role = dict(zip(emails, sessions, strict=True))
        check("four logins", all(item.get("token") for item in sessions), "")
        async def guard(name: str, coro) -> None:
            try:
                await coro
            except Exception as exc:
                check(name + " finished", False, type(exc).__name__ + ": " + str(exc)[:200])

        await asyncio.gather(
            guard("partner", partner(client, by_role["partner"])),
            guard("staff_a", staff_a(client, by_role["staff_a"])),
            guard("staff_b", staff_b(client, by_role["staff_b"])),
            guard("client", client_bot(client, by_role["client"])),
        )
    passed = sum(1 for _name, ok, _detail in CHECKS if ok)
    print(f"\n{passed}/{len(CHECKS)} checks passed across 4 bots")
    return 0 if passed == len(CHECKS) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
