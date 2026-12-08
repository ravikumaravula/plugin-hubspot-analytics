# HubSpot API limits and permissions

What the plugin asks HubSpot for, what the token needs, and how the plugin behaves at HubSpot's limits.

Figures for HubSpot's limits are from HubSpot's public developer documentation as the plugin was written. HubSpot changes them by plan and over time, so check [HubSpot's usage guidelines](https://developers.hubspot.com/docs/api/usage-details) before relying on an exact number.

## Permissions (scopes)

The plugin only reads. Create a **private app** in HubSpot (Settings, Integrations, Private Apps) and give it these scopes:

| Scope | Lets the plugin read | If missing |
|---|---|---|
| `crm.objects.deals.read` | deals and the deal pipelines and stages | deals and stages are skipped. The Overview has nothing to show. |
| `crm.objects.companies.read` | companies | companies are skipped. Everything else syncs. |
| `crm.objects.contacts.read` | contacts | contacts are skipped. The contact funnel is empty. |

A missing scope never fails the whole sync. The object is skipped, the run records `missing_scope` and the scope that is needed (visible in the sync log and under `objects` in `GET /api/plugins/hubspot-analytics/health-check` after a run), and the other objects carry on. The run fails only when **nothing** could be synced, or when HubSpot rejects the token (HTTP 401).

**Test connection** (on the Settings tab) asks HubSpot for one record of each object and tells you which of the three the token can read, before you run a sync.

Setting **Contacts** to No stops contacts being requested at all, so no email addresses or names are stored.

## Portal (account) selection

A HubSpot private-app token belongs to exactly one portal, so choosing the token chooses the portal. To guard against pasting the wrong one:

- the plugin reads the portal id from `/account-info/v3/details` and stores it (it is shown after Test connection and kept in `hubspot_sync_state`);
- if you fill in **Expected portal id**, a sync refuses to run when the token is for a different portal, and writes nothing;
- one install holds one portal. If you switch to a token for another portal, the next sync flags the old portal's rows as `archived` (they are not returned any more), so the dashboard shows only the new portal. Rows are keyed by HubSpot record id, so do not point two portals at the same install at the same time.

If a token cannot call the account-details endpoint, the sync still runs and the portal id is blank. Setting an expected portal id then makes the sync stop, because it cannot be checked.

## Choosing what is fetched

In the plugin's settings, **Deals and pipelines**, **Companies** and **Contacts** each have a Yes/No switch. A dataset switched off is not requested from HubSpot at all (no requests, no rows, no scope needed), and **Test connection** only checks the ones that are on. Turning Deals off also skips the pipelines. At least one dataset must stay on.

Data already stored for a dataset you switch off stays in its table, unchanged, until you remove it; it is not refreshed. When you switch it back on, its next run is a full read.

## Full and incremental reads

| Read | When | How | Notices deletions |
|---|---|---|---|
| **Full** | the first sync of a dataset; again every *Full refresh every (days)* (default 7, 0 = never); after **Full resync**; after a dataset was switched off and on again | HubSpot's list endpoint, every record, 100 per page | yes, after a complete read |
| **Incremental** | every other run | HubSpot's search endpoint: records modified since the last run, oldest first | no |

The watermark is the time the last successful read of that dataset **started**, minus 10 minutes. The overlap covers HubSpot's search index, which can take a few seconds to show a change. Records seen twice are harmless because every write is an upsert. A dataset that fails keeps its old watermark, so the next run picks up where the last good one ended.

HubSpot's search stops returning results after 10,000 per query, so a large change set is read in windows (each window starts at the last modified time of the previous one). If more than 10,000 records of one kind were modified at the same instant (a bulk import, for example), search cannot page through them and the run reports an error telling you to use **Full resync**.

**Deleted records:** search cannot see them. They stay in the table (and on the dashboard) until the next full read flags them `archived`. If you need them gone sooner, click **Full resync**, or lower *Full refresh every (days)*.

## What a sync requests

| Request | Page size | Requests |
|---|---|---|
| `GET /account-info/v3/details` | n/a | 1 |
| `GET /crm/v3/pipelines/deals` | n/a | 1 (only when deals are on) |
| **Full:** `GET /crm/v3/objects/{deals,companies,contacts}` | 100 | ceil(records / 100) per dataset |
| **Incremental:** `POST /crm/v3/objects/{...}/search` | 100 | ceil(changed records / 100) per dataset, at least 1 |

Example, a portal with 5,000 deals, 3,000 companies and 40,000 contacts: a full read is about 485 requests. A quiet incremental run is about 5 requests (the account check, the pipelines and one search per dataset). On the default schedule (4 runs a day, a full read once a week) that is about 20 requests a day plus 485 once a week, against about 1,940 a day if every run read everything.

Measured on a fake in-memory HubSpot with 100,000 records: a full read took 1,002 requests; an incremental run with 150 changed records took 5 requests and 0.2 s of plugin time.

## Pagination

The full read follows the list endpoint's `paging.next.after` cursor until HubSpot stops sending one. The incremental read does the same on the search endpoint, within the 10,000-result windows described above.

- A cursor that repeats is treated as an error (the run for that dataset stops and reports it) instead of looping forever.
- Pages are written as they arrive, so a long run keeps its progress.
- Records HubSpot no longer returns are flagged `archived` **only after a complete full read** of that dataset. A run that stops half way (an error, or Cancel) flags nothing, so a failure cannot make data look deleted. Archived rows stay in the tables and are left out of the dashboard.

## Rate limits and retries

HubSpot limits private apps per 10 seconds and per day. At the time of writing the burst limit is 100 requests per 10 seconds on Free and Starter and 190 on Professional and Enterprise, there is a daily allowance (250,000 requests on most plans), and the search endpoint allows about 4 requests a second. The plugin's usage is far below the burst and daily limits, but a busy portal shares the allowance with its other integrations.

Three layers:

1. **Spacing.** Search calls are kept at least 0.25 s apart.
2. **Looking ahead.** HubSpot reports the requests left in the current window in response headers (`X-HubSpot-RateLimit-Remaining`, `...-Interval-Milliseconds`). When 2 or fewer are left, the plugin pauses for the rest of the window instead of waiting to be refused. The number of pauses is recorded as `throttled`, and the daily allowance left (`X-HubSpot-RateLimit-Daily-Remaining`) as `daily_requests_left`, in each run's details.
3. **Retrying.** HTTP 429: the plugin waits (it honours `Retry-After` when HubSpot sends it, otherwise backs off 2, 4, 8 seconds and so on, capped at 60) and retries, up to 6 attempts. The number of waits is recorded as `rate_limited`. HTTP 5xx and network errors get the same retry.

After 6 failed attempts the dataset is reported as an error and the run moves on to the next one. HTTP 401 stops the run at once. HTTP 403 skips the dataset (see Permissions). If the daily allowance is used up by other integrations, datasets fail with an error and the next scheduled run recovers once HubSpot resets it.

## Data it stores and what it does not

- Stored: ids, names, amounts, stage, owner id, dates, lifecycle stage and lead status, and the raw property values it requested (JSON).
- Not stored: notes, emails, calls, meetings, tasks, custom objects, line items, and any property outside the lists in `src/hubspot_analytics_client.py`.
- `hubspot_contacts` holds personal data (email, first and last name). Treat the database accordingly or switch contacts off.
- The token is stored by NousViz in its encrypted credentials table and is never written to a log or a plugin table.

## Known limits

- Deleted records are noticed only by a full read (see above), so they can stay on the dashboard for up to *Full refresh every (days)* days.
- A full read of a very large portal is long: about one request per 100 records. 1,000,000 contacts is about 10,000 requests, which at 0.3 s each is close to the 3,600 s sync timeout. Set *Full refresh every (days)* to 0 and use **Full resync** by hand if that is a problem, and switch off datasets you do not need.
- The throttle and the search window logic follow HubSpot's documentation but were tested against a fake HubSpot, not a live portal.
- Deal owners are stored as HubSpot owner ids, not names (reading names needs `crm.objects.owners.read`).
- Only the deal pipelines are read. Ticket and custom-object pipelines are not.
- Amounts are in the portal's company currency; the plugin does not convert currencies.
- Contact lifecycle stages are the HubSpot standard ones. Custom lifecycle values are grouped under their own name at the end of the funnel.
