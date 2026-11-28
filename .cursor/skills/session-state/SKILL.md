---
name: session-state
description: Rules for SQLite 8-hour rolling resource context, session commands, and clarification loops.
---

Maintain per-user state in SQLite with a rolling TTL configured by `SESSION_TTL_HOURS` (default 8). Inherit `active_resource` unless a new book/URL is stated or expired. Save partial entries to `pending_draft_json` when `resource` or book `page` is missing, accept `"0"` as a valid page, and handle `"cancel"` (clear draft only) and `"reset"` (clear active resource and draft).
