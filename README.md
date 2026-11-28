# whatsapp-notetaker

Capture a book highlight or a web note from WhatsApp and append it as a row in a Google Sheet.

The running service is a Python 3.12+ FastAPI app. It accepts WhatsApp webhooks and keeps an 8-hour session in SQLite. The sheet writer is still a separate step. The behavioral contract lives in `.cursor/skills/`.

## Contract

### Webhook

`.cursor/skills/whatsapp-webhook/SKILL.md`

- Validate `X-Hub-Signature-256` against `WHATSAPP_APP_SECRET`.
- Accept only `ALLOWED_PHONE_NUMBER`, compared as digits.
- Deduplicate on `message_id` in SQLite before queueing.
- Return `200 OK` immediately with FastAPI `BackgroundTasks`. Run OCR and external API calls after that response.
- Keep phone numbers and tokens in the environment.

### Session

`.cursor/skills/session-state/SKILL.md`

- Store per-user state in SQLite.
- Use a rolling TTL from `SESSION_TTL_HOURS` (default 8).
- Inherit `active_resource` until a new book or URL is stated, or the TTL expires.
- Save a partial entry to `pending_draft_json` when `resource` or a book `page` is missing.
- Treat `"0"` as a valid page.
- `"cancel"` clears the draft only. `"reset"` clears the active resource and the draft.

### Google Sheet

`.cursor/skills/sheets-schema/SKILL.md`

- `GOOGLE_SHEET_URL_OR_ID` accepts a full Google Sheets URL or a raw spreadsheet ID.
- Columns, in order: `Date`, `Resource`, `Page`, `Snippet`, `Core Concept`.
- Format `Date` in `USER_TIMEZONE` as `YYYY-MM-DD HH:mm`.
- Default `Page` to `0` for URLs.
- Run synchronous `gspread` calls with `asyncio.to_thread(...)`.

## Setup

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Fill `.env` with your own tokens, phone number, sheet, and timezone. Provide a Google service account either as `credentials.json` or as `GOOGLE_SERVICE_ACCOUNT_JSON_B64`. When the base64 value is set, it is used instead of the file. Startup creates the parent directory of `SQLITE_DB_PATH` and opens that SQLite file, including the session table.

```bash
uvicorn app.main:app --reload
```

`GET /health` returns `{"status": "ok"}` when the process is up. `GET /ready` returns `{"status": "ok"}` after SQLite and the Sheets client are attached, and `503` with `{"status": "not_ready"}` before that. Readiness does not call the Google API.

`GET /webhook` answers the Meta subscription challenge. `POST /webhook` checks `X-Hub-Signature-256`, ignores senders other than `ALLOWED_PHONE_NUMBER`, claims `message_id` in SQLite, and returns `200` before OCR or other external calls. A new message returns `{"status": "accepted"}`. A message with no id is queued under a hash of its sender, time, and content. The claim becomes permanent only after processing succeeds. A failed attempt releases it, and a restart drops unfinished claims. Media downloads stop at 15 MB while reading. Text replies are not sent again after an HTTP 5xx response. Connect failures, rate limits, and media reads are retried with backoff.

A queued message then runs the orchestrator. `cancel` drops the pending draft and keeps the active book or URL. `reset` clears both. A note with no resource, or a book note with no page, is stored as a draft and the reply asks for the missing field. The draft keeps the original date. A finished note refreshes the 8-hour active resource and appends one row. Startup checks the header row unless `TESTING=true`. If Google denies access, share the spreadsheet with the service account `client_email` as an Editor. An empty `GOOGLE_WORKSHEET_NAME` uses the first worksheet.

## Docker

Create `.env` from `.env.example` first. `docker compose` refuses to start when that file is missing. `./credentials.json` must already be a file. Compose will not create it. A missing path fails the start instead of becoming a directory. When you only use `GOOGLE_SERVICE_ACCOUNT_JSON_B64`, the file can be empty; the app reads the base64 value.

```bash
docker compose up --build
```

The container listens on port 8000. The entrypoint starts as root only long enough to create `/app/data` and give it to uid 10001, then the server runs as that user.

## Tests

```bash
ruff check .
pytest
```

## Configuration

| Variable | Purpose |
| --- | --- |
| `WHATSAPP_VERIFY_TOKEN` | Token you choose for the Meta webhook handshake |
| `WHATSAPP_ACCESS_TOKEN` | Token used to call the WhatsApp Cloud API |
| `WHATSAPP_PHONE_NUMBER_ID` | Meta phone number ID, not the handset number |
| `WHATSAPP_APP_SECRET` | App secret for `X-Hub-Signature-256` |
| `ALLOWED_PHONE_NUMBER` | Only this sender may create notes. Normalized to 7–15 digits; a leading `00` is removed |
| `ANTHROPIC_API_KEY` | Key used to extract the note |
| `CLAUDE_MODEL` | Claude model ID. Defaults to `claude-sonnet-4-6` |
| `GOOGLE_SHEET_URL_OR_ID` | Sheet URL or spreadsheet ID |
| `GOOGLE_WORKSHEET_NAME` | Tab name. Empty uses the first tab |
| `GOOGLE_SERVICE_ACCOUNT_JSON_PATH` | Service-account file. Defaults to `./credentials.json` |
| `GOOGLE_SERVICE_ACCOUNT_JSON_B64` | Optional base64 service-account JSON. When set, it replaces the file |
| `USER_TIMEZONE` | IANA timezone for the Date column. Defaults to `UTC` |
| `SQLITE_DB_PATH` | SQLite path. Defaults to `./data/state.db` |
| `SESSION_TTL_HOURS` | Rolling session length. Defaults to `8` |

## Layout

```
app/claude_service.py
app/config.py
app/database.py
app/exceptions.py
app/main.py
app/orchestrator.py
app/schemas.py
app/sheets.py
app/sheets_service.py
app/state.py
app/webhook.py
app/whatsapp_client.py
docker/entrypoint.py
tests/test_claude_service.py
tests/test_config.py
tests/test_orchestrator.py
tests/test_schemas.py
tests/test_sheets_service.py
.env.example
Dockerfile
docker-compose.yml
.cursor/rules/whatsapp-notetaker.mdc
.cursor/skills/whatsapp-webhook/SKILL.md
.cursor/skills/session-state/SKILL.md
.cursor/skills/sheets-schema/SKILL.md
```
