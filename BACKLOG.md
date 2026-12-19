# BACKLOG.md

Portfolio backlog for this repository. Pending items are candidates for execution —
manually or via crew-chief. Entries sourced from archility audit are tagged
`[archility:YYYY-MM-DD]`; manual entries use `[manual:YYYY-MM-DD]`.

The archility twice-weekly job populates this file automatically via `archility audit --write-backlog`.
To execute a backlog item with crew-chief: `crew-chief agent "Work on item: <item text>"`.
Mark items `[x]` when complete and move them to Done.

## Pending

- [ ] [codecov:2026-12-19] **Raise patch coverage on PR #68: 7.94979% patched, 220 changed lines have no test coverage.** Files: intake/semantic.py (142 missing, 0%), intake/job_search_mail.py (50 missing, 18.03%), intake/cli.py (26 missing, 0%), intake/inbox_triage.py (2 missing, 80%). Add tests for the uncovered lines. (codecov-pr:68, https://github.com/casonk/intake/pull/68#issuecomment-7863068283)
- [ ] [bug-sweep:2026-11-29] **Medium — reconcile partial IMAP label moves instead of claiming no change.**
  Filing first adds the destination label and then separately removes Inbox/old labels
  (`intake/mail_actions.py:118-145`); if the second STORE fails, Gmail has changed while the local index remains stale and
  the UI says “Nothing was changed” (`intake/review_web.py:405-415`). Use one atomic provider operation where possible,
  otherwise compensate or resync/report the partial result, with a regression test where add succeeds and remove fails.
- [x] [manual:2026-11-03] Verify the sender of a reply with DKIM/SPF (`Authentication-Results`), not only the `From` header, before acting on it. (done: `sender_is_authenticated`, intake#30)
- [ ] [manual:2026-10-15] **Ask GitHub Support to purge pre-rewrite commits** — this
  repository's published history was rewritten (most recently on 2026-10-15,
  to remove per-commit AI attribution trailers). GitHub keeps serving the old
  commits to anyone with a hash, and through the read-only `refs/pull/*` refs
  of earlier pull requests, until Support garbage-collects them. The request
  is filed once for the whole portfolio from traction-control's backlog; mark
  this done when an old hash returns 404 here. Never push an old clone's
  history back.

## In Progress

## Done

- [x] [manual:2026-11-03] Limit reply handling and all outgoing mail to `[email].allowed_addresses` (fails closed; untrusted replies are recorded as `reply-untrusted`).
- [x] [manual:2026-11-03] Make a failing or key-less OpenAI translation fall back to local OCR and the local translation model (fixes `translation_provider = "openai"` silently translating nothing at ingest).
- [x] [manual:2026-06-15] Extract the file-inbox document routing pipeline from `intake/cli.py` into a dedicated module so `process` and daemon ingestion share one implementation for duplicate handling, OCR, document-type routing, moves, sidecars, DB writes, notifications, and finance events.
- [x] [manual:2026-06-15] Move large inline report templates out of `intake/report.py` into tracked template files, preserving the static HTML/Markdown output contract and focused report regression tests.
- [x] [manual:2026-06-15] Split low-level email body text, IMAP provider, and filing/save helpers out of `intake/email.py` while preserving compatibility wrappers for existing tests and patch points.
- [x] [manual:2026-06-15] Finish splitting `intake/email.py` by moving structured finance parsing and notification/reply handling into smaller modules while keeping Gmail ingestion behavior and existing regression coverage stable.
- [x] [manual:2026-11-24] Email review UI at `/mail` (local FTS index, queues, search, message view, reversible actions, daemon refresh, local summaries) and header-only inbox triage with a guarded local-model second stage; see CHANGELOG.
- [ ] [manual:2026-11-24] Review UI follow-ups: bulk select/act, a "filed today" feed, per-sender rules the page can add, a one-sweep tool for old automated mail.
