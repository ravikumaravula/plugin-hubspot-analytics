# HubSpot Analytics for NousViz

A [NousViz](https://github.com/nousviz/nousviz-app) plugin that copies HubSpot CRM data
(deals, pipeline stages, companies, contacts) into Postgres and shows a pipeline and funnel
dashboard that is useful straight after the first sync.

Built for the NousViz *HubSpot Analytics Plugin* bounty.

## What you get

**Datasets** (Postgres tables, one row per HubSpot record, keyed by HubSpot's id):

| Table | One row per |
|---|---|
| `hubspot_deals` | deal (name, amount, pipeline, stage, owner id, close date, created and updated) |
| `hubspot_pipeline_stages` | deal pipeline stage (label, order, closed or won, win probability) |
| `hubspot_companies` | company |
| `hubspot_contacts` | contact (holds emails and names: personal data) |
| `hubspot_sync_state` | checkpoint key (portal, last run, per-object status) |

**Overview dashboard**, which only reads this plugin's tables:

- Open deals, open pipeline value, deals won in the last 30 days, 30-day win rate
- Deals by pipeline stage (the deal funnel, in pipeline order)
- Contacts by lifecycle stage (the contact funnel, in HubSpot's order)
- Deals created per week (26 weeks)
- The 15 largest open deals

Before the first sync every panel shows empty rather than an error.

**Sync**: every 6 hours and on demand (*Run sync*).
- The first sync of each dataset reads everything. After that, each run asks HubSpot only for records
  changed since the last run, so a quiet portal costs a handful of requests.
- Because HubSpot's change search cannot see deleted records, everything is re-read once a week (you can
  change that, or click *Full resync*), and records that are gone are then flagged archived.
- Each of deals, companies and contacts has a Yes/No switch in the settings. A dataset that is off is
  not requested at all, so you fetch only what you use.
- It is repeatable: a re-run updates rows in place and never duplicates them.

Details, request counts and the exact guarantees are in
[docs/api-limits-and-permissions.md](docs/api-limits-and-permissions.md).

## Setup

1. In HubSpot: **Settings, Integrations, Private Apps, Create a private app**. Under *Scopes* add
   `crm.objects.deals.read`, `crm.objects.companies.read` and `crm.objects.contacts.read`
   (read only; the plugin never writes to HubSpot). Create it and copy the access token.
2. Install the plugin in NousViz from this repository. NousViz installs a git tag, so install the tag matching `version` in `plugin.yaml`.
3. Open the plugin's **Settings** tab, paste the token into *Access token* and save.
   Optional: enter your *Expected portal id* so a wrong token is refused, switch off the datasets you do
   not need (for example Contacts, to keep personal data out), and set *Full refresh every (days)*.
4. Click **Test connection**. It shows the portal and which of deals, companies and contacts the
   token can read.
5. Click **Run sync**. Open the **Overview** when it finishes.

Accounts needed to test: a HubSpot account (a free HubSpot developer test account
works) with some deals, companies and contacts. No paid service and no other API key is involved.

## Assumptions

- **Closed won** means a deal stage HubSpot marks closed with win probability 100%. Closed lost is a
  closed stage with a lower probability. Custom pipelines are handled the same way.
- **Amounts** are summed as stored, in the portal's currency. There is no currency conversion.
- **Win rate** is won / (won + lost) among deals whose close date is in the last 30 days.
- **Open** means the deal's stage is not closed and the deal is not archived.
- One install covers one HubSpot portal (a private-app token belongs to one portal).

## Known limitations

- Deleted records stay visible until the next full read (7 days by default, or click *Full resync*).
- A full read of a very large portal takes about one request per 100 records and can approach the
  one-hour sync timeout at around a million records.
- Incremental reading and the rate-limit throttle were tested against a fake HubSpot, not a live portal.
- Owners are shown as HubSpot owner ids, not names.
- Only deal pipelines are read; tickets, line items, activities and custom objects are not.
- Contacts hold personal data. The dashboard shows only contact counts, but the table has emails and names.

## Testing

```bash
pip install httpx psycopg2-binary pyyaml pytest fastapi
pip install -e path/to/nousviz-app/sdk          # the real SDK, for the data-description checks (optional)
pytest tests/                                   # no database: 40 checks run, the database ones are skipped
docker run -d --rm --name hs_test_pg -e POSTGRES_PASSWORD=pw -e POSTGRES_DB=hs_test -p 55432:5432 postgres:16
HS_TEST_DSN=postgresql://postgres:pw@127.0.0.1:55432/hs_test pytest tests/    # everything: 73 checks
```

**`tests/test_sync.py`** runs the real sync against an in-memory fake HubSpot (`httpx.MockTransport`) and a
real Postgres. It covers paging (an exact multiple of the page size, an empty portal, a repeated cursor),
incremental reads (including the 10,000-result search windows and the overlap), the dataset switches,
deletions, rate limiting and the quota throttle, a rejected token, a missing scope, a wrong portal,
idempotent re-runs, cancel, and every dashboard query checked against numbers computed independently from
the fixture data.

**`tests/test_checklist.py`** is NousViz's "Build a Plugin" validation checklist as tests: manifest rules,
routes (all under `/plugins/hubspot-analytics/`, every connection in a `with`, parameterised SQL only, only
declared tables, only SDK imports), migrations (every up has a down, `IF NOT EXISTS`, no core table names),
and install, uninstall and reinstall by running the migrations in sequence, `health-check` returning 200 in a
real FastAPI app, and the anonymous-caller refusals. It also runs NousViz's own manifest validator and
the SDK's `semantics check` and `score` when they are available, and fails if a secret or a tool label
is committed.

**The database named in `HS_TEST_DSN` is wiped**; never point it at a real install. All names, emails and
amounts in the fixtures are made up.

The checklist items that need a running NousViz (an install through the Marketplace, an uninstall from the
UI) are not covered by these tests; see the manual steps in the section below.

### Manual check in NousViz

1. Install the plugin (the tag must match `version` in `plugin.yaml`) and confirm the API starts.
2. `GET /api/plugins/hubspot-analytics/health-check` returns 200.
3. Settings, paste the token, **Test connection**, **Run sync**, open the Overview.
4. Run sync again and look at the run details: the second run should say `incremental`.
5. Uninstall with remove data: the five `hubspot_` tables are gone. Reinstall: they come back.

## Layout

```
plugin.yaml                        manifest (connection, sync, hooks, actions, dashboard, datasets)
semantics.yaml                     what every table and column means (the datasets block is built from it)
metrics.yaml                       certified KPIs
evals/questions.yaml               the questions users ask of this data
src/hubspot_analytics_client.py    the only code that talks to HubSpot
src/hubspot_analytics_store.py     settings, state and database writes
src/hubspot_analytics_sync.py      the sync (full and incremental)
hooks/lifecycle.py                 checks the token when it is saved
api/routes.py                      health-check, test-connection, sync-now, full-resync
dashboards/overview.yaml           the dashboard
storage/migrations/                schema and rollback
docs/api-limits-and-permissions.md
tests/                             test_sync.py, test_checklist.py
```

## License

MIT
