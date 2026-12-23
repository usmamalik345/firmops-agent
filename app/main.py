"""FirmOps Agent web app."""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse, Response

from app import __version__
from app.api import router
from app.config import ensure_utc, get_settings
from app.db import get_engine, init_database, session_factory
from app.telemetry import setup_telemetry

log = logging.getLogger("firmops")


def create_app(settings=None) -> FastAPI:
    ensure_utc()
    setup_telemetry()
    settings = settings or get_settings()
    init_database(settings.database_url, seed=True)
    app = FastAPI(title="FirmOps Agent", version=__version__)
    app.state.settings = settings
    app.state.database_url = settings.database_url
    app.state.engine = get_engine(settings.database_url)
    app.state.Session = session_factory(settings.database_url)
    app.include_router(router)

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(Path(__file__).resolve().parent / "ui" / "index.html")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        return Response(status_code=204)

    @app.exception_handler(HTTPException)
    async def http_error(_request, exc: HTTPException) -> JSONResponse:
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

    @app.exception_handler(Exception)
    async def unhandled(_request, exc: Exception) -> JSONResponse:
        log.error("request failed: %s", type(exc).__name__)
        return JSONResponse({"error": "Something went wrong."}, status_code=500)

    return app


app = create_app()


def main() -> None:
    import uvicorn

    settings = get_settings()
    uvicorn.run("app.main:app", host=settings.host, port=settings.port, reload=False)
