---
name: session-state
description: Rules for SQLite capture state, explicit resources, and clarification loops.
---

Every new capture must establish its `resource` in the message or in the clarification loop. Do not inherit a resource from an 8-hour window or from the previous note.

Store `last_completed_resource`, `last_completed_resource_type`, and `last_completed_author` in SQLite after a note is saved. If the user replies `same`, `same as last`, `previous`, or `ditto`, resolve that reply to `last_completed_resource`, its type, and `last_completed_author`. Do not guess a resource from any other phrasing.

Save a partial capture to `pending_draft_json` until `resource` is known. A book also waits until its page is known. Page `0` is a valid unnumbered book page. An image with no stated action or priority also waits. The reply can set both, and `ok`, `default`, or `none` accepts Action Item `None` and Priority `3`. `cancel` discards the pending draft only. `reset` clears the pending draft, `last_completed_resource`, and `last_completed_author`.
