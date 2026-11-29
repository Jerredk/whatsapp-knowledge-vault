---
name: sheets-schema
description: Google Sheets column schema, URL/ID config parsing, and async gspread execution rules.
---

Support pasting either a full Google Sheets URL or raw spreadsheet ID in `GOOGLE_SHEET_URL_OR_ID`. Enforce this exact header:

`["Date", "Resource", "Author", "Page/Link", "Snippet", "Core Concept", "Action Item", "Priority"]`

`Author` is the book author, LinkedIn post creator, YouTube channel, or article writer. Use `"Unknown"` when an online resource has no identifiable author.

Format `Date` in `USER_TIMEZONE` as `YYYY-MM-DD HH:mm`.

`Page/Link` is the URL for an online bookmark (LinkedIn, YouTube, or an article) or the integer page number for a book. Use `0` when a book page is unnumbered.

`Action Item` is exactly one of `"None"`, `"To read"`, `"To watch"`, `"To listen"`, or `"Remember"`. The default is `"None"`.

`Priority` is an integer from `1` to `5`, where `5` is highest. The default is `3` when the user does not specify one.

Always wrap synchronous `gspread` calls in `asyncio.to_thread(...)` so FastAPI never blocks.
