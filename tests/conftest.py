import os

os.environ.setdefault("LLM_PROVIDER", "deterministic")
os.environ.setdefault("FIRMOPS_LLM_PROVIDER", "local")
os.environ.setdefault("EMBEDDING_PROVIDER", "local_hash")
os.environ.setdefault("FIRMOPS_EMBEDDING_PROVIDER", "local")
os.environ.pop("N8N_WEBHOOK_URL", None)

import pytest

from app.config import Settings, ensure_utc
from app.db import dispose_engine, init_database, session_factory

ensure_utc()


@pytest.fixture()
def db(tmp_path):
    url = f"sqlite:///{tmp_path}/firm.db"
    init_database(url, seed=True)
    session = session_factory(url)()
    try:
        yield session
    finally:
        session.close()
        dispose_engine(url)


@pytest.fixture()
def api(tmp_path):
    from fastapi.testclient import TestClient

    from app.main import create_app

    url = f"sqlite:///{tmp_path}/api.db"
    application = create_app(Settings(database_url=url))
    with TestClient(application) as client:
        yield client
    dispose_engine(url)
