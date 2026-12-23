"""Vercel entrypoint for the public demo.

Serverless instances have a read-only filesystem except /tmp, so the demo keeps
its SQLite database in /tmp and seeds it on every cold start. The demo runs the
deterministic path (no model API key). Seeded ids are deterministic (uuid5), so
a fixed demo session secret lets a bearer token issued by one instance be
accepted by another instance that holds the same seed.
"""

from __future__ import annotations

import os

os.environ.setdefault("FIRMOPS_DATABASE_URL", "sqlite:////tmp/firmops-demo.db")
os.environ.setdefault("LLM_PROVIDER", "deterministic")
os.environ.setdefault("FIRMOPS_SESSION_SECRET", "firmops-public-demo-synthetic-data-only")

from app.main import app  # noqa: E402

__all__ = ["app"]
