"""stdio MCP transport for Claude Desktop. Content-Length framing, bearer from the environment.

    python -m app.mcp_stdio
"""

from __future__ import annotations

import json
import os
import sys

from app.config import ensure_utc, load_local_env
from app.db import init_database, session_scope
from app.mcp_server import handle_rpc
from app.models import StaffUser
from app.tokens import read_token


def read_message(stream) -> dict | None:
    headers: dict[str, str] = {}
    while True:
        line = stream.readline()
        if not line:
            return None
        if line in (b"\r\n", b"\n"):
            break
        decoded = line.decode("utf-8", errors="replace")
        if ":" not in decoded:
            continue
        key, value = decoded.split(":", 1)
        headers[key.strip().lower()] = value.strip()
    length = int(headers.get("content-length") or "0")
    if length <= 0:
        return None
    body = stream.read(length)
    if not body:
        return None
    return json.loads(body.decode("utf-8"))


def write_message(stream, payload: dict) -> None:
    body = json.dumps(payload).encode("utf-8")
    stream.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    stream.flush()


def main() -> None:
    ensure_utc()
    load_local_env()
    url = os.environ.get("FIRMOPS_DATABASE_URL", "sqlite:///data/firmops.db")
    init_database(url, seed=True)
    token = os.environ.get("FIRMOPS_MCP_TOKEN", "")
    while True:
        message = read_message(sys.stdin.buffer)
        if message is None:
            return
        with session_scope(url) as session:
            staff_id = read_token(session, token) if token else None
            actor = session.get(StaffUser, staff_id) if staff_id else None
            if actor is None or not actor.is_active:
                response = {
                    "jsonrpc": "2.0",
                    "id": message.get("id"),
                    "error": {"code": -32001, "message": "Unauthorized"},
                }
            else:
                response = handle_rpc(session, actor, message)
        if response is not None:
            write_message(sys.stdout.buffer, response)


if __name__ == "__main__":
    main()
