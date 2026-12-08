"""
src/hubspot_analytics_client.py: the only place that talks to HubSpot.

Read-only. Uses a private-app access token (Authorization: Bearer). Covers
the account details (portal), the deal pipelines and the paged CRM object
lists for contacts, companies and deals.

Paging follows HubSpot's `paging.next.after` cursor. A cursor that repeats is
treated as an error rather than looped on, and a run that ends early never
looks like a complete one (the caller gets an exception, not a short list).
"""

from __future__ import annotations

import datetime as dt
import time
from decimal import Decimal, InvalidOperation
from typing import Any, Iterator

import httpx

BASE_URL = "https://api.hubapi.com"
PAGE_SIZE = 100            # the maximum HubSpot accepts for the list endpoints
MAX_ATTEMPTS = 6
MAX_PAGES = 100_000        # a stop for a runaway cursor: 10 million records

# Properties requested per object. Anything else HubSpot holds is not fetched.
OBJECT_PROPERTIES: dict[str, tuple[str, ...]] = {
    "contacts": ("email", "firstname", "lastname", "lifecyclestage", "hs_lead_status",
                 "hubspot_owner_id"),
    "companies": ("name", "domain", "industry", "hubspot_owner_id"),
    "deals": ("dealname", "amount", "pipeline", "dealstage", "hubspot_owner_id", "closedate"),
}
# The property HubSpot's search sorts and filters on to find recent changes.
MODIFIED_PROPERTY: dict[str, str] = {
    "contacts": "lastmodifieddate",
    "companies": "hs_lastmodifieddate",
    "deals": "hs_lastmodifieddate",
}
# What the token needs for each object (shown to the operator on a 403).
OBJECT_SCOPES: dict[str, str] = {
    "contacts": "crm.objects.contacts.read",
    "companies": "crm.objects.companies.read",
    "deals": "crm.objects.deals.read",
}


class HubSpotError(Exception):
    """A problem the operator can act on; the message is shown as it is."""


class HubSpotAuthError(HubSpotError):
    """HubSpot rejected the token (HTTP 401). The run stops at once."""


class HubSpotScopeError(HubSpotError):
    """The token is valid but may not read this object (HTTP 403)."""


# ── value helpers (HubSpot sends every property as a string) ────────────────

def parse_timestamp(value: Any) -> dt.datetime | None:
    """An ISO 8601 time, or epoch milliseconds, as an aware datetime. None
    for empty or unreadable values (a missing close date is normal)."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.lstrip("-").isdigit():
        try:
            return dt.datetime.fromtimestamp(int(text) / 1000, tz=dt.timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    try:
        when = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=dt.timezone.utc)


def parse_amount(value: Any) -> Decimal | None:
    """A deal amount. Empty, non-numeric and non-finite values are None."""
    text = str(value if value is not None else "").strip()
    if not text:
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def parse_bool(value: Any) -> bool:
    return str(value).strip().lower() == "true"


def _wait_seconds(header: str | None, attempt: int) -> float:
    try:
        return max(0.5, min(float(header), 60.0))
    except (TypeError, ValueError):
        return float(min(2 ** attempt, 60))


def _message(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:200]
    return str(body.get("message") or body.get("error") or "")[:300] if isinstance(body, dict) else ""


class HubSpotClient:
    SEARCH_GAP = 0.25          # seconds between search calls: HubSpot allows about 4 a second
    SEARCH_CAP = 10_000        # HubSpot's search stops returning results after this many per query
    LOW_QUOTA = 2              # slow down when this few requests are left in the 10-second window

    def __init__(self, access_token: str, *, transport: httpx.BaseTransport | None = None,
                 sleep=time.sleep, clock=time.monotonic) -> None:
        if not access_token:
            raise HubSpotAuthError("No HubSpot access token saved. Add it on the Settings tab.")
        self._sleep = sleep
        self._clock = clock
        self._last_search = -1e9
        self._http = httpx.Client(
            base_url=BASE_URL, timeout=60.0, transport=transport,
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json",
                     "User-Agent": "nousviz-hubspot-analytics"})
        self.requests = 0
        self.rate_limited = 0
        self.throttled = 0
        self.daily_remaining: int | None = None

    def __enter__(self) -> "HubSpotClient":
        return self

    def __exit__(self, *_exc) -> None:
        self._http.close()

    # ── transport ────────────────────────────────────────────────────────────

    def _get(self, path: str, params: dict[str, Any] | None = None, *, what: str = "HubSpot") -> dict[str, Any]:
        return self._call("GET", path, params=params, what=what)

    def _after(self, r: httpx.Response) -> None:
        """Use HubSpot's own quota headers: pause before the window is empty
        instead of waiting for a 429."""
        def number(name: str) -> int | None:
            try:
                return int(r.headers[name])
            except (KeyError, ValueError):
                return None
        daily = number("X-HubSpot-RateLimit-Daily-Remaining")
        if daily is not None:
            self.daily_remaining = daily
        left, window = number("X-HubSpot-RateLimit-Remaining"), number("X-HubSpot-RateLimit-Interval-Milliseconds")
        if left is not None and window and left <= self.LOW_QUOTA:
            self.throttled += 1
            self._sleep(min(window / 1000, 11.0))

    def _call(self, method: str, path: str, *, params: dict[str, Any] | None = None,
              json: dict[str, Any] | None = None, what: str = "HubSpot") -> dict[str, Any]:
        last = ""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            self.requests += 1
            try:
                r = self._http.request(method, path, params=params, json=json)
            except httpx.HTTPError as exc:
                last = f"{exc.__class__.__name__}: {exc}"
                self._sleep(min(2 ** attempt, 30))
                continue
            self._after(r)
            if r.status_code == 429:
                # Burst limit (per 10 seconds) or daily limit: wait and retry.
                self.rate_limited += 1
                last = "HubSpot's rate limit (HTTP 429)"
                self._sleep(_wait_seconds(r.headers.get("Retry-After"), attempt))
                continue
            if r.status_code >= 500:
                last = f"HubSpot server error (HTTP {r.status_code})"
                self._sleep(min(2 ** attempt, 30))
                continue
            if r.status_code == 401:
                raise HubSpotAuthError(
                    "HubSpot rejected the access token (HTTP 401). Create a new private-app token "
                    "and paste it on the Settings tab.")
            if r.status_code == 403:
                raise HubSpotScopeError(f"The token may not read {what} (HTTP 403). {_message(r)}".strip())
            if r.status_code >= 300:
                raise HubSpotError(f"HubSpot answered HTTP {r.status_code} for {what}: {_message(r)}")
            try:
                body = r.json()
            except ValueError:
                raise HubSpotError(f"HubSpot's reply for {what} was not JSON.")
            return body if isinstance(body, dict) else {"results": body}
        raise HubSpotError(f"Gave up on {what} after {MAX_ATTEMPTS} tries: {last}.")

    # ── account ──────────────────────────────────────────────────────────────

    def account(self) -> dict[str, Any]:
        """Which portal the token belongs to. Needs no CRM scope."""
        body = self._get("/account-info/v3/details", what="the account details")
        return {
            "portal_id": str(body.get("portalId") or ""),
            "account_type": body.get("accountType"),
            "time_zone": body.get("timeZone"),
            "currency": body.get("companyCurrency"),
            "data_hosting": body.get("dataHostingLocation"),
        }

    def account_or_unknown(self) -> dict[str, Any]:
        """Like account(), but a token that may not call it gives an empty
        portal id instead of an error: the sync does not need it."""
        try:
            return self.account()
        except HubSpotScopeError:
            return {"portal_id": "", "account_type": None, "time_zone": None, "currency": None, "data_hosting": None}

    # ── pipelines ────────────────────────────────────────────────────────────

    def deal_pipelines(self) -> list[dict[str, Any]]:
        """One row per stage, with its pipeline, order and whether it closes
        a deal as won. HubSpot marks a stage closed with metadata.isClosed and
        won with probability 1.0."""
        body = self._get("/crm/v3/pipelines/deals", what="deal pipelines")
        rows: list[dict[str, Any]] = []
        for pipeline in body.get("results") or []:
            for stage in pipeline.get("stages") or []:
                meta = stage.get("metadata") or {}
                closed = parse_bool(meta.get("isClosed"))
                try:
                    probability = Decimal(str(meta.get("probability")))
                except InvalidOperation:
                    probability = None
                rows.append({
                    "pipeline_id": str(pipeline["id"]),
                    "pipeline_label": pipeline.get("label") or str(pipeline["id"]),
                    "stage_id": str(stage["id"]),
                    "stage_label": stage.get("label") or str(stage["id"]),
                    "display_order": int(stage.get("displayOrder") or 0),
                    "is_closed": closed,
                    "is_closed_won": closed and probability is not None and probability >= 1,
                    "probability": probability,
                })
        return rows

    # ── objects ──────────────────────────────────────────────────────────────

    def access(self, kinds: tuple[str, ...] | list[str] | None = None) -> dict[str, bool]:
        """Which objects this token may read, found by asking for one record
        of each (only the ones asked about). Only a 403 means 'no'; any
        other failure is raised."""
        found: dict[str, bool] = {}
        for kind in kinds or OBJECT_PROPERTIES:
            try:
                self._get(f"/crm/v3/objects/{kind}", {"limit": 1}, what=kind)
                found[kind] = True
            except HubSpotScopeError:
                found[kind] = False
        return found

    def objects(self, kind: str) -> Iterator[list[dict[str, Any]]]:
        """Every record of `kind` ('contacts', 'companies' or 'deals'), one
        page at a time, following the `after` cursor to the end."""
        if kind not in OBJECT_PROPERTIES:
            raise ValueError(f"Unknown HubSpot object: {kind}")
        params: dict[str, Any] = {"limit": PAGE_SIZE, "archived": "false",
                                  "properties": ",".join(OBJECT_PROPERTIES[kind])}
        seen: set[str] = set()
        for _ in range(MAX_PAGES):
            body = self._get(f"/crm/v3/objects/{kind}", params, what=kind)
            yield list(body.get("results") or [])
            after = ((body.get("paging") or {}).get("next") or {}).get("after")
            if not after:
                return
            after = str(after)
            if after in seen:
                raise HubSpotError(f"HubSpot returned the same page cursor twice while reading {kind}; stopped.")
            seen.add(after)
            params["after"] = after
        raise HubSpotError(f"Stopped reading {kind} after {MAX_PAGES} pages.")

    def changed_since(self, kind: str, since: dt.datetime) -> Iterator[list[dict[str, Any]]]:
        """Records of `kind` modified at or after `since`, oldest first, one
        page at a time, using HubSpot's search.

        Search stops after SEARCH_CAP results per query, so a large change set
        is read in windows: when a window is full, the next one starts at the
        last modified time seen. Records on a window's edge come twice, which
        is harmless because writes are upserts. Search cannot see deleted
        records: the sync's periodic full read covers those.
        """
        if kind not in OBJECT_PROPERTIES:
            raise ValueError(f"Unknown HubSpot object: {kind}")
        prop = MODIFIED_PROPERTY[kind]
        start = since if since.tzinfo else since.replace(tzinfo=dt.timezone.utc)
        for _ in range(MAX_PAGES):
            after: str | None = None
            read = 0
            newest = start
            seen: set[str] = set()
            while True:
                body = {"filterGroups": [{"filters": [
                            {"propertyName": prop, "operator": "GTE", "value": str(int(start.timestamp() * 1000))}]}],
                        "sorts": [{"propertyName": prop, "direction": "ASCENDING"}],
                        "properties": list(OBJECT_PROPERTIES[kind]), "limit": PAGE_SIZE}
                if after:
                    body["after"] = after
                gap = self.SEARCH_GAP - (self._clock() - self._last_search)
                if gap > 0:
                    self._sleep(gap)
                self._last_search = self._clock()
                reply = self._call("POST", f"/crm/v3/objects/{kind}/search", json=body, what=f"changed {kind}")
                page = list(reply.get("results") or [])
                yield page
                read += len(page)
                for rec in page:
                    when = parse_timestamp(rec.get("updatedAt"))
                    if when and when > newest:
                        newest = when
                after = ((reply.get("paging") or {}).get("next") or {}).get("after")
                if not after:
                    return
                after = str(after)
                if after in seen:
                    raise HubSpotError(f"HubSpot returned the same search cursor twice while reading {kind}; stopped.")
                seen.add(after)
                if read >= self.SEARCH_CAP:
                    break
            if newest <= start:
                raise HubSpotError(
                    f"More than {self.SEARCH_CAP} {kind} changed at the same instant, which a search cannot page "
                    "through. Run a full resync.")
            start = newest
        raise HubSpotError(f"Stopped reading changed {kind} after {MAX_PAGES} windows.")
