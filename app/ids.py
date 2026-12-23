"""Stable ids for synthetic rows so tests and the demo do not depend on insert order."""

from __future__ import annotations

import uuid

NS = uuid.UUID("6f0c1a2e-7b34-4c1d-9a55-0c1f2a3b4d5e")


def sid(key: str) -> str:
    return str(uuid.uuid5(NS, "firmops:" + key))
