# Changelog

## [Unreleased]

## [0.3.1] - 2026-12-08

### Changed
- The access token field is now masked in Settings (`secret: true`); it was always stored encrypted.
- README: demo video, assumptions, known limitations and what a reviewer needs to test.

## [0.3.0] - 2026-12-08

### Added
- **Contacts & companies** dashboard: contacts, new contacts, contacts without a lifecycle stage, companies, new
  contacts per week, new companies per month, companies by industry (codes shown as words) and the newest
  companies. It shows counts and company names only, never contact emails or names.

## [0.2.0] - 2026-12-08

### Added
- **Deals** dashboard: average won deal, average sales cycle, open value expected to close in 30 days, open
  deals not touched for 30 days, open value by stage, won value per month, open deals by owner, and the lists of
  deals about to close and gone quiet.
- Insight cards for NousViz's Insights page: HubSpot at a glance, deals closing soon, open deals untouched for
  30 days (shown only when there are some) and the last sync. The data-description score is now 100/100.
- The plugin now has two navigation entries, so NousViz shows it as an expandable group (Overview, Deals,
  Data guide, Settings) like other plugins, instead of a single link.

## [0.1.1] - 2026-12-08

### Fixed
- The sync switches and the refresh interval were shown as plain text boxes. NousViz draws dropdowns and fills in
  defaults only for fields in a plugin's `settings:` block, not for connection fields, so they moved there. The
  options are plain `yes` / `no` strings, which is what the form can render. Blank or missing means yes, and
  `true`/`false` are understood too.

## [0.1.0] - 2026-12-08

First release.

### Added
- Sync of deals, deal pipeline stages, companies and contacts from HubSpot with a private-app token.
- Incremental reads after the first full read, a full re-read every N days (default 7) and a Full resync action.
  The full read flags records deleted in HubSpot as archived.
- Yes/No switches for deals, companies and contacts; optional expected portal id.
- Overview dashboard: open deals and pipeline value, won deals and win rate, deal funnel, contact funnel,
  deals created per week, largest open deals.
- Test connection and Run sync actions, health-check route.
- Rate limiting: spaced search calls, a pause when HubSpot's quota headers run low, retry on 429 and 5xx.
- Data description for agents and the catalog (`semantics.yaml`, `metrics.yaml`, `evals/questions.yaml`).
- Tests, and NousViz's plugin validation checklist as tests.
- `docs/api-limits-and-permissions.md`.
