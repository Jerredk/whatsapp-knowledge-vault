"""FastAPI application entrypoint."""

import asyncio
import importlib
import json
import logging
import os
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import aiosqlite
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from app.config import get_settings, normalize_phone_number
from app.database import (
    close_database,
    connect_database,
    is_duplicate_message,
    mark_message_done,
    release_message,
)
from app.exceptions import ConfigurationError, ExternalServiceError
from app.schemas import IncomingMessageEvent
from app.sheets import build_sheets_client
from app.sheets_service import ensure_headers
from app.webhook import parse_incoming_messages, secrets_equal, signature_is_valid
from app.whatsapp_client import WhatsAppClient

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
    app.state.whatsapp = None
    db = await connect_database(settings.sqlite_db_path)
    app.state.db = db
    whatsapp = WhatsAppClient(
        access_token=settings.whatsapp_access_token.get_secret_value(),
        phone_number_id=settings.whatsapp_phone_number_id,
    )
    app.state.whatsapp = whatsapp
    try:
        try:
            info = settings.google_service_account_info()
            app.state.sheets = await asyncio.to_thread(build_sheets_client, info)
            if os.environ.get("TESTING", "").strip().lower() != "true":
                await ensure_headers()
        except ValueError as exc:
            logger.exception("Google Sheets client could not be built")
            raise ConfigurationError(str(exc)) from exc
        except ConfigurationError:
            logger.exception("Google Sheets client could not be built")
            raise
        except ExternalServiceError:
            logger.exception(
                "Google Sheets rejected startup. Share the spreadsheet with the "
                "service account client_email as an Editor."
            )
            raise
        logger.info(
            "startup complete timezone=%s session_ttl_hours=%s",
            settings.user_timezone,
            settings.session_ttl_hours,
        )
        yield
    finally:
        await whatsapp.aclose()
        await close_database()
        app.state.db = None
        app.state.sheets = None
        app.state.whatsapp = None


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


_DELIVER_ATTEMPTS = 3
deliver_backoff_seconds = 0.5


async def process_incoming_message(event: IncomingMessageEvent) -> None:
    """Run queued work. Release the dedupe claim when every attempt fails."""
    for attempt in range(_DELIVER_ATTEMPTS):
        try:
            await _deliver_incoming_message(event)
        except Exception:
            logger.exception("message processing failed message_id=%s", event.message_id)
            if attempt + 1 == _DELIVER_ATTEMPTS:
                await release_message(event.message_id)
                return
            await asyncio.sleep(deliver_backoff_seconds * (2**attempt))
            continue
        await mark_message_done(event.message_id)
        return


async def _deliver_incoming_message(event: IncomingMessageEvent) -> None:
    """Hand a queued message to the orchestrator after the webhook has returned."""
    if importlib.util.find_spec("app.orchestrator") is None:
        logger.info(
            "message accepted message_id=%s type=%s",
            event.message_id,
            event.message_type,
        )
        return
    module = importlib.import_module("app.orchestrator")
    handler = getattr(module, "process_incoming_message", None)
    if handler is None:
        logger.info(
            "message accepted message_id=%s type=%s",
            event.message_id,
            event.message_type,
        )
        return
    await handler(event)


@app.get("/webhook", response_class=PlainTextResponse)
async def verify_webhook(
    hub_mode: str | None = Query(default=None, alias="hub.mode"),
    hub_verify_token: str | None = Query(default=None, alias="hub.verify_token"),
    hub_challenge: str | None = Query(default=None, alias="hub.challenge"),
) -> PlainTextResponse:
    """Confirm the Meta webhook subscription."""
    settings = app.state.settings
    expected = settings.whatsapp_verify_token.get_secret_value()
    token_matches = secrets_equal(hub_verify_token, expected)
    if hub_mode == "subscribe" and hub_challenge is not None and token_matches:
        return PlainTextResponse(content=hub_challenge, status_code=200)
    raise HTTPException(status_code=403, detail="Webhook verification failed")


@app.post("/webhook")
async def receive_webhook(request: Request, background_tasks: BackgroundTasks) -> dict[str, str]:
    """Authenticate the payload, dedupe, and queue work before any external call."""
    body = await request.body()
    settings = request.app.state.settings
    secret = settings.whatsapp_app_secret.get_secret_value()
    if not signature_is_valid(body, request.headers.get("x-hub-signature-256"), secret):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")
    queued = False
    for event in parse_incoming_messages(body):
        try:
            sender = normalize_phone_number(event.sender_phone)
        except ValueError:
            logger.warning("webhook sender is not allowlisted")
            continue
        if sender != settings.normalized_allowed_phone:
            logger.warning("webhook sender is not allowlisted")
            continue
        if await is_duplicate_message(event.message_id):
            continue
        background_tasks.add_task(process_incoming_message, event)
        queued = True
    if queued:
        return {"status": "accepted"}
    return {"status": "ok"}
