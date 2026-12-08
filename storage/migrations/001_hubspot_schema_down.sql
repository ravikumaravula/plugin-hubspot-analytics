-- Manual rollback for 001_hubspot_schema.sql. Drops all synced HubSpot data.
DROP TABLE IF EXISTS hubspot_sync_state;
DROP TABLE IF EXISTS hubspot_companies;
DROP TABLE IF EXISTS hubspot_contacts;
DROP TABLE IF EXISTS hubspot_deals;
DROP TABLE IF EXISTS hubspot_pipeline_stages;
