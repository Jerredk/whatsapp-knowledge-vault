"""Webhook authentication, deduplication, and media download."""

import asyncio
import hashlib
import hmac
import json
from collections.abc import AsyncIterator

import httpx
import pytest

from app.exceptions import ExternalServiceError
from app.schemas import IncomingMessageEvent
from app.whatsapp_client import WhatsAppClient

_SECRET = "app-secret"
_ALLOWED = "15551234567"


def _sign(body: bytes, secret: str = _SECRET) -> dict[str, str]:
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return {"X-Hub-Signature-256": f"sha256={digest}"}


def _text_message(message_id: str, sender: str, text: str = "hello") -> bytes:
    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messages": [
                                {
                                    "from": sender,
                                    "id": message_id,
                                    "timestamp": "1710000000",
                                    "type": "text",
                                    "text": {"body": text},
                                }
                            ]
                        }
                    }
                ]
            }
        ],
    }
    return json.dumps(payload).encode()


async def test_webhook_verification_accepts_challenge(client: httpx.AsyncClient) -> None:
    response = await client.get(
        "/webhook",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "verify-token",
            "hub.challenge": "challenge-token",
        },
    )
    assert response.status_code == 200
    assert response.text == "challenge-token"


async def test_webhook_verification_rejects_token(client: httpx.AsyncClient) -> None:
    response = await client.get(
        "/webhook",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "wrong-token",
            "hub.challenge": "challenge-token",
        },
    )
    assert response.status_code == 403


async def test_webhook_accepts_valid_signature(client: httpx.AsyncClient, monkeypatch) -> None:
    queued: list[str] = []

    async def record(event: IncomingMessageEvent) -> None:
        queued.append(event.message_id)

    monkeypatch.setattr("app.main.process_incoming_message", record)
    body = _text_message("wamid.ok", _ALLOWED, "note")
    response = await client.post("/webhook", content=body, headers=_sign(body))
    assert response.status_code == 200
    assert response.json() == {"status": "accepted"}
    assert queued == ["wamid.ok"]


async def test_webhook_rejects_missing_or_tampered_signature(client: httpx.AsyncClient) -> None:
    body = _text_message("wamid.signed", _ALLOWED)
    missing = await client.post("/webhook", content=body)
    tampered = await client.post(
        "/webhook",
        content=body + b" ",
        headers=_sign(body),
    )
    assert missing.status_code == 401
    assert tampered.status_code == 401


async def test_webhook_ignores_other_senders(client: httpx.AsyncClient, monkeypatch) -> None:
    queued: list[str] = []

    async def record(event: IncomingMessageEvent) -> None:
        queued.append(event.message_id)

    monkeypatch.setattr("app.main.process_incoming_message", record)
    body = _text_message("wamid.other", "19995550123")
    response = await client.post("/webhook", content=body, headers=_sign(body))
    assert response.status_code == 200
    assert queued == []


async def test_duplicate_message_enqueues_once(client: httpx.AsyncClient, monkeypatch) -> None:
    queued: list[str] = []

    async def record(event: IncomingMessageEvent) -> None:
        queued.append(event.message_id)

    monkeypatch.setattr("app.main.process_incoming_message", record)
    body = _text_message("wamid.once", _ALLOWED)
    headers = _sign(body)

    async def post() -> httpx.Response:
        return await client.post("/webhook", content=body, headers=headers)

    first, second = await asyncio.gather(post(), post())
    assert first.status_code == 200
    assert second.status_code == 200
    assert queued == ["wamid.once"]


async def test_status_updates_are_ignored(client: httpx.AsyncClient, monkeypatch) -> None:
    queued: list[str] = []

    async def record(event: IncomingMessageEvent) -> None:
        queued.append(event.message_id)

    monkeypatch.setattr("app.main.process_incoming_message", record)
    body = json.dumps(
        {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "statuses": [
                                    {"id": "wamid.status", "status": "delivered"},
                                    {"id": "wamid.status", "status": "read"},
                                ]
                            }
                        }
                    ]
                }
            ]
        }
    ).encode()
    response = await client.post("/webhook", content=body, headers=_sign(body))
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert queued == []


async def test_batched_messages_are_queued(client: httpx.AsyncClient, monkeypatch) -> None:
    queued: list[str] = []

    async def record(event: IncomingMessageEvent) -> None:
        queued.append(event.message_id)

    monkeypatch.setattr("app.main.process_incoming_message", record)
    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messages": [
                                {
                                    "from": _ALLOWED,
                                    "id": "wamid.batch-1",
                                    "timestamp": "1710000000",
                                    "type": "text",
                                    "text": {"body": "one"},
                                },
                                {
                                    "from": _ALLOWED,
                                    "id": "wamid.batch-2",
                                    "timestamp": "1710000001",
                                    "type": "image",
                                    "image": {"id": "media-9", "caption": "page"},
                                },
                            ]
                        }
                    }
                ]
            }
        ]
    }
    body = json.dumps(payload).encode()
    response = await client.post("/webhook", content=body, headers=_sign(body))
    assert response.status_code == 200
    assert response.json() == {"status": "accepted"}
    assert queued == ["wamid.batch-1", "wamid.batch-2"]


async def test_download_media_rejects_oversized_file() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v21.0/media-big":
            return httpx.Response(
                200,
                json={"url": "https://cdn.example/big.jpg", "mime_type": "image/jpeg"},
            )
        return httpx.Response(200, content=b"x", headers={"content-length": str(16 * 1024 * 1024)})

    whatsapp = WhatsAppClient(
        "access-token",
        "phone-number-id",
        transport=httpx.MockTransport(handler),
        backoff_seconds=0,
    )
    try:
        with pytest.raises(ExternalServiceError, match="size limit"):
            await whatsapp.download_media("media-big")
    finally:
        await whatsapp.aclose()


async def test_message_without_id_is_queued_once(client: httpx.AsyncClient, monkeypatch) -> None:
    queued: list[str] = []

    async def record(event: IncomingMessageEvent) -> None:
        queued.append(event.message_id)

    monkeypatch.setattr("app.main.process_incoming_message", record)
    body = json.dumps(
        {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "messages": [
                                    {
                                        "from": _ALLOWED,
                                        "timestamp": "1710000000",
                                        "type": "text",
                                        "text": {"body": "no id"},
                                    }
                                ]
                            }
                        }
                    ]
                }
            ]
        }
    ).encode()
    headers = _sign(body)
    first = await client.post("/webhook", content=body, headers=headers)
    second = await client.post("/webhook", content=body, headers=headers)
    assert first.status_code == 200
    assert first.json() == {"status": "accepted"}
    assert second.json() == {"status": "ok"}
    assert len(queued) == 1
    assert queued[0].startswith("missing:")


async def test_failed_processing_releases_the_claim(client: httpx.AsyncClient, monkeypatch) -> None:
    monkeypatch.setattr("app.main.deliver_backoff_seconds", 0)
    calls = 0

    async def boom(event: IncomingMessageEvent) -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError(event.message_id)

    monkeypatch.setattr("app.main._deliver_incoming_message", boom)
    body = _text_message("wamid.fail", _ALLOWED)
    headers = _sign(body)
    first = await client.post("/webhook", content=body, headers=headers)
    second = await client.post("/webhook", content=body, headers=headers)
    assert first.status_code == 200
    assert first.json() == {"status": "accepted"}
    assert second.status_code == 200
    assert second.json() == {"status": "accepted"}
    assert calls == 6


async def test_restart_drops_unfinished_claims(tmp_path) -> None:
    from app.database import close_database, connect_database

    path = tmp_path / "restart.db"
    connection = await connect_database(str(path))
    await connection.execute(
        "INSERT INTO processed_messages (message_id, processed_at, status) VALUES (?, ?, ?)",
        ("wamid.done", "t", "done"),
    )
    await connection.execute(
        "INSERT INTO processed_messages (message_id, processed_at, status) VALUES (?, ?, ?)",
        ("wamid.pending", "t", "pending"),
    )
    await connection.commit()
    await close_database()
    connection = await connect_database(str(path))
    try:
        cursor = await connection.execute(
            "SELECT message_id FROM processed_messages ORDER BY message_id"
        )
        rows = [row[0] for row in await cursor.fetchall()]
    finally:
        await close_database()
    assert rows == ["wamid.done"]


async def test_send_text_does_not_retry_server_error() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500, text="unavailable")

    whatsapp = WhatsAppClient(
        "access-token",
        "phone-number-id",
        transport=httpx.MockTransport(handler),
        backoff_seconds=0,
    )
    try:
        with pytest.raises(ExternalServiceError, match="HTTP 500"):
            await whatsapp.send_text_message(_ALLOWED, "hello")
    finally:
        await whatsapp.aclose()
    assert calls == 1


async def test_send_text_retries_rate_limit() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, text="slow")
        return httpx.Response(200, json={"messages": [{"id": "wamid.out"}]})

    whatsapp = WhatsAppClient(
        "access-token",
        "phone-number-id",
        transport=httpx.MockTransport(handler),
        backoff_seconds=0,
    )
    try:
        await whatsapp.send_text_message(_ALLOWED, "hello")
    finally:
        await whatsapp.aclose()
    assert calls == 2


async def test_download_media_retries_connect_timeout() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectTimeout("timed out")
        if request.url.path == "/v21.0/media-1":
            return httpx.Response(
                200,
                json={"url": "https://cdn.example/file.jpg", "mime_type": "image/jpeg"},
            )
        return httpx.Response(200, content=b"jpeg-bytes")

    whatsapp = WhatsAppClient(
        "access-token",
        "phone-number-id",
        transport=httpx.MockTransport(handler),
        backoff_seconds=0,
    )
    try:
        body, mime_type = await whatsapp.download_media("media-1")
    finally:
        await whatsapp.aclose()
    assert body == b"jpeg-bytes"
    assert mime_type == "image/jpeg"
    assert calls == 3


async def test_download_media_stops_reading_past_the_limit() -> None:
    class _Chunks(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"12345"
            yield b"67890"

        async def aclose(self) -> None:
            return None

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v21.0/media-stream":
            return httpx.Response(
                200,
                json={
                    "url": "https://cdn.example/stream.bin",
                    "mime_type": "application/octet-stream",
                },
            )
        return httpx.Response(200, stream=_Chunks())

    whatsapp = WhatsAppClient(
        "access-token",
        "phone-number-id",
        transport=httpx.MockTransport(handler),
        backoff_seconds=0,
        max_media_bytes=8,
    )
    try:
        with pytest.raises(ExternalServiceError, match="size limit"):
            await whatsapp.download_media("media-stream")
    finally:
        await whatsapp.aclose()


async def test_download_media_uses_graph_then_cdn() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer access-token"
        if request.url.path == "/v21.0/media-1":
            return httpx.Response(
                200,
                json={"url": "https://cdn.example/file.jpg", "mime_type": "image/jpeg"},
            )
        if str(request.url) == "https://cdn.example/file.jpg":
            return httpx.Response(200, content=b"jpeg-bytes")
        return httpx.Response(404, text="missing")

    whatsapp = WhatsAppClient(
        "access-token",
        "phone-number-id",
        transport=httpx.MockTransport(handler),
        backoff_seconds=0,
    )
    try:
        body, mime_type = await whatsapp.download_media("media-1")
    finally:
        await whatsapp.aclose()
    assert body == b"jpeg-bytes"
    assert mime_type == "image/jpeg"
