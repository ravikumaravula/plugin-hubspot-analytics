"""
src/hubspot_analytics_store.py: settings, sync state and database writes.

Shared by the sync, the hooks and the routes. The token and settings come
through the SDK only (never os.environ).
"""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from psycopg2.extras import execute_values

from nousviz_sdk import get_credential, get_pg_conn
from nousviz_sdk.settings import get_connection_field, get_setting

from hubspot_analytics_client import (
    HubSpotAuthError,
    HubSpotClient,
    parse_amount,
    parse_timestamp,
)

PLUGIN_SLUG = "hubspot-analytics"
OBJECT_KINDS: tuple[str, ...] = ("deals", "companies", "contacts")   # deals first: the dashboard needs them most


DEFAULT_FULL_REFRESH_DAYS = 7
MAX_FULL_REFRESH_DAYS = 90


@dataclass
class Config:
    access_token: str
    expected_portal_id: str
    enabled: dict[str, bool]          # which datasets to fetch: deals, companies, contacts
    full_refresh_days: int            # 0 = never re-read everything after the first sync

    def kinds(self) -> list[str]:
        return [k for k in OBJECT_KINDS if self.enabled.get(k)]

    def client(self, **kw) -> HubSpotClient:
        return HubSpotClient(self.access_token, **kw)


def load_config() -> Config:
    """Raises HubSpotAuthError when no token is saved."""
    token = (get_credential(PLUGIN_SLUG, "access_token") or "").strip()
    if not token:
        raise HubSpotAuthError("No HubSpot access token saved. Add it on the Settings tab.")
    return Config(
        access_token=token,
        expected_portal_id=str(get_connection_field(PLUGIN_SLUG, "expected_portal_id") or "").strip(),
        enabled={k: _is_on(get_setting(PLUGIN_SLUG, f"sync_{k}")) for k in OBJECT_KINDS},
        full_refresh_days=_days(get_setting(PLUGIN_SLUG, "full_refresh_days")),
    )


def _is_on(value: Any) -> bool:
    """A yes/no setting. Only an explicit no (or false, off, 0) turns it off;
    unset or blank is on, as the default says."""
    return str(value if value is not None else "").strip().lower() not in ("no", "false", "off", "0")


def _days(value: Any) -> int:
    try:
        n = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return DEFAULT_FULL_REFRESH_DAYS
    return max(0, min(MAX_FULL_REFRESH_DAYS, n))


def portal_problem(config: Config, account: dict[str, Any]) -> str | None:
    """Why this token must not be used, or None. Only set when the operator
    entered an expected portal id."""
    if not config.expected_portal_id:
        return None
    if not account["portal_id"]:
        return (f"The connection expects portal {config.expected_portal_id}, but this token cannot show which "
                "portal it is for. Clear the expected portal id or use a token that can.")
    if account["portal_id"] != config.expected_portal_id:
        return (f"This token belongs to HubSpot portal {account['portal_id']}, but the connection is set to portal "
                f"{config.expected_portal_id}. Nothing was synced. Paste the right token or clear the expected portal id.")
    return None


# ── state ────────────────────────────────────────────────────────────────────

def get_state(key: str) -> dict[str, Any]:
    with get_pg_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT value FROM hubspot_sync_state WHERE key = %s", (key,))
        row = cur.fetchone()
    value = row[0] if row else {}
    if isinstance(value, str):
        value = json.loads(value)
    return value if isinstance(value, dict) else {}


def set_state(key: str, value: dict[str, Any]) -> None:
    with get_pg_conn() as conn:
        conn.cursor().execute(
            """INSERT INTO hubspot_sync_state (key, value, updated_at) VALUES (%s, %s::jsonb, now())
               ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()""",
            (key, json.dumps(value, default=str)))
        conn.commit()


# ── writes ───────────────────────────────────────────────────────────────────

def upsert_stages(rows: Iterable[dict[str, Any]], stamp: dt.datetime) -> int:
    """Replace the stage list. Stages HubSpot no longer has are removed: the
    table is a small copy of the current pipeline setup, not history."""
    rows = list(rows)
    with get_pg_conn() as conn:
        cur = conn.cursor()
        if rows:
            execute_values(
                cur,
                """INSERT INTO hubspot_pipeline_stages
                       (pipeline_id, pipeline_label, stage_id, stage_label, display_order,
                        is_closed, is_closed_won, probability, synced_at)
                   VALUES %s
                   ON CONFLICT (pipeline_id, stage_id) DO UPDATE SET
                       pipeline_label = EXCLUDED.pipeline_label, stage_label = EXCLUDED.stage_label,
                       display_order = EXCLUDED.display_order, is_closed = EXCLUDED.is_closed,
                       is_closed_won = EXCLUDED.is_closed_won, probability = EXCLUDED.probability,
                       synced_at = EXCLUDED.synced_at""",
                [(r["pipeline_id"], r["pipeline_label"], r["stage_id"], r["stage_label"], r["display_order"],
                  r["is_closed"], r["is_closed_won"], r["probability"], stamp) for r in rows])
            cur.execute("DELETE FROM hubspot_pipeline_stages WHERE synced_at < %s", (stamp,))
        conn.commit()
    return len(rows)


def _row_deal(rec: dict[str, Any], stamp: dt.datetime) -> tuple:
    p = rec.get("properties") or {}
    return (str(rec["id"]), p.get("dealname"), parse_amount(p.get("amount")), p.get("pipeline"), p.get("dealstage"),
            p.get("hubspot_owner_id"), parse_timestamp(p.get("closedate")), parse_timestamp(rec.get("createdAt")),
            parse_timestamp(rec.get("updatedAt")), json.dumps(p), stamp)


def _row_company(rec: dict[str, Any], stamp: dt.datetime) -> tuple:
    p = rec.get("properties") or {}
    return (str(rec["id"]), p.get("name"), p.get("domain"), p.get("industry"), p.get("hubspot_owner_id"),
            parse_timestamp(rec.get("createdAt")), parse_timestamp(rec.get("updatedAt")), json.dumps(p), stamp)


def _row_contact(rec: dict[str, Any], stamp: dt.datetime) -> tuple:
    p = rec.get("properties") or {}
    return (str(rec["id"]), p.get("email"), p.get("firstname"), p.get("lastname"), p.get("lifecyclestage"),
            p.get("hs_lead_status"), p.get("hubspot_owner_id"), parse_timestamp(rec.get("createdAt")),
            parse_timestamp(rec.get("updatedAt")), json.dumps(p), stamp)


_UPSERTS: dict[str, tuple[str, Callable[[dict[str, Any], dt.datetime], tuple]]] = {
    "deals": (
        """INSERT INTO hubspot_deals (id, name, amount, pipeline_id, stage_id, owner_id, close_date,
                                      created_hs, updated_hs, properties, synced_at)
           VALUES %s ON CONFLICT (id) DO UPDATE SET
               name = EXCLUDED.name, amount = EXCLUDED.amount, pipeline_id = EXCLUDED.pipeline_id,
               stage_id = EXCLUDED.stage_id, owner_id = EXCLUDED.owner_id, close_date = EXCLUDED.close_date,
               created_hs = EXCLUDED.created_hs, updated_hs = EXCLUDED.updated_hs,
               properties = EXCLUDED.properties, archived = false, synced_at = EXCLUDED.synced_at""",
        _row_deal),
    "companies": (
        """INSERT INTO hubspot_companies (id, name, domain, industry, owner_id, created_hs, updated_hs,
                                          properties, synced_at)
           VALUES %s ON CONFLICT (id) DO UPDATE SET
               name = EXCLUDED.name, domain = EXCLUDED.domain, industry = EXCLUDED.industry,
               owner_id = EXCLUDED.owner_id, created_hs = EXCLUDED.created_hs, updated_hs = EXCLUDED.updated_hs,
               properties = EXCLUDED.properties, archived = false, synced_at = EXCLUDED.synced_at""",
        _row_company),
    "contacts": (
        """INSERT INTO hubspot_contacts (id, email, first_name, last_name, lifecycle_stage, lead_status, owner_id,
                                         created_hs, updated_hs, properties, synced_at)
           VALUES %s ON CONFLICT (id) DO UPDATE SET
               email = EXCLUDED.email, first_name = EXCLUDED.first_name, last_name = EXCLUDED.last_name,
               lifecycle_stage = EXCLUDED.lifecycle_stage, lead_status = EXCLUDED.lead_status,
               owner_id = EXCLUDED.owner_id, created_hs = EXCLUDED.created_hs, updated_hs = EXCLUDED.updated_hs,
               properties = EXCLUDED.properties, archived = false, synced_at = EXCLUDED.synced_at""",
        _row_contact),
}


def upsert_objects(kind: str, records: list[dict[str, Any]], stamp: dt.datetime) -> int:
    """Insert or update one page of records. A record id repeated within the
    page is written once (Postgres refuses a batch that touches a row twice)."""
    sql, build = _UPSERTS[kind]
    unique = {str(r["id"]): r for r in records if r.get("id") is not None}
    if not unique:
        return 0
    with get_pg_conn() as conn:
        cur = conn.cursor()
        execute_values(cur, sql, [build(r, stamp) for r in unique.values()])
        conn.commit()
    return len(unique)


_ARCHIVE_UNSEEN = {
    "deals": "UPDATE hubspot_deals SET archived = true WHERE synced_at < %s AND NOT archived",
    "companies": "UPDATE hubspot_companies SET archived = true WHERE synced_at < %s AND NOT archived",
    "contacts": "UPDATE hubspot_contacts SET archived = true WHERE synced_at < %s AND NOT archived",
}


def archive_unseen(kind: str, stamp: dt.datetime) -> int:
    """After a COMPLETE read of `kind`: flag the stored records HubSpot did
    not return this time (deleted or archived there). Never called after a
    partial read, so a failed run cannot hide data."""
    with get_pg_conn() as conn:
        cur = conn.cursor()
        cur.execute(_ARCHIVE_UNSEEN[kind], (stamp,))
        n = cur.rowcount
        conn.commit()
    return n


def count_rows() -> dict[str, int]:
    with get_pg_conn() as conn:
        cur = conn.cursor()
        cur.execute("""SELECT (SELECT count(*) FROM hubspot_deals WHERE NOT archived),
                              (SELECT count(*) FROM hubspot_companies WHERE NOT archived),
                              (SELECT count(*) FROM hubspot_contacts WHERE NOT archived),
                              (SELECT count(*) FROM hubspot_pipeline_stages)""")
        d, c, p, s = cur.fetchone()
    return {"deals": int(d), "companies": int(c), "contacts": int(p), "stages": int(s)}
