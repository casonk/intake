# BACKLOG.md

Portfolio backlog for this repository. Pending items are candidates for execution —
manually or via crew-chief. Entries sourced from archility audit are tagged
`[archility:YYYY-MM-DD]`; manual entries use `[manual:YYYY-MM-DD]`.

The archility twice-weekly job populates this file automatically via `archility audit --write-backlog`.
To execute a backlog item with crew-chief: `crew-chief agent "Work on item: <item text>"`.
Mark items `[x]` when complete and move them to Done.

## Pending

- [x] [manual:2026-11-03] Verify the sender of a reply with DKIM/SPF (`Authentication-Results`), not only the `From` header, before acting on it. (done: `sender_is_authenticated`, intake#30)
- [ ] [manual:2026-10-15] **Ask GitHub Support to purge pre-rewrite commits** — this
  repository's published history was rewritten (most recently on 2026-10-15,
  to remove per-commit AI attribution trailers). GitHub keeps serving the old
  commits to anyone with a hash, and through the read-only `refs/pull/*` refs
  of earlier pull requests, until Support garbage-collects them. The request
  is filed once for the whole portfolio from traction-control's backlog; mark
  this done when an old hash returns 404 here. Never push an old clone's
  history back. **Requires human:** file the GitHub Support request (contacts a third party).

## In Progress

## Done

- [x] [codecov:2026-12-26] **Raise patch coverage on PR #97: 79.8439% patched, 155 changed lines have no test coverage.** Files: intake/cli.py (67 missing), intake/library.py (41 missing), intake/fileops.py (22 missing), intake/browse.py (12 missing), intake/library_job.py (10 missing), intake/thumbs.py (3 missing). Done: tests added; every line the PR left uncovered now runs in the suite. (codecov-pr:97, https://github.com/casonk/intake/pull/97#issuecomment-8096117356)
- [x] [manual:2026-11-24] Review UI follow-ups: bulk select/act, a "filed today" feed, per-sender rules the page can add, a one-sweep tool for old automated mail. (done: bulk actions, Filed today, sender rules, `intake email sweep`.)
- [x] [codecov:2026-12-23] **Raise patch coverage on PR #85: 71.7949% patched, 33 changed lines have no test coverage.** Files: intake/cli.py (28 missing, 39.13%), intake/inbox_watch.py (5 missing, 92.75%). Done: tests added; every line the PR left uncovered now runs in the suite. (codecov-pr:85, https://github.com/casonk/intake/pull/85#issuecomment-7972929907)
- [x] [codecov:2026-12-20] **Raise patch coverage on PR #75: 41.1111% patched, 53 changed lines have no test coverage.** Files: intake/cli.py (51 missing, 1.92%), intake/semantic_show.py (2 missing, 94.59%). Done: tests added; every line the PR left uncovered now runs in the suite. (codecov-pr:75, https://github.com/casonk/intake/pull/75#issuecomment-7882891916)
- [x] [codecov:2026-12-19] **Raise patch coverage on PR #68: 7.94979% patched, 220 changed lines have no test coverage.** Files: intake/semantic.py (142 missing, 0%), intake/job_search_mail.py (50 missing, 18.03%), intake/cli.py (26 missing, 0%), intake/inbox_triage.py (2 missing, 80%). Done: tests added; every line the PR left uncovered now runs in the suite. (codecov-pr:68, https://github.com/casonk/intake/pull/68#issuecomment-7863068283)
- [x] [codecov:2026-11-25] **Raise patch coverage on PR #59: 89.7436% patched, 4 changed lines have no test coverage.** Files: intake/cli.py (2 missing, 0%), intake/promo_digest.py (2 missing, 94.59%). Done: tests added; every line the PR left uncovered now runs in the suite. (codecov-pr:59, https://github.com/casonk/intake/pull/59#issuecomment-7155186079)
- [x] [codecov:2026-11-24] **Raise patch coverage on PR #43: 88.4615% patched, 21 changed lines have no test coverage.** Files: intake/email_finance.py (11 missing, 90%), intake/email.py (10 missing, 85.5%). Done: tests added; every line the PR left uncovered now runs in the suite. (codecov-pr:43, https://github.com/casonk/intake/pull/43#issuecomment-7126811880)
- [x] [codecov:2026-12-20] **Raise patch coverage on PR #77: 25.6757% patched, 55 changed lines have no test coverage.** Files: intake/cli.py (38 missing, 2.56%), intake/semantic.py (15 missing, 21.05%), intake/mailindex.py (1 missing, 90%), intake/semantic_show.py (1 missing, 83.33%). Done: tests added; every line the PR left uncovered now runs in the suite. (codecov-pr:77, https://github.com/casonk/intake/pull/77#issuecomment-7883001232)
- [x] [manual:2026-12-23] **Run CI jobs only when relevant files change.** Jobs are skipped when a change cannot affect them (rules in `ci.yml`).
- [x] [bug-sweep:2026-12-22] Reject non-finite and negative inbox wait settings (done: configuration error before any upload is touched; corrupt >= settle kept).
- [x] [bug-sweep:2026-12-20] Reject malformed `finance_labels` (done: non-empty list of strings required; unreadable stored labels are never condensed).
- [x] [bug-sweep:2026-11-29] Reconcile partial IMAP label moves (done: confirmed STOREs are mirrored and the page reports a partial change).
- [x] [manual:2026-11-03] Limit reply handling and all outgoing mail to `[email].allowed_addresses` (fails closed; untrusted replies are recorded as `reply-untrusted`).
- [x] [manual:2026-11-03] Make a failing or key-less OpenAI translation fall back to local OCR and the local translation model (fixes `translation_provider = "openai"` silently translating nothing at ingest).
- [x] [manual:2026-06-15] Extract the file-inbox document routing pipeline from `intake/cli.py` into a dedicated module so `process` and daemon ingestion share one implementation for duplicate handling, OCR, document-type routing, moves, sidecars, DB writes, notifications, and finance events.
- [x] [manual:2026-06-15] Move large inline report templates out of `intake/report.py` into tracked template files, preserving the static HTML/Markdown output contract and focused report regression tests.
- [x] [manual:2026-06-15] Split low-level email body text, IMAP provider, and filing/save helpers out of `intake/email.py` while preserving compatibility wrappers for existing tests and patch points.
- [x] [manual:2026-06-15] Finish splitting `intake/email.py` by moving structured finance parsing and notification/reply handling into smaller modules while keeping Gmail ingestion behavior and existing regression coverage stable.
- [x] [manual:2026-11-24] Email review UI at `/mail` (local FTS index, queues, search, message view, reversible actions, daemon refresh, local summaries) and header-only inbox triage with a guarded local-model second stage; see CHANGELOG.
