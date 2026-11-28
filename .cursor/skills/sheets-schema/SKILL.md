---
name: sheets-schema
description: Google Sheets column schema, URL/ID config parsing, and async gspread execution rules.
---

Support pasting either a full Google Sheets URL or raw spreadsheet ID in `GOOGLE_SHEET_URL_OR_ID`. Enforce exact columns `["Date", "Resource", "Page", "Snippet", "Core Concept"]` formatted in `USER_TIMEZONE` (`YYYY-MM-DD HH:mm`). Default `Page` to `0` for URLs. Always wrap synchronous `gspread` calls in `asyncio.to_thread(...)` so FastAPI never blocks.
