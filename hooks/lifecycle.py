"""
hooks/lifecycle.py: lifecycle hooks for hubspot-analytics.
"""

from __future__ import annotations

import sys
from pathlib import Path

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_PLUGIN_ROOT / "src"))

from nousviz_sdk.hooks import HookContext, HookResult

from hubspot_analytics_client import HubSpotError  # noqa: E402
from hubspot_analytics_store import load_config, portal_problem  # noqa: E402


def on_credentials_saved(ctx: HookContext) -> HookResult:
    """Try the token at once, so a wrong token is known before the first sync."""
    try:
        config = load_config()
        with config.client() as client:
            account = client.account_or_unknown()
    except HubSpotError as exc:
        return HookResult(ok=False, message=f"Saved, but HubSpot did not accept it: {exc}")
    except Exception as exc:  # noqa: BLE001
        return HookResult(ok=False, message=f"Saved, but the check failed: {exc.__class__.__name__}: {exc}")
    problem = portal_problem(config, account)
    if problem:
        return HookResult(ok=False, message=f"Saved, but {problem}")
    where = f"portal {account['portal_id']}" if account["portal_id"] else "HubSpot"
    return HookResult(ok=True, data=account, message=f"Saved. Connected to {where}. Click Run sync to fetch your CRM data.")


def on_first_run_success(ctx: HookContext) -> HookResult:
    return HookResult(ok=True, message="HubSpot Analytics is live: the first sync finished. Open the Overview.")
