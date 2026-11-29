# WhatsApp Knowledge Vault

[![CI](https://github.com/Jerredk/whatsapp-knowledge-vault/actions/workflows/ci.yml/badge.svg)](https://github.com/Jerredk/whatsapp-knowledge-vault/actions/workflows/ci.yml)

Send a highlight, a photo, or a link on WhatsApp. The app saves the takeaway, the source, and the next action in a Google Sheet.

Fork this repository and use your own WhatsApp number, Anthropic key, and Google Sheet. Nothing in the source is an account default. Tokens, phone numbers, and spreadsheet IDs come from the environment.

## Workflow

```mermaid
flowchart LR
    Phone[WhatsApp] --> Meta[Meta webhook]
    Meta --> App[FastAPI]
    App --> SQLite[(SQLite)]
    App --> Claude[Claude]
    App --> Sheet[Google Sheet]
    App --> Phone
```

You send the note. If it already has what a row needs, the app saves it and confirms. If something is missing, it asks for that one thing and waits.

A book needs a title, an author, and a page. `0` covers a preface or any unnumbered page. A famous title can supply the author. A post, video, or article needs a link, and the author is `Unknown` when nobody is named. Put the action and priority in the message or in a photo caption, such as `to read, p5`. A photo with neither asks once. `ok`, `default`, or `none` keeps Action Item `None` and Priority `3`.

The next highlight from the same book can be just the quote. Reply `same` and the app reuses the last title and author, then asks for the page if you did not include one. `same as last`, `same as before`, `previous`, and `ditto` work the same way.

`cancel` drops the note you have not finished and keeps the last title. `reset` clears that unfinished note and forgets the title too.

WhatsApp gets `200` before any download or model call, so a slow save does not make Meta send the same message again. Only `ALLOWED_PHONE_NUMBER` is accepted, and each message id is saved once.

`GET /health` reports that the process is up. `GET /ready` reports that SQLite and the Sheets client are attached. Readiness does not call Google.

## Google Sheets schema

The header row is `Date`, `Resource`, `Author`, `Page/Link`, `Snippet`, `Core Concept`, `Action Item`, `Priority`. Startup inserts that row when the selected worksheet is empty. A different header is left in place and a warning names the expected columns and the columns found.

If a tab was created before `Author` existed, insert `Author` as column C and shift `Page/Link` and every column after it one place to the right. Or start a fresh empty tab, set `GOOGLE_WORKSHEET_NAME` to that tab, and let startup write the eight headers. The app does not insert the column or rewrite a header that is already present.

| Column | Meaning |
| --- | --- |
| Date | When the note arrived, in `USER_TIMEZONE`, as `YYYY-MM-DD HH:mm`. A clarification keeps the original message time. |
| Resource | Book title, or a short name such as `LinkedIn - <Topic>` or `YouTube - <Title>`. |
| Author | Book author, LinkedIn post creator, YouTube channel, or article writer. `Unknown` when an online source has no identifiable author. |
| Page/Link | Book page, or the URL for a LinkedIn post, video, or article. `0` is an unnumbered book page. A screenshot with no visible URL is stored as `N/A`. |
| Snippet | The passage, with obvious typos repaired and the author's wording kept. |
| Core Concept | One or two sentences you want to remember. |
| Action Item | One of `None`, `To read`, `To watch`, `To listen`, or `Remember`. The default is `None`. |
| Priority | An integer from `1` to `5`. `5` is the highest. The default is `3`, from `DEFAULT_PRIORITY`, when the message does not name one. |

An empty `GOOGLE_WORKSHEET_NAME` uses the first worksheet. Share the spreadsheet with the service account `client_email` as an Editor.

## Setup

### 1. Google Sheet and service account

1. Create a spreadsheet in Google Sheets. You can leave the first row empty. The app writes the headers.
2. In [Google Cloud](https://console.cloud.google.com/), create or select a project and enable the **Google Sheets API**.
3. Create a service account and a JSON key. The key contains `client_email` and a private key.
4. Open the spreadsheet, choose **Share**, and add that `client_email` as an **Editor**.

Keep the JSON key out of git. Use it as `credentials.json` on disk, or base64-encode it for `GOOGLE_SERVICE_ACCOUNT_JSON_B64`. When the base64 value is set, it replaces the file.

### 2. WhatsApp app and webhook

Meta delivers webhooks only to a public `https://` URL.

1. Create an app in the [Meta developer dashboard](https://developers.facebook.com/) and add the WhatsApp product.
2. Copy the **Phone number ID**. That value is `WHATSAPP_PHONE_NUMBER_ID`. It is not the handset number.
3. In Meta Business settings, create a system user, assign this app, and generate a permanent token with WhatsApp messaging permission. That token is `WHATSAPP_ACCESS_TOKEN`.
4. Copy the app secret. That value is `WHATSAPP_APP_SECRET`.
5. Invent a verify token and store the same string as `WHATSAPP_VERIFY_TOKEN`.
6. Set the callback URL to `https://<your-host>/webhook` and subscribe to the **messages** field. Meta calls `GET /webhook` with the verify token, then sends message notifications to `POST /webhook`.

For a laptop, expose port 8000 with a tunnel such as Cloudflare Tunnel or ngrok, and paste that HTTPS URL into Meta. Put a reverse proxy with a certificate in front of the app when you leave the laptop. Do not publish port 8000 directly to the internet.

`ALLOWED_PHONE_NUMBER` is the only sender that can create notes. `+`, spaces, dashes, and parentheses are removed, and a leading `00` is dropped. The result must be 7 to 15 digits.

### 3. Environment file

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Edit `.env`. Paste your own sheet URL or spreadsheet ID, WhatsApp credentials, allowed phone number, Anthropic key, and timezone. `.env.example` lists every variable. `.env` stays untracked.

| Variable | Purpose |
| --- | --- |
| `WHATSAPP_VERIFY_TOKEN` | Token you choose for the Meta webhook handshake |
| `WHATSAPP_ACCESS_TOKEN` | Token used to call the WhatsApp Cloud API |
| `WHATSAPP_PHONE_NUMBER_ID` | Meta phone number ID, not the handset number |
| `WHATSAPP_APP_SECRET` | App secret for `X-Hub-Signature-256` |
| `ALLOWED_PHONE_NUMBER` | Only this sender may create notes |
| `ANTHROPIC_API_KEY` | Key used to extract the note |
| `CLAUDE_MODEL` | Claude model ID. Defaults to `claude-sonnet-4-6` |
| `GOOGLE_SHEET_URL_OR_ID` | Sheet URL or spreadsheet ID |
| `GOOGLE_WORKSHEET_NAME` | Tab name. Empty uses the first worksheet |
| `GOOGLE_SERVICE_ACCOUNT_JSON_PATH` | Service-account file. Defaults to `./credentials.json` |
| `GOOGLE_SERVICE_ACCOUNT_JSON_B64` | Optional base64 service-account JSON. When set, it replaces the file |
| `USER_TIMEZONE` | IANA timezone for the Date column. Defaults to `UTC` |
| `SQLITE_DB_PATH` | SQLite path. Defaults to `./data/state.db` |
| `DEFAULT_PRIORITY` | Priority from 1 to 5 when a capture does not name one. Defaults to `3` |

### 4. Run locally or with Docker

Local server:

```bash
uvicorn app.main:app --reload
```

The API listens on port 8000. `GET /health` returns `{"status": "ok"}` when the process is up.

Docker Compose:

```bash
docker-compose up -d --build
```

Docker Compose v2 uses the same flags as `docker compose up -d --build`. Create `.env` first. `./credentials.json` must already be a file. Compose will not create it. When you only use `GOOGLE_SERVICE_ACCOUNT_JSON_B64`, the file can be empty. The container listens on port 8000. It starts as root only long enough to create `/app/data` and give it to uid 10001, then the server runs as that user. SQLite is stored in `./data`.

Startup checks the sheet headers unless `TESTING=true`. If Google returns 403, share the spreadsheet with the service account email as an Editor.

## WhatsApp usage

Send these to the WhatsApp number connected to the app. Only `ALLOWED_PHONE_NUMBER` is accepted.

| You send | What happens |
| --- | --- |
| `Great breakdown on GTM alignment, to read later, priority 5` plus a LinkedIn URL | Saves the post. The link is the page, the action is `To read`, and the priority is `5`. |
| `Continue watching from 14:20, action: to watch, p4` plus a YouTube link | Saves the video as `To watch`, priority `4`. |
| `Thinking in Systems, page 42.` plus the highlight | Saves page `42` and the author, and remembers both for the next note. |
| `The Quiet Ledger, page 17.` plus the highlight | Asks who wrote it. `Mira Solano` then saves the row. |
| A second highlight, with no title | Asks which source, and offers `same` for the previous one. |
| `same`, then `118` | Reuses the title and author, then saves that page. |
| `42`, `page 42`, `p. 42`, or `0` | Fills the page. `0` is an unnumbered section. |
| A photo, caption `To read, priority 5, page 18` | Reads the highlight and saves that action, priority, and page. |
| A photo with no caption | Asks for the action and priority. `Remember, 4` sets both. `ok` keeps `None` and `3`. |
| `cancel` | Drops the unfinished note and keeps the last title and author. |
| `reset` | Drops the unfinished note and forgets the last title and author. |

A finished bookmark is confirmed with the resource, author, page or link, action, priority, and core concept. The same WhatsApp message id is processed once. A failed attempt releases the claim so a later delivery can run. Media downloads stop at 15 MB. Text replies are not sent again after an HTTP 5xx response.

## Tests

GitHub Actions runs this on every push and pull request, on Python 3.12:

```bash
ruff check .
ruff format --check .
pytest -v
```

The tests use an in-memory service-account key and do not call WhatsApp, Anthropic, or Google.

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
tests/test_e2e.py
.github/workflows/ci.yml
.env.example
Dockerfile
docker-compose.yml
```

The behavioral details also live in `.cursor/skills/`.
