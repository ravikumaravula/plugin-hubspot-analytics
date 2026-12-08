"""
api/routes.py: HTTP routes for hubspot-analytics.

Mounted at /api/plugins/hubspot-analytics/*. Every data route also requires a
logged-in user (defence in depth). No route is named after a core-reserved
word (connections, settings, sync): core answers those first.
"""

from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from nousviz_sdk import get_pg_conn, log_event

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_PLUGIN_ROOT / "src"))

from hubspot_analytics_client import HubSpotError  # noqa: E402
from hubspot_analytics_store import count_rows, get_state, load_config, portal_problem, set_state  # noqa: E402

router = APIRouter()
PLUGIN_SLUG = "hubspot-analytics"
BASE = f"/plugins/{PLUGIN_SLUG}"


def _read_plugin_version() -> str:
    try:
        text = (_PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8")
        match = re.search(r"^version:\s*([0-9][0-9a-zA-Z.\-]*)\s*$", text, re.M)
        return match.group(1) if match else "0.0.0"
    except OSError:
        return "0.0.0"


PLUGIN_VERSION = _read_plugin_version()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _require_analyst(request: Request) -> str:
    identity = getattr(request.state, "user_identity", None)
    if not identity:
        raise HTTPException(status_code=401, detail="Authentication required")
    return identity


def _record_action_run(*, job_id: str, status: str, duration_ms: int, detail: dict[str, Any]) -> None:
    """A job_runs row, so the setup checklist's "test" step ticks."""
    try:
        with get_pg_conn() as conn:
            conn.cursor().execute(
                """INSERT INTO job_runs (job_id, status, source, started_at, completed_at, duration_ms, details)
                   VALUES (%s, %s, 'manual', now(), now(), %s, %s::jsonb)""",
                (job_id, status, duration_ms, json.dumps(detail)))
            conn.commit()
    except Exception as exc:  # noqa: BLE001
        log_event("warn", f"Failed to write job_runs row for {job_id}",
                  detail={"error": f"{exc.__class__.__name__}: {exc}"})


# ── Health ──────────────────────────────────────────────────────────────────

@router.get(f"{BASE}/health-check")
def health_check() -> dict[str, Any]:
    """The version running on this host and how much is stored. No names."""
    try:
        counts = count_rows()
        last = get_state("last_run")
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"Health check failed: {exc.__class__.__name__}")
    return {"plugin": PLUGIN_SLUG, "version": PLUGIN_VERSION, "ok": True, "rows": counts,
            "last_sync_at": last.get("at"), "objects": last.get("objects"), "portal_id": last.get("portal_id"),
            "as_of": _now_iso()}


# ── Actions ─────────────────────────────────────────────────────────────────

@router.post(f"{BASE}/test-connection")
def test_connection(_: str = Depends(_require_analyst)) -> dict[str, Any]:
    """Check the saved token: which portal it is for and which objects it may read."""
    started = time.monotonic()
    job = f"hook:{PLUGIN_SLUG}:test_connection"

    def fail(message: str, stage: str) -> dict[str, Any]:
        _record_action_run(job_id=job, status="error", duration_ms=int((time.monotonic() - started) * 1000),
                           detail={"stage": stage, "error": message[:500]})
        log_event("error", "HubSpot test connection failed", detail={"stage": stage, "error": message[:500]})
        return {"ok": False, "level": "error", "toast": message[:400]}

    try:
        config = load_config()
        with config.client() as client:
            account = client.account_or_unknown()
            access = client.access(config.kinds())
    except HubSpotError as exc:
        return fail(str(exc), "hubspot")
    except Exception as exc:  # noqa: BLE001
        return fail(f"{exc.__class__.__name__}: {exc}", "unexpected")

    problem = portal_problem(config, account)
    if problem:
        return fail(problem, "portal")
    set_state("portal", {**account, "checked_at": _now_iso(), "access": access})
    denied = [k for k, ok in access.items() if not ok]
    where = f"portal {account['portal_id']}" if account["portal_id"] else "HubSpot"
    _record_action_run(job_id=job, status="success", duration_ms=int((time.monotonic() - started) * 1000),
                       detail={"portal_id": account["portal_id"], "access": access})
    if denied:
        return {"ok": True, "level": "warning", "refetch": True,
                "toast": f"Connected to {where}, but the token cannot read: "
                         f"{', '.join(denied)}. Add the matching read scope to the private app. "
                         "Those datasets will be skipped."}
    return {"ok": True, "level": "info", "refetch": True,
            "toast": f"Connected to {where}. Deals, companies and contacts are readable."}


@router.post(f"{BASE}/sync-now")
def sync_now(_: str = Depends(_require_analyst)) -> dict[str, Any]:
    """Queue a sync for the jobs worker; never run it inside the request."""
    job_id = f"sync:{PLUGIN_SLUG}"
    try:
        with get_pg_conn() as conn:
            cur = conn.cursor()
            cur.execute("""SELECT EXISTS (SELECT 1 FROM job_runs WHERE job_id = %s
                                          AND status IN ('queued', 'running', 'cancelling', 'paused'))""", (job_id,))
            if cur.fetchone()[0]:
                return {"level": "warning", "toast": "A sync is already running. Watch the Overview.",
                        "navigate": f"/plugin/{PLUGIN_SLUG}"}
            cur.execute("""INSERT INTO job_runs (job_id, status, source, started_at, details)
                           VALUES (%s, 'queued', 'manual', now(), %s::jsonb) RETURNING id""",
                        (job_id, json.dumps({"via": "plugin_action"})))
            run_id = cur.fetchone()[0]
            conn.commit()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"Could not queue the sync: {exc.__class__.__name__}")
    return {"level": "info", "toast": f"Sync queued (job #{run_id}). The Overview shows its progress.",
            "navigate": f"/plugin/{PLUGIN_SLUG}"}


@router.post(f"{BASE}/full-resync")
def full_resync(_: str = Depends(_require_analyst)) -> dict[str, Any]:
    """Forget where each dataset was and queue a sync, so the next run reads
    everything again (and notices records deleted in HubSpot)."""
    set_state("cursor", {})
    return sync_now(_)
