# Changelog

## [Unreleased]

### Added
- HubSpot client: private-app token auth, account (portal) lookup, deal pipelines and cursor-paged contacts, companies and deals, with retry on 429 and 5xx.
- Sync script: repeatable upsert of all four datasets, archive-flagging of records HubSpot no longer returns (only after a complete read), per-object isolation of missing scopes, wrong-portal guard.
- Test connection and Run sync actions, health-check route, on-credentials-saved check.
- Optional settings: expected portal id, switch contacts off to keep personal data out.
- Tests (fake HubSpot server and a real Postgres) and `docs/api-limits-and-permissions.md`.

- Incremental sync: after the first full read, each run fetches only records modified since the last one (search, in windows past HubSpot's 10,000-result cap), with a 10-minute overlap and a full re-read every N days (default 7) that also catches deletions.
- Yes/No switches for deals, companies and contacts: a dataset that is off is not requested.
- Full resync action.
- Proactive rate limiting: search calls spaced out, and a pause when HubSpot's quota headers say the window is nearly used up.

- Data description for agents and the data catalog: `semantics.yaml`, `metrics.yaml`, `evals/questions.yaml` and the generated `datasets:` block (semantic score 95/100).
- Tests for NousViz's "Build a Plugin" validation checklist (`tests/test_checklist.py`).

### Changed
- The archive step now uses fixed SQL statements instead of building the table name into the query.

### Fixed
- Navigation used `href`, which the NousViz sidebar does not read. It now uses `path`.

## [0.1.0] - scaffold
- Manifest, first migration (five tables, with rollback) and the Overview dashboard.
