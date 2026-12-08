"""
Tests for hubspot-analytics, without NousViz and without HubSpot.

The SDK is replaced by small stand-ins and HubSpot by an in-memory server
(httpx.MockTransport) that pages, rate-limits and refuses on demand.

    pip install httpx psycopg2-binary pyyaml pytest
    pytest tests/                                       # client tests only
    HS_TEST_DSN=postgresql://postgres:pw@127.0.0.1:55432/hs_test pytest tests/

The database named in HS_TEST_DSN is wiped: every hubspot_ table is dropped
and recreated from storage/migrations. Never point it at a real install.
All names, emails and amounts here are made up.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import os
import re
import sys
import types
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
DSN = os.environ.get("HS_TEST_DSN", "")
SETTINGS: dict[str, object] = {}
CREDS: dict[str, str] = {"access_token": "pat-test"}
EVENTS: list[tuple[str, str]] = []
CANCEL = {"after_calls": None, "calls": 0}


# ── SDK stand-ins, installed before the plugin modules are imported ──────────

@contextlib.contextmanager
def get_pg_conn():
    import psycopg2
    conn = psycopg2.connect(DSN)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


class BaseSyncScript:
    def log_sync_result(self, **kw) -> None:
        self.logged = kw


def check_cancelled() -> bool:
    CANCEL["calls"] += 1
    limit = CANCEL["after_calls"]
    return limit is not None and CANCEL["calls"] > limit


def _install_sdk() -> None:
    sdk = types.ModuleType("nousviz_sdk")
    sdk.get_pg_conn = get_pg_conn
    sdk.get_credential = lambda plugin, key, **_: CREDS.get(key)
    sdk.log_event = lambda level, message, detail=None, **_: EVENTS.append((level, message))
    settings = types.ModuleType("nousviz_sdk.settings")
    settings.get_connection_field = lambda plugin, name, default=None: SETTINGS.get(name, default)
    settings.get_setting = lambda plugin, key, default=None: SETTINGS.get(key, default)
    sync = types.ModuleType("nousviz_sdk.sync")
    sync.BaseSyncScript = BaseSyncScript
    jobs = types.ModuleType("nousviz_sdk.jobs")
    jobs.check_cancelled = check_cancelled
    jobs.heartbeat = lambda progress=None: None
    hooks = types.ModuleType("nousviz_sdk.hooks")

    class HookResult:
        def __init__(self, ok, message="", data=None):
            self.ok, self.message, self.data = ok, message, data

    hooks.HookResult = HookResult
    hooks.HookContext = object
    sys.modules.update({"nousviz_sdk": sdk, "nousviz_sdk.settings": settings, "nousviz_sdk.sync": sync,
                        "nousviz_sdk.jobs": jobs, "nousviz_sdk.hooks": hooks})
    sys.path.insert(0, str(ROOT / "src"))
    sys.path.insert(0, str(ROOT))


_install_sdk()

import hubspot_analytics_client as client_mod  # noqa: E402
import hubspot_analytics_store as store  # noqa: E402
import hubspot_analytics_sync as sync_mod  # noqa: E402
from hubspot_analytics_client import (  # noqa: E402
    HubSpotAuthError, HubSpotClient, HubSpotError, HubSpotScopeError)

NOW = dt.datetime.now(dt.timezone.utc)


def iso(when: dt.datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%S.000Z")


# ── a fake HubSpot ───────────────────────────────────────────────────────────

STAGES = [("appointment", "Appointment", 0, "false", "0.2"), ("qualified", "Qualified", 1, "false", "0.4"),
          ("closedwon", "Closed won", 2, "true", "1.0"), ("closedlost", "Closed lost", 3, "true", "0.0")]


class FakeHubSpot:
    """A portal with `n_deals` deals, companies and contacts. `deny` lists
    objects answering 403; `fail_once` queues one-off status codes."""

    def __init__(self, n_deals=250, n_companies=130, n_contacts=205, portal="4242") -> None:
        self.portal = portal
        self.deals = [self._deal(i) for i in range(n_deals)]
        self.companies = [self._company(i) for i in range(n_companies)]
        self.contacts = [self._contact(i) for i in range(n_contacts)]
        self.deny: set[str] = set()
        self.fail_once: list[int] = []
        self.token_ok = True
        self.requests: list[httpx.Request] = []
        self.repeat_cursor = False
        self.deny_account = False
        self.search_cap = 10_000
        self.extra_headers: dict[str, str] = {}

    @staticmethod
    def _deal(i: int) -> dict:
        stage = STAGES[i % 4]
        closed = stage[3] == "true"
        close = iso(NOW - dt.timedelta(days=i % 40)) if closed else (iso(NOW + dt.timedelta(days=10)) if i % 8 else "")
        return {"id": str(1000 + i), "createdAt": iso(NOW - dt.timedelta(days=i % 60)),
                "updatedAt": iso(NOW - dt.timedelta(days=1)), "archived": False,
                "properties": {"dealname": f"Deal {i}", "amount": str(1000 + i) if i % 10 else "",
                               "pipeline": "default", "dealstage": stage[0], "hubspot_owner_id": "77",
                               "closedate": close}}

    @staticmethod
    def _company(i: int) -> dict:
        return {"id": str(2000 + i), "createdAt": iso(NOW), "updatedAt": iso(NOW - dt.timedelta(days=1)), "archived": False,
                "properties": {"name": f"Company {i}", "domain": f"c{i}.example.com", "industry": "SOFTWARE",
                               "hubspot_owner_id": "77"}}

    @staticmethod
    def _contact(i: int) -> dict:
        stages = ["subscriber", "lead", "marketingqualifiedlead", "customer", None]
        return {"id": str(3000 + i), "createdAt": iso(NOW), "updatedAt": iso(NOW - dt.timedelta(days=1)), "archived": False,
                "properties": {"email": f"person{i}@example.com", "firstname": f"First{i}", "lastname": f"Last{i}",
                               "lifecyclestage": stages[i % 5], "hs_lead_status": None, "hubspot_owner_id": None}}

    def _serve(self, request: httpx.Request) -> httpx.Response:
        response = self.handler(request)
        response.headers.update(self.extra_headers)
        return response

    def _search(self, kind: str, request: httpx.Request) -> httpx.Response:
        import json as _json
        body = _json.loads(request.content)
        flt = body["filterGroups"][0]["filters"][0]
        assert flt["operator"] == "GTE" and body["sorts"][0]["direction"] == "ASCENDING"
        floor = dt.datetime.fromtimestamp(int(flt["value"]) / 1000, tz=dt.timezone.utc)
        rows = sorted((r for r in getattr(self, kind) if client_mod.parse_timestamp(r["updatedAt"]) >= floor),
                      key=lambda r: (client_mod.parse_timestamp(r["updatedAt"]), r["id"]))
        start, limit = int(body.get("after", 0)), min(int(body.get("limit", 10)), 100)
        if start + limit > self.search_cap:
            return httpx.Response(400, json={"message": "Search results are limited to the first 10,000"})
        out: dict = {"results": rows[start:start + limit]}
        if start + limit < len(rows):
            out["paging"] = {"next": {"after": str(start + limit)}}
        return httpx.Response(200, json=out)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail_once:
            return httpx.Response(self.fail_once.pop(0), headers={"Retry-After": "1"}, json={"message": "later"})
        if not self.token_ok:
            return httpx.Response(401, json={"message": "Authentication credentials not found."})
        path = request.url.path
        if path == "/account-info/v3/details":
            if self.deny_account:
                return httpx.Response(403, json={"message": "missing scope"})
            return httpx.Response(200, json={"portalId": int(self.portal), "accountType": "STANDARD",
                                             "timeZone": "Europe/London", "companyCurrency": "GBP"})
        if path == "/crm/v3/pipelines/deals":
            if "deals" in self.deny:
                return httpx.Response(403, json={"message": "missing scope", "category": "MISSING_SCOPES"})
            return httpx.Response(200, json={"results": [{"id": "default", "label": "Sales Pipeline", "stages": [
                {"id": s[0], "label": s[1], "displayOrder": s[2], "metadata": {"isClosed": s[3], "probability": s[4]}}
                for s in STAGES]}]})
        kind = path.rsplit("/", 1)[-1]
        if request.method == "POST" and path.endswith("/search"):
            kind = path.split("/")[-2]
            if kind in self.deny:
                return httpx.Response(403, json={"message": "missing scope"})
            return self._search(kind, request)
        if path.startswith("/crm/v3/objects/") and kind in ("deals", "companies", "contacts"):
            if kind in self.deny:
                return httpx.Response(403, json={"message": "missing scope", "category": "MISSING_SCOPES"})
            rows = getattr(self, kind)
            limit = min(int(request.url.params.get("limit", "10")), 100)
            start = int(request.url.params.get("after", "0"))
            body: dict = {"results": rows[start:start + limit]}
            if start + limit < len(rows):
                nxt = "0" if self.repeat_cursor else str(start + limit)
                body["paging"] = {"next": {"after": nxt}}
            return httpx.Response(200, json=body)
        return httpx.Response(404, json={"message": "not found"})

    def client(self, token="pat-test", **kw) -> HubSpotClient:
        kw.setdefault("sleep", lambda s: None)
        return HubSpotClient(token, transport=httpx.MockTransport(self._serve), **kw)


@pytest.fixture
def hs() -> FakeHubSpot:
    return FakeHubSpot()


# ── client ───────────────────────────────────────────────────────────────────

def test_pagination_reads_every_record_once(hs):
    with hs.client() as c:
        pages = list(c.objects("deals"))
    assert [len(p) for p in pages] == [100, 100, 50]
    ids = [r["id"] for p in pages for r in p]
    assert len(ids) == len(set(ids)) == 250


def test_exact_multiple_of_page_size_has_no_empty_extra_page():
    hs = FakeHubSpot(n_deals=200)
    with hs.client() as c:
        assert [len(p) for p in c.objects("deals")] == [100, 100]


def test_empty_object_yields_one_empty_page():
    hs = FakeHubSpot(n_deals=0)
    with hs.client() as c:
        assert list(c.objects("deals")) == [[]]


def test_repeated_cursor_is_an_error_not_a_loop(hs):
    hs.repeat_cursor = True
    with hs.client() as c, pytest.raises(HubSpotError, match="same page cursor"):
        list(c.objects("deals"))


def test_rate_limit_is_waited_out_then_succeeds(hs):
    hs.fail_once = [429, 429, 502]
    with hs.client() as c:
        assert c.account()["portal_id"] == "4242"
        assert c.rate_limited == 2


def test_rate_limit_that_never_clears_gives_up_clearly(hs):
    hs.fail_once = [429] * 20
    with hs.client() as c, pytest.raises(HubSpotError, match="Gave up"):
        c.account()


def test_401_is_an_auth_error(hs):
    hs.token_ok = False
    with hs.client() as c, pytest.raises(HubSpotAuthError, match="rejected the access token"):
        c.account()


def test_403_is_a_scope_error_and_access_reports_per_object(hs):
    hs.deny = {"contacts"}
    with hs.client() as c:
        assert c.access() == {"contacts": False, "companies": True, "deals": True}
        with pytest.raises(HubSpotScopeError):
            list(c.objects("contacts"))


def test_missing_token_is_refused_before_any_request():
    with pytest.raises(HubSpotAuthError):
        HubSpotClient("")


def test_pipeline_stages_closed_won_and_order(hs):
    with hs.client() as c:
        stages = {s["stage_id"]: s for s in c.deal_pipelines()}
    assert stages["closedwon"]["is_closed"] and stages["closedwon"]["is_closed_won"]
    assert stages["closedlost"]["is_closed"] and not stages["closedlost"]["is_closed_won"]
    assert not stages["qualified"]["is_closed"] and stages["qualified"]["probability"] == Decimal("0.4")
    assert [s["display_order"] for s in stages.values()] == [0, 1, 2, 3]


def test_value_parsers_cope_with_hubspot_oddities():
    p = client_mod
    assert p.parse_amount("1234.50") == Decimal("1234.50")
    assert p.parse_amount("") is None and p.parse_amount(None) is None
    assert p.parse_amount("abc") is None and p.parse_amount("NaN") is None and p.parse_amount("Infinity") is None
    assert p.parse_timestamp("2024-03-01T10:00:00.000Z") == dt.datetime(2024, 3, 1, 10, tzinfo=dt.timezone.utc)
    assert p.parse_timestamp("1709287200000") == dt.datetime(2024, 3, 1, 10, tzinfo=dt.timezone.utc)
    assert p.parse_timestamp("") is None and p.parse_timestamp("garbage") is None and p.parse_timestamp(None) is None


# ── database-backed tests ────────────────────────────────────────────────────

needs_db = pytest.mark.skipif(not DSN, reason="set HS_TEST_DSN to run the database tests")


@pytest.fixture
def db():
    import psycopg2
    conn = psycopg2.connect(DSN)
    cur = conn.cursor()
    cur.execute("""DROP TABLE IF EXISTS hubspot_pipeline_stages, hubspot_deals, hubspot_contacts,
                   hubspot_companies, hubspot_sync_state CASCADE""")
    cur.execute((ROOT / "storage/migrations/001_hubspot_schema.sql").read_text())
    conn.commit()
    SETTINGS.clear()
    CANCEL.update(after_calls=None, calls=0)
    EVENTS.clear()
    yield conn
    conn.close()


def edit(record: dict, **props) -> None:
    """Change a record the way HubSpot would: new values and a new modified time."""
    record["properties"].update(props)
    record["updatedAt"] = iso(dt.datetime.now(dt.timezone.utc))


def run_sync(hs: FakeHubSpot, full: bool = False) -> dict:
    """Run the real sync against the fake server. `full` forgets the
    watermarks first, as the Full resync action does."""
    if full:
        store.set_state("cursor", {})
    original = store.Config.client
    store.Config.client = lambda self, **kw: hs.client(self.access_token)
    try:
        return sync_mod.HubSpotAnalyticsSync().run()
    finally:
        store.Config.client = original


def scalar(db, sql, *args):
    cur = db.cursor()
    cur.execute(sql, args)
    return cur.fetchone()[0]


@needs_db
def test_first_sync_loads_all_four_datasets(db, hs):
    result = run_sync(hs)
    assert result["rows"] == {"stages": 4, "deals": 250, "companies": 130, "contacts": 205}
    assert scalar(db, "SELECT count(*) FROM hubspot_deals") == 250
    assert scalar(db, "SELECT count(*) FROM hubspot_pipeline_stages") == 4
    assert scalar(db, "SELECT count(*) FROM hubspot_companies") == 130
    assert scalar(db, "SELECT count(*) FROM hubspot_contacts") == 205
    assert store.get_state("portal")["portal_id"] == "4242"
    assert store.get_state("last_run")["objects"]["deals"]["status"] == "success"


@needs_db
def test_rows_are_typed_not_just_stored(db, hs):
    run_sync(hs)
    cur = db.cursor()
    cur.execute("SELECT name, amount, stage_id, close_date, created_hs FROM hubspot_deals WHERE id = '1001'")
    name, amount, stage, close, created = cur.fetchone()
    assert (name, amount, stage) == ("Deal 1", Decimal("1001.00"), "qualified")
    assert close is not None and created is not None
    # i=10 has an empty amount, i=8 an empty close date: both are NULL, not 0 or ''.
    assert scalar(db, "SELECT amount FROM hubspot_deals WHERE id = '1010'") is None
    assert scalar(db, "SELECT close_date FROM hubspot_deals WHERE id = '1008'") is None


@needs_db
def test_second_sync_updates_in_place_and_never_duplicates(db, hs):
    run_sync(hs)
    edit(hs.deals[0], dealname="Renamed", dealstage="closedwon")
    run_sync(hs)
    assert scalar(db, "SELECT count(*) FROM hubspot_deals") == 250
    assert scalar(db, "SELECT name FROM hubspot_deals WHERE id = '1000'") == "Renamed"
    assert scalar(db, "SELECT stage_id FROM hubspot_deals WHERE id = '1000'") == "closedwon"


@needs_db
def test_record_deleted_in_hubspot_is_archived_not_deleted(db, hs):
    run_sync(hs)
    gone = hs.deals.pop(5)
    result = run_sync(hs, full=True)
    assert result["archived"]["deals"] == 1
    assert scalar(db, "SELECT archived FROM hubspot_deals WHERE id = %s", gone["id"]) is True
    assert scalar(db, "SELECT count(*) FROM hubspot_deals WHERE NOT archived") == 249
    hs.deals.insert(5, gone)                      # restored in HubSpot
    run_sync(hs, full=True)
    assert scalar(db, "SELECT archived FROM hubspot_deals WHERE id = %s", gone["id"]) is False


@needs_db
def test_failed_read_never_archives_what_it_did_not_reach(db, hs):
    run_sync(hs)
    hs.fail_once = []
    original = hs.handler

    def break_second_page(request):
        if request.url.path.endswith("/deals") and request.url.params.get("after") == "100":
            return httpx.Response(400, json={"message": "boom"})
        return original(request)

    hs.handler = break_second_page
    result = run_sync(hs, full=True)
    assert result["objects"]["deals"]["status"] == "error"
    assert scalar(db, "SELECT count(*) FROM hubspot_deals WHERE NOT archived") == 250
    assert result["objects"]["companies"]["status"] == "success"      # other objects still synced


@needs_db
def test_object_without_permission_is_skipped_and_reported(db, hs):
    hs.deny = {"contacts"}
    result = run_sync(hs)
    assert result["objects"]["contacts"]["status"] == "missing_scope"
    assert result["objects"]["contacts"]["needs"] == "crm.objects.contacts.read"
    assert result["rows"]["deals"] == 250 and result["rows"]["contacts"] == 0
    assert scalar(db, "SELECT count(*) FROM hubspot_contacts") == 0


@needs_db
def test_nothing_readable_fails_the_run(db, hs):
    hs.deny = {"deals", "companies", "contacts"}
    with pytest.raises(HubSpotError, match="Nothing could be synced"):
        run_sync(hs)


@needs_db
def test_contacts_can_be_switched_off_so_no_personal_data_is_stored(db, hs):
    SETTINGS["sync_contacts"] = "no"
    result = run_sync(hs)
    assert result["objects"]["contacts"]["status"] == "off"
    assert scalar(db, "SELECT count(*) FROM hubspot_contacts") == 0
    assert not any(r.url.path.endswith("/contacts") for r in hs.requests)


@needs_db
def test_wrong_portal_stops_the_run_before_writing(db, hs):
    SETTINGS["expected_portal_id"] = "9999"
    with pytest.raises(HubSpotError, match="portal 4242"):
        run_sync(hs)
    assert scalar(db, "SELECT count(*) FROM hubspot_deals") == 0


@needs_db
def test_token_that_cannot_show_its_portal_still_syncs(db, hs):
    hs.deny_account = True
    result = run_sync(hs)
    assert result["rows"]["deals"] == 250 and result["portal_id"] == ""


@needs_db
def test_expected_portal_cannot_be_checked_without_account_access(db, hs):
    hs.deny_account = True
    SETTINGS["expected_portal_id"] = "4242"
    with pytest.raises(HubSpotError, match="cannot show which portal"):
        run_sync(hs)
    assert scalar(db, "SELECT count(*) FROM hubspot_deals") == 0


@needs_db
def test_matching_expected_portal_syncs(db, hs):
    SETTINGS["expected_portal_id"] = "4242"
    assert run_sync(hs)["rows"]["deals"] == 250


@needs_db
def test_switching_to_another_portal_archives_the_old_rows(db, hs):
    run_sync(hs)
    other = FakeHubSpot(n_deals=30, n_companies=5, n_contacts=5, portal="777")
    for i, d in enumerate(other.deals):
        d["id"] = str(9000 + i)                                  # ids from the other portal
    for kind, base in (("companies", 8000), ("contacts", 7000)):
        for i, r in enumerate(getattr(other, kind)):
            r["id"] = str(base + i)
    run_sync(other, full=True)
    assert scalar(db, "SELECT count(*) FROM hubspot_deals WHERE NOT archived") == 30
    assert scalar(db, "SELECT count(*) FROM hubspot_deals WHERE archived") == 250


@needs_db
def test_rejected_token_stops_the_run(db, hs):
    hs.token_ok = False
    with pytest.raises(HubSpotAuthError):
        run_sync(hs)


@needs_db
def test_cancel_stops_without_archiving(db, hs):
    run_sync(hs)
    hs.deals.pop(0)
    CANCEL.update(after_calls=2, calls=0)
    result = run_sync(hs, full=True)
    assert result.get("cancelled") is True
    assert scalar(db, "SELECT count(*) FROM hubspot_deals WHERE archived") == 0


@needs_db
def test_duplicate_ids_in_a_page_do_not_break_the_batch(db, hs):
    hs.deals.append(dict(hs.deals[0]))
    run_sync(hs)
    assert scalar(db, "SELECT count(*) FROM hubspot_deals") == 250


@needs_db
def test_overview_dashboard_queries_run_and_match_the_data(db, hs):
    run_sync(hs)
    panels = {p["id"]: p for p in yaml.safe_load((ROOT / "dashboards/overview.yaml").read_text())["panels"]}
    cur = db.cursor()

    def rows(panel_id):
        cur.execute(panels[panel_id]["query"])
        return cur.fetchall()

    open_deals = [d for d in hs.deals if d["properties"]["dealstage"] in ("appointment", "qualified")]
    assert rows("open_deals")[0][0] == len(open_deals)
    assert rows("open_pipeline_value")[0][0] == sum(
        Decimal(d["properties"]["amount"]) for d in open_deals if d["properties"]["amount"])
    cutoff = NOW - dt.timedelta(days=30)

    def closed_recent(stage):
        return [d for d in hs.deals if d["properties"]["dealstage"] == stage
                and client_mod.parse_timestamp(d["properties"]["closedate"]) >= cutoff]

    won, lost = closed_recent("closedwon"), closed_recent("closedlost")
    assert rows("won_30d")[0][0] == len(won)
    assert float(rows("win_rate_30d")[0][0]) == pytest.approx(round(100 * len(won) / (len(won) + len(lost)), 1))
    funnel = {r[0]: r[1] for r in rows("deal_funnel")}
    assert funnel["Sales Pipeline / Appointment"] == 63 and funnel["Sales Pipeline / Closed lost"] == 62
    assert {r[0]: r[1] for r in rows("contact_funnel")}["lead"] == 41
    assert sum(r[1] for r in rows("deals_created_weekly")) == sum(
        1 for d in hs.deals if client_mod.parse_timestamp(d["createdAt"]) >= NOW - dt.timedelta(weeks=26))
    assert len(rows("largest_open_deals")) == 15
    for pid in panels:
        rows(pid)                                             # every panel's SQL is valid


def all_panels():
    out = {}
    for d in yaml.safe_load((ROOT / "plugin.yaml").read_text())["dashboards"]:
        for p in yaml.safe_load((ROOT / d["file"]).read_text())["panels"]:
            out[f"{d['name']}/{p['id']}"] = p
    return out


@needs_db
def test_every_dashboard_is_empty_not_broken_before_the_first_sync(db):
    cur = db.cursor()
    for panel in all_panels().values():
        cur.execute(panel["query"])
        cur.fetchall()


@needs_db
def test_deals_dashboard_queries_match_the_data(db, hs):
    run_sync(hs)
    panels, cur = all_panels(), db.cursor()

    def rows(name):
        cur.execute(panels[f"deals/{name}"]["query"])
        return cur.fetchall()

    now = dt.datetime.now(dt.timezone.utc)
    ts = client_mod.parse_timestamp
    kind = lambda d: d["properties"]["dealstage"]                       # noqa: E731
    amount = lambda d: Decimal(d["properties"]["amount"]) if d["properties"]["amount"] else None   # noqa: E731
    open_ = [d for d in hs.deals if kind(d) in ("appointment", "qualified")]
    won = [d for d in hs.deals if kind(d) == "closedwon"]

    # open value by stage: the stages' values add up to the open pipeline value, in pipeline order
    by_stage = rows("open_value_by_stage")
    assert [r[0] for r in by_stage] == ["Sales Pipeline / Appointment", "Sales Pipeline / Qualified"]
    assert sum(r[1] for r in by_stage) == sum(amount(d) for d in open_ if amount(d))

    # won value per month: 12 months of won deals, all of the fixture's won deals fall inside
    assert sum(r[1] for r in rows("won_value_monthly")) == sum(amount(d) for d in won if amount(d))

    # average won deal (90 days): only deals that have an amount, closed in the last 90 days
    recent = [amount(d) for d in won if amount(d) and ts(d["properties"]["closedate"]) >= now - dt.timedelta(days=90)]
    assert float(rows("avg_won_deal_90d")[0][0]) == pytest.approx(round(float(sum(recent) / len(recent)), 2), abs=0.01)

    # sales cycle: closed after created, in days, one decimal
    cycles = [(ts(d["properties"]["closedate"]) - ts(d["createdAt"])).total_seconds() / 86400 for d in won
              if ts(d["properties"]["closedate"]) >= ts(d["createdAt"])
              and ts(d["properties"]["closedate"]) >= now - dt.timedelta(days=90)]
    assert float(rows("sales_cycle_days_90d")[0][0]) == pytest.approx(sum(cycles) / len(cycles), abs=0.1)

    # closing soon: open deals with a close date inside the next 30 days (fixture: +10 days, none for i % 8 == 0)
    soon = [d for d in open_ if d["properties"]["closedate"]]
    assert rows("closing_30d_value")[0][0] == sum(amount(d) for d in soon if amount(d))
    listed = rows("closing_soon")
    assert len(listed) == 15 and all(now <= r[3] < now + dt.timedelta(days=30) for r in listed)
    assert [r[3] for r in listed] == sorted(r[3] for r in listed)

    # open deals by owner: one owner in the fixture, and an unowned deal shows as 'unassigned'
    cur.execute("UPDATE hubspot_deals SET owner_id = NULL WHERE id = %s", (open_[0]["id"],))
    db.commit()
    owners = dict(rows("open_deals_by_owner"))
    assert owners == {"77": len(open_) - 1, "unassigned": 1}

    # nothing is stale yet (everything changed a day ago); age three open deals and they appear
    assert rows("stale_open_count")[0][0] == 0 and rows("stale_open_deals") == []
    cur.execute("UPDATE hubspot_deals SET updated_hs = now() - interval '60 days' WHERE id = ANY(%s)",
                ([d["id"] for d in open_[:3]],))
    db.commit()
    assert rows("stale_open_count")[0][0] == 3
    stale = rows("stale_open_deals")
    assert len(stale) == 3 and {r[0] for r in stale} == {d["properties"]["dealname"] for d in open_[:3]}
    # a won deal that has gone quiet is not "stale": only open deals are
    cur.execute("UPDATE hubspot_deals SET updated_hs = now() - interval '60 days' WHERE id = %s", (won[0]["id"],))
    db.commit()
    assert rows("stale_open_count")[0][0] == 3


def insight_queries():
    return {q["id"]: q["sql"] for q in yaml.safe_load((ROOT / "insights.yaml").read_text())["queries"]}


@needs_db
def test_insights_are_safe_on_an_empty_install(db):
    cur = db.cursor()
    rows = {}
    for name, sql in insight_queries().items():
        cur.execute(sql)
        rows[name] = cur.fetchall()
    assert rows["crm_summary"] == [(0, 0, 0, 0)]                      # zeros, not an error
    assert rows["deals_closing_soon"] == [] and rows["stale_open_deals"] == [] and rows["last_sync"] == []


@needs_db
def test_insights_match_the_data(db, hs):
    run_sync(hs)
    cur, sql = db.cursor(), insight_queries()
    open_ = [d for d in hs.deals if d["properties"]["dealstage"] in ("appointment", "qualified")]
    cur.execute(sql["crm_summary"])
    deals, value, companies, contacts = cur.fetchone()
    assert (deals, companies, contacts) == (len(open_), 130, 205)
    assert value == sum(Decimal(d["properties"]["amount"]) for d in open_ if d["properties"]["amount"])

    soon = [d for d in open_ if d["properties"]["closedate"]]
    cur.execute(sql["deals_closing_soon"])
    n, v = cur.fetchone()
    assert n == len(soon) and v == sum(Decimal(d["properties"]["amount"]) for d in soon if d["properties"]["amount"])

    cur.execute(sql["stale_open_deals"])                               # nothing is stale: the card stays away
    assert cur.fetchall() == []
    cur.execute("UPDATE hubspot_deals SET updated_hs = now() - interval '45 days' WHERE id = ANY(%s)",
                ([d["id"] for d in open_[:4]],))
    db.commit()
    cur.execute(sql["stale_open_deals"])
    n, v, since = cur.fetchone()
    assert n == 4 and since < dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=44)

    cur.execute(sql["last_sync"])
    at, d, c, k = cur.fetchone()
    assert (d, c, k) == ("250", "130", "205") and client_mod.parse_timestamp(at) is not None


@needs_db
def test_contacts_dashboard_queries_match_the_data(db, hs):
    run_sync(hs)
    panels, cur = all_panels(), db.cursor()

    def rows(name):
        cur.execute(panels[f"contacts/{name}"]["query"])
        return cur.fetchall()

    # shape the data so every panel has something to tell: 30 older contacts, 5 contacts with an empty
    # lifecycle stage, companies in other industries (one written the way HubSpot sends it), one archived
    cur.execute("UPDATE hubspot_contacts SET created_hs = now() - interval '60 days' WHERE id = ANY(%s)",
                ([c["id"] for c in hs.contacts[:30]],))
    cur.execute("UPDATE hubspot_contacts SET lifecycle_stage = '' WHERE id = ANY(%s)",
                ([c["id"] for c in hs.contacts[30:35]],))
    cur.execute("UPDATE hubspot_companies SET industry = 'FINANCIAL_SERVICES' WHERE id = ANY(%s)",
                ([c["id"] for c in hs.companies[:10]],))
    cur.execute("UPDATE hubspot_companies SET industry = NULL WHERE id = ANY(%s)",
                ([c["id"] for c in hs.companies[10:14]],))
    cur.execute("UPDATE hubspot_companies SET archived = true WHERE id = %s", (hs.companies[-1]["id"],))
    db.commit()

    no_stage_in_fixture = sum(1 for c in hs.contacts if c["properties"]["lifecyclestage"] is None)
    assert rows("contacts_total") == [(205,)]
    assert rows("contacts_new_30d") == [(205 - 30,)]
    assert rows("contacts_no_lifecycle") == [(no_stage_in_fixture + 5 - sum(
        1 for c in hs.contacts[30:35] if c["properties"]["lifecyclestage"] is None),)]
    assert rows("companies_total") == [(129,)]

    weekly = rows("contacts_new_weekly")
    assert sum(r[1] for r in weekly) == 205 and [r[0] for r in weekly] == sorted(r[0] for r in weekly)
    assert sum(r[1] for r in rows("companies_new_monthly")) == 129      # the archived one is left out

    industries = dict(rows("companies_by_industry"))
    assert industries["Financial Services"] == 10 and industries["Not set"] == 4        # codes read as words
    assert industries["Software"] == 129 - 14 and "SOFTWARE" not in industries
    listed = rows("newest_companies")
    assert len(listed) == 15 and all(r[0] for r in listed)
    assert all(r[3] is not None for r in listed)
    assert not any(hs.companies[-1]["properties"]["name"] == r[0] for r in listed)      # archived: hidden

    # personal data never reaches a panel: no query names an email or a person's name
    for panel in panels.values():
        if panel["id"] in ("contacts_total", "contacts_new_30d", "contacts_no_lifecycle", "contacts_new_weekly"):
            assert not re.search(r"\b(email|first_name|last_name)\b", panel["query"])


@needs_db
def test_migration_rolls_back_cleanly(db):
    cur = db.cursor()
    cur.execute((ROOT / "storage/migrations/001_hubspot_schema_down.sql").read_text())
    db.commit()
    cur.execute("SELECT count(*) FROM information_schema.tables WHERE table_name LIKE 'hubspot\\_%'")
    assert cur.fetchone()[0] == 0


# ── incremental reads ────────────────────────────────────────────────────────

def paths(hs, method=None):
    return [(r.method, r.url.path) for r in hs.requests if method is None or r.method == method]


@needs_db
def test_second_sync_fetches_only_what_changed(db, hs):
    first = run_sync(hs)
    assert first["objects"]["deals"]["mode"] == "full"
    for i in (3, 4, 5):
        edit(hs.deals[i], dealname=f"Changed {i}")
    hs.deals.extend([hs._deal(500), hs._deal(501)])
    hs.deals[-2]["updatedAt"] = hs.deals[-1]["updatedAt"] = iso(dt.datetime.now(dt.timezone.utc))
    hs.requests.clear()
    second = run_sync(hs)
    assert second["objects"]["deals"] == {"status": "success", "mode": "incremental", "rows": 5}
    assert second["rows"]["companies"] == 0 and second["rows"]["contacts"] == 0
    assert ("GET", "/crm/v3/objects/deals") not in paths(hs)            # no full list read
    assert len(hs.requests) < 12                                        # 250+130+205 records, 5 fetched
    assert scalar(db, "SELECT count(*) FROM hubspot_deals") == 252
    assert scalar(db, "SELECT name FROM hubspot_deals WHERE id = '1004'") == "Changed 4"


@needs_db
def test_incremental_read_starts_before_the_last_run_not_after(db, hs):
    run_sync(hs)
    hs.requests.clear()
    run_sync(hs)
    import json as _json
    sent = int(_json.loads(next(r for r in hs.requests if r.method == "POST").content)
               ["filterGroups"][0]["filters"][0]["value"])
    ago = (dt.datetime.now(dt.timezone.utc).timestamp() * 1000 - sent) / 60000
    assert 9 < ago < 12                                                  # a 10-minute overlap


@needs_db
def test_incremental_runs_do_not_notice_deletions_until_the_full_refresh(db, hs):
    run_sync(hs)
    gone = hs.deals.pop(7)
    assert run_sync(hs)["archived"]["deals"] == 0
    assert scalar(db, "SELECT archived FROM hubspot_deals WHERE id = %s", gone["id"]) is False
    cursor = store.get_state("cursor")                                   # pretend the last full read was 8 days ago
    cursor["deals"]["last_full"] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=8)).isoformat()
    store.set_state("cursor", cursor)
    result = run_sync(hs)
    assert result["objects"]["deals"]["mode"] == "full" and result["archived"]["deals"] == 1
    assert scalar(db, "SELECT archived FROM hubspot_deals WHERE id = %s", gone["id"]) is True


@needs_db
def test_full_refresh_can_be_switched_off(db, hs):
    run_sync(hs)
    cursor = store.get_state("cursor")
    cursor["deals"]["last_full"] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=400)).isoformat()
    store.set_state("cursor", cursor)
    SETTINGS["full_refresh_days"] = "0"
    assert run_sync(hs)["objects"]["deals"]["mode"] == "incremental"


@needs_db
def test_failed_dataset_keeps_its_old_watermark(db, hs):
    run_sync(hs)
    before = store.get_state("cursor")["deals"]["watermark"]
    original = hs.handler
    hs.handler = lambda r: httpx.Response(400, json={"message": "boom"}) if r.method == "POST" and "deals" in r.url.path else original(r)
    result = run_sync(hs)
    assert result["objects"]["deals"]["status"] == "error"
    assert store.get_state("cursor")["deals"]["watermark"] == before
    assert result["objects"]["companies"]["status"] == "success"


def test_plan_chooses_full_or_incremental():
    now = dt.datetime(2026, 1, 20, tzinfo=dt.timezone.utc)
    ok = {"watermark": "2026-01-19T00:00:00+00:00", "last_full": "2026-01-18T00:00:00+00:00"}
    assert sync_mod.plan(None, now, 7) == ("full", None)
    assert sync_mod.plan({}, now, 7) == ("full", None)
    assert sync_mod.plan({"watermark": "2026-01-19T00:00:00+00:00"}, now, 7) == ("full", None)
    assert sync_mod.plan(ok, now, 7) == ("incremental", dt.datetime(2026, 1, 19, tzinfo=dt.timezone.utc))
    assert sync_mod.plan({**ok, "last_full": "2026-01-10T00:00:00+00:00"}, now, 7)[0] == "full"
    assert sync_mod.plan({**ok, "last_full": "2020-01-01T00:00:00+00:00"}, now, 0)[0] == "incremental"
    assert sync_mod.plan({"watermark": "nonsense", "last_full": "nonsense"}, now, 7) == ("full", None)


# ── which datasets are fetched ───────────────────────────────────────────────

@needs_db
def test_switched_off_datasets_are_never_requested(db, hs):
    SETTINGS.update(sync_companies="no", sync_contacts="no")
    result = run_sync(hs)
    assert result["objects"]["companies"] == {"status": "off"} and result["objects"]["contacts"] == {"status": "off"}
    assert not any("companies" in p or "contacts" in p for _, p in paths(hs))
    assert scalar(db, "SELECT count(*) FROM hubspot_deals") == 250


@needs_db
def test_switching_deals_off_skips_pipelines_too(db, hs):
    SETTINGS["sync_deals"] = "no"
    result = run_sync(hs)
    assert result["objects"]["stages"] == {"status": "off"} and result["rows"]["companies"] == 130
    assert not any("deals" in p for _, p in paths(hs))
    assert scalar(db, "SELECT count(*) FROM hubspot_pipeline_stages") == 0


@pytest.mark.parametrize("value,expected", [
    ("yes", True), ("no", False), ("No", False), (" NO ", False), (None, True), ("", True), ("true", True),
    (False, False), (True, True), ("false", False), ("off", False), ("0", False)])
def test_yes_no_settings_are_read_leniently(value, expected):
    assert store._is_on(value) is expected


@needs_db
def test_all_datasets_off_is_a_clear_error(db, hs):
    SETTINGS.update(sync_deals="no", sync_companies="no", sync_contacts="no")
    with pytest.raises(HubSpotError, match="switched off"):
        run_sync(hs)
    assert hs.requests == []


@needs_db
def test_turning_a_dataset_back_on_starts_with_a_full_read(db, hs):
    run_sync(hs)
    SETTINGS["sync_contacts"] = "no"
    run_sync(hs)
    assert "contacts" not in store.get_state("cursor")
    del SETTINGS["sync_contacts"]
    hs.contacts.pop(0)                                                   # deleted while it was off
    result = run_sync(hs)
    assert result["objects"]["contacts"]["mode"] == "full" and result["archived"]["contacts"] == 1


@needs_db
def test_test_connection_probes_only_switched_on_datasets(db, hs):
    with hs.client() as c:
        assert list(c.access(["deals"])) == ["deals"]


# ── search windows, throttling ──────────────────────────────────────────────

def ordered_deals(n, same_time=False):
    base = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    out = []
    for i in range(n):
        d = FakeHubSpot._deal(i)
        d["updatedAt"] = iso(base if same_time else base + dt.timedelta(seconds=i))
        out.append(d)
    return out


def test_search_past_the_result_cap_is_read_in_windows():
    hs = FakeHubSpot(n_deals=0)
    hs.deals, hs.search_cap = ordered_deals(730), 200
    HubSpotClient.SEARCH_CAP = 200
    try:
        with hs.client() as c:
            ids = [r["id"] for page in c.changed_since("deals", dt.datetime(2025, 1, 1, tzinfo=dt.timezone.utc))
                   for r in page]
    finally:
        HubSpotClient.SEARCH_CAP = 10_000
    assert set(ids) == {d["id"] for d in hs.deals}                       # nothing missed
    assert len(ids) < 730 + 5 * 2                                        # only window edges repeat


def test_more_changes_at_one_instant_than_search_can_page_is_an_error_not_a_loop():
    hs = FakeHubSpot(n_deals=0)
    hs.deals, hs.search_cap = ordered_deals(300, same_time=True), 200
    HubSpotClient.SEARCH_CAP = 200
    try:
        with hs.client() as c, pytest.raises(HubSpotError, match="Run a full resync"):
            list(c.changed_since("deals", dt.datetime(2025, 1, 1, tzinfo=dt.timezone.utc)))
    finally:
        HubSpotClient.SEARCH_CAP = 10_000


def test_search_calls_are_spaced_out():
    hs = FakeHubSpot(n_deals=0)
    hs.deals = ordered_deals(250)
    sleeps: list[float] = []
    with hs.client(sleep=sleeps.append, clock=lambda: 100.0) as c:
        list(c.changed_since("deals", dt.datetime(2025, 1, 1, tzinfo=dt.timezone.utc)))
    assert sleeps.count(HubSpotClient.SEARCH_GAP) == 2                   # between 3 pages


def test_client_slows_down_before_hubspot_says_stop(hs):
    hs.extra_headers = {"X-HubSpot-RateLimit-Remaining": "1", "X-HubSpot-RateLimit-Interval-Milliseconds": "10000",
                        "X-HubSpot-RateLimit-Daily-Remaining": "123456"}
    sleeps: list[float] = []
    with hs.client(sleep=sleeps.append) as c:
        c.account()
        assert c.throttled == 1 and sleeps == [10.0] and c.daily_remaining == 123456 and c.rate_limited == 0


def test_client_does_not_slow_down_with_plenty_of_quota(hs):
    hs.extra_headers = {"X-HubSpot-RateLimit-Remaining": "90", "X-HubSpot-RateLimit-Interval-Milliseconds": "10000"}
    sleeps: list[float] = []
    with hs.client(sleep=sleeps.append) as c:
        c.account()
    assert sleeps == []


def test_manifest_secret_fields_and_tables_agree_with_the_migration():
    manifest = yaml.safe_load((ROOT / "plugin.yaml").read_text())
    token = next(f for c in manifest["connections"] for f in c["fields"] if f["name"] == "access_token")
    assert token["type"] == "password"
    sql = (ROOT / "storage/migrations/001_hubspot_schema.sql").read_text()
    for table in manifest["databases"]["postgres"]["tables"]:
        assert f"CREATE TABLE IF NOT EXISTS {table} " in sql
    assert all(n["path"].startswith("/plugin/hubspot-analytics") for n in manifest["navigation"])
