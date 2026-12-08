# plugin-hubspot-analytics

A [NousViz](https://github.com/nousviz/nousviz-app) plugin that copies HubSpot CRM
data (contacts, companies, deals, pipeline stages) into Postgres and shows a
pipeline and funnel dashboard.

> **Status: work in progress.** The schema and dashboard exist; the sync script,
> connection test and tests are being added. Setup, scopes, API limits and
> screenshots will be documented here before the first release.

Built for the NousViz *HubSpot Analytics Plugin* bounty.

## Data

| Table | One row per |
|---|---|
| `hubspot_pipeline_stages` | pipeline stage |
| `hubspot_deals` | deal |
| `hubspot_contacts` | contact (holds emails and names: personal data) |
| `hubspot_companies` | company |
| `hubspot_sync_state` | checkpoint key |

## License

MIT
