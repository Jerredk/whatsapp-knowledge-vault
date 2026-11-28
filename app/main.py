"""FastAPI application entrypoint."""

import asyncio
import json
import logging
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import aiosqlite
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from app.config import get_settings
from app.exceptions import ConfigurationError
from app.sheets import build_sheets_client
from app.state import ensure_sqlite_parent

logger = logging.getLogger("whatsapp_notetaker")


class JsonFormatter(logging.Formatter):
    """One JSON object per log line, without request or secret fields."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "time": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


_LOGGING_CONFIGURED = False


def configure_logging() -> None:
    """Attach a JSON handler to this app's logger without touching uvicorn's handlers."""
    global _LOGGING_CONFIGURED
    if _LOGGING_CONFIGURED:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    logger.propagate = False
    _LOGGING_CONFIGURED = True


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Validate settings, open SQLite, and build the Sheets client."""
    try:
        settings = get_settings()
    except ConfigurationError:
        logger.exception("Startup configuration is invalid")
        raise
    app.state.settings = settings
    app.state.db = None
    app.state.sheets = None
    db_path = ensure_sqlite_parent(settings.sqlite_db_path)
    db = await aiosqlite.connect(db_path)
    app.state.db = db
    try:
        try:
            info = settings.google_service_account_info()
            app.state.sheets = await asyncio.to_thread(build_sheets_client, info)
        except ValueError as exc:
            logger.exception("Google Sheets client could not be built")
            raise ConfigurationError(str(exc)) from exc
        except ConfigurationError:
            logger.exception("Google Sheets client could not be built")
            raise
        logger.info(
            "startup complete timezone=%s session_ttl_hours=%s",
            settings.user_timezone,
            settings.session_ttl_hours,
        )
        yield
    finally:
        await db.close()
        app.state.db = None
        app.state.sheets = None


configure_logging()
app = FastAPI(title="whatsapp-notetaker", lifespan=lifespan)


@app.get("/health")
async def health() -> dict[str, str]:
    """Liveness probe. It does not call SQLite or Google."""
    return {"status": "ok"}


@app.get("/ready", response_model=None)
async def ready() -> JSONResponse:
    """Readiness probe. It checks that SQLite and the Sheets client are attached."""
    db = getattr(app.state, "db", None)
    sheets = getattr(app.state, "sheets", None)
    if db is None or sheets is None:
        return JSONResponse(status_code=503, content={"status": "not_ready"})
    try:
        await db.execute("SELECT 1")
    except (sqlite3.Error, aiosqlite.Error):
        return JSONResponse(status_code=503, content={"status": "not_ready"})
    return JSONResponse(status_code=200, content={"status": "ok"})
