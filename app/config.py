"""Runtime settings. External providers stay off unless an env var selects them."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_ENV_LOADED = False


def load_local_env() -> None:
    """Load a gitignored .env without overriding variables already set in the process."""
    global _ENV_LOADED
    if _ENV_LOADED:
        return
    _ENV_LOADED = True
    path = ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


@dataclass
class Settings:
    database_url: str = "sqlite:///data/firmops.db"
    embedding_provider: str = "local"
    rerank_provider: str = "local"
    llm_provider: str = "local"
    llm_model: str = ""
    embedding_model: str = ""
    data_key: str = ""
    request_limit_per_minute: int = 120
    host: str = "0.0.0.0"
    port: int = 8000


def get_settings(**overrides: object) -> Settings:
    load_local_env()
    raw = {
        "database_url": os.environ.get("FIRMOPS_DATABASE_URL", "sqlite:///data/firmops.db"),
        "embedding_provider": os.environ.get("FIRMOPS_EMBEDDING_PROVIDER", "local"),
        "rerank_provider": os.environ.get("FIRMOPS_RERANK_PROVIDER", "local"),
        "llm_provider": os.environ.get("FIRMOPS_LLM_PROVIDER", "local"),
        "llm_model": os.environ.get("FIRMOPS_LLM_MODEL", ""),
        "embedding_model": os.environ.get("FIRMOPS_EMBEDDING_MODEL", ""),
        "data_key": os.environ.get("FIRMOPS_DATA_KEY", ""),
        "request_limit_per_minute": int(os.environ.get("FIRMOPS_REQUEST_LIMIT_PER_MINUTE", "120")),
        "host": os.environ.get("FIRMOPS_HOST", "0.0.0.0"),
        "port": int(os.environ.get("FIRMOPS_PORT", "8000")),
    }
    raw.update(overrides)
    return Settings(**raw)  # type: ignore[arg-type]


def resolve_sqlite_url(url: str) -> str:
    prefix = "sqlite:///"
    if not url.startswith(prefix) or url.startswith("sqlite:////"):
        return url
    path = Path(url[len(prefix) :])
    if not path.is_absolute():
        path = (ROOT / path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    return prefix + path.as_posix()


def ensure_utc() -> None:
    os.environ["TZ"] = "UTC"
    try:
        import time

        if hasattr(time, "tzset"):
            time.tzset()
    except Exception:
        return
