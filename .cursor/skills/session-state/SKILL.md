---
name: session-state
description: Rules for SQLite 8-hour rolling resource context, session commands, and clarification loops.
---

Maintain per-user state in SQLite with a rolling TTL configured by `SESSION_TTL_HOURS` (default 8). Inherit `active_resource` unless a new book/URL is stated or expired. `book <title>`, `url <link>`, and `resource <title or link>` replace the active resource. An open draft keeps its passage: a book asks for the page again, and a URL saves the draft at page 0. Save partial entries to `pending_draft_json` when `resource` or book `page` is missing, accept `"0"` as a valid page, and handle `"cancel"` (clear draft only) and `"reset"` (clear active resource and draft).
