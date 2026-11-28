# whatsapp-notetaker

Capture a note from WhatsApp and append it as a row in a Google Sheet.

This repository currently holds that contract as Cursor Agent Skills and a project rule. Implementation should follow those files.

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

## Configuration

Copy `.env.example` to `.env` and fill the values locally. `.env` stays out of git.

| Variable | Purpose |
| --- | --- |
| `WHATSAPP_APP_SECRET` | Meta app secret for `X-Hub-Signature-256` |
| `ALLOWED_PHONE_NUMBER` | Digits-only number allowed to create notes |
| `SESSION_TTL_HOURS` | Rolling session length. Defaults to 8 |
| `GOOGLE_SHEET_URL_OR_ID` | Sheet URL or spreadsheet ID |
| `USER_TIMEZONE` | IANA timezone for the Date column |

## Layout

```
.cursor/rules/whatsapp-notetaker.mdc
.cursor/skills/whatsapp-webhook/SKILL.md
.cursor/skills/session-state/SKILL.md
.cursor/skills/sheets-schema/SKILL.md
.env.example
```
