"""WhatsApp Cloud API client. Webhook handlers must not call this before returning."""

import asyncio
import random
from typing import Any

import httpx

from app.exceptions import ExternalServiceError

_GRAPH_VERSION = "v21.0"
_GRAPH_ROOT = f"https://graph.facebook.com/{_GRAPH_VERSION}"
_MAX_MEDIA_BYTES = 15 * 1024 * 1024
_RETRY_STATUS = 429
_DEFAULT_ATTEMPTS = 5


def _announced_size(content_length: str | None) -> int | None:
    if content_length is None:
        return None
    try:
        return int(content_length)
    except ValueError:
        return None


class WhatsAppClient:
    """Graph API client. Idempotent reads retry; a text send does not retry after 5xx."""

    def __init__(
        self,
        access_token: str,
        phone_number_id: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        max_attempts: int = _DEFAULT_ATTEMPTS,
        backoff_seconds: float = 0.5,
        max_media_bytes: int = _MAX_MEDIA_BYTES,
    ) -> None:
        self._phone_number_id = phone_number_id
        self._max_attempts = max_attempts
        self._backoff_seconds = backoff_seconds
        self._max_media_bytes = max_media_bytes
        self._client = httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(30.0, connect=10.0),
            headers={"Authorization": f"Bearer {access_token}"},
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def send_text_message(self, to_phone: str, text: str) -> None:
        """Send one text reply. A 5xx response is not retried."""
        response = await self._request(
            "POST",
            f"{_GRAPH_ROOT}/{self._phone_number_id}/messages",
            idempotent=False,
            json={
                "messaging_product": "whatsapp",
                "to": to_phone,
                "type": "text",
                "text": {"body": text},
            },
        )
        if not response.is_success:
            raise self._error(response)

    async def download_media(self, media_id: str) -> tuple[bytes, str]:
        """Fetch media metadata, then the binary, stopping at the size limit."""
        meta = await self._request("GET", f"{_GRAPH_ROOT}/{media_id}", idempotent=True)
        if not meta.is_success:
            raise self._error(meta)
        payload: Any = meta.json()
        if not isinstance(payload, dict):
            raise ExternalServiceError("WhatsApp media metadata was not a JSON object.")
        url = payload.get("url")
        mime_type = payload.get("mime_type")
        if not isinstance(url, str) or not url:
            raise ExternalServiceError("WhatsApp media metadata did not include a download URL.")
        if not isinstance(mime_type, str) or not mime_type:
            mime_type = "application/octet-stream"
        download = await self._request("GET", url, idempotent=True)
        if not download.is_success:
            raise self._error(download)
        body = await self._read_limited(download)
        return body, mime_type

    async def _read_limited(self, response: httpx.Response) -> bytes:
        announced = _announced_size(response.headers.get("content-length"))
        if announced is not None and announced > self._max_media_bytes:
            await response.aclose()
            raise ExternalServiceError("WhatsApp media exceeds the size limit.")
        chunks: list[bytes] = []
        total = 0
        async for chunk in response.aiter_bytes():
            total += len(chunk)
            if total > self._max_media_bytes:
                await response.aclose()
                raise ExternalServiceError("WhatsApp media exceeds the size limit.")
            chunks.append(chunk)
        return b"".join(chunks)

    async def _request(
        self,
        method: str,
        url: str,
        *,
        idempotent: bool,
        **kwargs: Any,
    ) -> httpx.Response:
        response: httpx.Response | None = None
        last_error: httpx.TransportError | None = None
        for attempt in range(self._max_attempts):
            try:
                response = await self._client.request(method, url, **kwargs)
            except httpx.TransportError as exc:
                if not _retry_transport(exc, idempotent=idempotent):
                    raise ExternalServiceError(
                        "WhatsApp request failed before a response was received."
                    ) from exc
                last_error = exc
                response = None
            else:
                if not _retry_status(response.status_code, idempotent=idempotent):
                    return response
            if attempt + 1 == self._max_attempts:
                break
            await self._pause(attempt)
        if response is not None:
            return response
        raise ExternalServiceError(
            "WhatsApp request failed before a response was received."
        ) from last_error

    async def _pause(self, attempt: int) -> None:
        delay = self._backoff_seconds * (2**attempt)
        if delay > 0:
            delay += random.uniform(0, delay)
        await asyncio.sleep(delay)

    def _error(self, response: httpx.Response) -> ExternalServiceError:
        detail = response.text[:500]
        return ExternalServiceError(
            f"WhatsApp request failed with HTTP {response.status_code}: {detail}"
        )


def _retry_status(status_code: int, *, idempotent: bool) -> bool:
    if status_code == _RETRY_STATUS:
        return True
    return idempotent and status_code >= 500


def _retry_transport(exc: httpx.TransportError, *, idempotent: bool) -> bool:
    if idempotent:
        return True
    return isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
