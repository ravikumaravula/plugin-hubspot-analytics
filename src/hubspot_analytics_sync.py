"""
src/hubspot_analytics_sync.py: the sync (every 6 hours and on Run sync).

Order: account check, deal pipelines, then the switched-on datasets (deals,
companies, contacts). A switched-off dataset is not requested at all.

Each dataset is read in one of two ways:
  full         every record, through HubSpot's list endpoint (no 10,000 cap).
               The first sync, and again every `full_refresh_days`. It is the
               only read that notices records deleted in HubSpot, and only a
               complete one may flag them archived.
  incremental  only records modified since the last run, through search.
Writes are upserts either way, so a repeated or overlapping read never
duplicates a row.

One object the token may not read (HTTP 403) is skipped and reported; a
rejected token (HTTP 401) stops the run at once.
"""

from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from nousviz_sdk.sync import BaseSyncScript
from nousviz_sdk.jobs import check_cancelled, heartbeat
from nousviz_sdk import log_event

from hubspot_analytics_client import (
    OBJECT_SCOPES,
    HubSpotAuthError,
    HubSpotClient,
    HubSpotError,
    HubSpotScopeError,
)
import hubspot_analytics_store as store

PLUGIN_SLUG = store.PLUGIN_SLUG


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


# Search is eventually consistent (a change can take seconds to appear), so each
# incremental read starts a little before the last one began.
OVERLAP = dt.timedelta(minutes=10)


def plan(cursor: dict[str, Any] | None, now: dt.datetime, full_refresh_days: int) -> tuple[str, dt.datetime | None]:
    """('full', None) or ('incremental', since) for one object.

    Full when nothing was synced yet, or when the last full read is older than
    the refresh interval (0 turns that off). A full read is the only thing
    that notices records deleted in HubSpot."""
    if not cursor or not cursor.get("watermark") or not cursor.get("last_full"):
        return "full", None
    try:
        watermark = dt.datetime.fromisoformat(cursor["watermark"])
        last_full = dt.datetime.fromisoformat(cursor["last_full"])
    except ValueError:
        return "full", None
    if full_refresh_days and now - last_full >= dt.timedelta(days=full_refresh_days):
        return "full", None
    return "incremental", watermark


class HubSpotAnalyticsSync(BaseSyncScript):
    plugin_id = PLUGIN_SLUG

    def run(self, since: Any = None) -> dict[str, Any]:
        config = store.load_config()
        wanted = config.kinds()
        if not wanted:
            raise HubSpotError("Every dataset is switched off in the plugin settings. Turn on at least one.")
        totals = {"stages": 0, "deals": 0, "companies": 0, "contacts": 0}
        archived = {"deals": 0, "companies": 0, "contacts": 0}
        status: dict[str, dict[str, Any]] = {}
        cursors = store.get_state("cursor")
        with config.client() as client:
            account = client.account_or_unknown()
            problem = store.portal_problem(config, account)
            if problem:
                raise HubSpotError(problem)
            store.set_state("portal", {**account, "checked_at": _now().isoformat()})
            log_event("info", "HubSpot sync starting", detail={"portal_id": account["portal_id"], "datasets": wanted})

            # A dataset that is switched off is not requested. Forget where it
            # was, so turning it back on starts with a full read instead of
            # trusting a watermark that has gone stale.
            for kind in store.OBJECT_KINDS:
                if kind not in wanted:
                    status[kind] = {"status": "off"}
                    cursors.pop(kind, None)

            if "deals" in wanted:
                heartbeat(progress={"phase": "pipelines"})
                try:
                    totals["stages"] = store.upsert_stages(client.deal_pipelines(), _now())
                    status["stages"] = {"status": "success"}
                except HubSpotScopeError as exc:
                    status["stages"] = {"status": "missing_scope", "needs": OBJECT_SCOPES["deals"], "error": str(exc)[:300]}
                except HubSpotAuthError:
                    raise
                except HubSpotError as exc:
                    status["stages"] = {"status": "error", "error": str(exc)[:300]}
            else:
                status["stages"] = {"status": "off"}

            for kind in wanted:
                if check_cancelled():
                    return self._finish(totals, archived, status, account, client, cursors, cancelled=True)
                heartbeat(progress={"phase": kind, "rows": totals[kind]})
                mode, watermark = plan(cursors.get(kind), _now(), config.full_refresh_days)
                try:
                    started = _now()
                    totals[kind], archived[kind] = self._sync_kind(client, kind, mode, watermark)
                    cursors[kind] = {
                        "watermark": (started - OVERLAP).isoformat(),
                        "last_full": started.isoformat() if mode == "full" else (cursors.get(kind) or {}).get("last_full"),
                    }
                    store.set_state("cursor", cursors)     # saved per dataset: a later failure keeps this progress
                    status[kind] = {"status": "success", "mode": mode, "rows": totals[kind]}
                except _Cancelled:
                    return self._finish(totals, archived, status, account, client, cursors, cancelled=True)
                except HubSpotScopeError as exc:
                    status[kind] = {"status": "missing_scope", "needs": OBJECT_SCOPES[kind], "error": str(exc)[:300]}
                    log_event("warn", f"HubSpot {kind} skipped: token lacks {OBJECT_SCOPES[kind]}")
                except HubSpotAuthError:
                    raise
                except HubSpotError as exc:
                    status[kind] = {"status": "error", "mode": mode, "error": str(exc)[:300]}
                    log_event("error", f"HubSpot {kind} sync failed", detail={"error": str(exc)[:300]})
            store.set_state("cursor", cursors)

        if all(status[k]["status"] != "success" for k in wanted):
            first = next(status[k] for k in wanted if status[k]["status"] != "success")
            raise HubSpotError("Nothing could be synced. First problem: " + str(first.get("error") or first["status"]))
        return self._finish(totals, archived, status, account, client, cursors)

    def _sync_kind(self, client: HubSpotClient, kind: str, mode: str, watermark: dt.datetime | None) -> tuple[int, int]:
        """Write one dataset; returns (rows written, rows flagged archived).
        Only a complete full read may flag records as gone."""
        stamp = _now()
        rows = 0
        pages = client.objects(kind) if mode == "full" else client.changed_since(kind, watermark)
        for page in pages:
            rows += store.upsert_objects(kind, page, stamp)
            heartbeat(progress={"phase": kind, "mode": mode, "rows": rows})
            if check_cancelled():
                raise _Cancelled()
        return rows, (store.archive_unseen(kind, stamp) if mode == "full" else 0)

    def _finish(self, totals: dict[str, int], archived: dict[str, int], status: dict[str, Any],
                account: dict[str, Any], client: HubSpotClient, cursors: dict[str, Any], **more: Any) -> dict[str, Any]:
        failed = [k for k, v in status.items() if v["status"] in ("error", "missing_scope")]
        rows = sum(totals.values())
        details = {"rows": totals, "archived": archived, "objects": status, "portal_id": account["portal_id"],
                   "requests": client.requests, "rate_limited": client.rate_limited, "throttled": client.throttled,
                   "daily_requests_left": client.daily_remaining, **more}
        store.set_state("cursor", cursors)
        store.set_state("last_run", {"at": _now().isoformat(), **details})
        self.log_sync_result(rows_synced=rows, rows_failed=len(failed), details=details)
        log_event("warn" if failed else "info", "HubSpot sync finished", detail=details)
        return {"rows_synced": rows, **details}


class _Cancelled(Exception):
    """The operator pressed Cancel; the partial object is left unswept."""


if __name__ == "__main__":
    HubSpotAnalyticsSync().main()
