---
name: whatsapp-webhook
description: Rules for Meta WhatsApp Cloud API webhook handling, security, and async queueing.
---

Always validate `X-Hub-Signature-256` against `WHATSAPP_APP_SECRET`, enforce `ALLOWED_PHONE_NUMBER` (normalized digits only), deduplicate via `message_id` in SQLite before queueing, and return `200 OK` immediately using FastAPI `BackgroundTasks` before running OCR or external API calls. Never hardcode phone numbers or tokens.
