# HubSpot Analytics for NousViz

HubSpot CRM and funnel analytics in [NousViz](https://github.com/nousviz/nousviz-app): your deals, deal
pipeline stages, companies and contacts copied into Postgres, with a pipeline and funnel dashboard that is
useful straight after the first sync. Read-only: it never writes to HubSpot.

**Demo video:** https://youtu.be/8oj7oEwciHo

## Install

In NousViz: Marketplace → Install from URL →
`https://github.com/ravikumaravula/plugin-hubspot-analytics.git`, plugin ID `hubspot-analytics`.
(For a private repository, add a deploy key or Git access token first; see NousViz's private plugins guide.)

## Connect

1. HubSpot → Settings → Integrations → Private Apps → create an app with the scopes
   `crm.objects.deals.read`, `crm.objects.companies.read` and `crm.objects.contacts.read`, and copy its
   access token.
2. This plugin's Settings tab: paste the token and save. Switch off the datasets you do not need.
3. **Test connection**, then **Run sync**.

## Pages

**Overview**:
- open deals, open pipeline value, deals won and win rate over 30 days
- deals by pipeline stage (the deal funnel)
- contacts by lifecycle stage (the contact funnel)
- deals created per week, and the 15 largest open deals

**Deals**:
- average won deal and average sales cycle (last 90 days), open value expected to close in 30 days
- open pipeline value by stage, won value per month, open deals by owner
- the open deals about to close, and the open deals nobody has touched for 30 days

**Contacts & companies**:
- contacts, new contacts in 30 days, contacts without a lifecycle stage, companies
- new contacts per week, new companies per month
- companies by industry, and the newest companies (no contact emails or names are shown)

## What to know

- **Datasets.** Deals (with their pipeline stages), companies and contacts each have a Yes/No switch. A
  dataset that is off is not requested from HubSpot at all.
- **Incremental.** The first sync reads everything. After that each run fetches only records changed since the
  last one. HubSpot's change search cannot see deleted records, so everything is re-read every 7 days
  (a setting) or on **Full resync**; records that are gone are then flagged archived and left out of the dashboard.
- **One portal.** A token belongs to one HubSpot portal. Enter its id as *Expected portal id* to refuse a wrong token.
- **Personal data.** Contacts hold emails and names. Switch contacts off to keep them out of NousViz.
- Scopes, request counts, pagination, rate limiting and retries are in
  [docs/api-limits-and-permissions.md](docs/api-limits-and-permissions.md).

## Assumptions and known limitations

- A deal counts as won when its stage is closed with a probability of 1; open means not closed.
- Amounts are in the portal's currency and are not converted.
- Owners appear as HubSpot owner ids, not names, and deal-to-company links are not synced.
- A deleted record stays in the dashboard until the next full read (at most 7 days by default).
- Tested against a small portal (about 120 deals, 120 contacts, 30 companies). Rate-limit handling and the
  10,000-result search cap were tested only against a fake HubSpot, not a large live account.
- A first full read of about a million contacts may approach the 3600 second job timeout.

## Testing it

You need a HubSpot account (a free one is enough, nothing here is paid) and a private-app token with the three
read scopes above. Without HubSpot, `pytest tests/` runs the whole sync against a fake HubSpot with made-up data.

## Develop

```
pip install httpx psycopg2-binary pyyaml pytest fastapi
pytest tests/                                                    # no database: the database checks are skipped
HS_TEST_DSN=postgresql://postgres:pw@127.0.0.1:55432/hs_test pytest tests/
```

`tests/test_sync.py` runs the sync against a fake HubSpot and a real Postgres; `tests/test_checklist.py` is
NousViz's plugin validation checklist as tests. The database named in `HS_TEST_DSN` is wiped. All test data is
made up.

MIT licence.
