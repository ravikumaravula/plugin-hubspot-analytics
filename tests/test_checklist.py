"""
The NousViz "Build a Plugin" validation checklist, as tests.

One test per item on the checklist (the page in the app, and section 15 of
docs/plugin-architecture.md in nousviz-app). Items that need a running NousViz
(a clean install through the Marketplace) cannot be tested here; the closest
equivalents are: migrations on an empty database, the routes loaded into a
real FastAPI app, and uninstall and reinstall by running the down and up
migrations.

    pytest tests/test_checklist.py
    HS_TEST_DSN=postgresql://... pytest tests/test_checklist.py      # adds the database checks
"""
from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

import test_sync as base          # installs the SDK stand-ins the plugin modules import

ROOT = Path(__file__).resolve().parent.parent
SLUG = "hubspot-analytics"
MANIFEST = yaml.safe_load((ROOT / "plugin.yaml").read_text())
CODE = sorted([*ROOT.glob("src/*.py"), *ROOT.glob("api/*.py"), *ROOT.glob("hooks/*.py")])
MIGRATIONS = sorted((ROOT / "storage/migrations").glob("*.sql"))
UP = [m for m in MIGRATIONS if not m.stem.endswith("_down")]
DOWN = [m for m in MIGRATIONS if m.stem.endswith("_down")]
DECLARED = set(MANIFEST["databases"]["postgres"]["tables"])
CORE_TABLES = {"users", "alerts", "annotations", "dashboards", "datasets", "api_keys", "schema_migrations",
               "connections"}
# Core tables a plugin route may touch to queue or record a job (the setup checklist reads them).
CORE_TABLES_USED = {"job_runs"}
# The icons the NousViz sidebar can draw (apps/web/src/components/layout/Sidebar.tsx, ICON_MAP).
SIDEBAR_ICONS = {"LayoutDashboard", "Activity", "BarChart2", "Database", "FileText", "Gift", "Globe", "Link2", "Plug",
                 "Puzzle", "Search", "Settings", "ShieldAlert", "Users", "Zap"}


# ── plugin.yaml ──────────────────────────────────────────────────────────────

def test_name_is_lowercase_hyphenated_and_matches_the_slug():
    assert MANIFEST["name"] == SLUG and re.fullmatch(r"[a-z0-9][a-z0-9\-_]{0,63}", MANIFEST["name"])


def test_name_is_not_taken_by_a_plugin_in_the_marketplace_catalogue():
    core = ROOT.parent / "nousviz-app" / "plugins"
    if not core.is_dir():
        pytest.skip("no nousviz-app checkout next to this repo")
    taken = [d.name for sub in ("official", "community", "utilities") if (core / sub).is_dir()
             for d in (core / sub).iterdir() if d.is_dir()]
    assert SLUG not in taken


def test_version_is_semver():
    assert re.fullmatch(r"\d+\.\d+\.\d+", str(MANIFEST["version"]))


def test_icons_are_ones_the_app_can_draw():
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", MANIFEST["icon"])           # a Lucide name
    assert all(n["icon"] in SIDEBAR_ICONS for n in MANIFEST["navigation"])


def test_databases_and_datasets_list_every_table_the_migrations_create():
    created = set()
    for m in UP:
        created |= set(re.findall(r"CREATE TABLE IF NOT EXISTS\s+(\w+)", m.read_text()))
    assert created == DECLARED
    assert {d["name"] for d in MANIFEST["datasets"]} == DECLARED
    assert all(t.startswith(MANIFEST["databases"]["postgres"]["table_prefix"]) for t in DECLARED)


def test_navigation_points_into_this_plugin():
    assert MANIFEST["navigation"] and all(n["path"].startswith(f"/plugin/{SLUG}") for n in MANIFEST["navigation"])


def test_every_navigation_entry_is_a_declared_dashboard_and_there_are_several():
    """One navigation entry gives a single sidebar link; two or more give the expandable group with
    Data guide and Settings, like the other plugins. Each entry's last path segment names a dashboard tab."""
    names = {d["name"] for d in MANIFEST["dashboards"]}
    assert len(MANIFEST["navigation"]) >= 2
    assert {n["path"].rsplit("/", 1)[-1] for n in MANIFEST["navigation"]} == names


def test_repository_is_the_external_plugin_repo():
    repo = MANIFEST["repository"]
    assert repo.startswith("https://github.com/") and repo.rstrip("/").endswith(SLUG) and "nousviz-app" not in repo


def test_no_depends_on():
    assert "depends_on" not in MANIFEST


def test_token_field_is_secret():
    fields = {f["name"]: f for c in MANIFEST["connections"] for f in c["fields"]}
    assert fields["access_token"]["type"] == "password"
    for name, f in fields.items():                              # the rule from the authoring guide
        if re.search(r"key|token|secret|password|auth|bearer|credential|private", name):
            assert f["type"] == "password" or f.get("secret") is True, name


def test_select_options_are_plain_strings_the_settings_form_can_render():
    """NousViz's settings form draws a select from `options` as plain strings
    (<option value={opt}>{opt}</option>); {label, value} objects do not render."""
    fields = [f for c in MANIFEST["connections"] for f in c["fields"]] + MANIFEST["settings"]
    selects = [f for f in fields if f["type"] == "select"]
    assert selects
    for f in selects:
        assert f["options"] and all(isinstance(o, str) for o in f["options"]), f["name"]
        assert str(f.get("default")) in f["options"], f["name"]


def test_dropdowns_and_numbers_are_settings_not_connection_fields():
    """The Settings tab draws select and toggle (and fills defaults) only for `settings:` fields; a connection
    field of any type other than text, password, file, port, cron or url shows as a plain text box."""
    plain = {"text", "password", "file", "port", "cron", "url"}
    assert all(f["type"] in plain for c in MANIFEST["connections"] for f in c["fields"])
    assert {s["name"] for s in MANIFEST["settings"]} == {"sync_deals", "sync_companies", "sync_contacts",
                                                         "full_refresh_days"}
    assert all("default" in s for s in MANIFEST["settings"])


def test_core_manifest_validators_accept_the_manifest():
    core = ROOT.parent / "nousviz-app" / "apps" / "api"
    if not core.is_dir():
        pytest.skip("no nousviz-app checkout next to this repo")
    code = ("import sys, yaml; sys.path.insert(0, %r)\n"
            "from src import plugin_validation as pv\n"
            "m = yaml.safe_load(open(%r))\n"
            "pv.validate_manifest_extensions(%r, m); pv.validate_field_types(%r, m['connections'])\n"
            "print('valid')" % (str(core), str(ROOT / "plugin.yaml"), SLUG, SLUG))
    done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, cwd=str(core))
    assert done.returncode == 0 and "valid" in done.stdout, done.stderr[-600:]


def test_declared_files_exist():
    assert (ROOT / MANIFEST["sync"]["script"]).is_file()
    assert all((ROOT / d["file"]).is_file() for d in MANIFEST["dashboards"])
    for target in MANIFEST["hooks"].values():
        module, func = target.split(":")
        assert (ROOT / (module.replace(".", "/") + ".py")).is_file() and f"def {func}(" in (
            ROOT / (module.replace(".", "/") + ".py")).read_text()


# ── api/routes.py (and the rest of the plugin's code) ────────────────────────

def calls_in(path: Path):
    tree = ast.parse(path.read_text())
    return tree, [n for n in ast.walk(tree) if isinstance(n, ast.Call)]


def test_all_routes_are_under_plugins_slug():
    import api.routes as routes
    paths = [r.path for r in routes.router.routes]
    assert paths and all(p.startswith(f"/plugins/{SLUG}/") for p in paths), paths


def test_every_postgres_connection_uses_the_context_manager():
    for path in CODE:
        tree, calls = calls_in(path)
        managed = {id(i.context_expr) for n in ast.walk(tree) if isinstance(n, ast.With) for i in n.items}
        for c in calls:
            if getattr(c.func, "id", None) == "get_pg_conn" or getattr(c.func, "attr", None) == "get_pg_conn":
                assert id(c) in managed, f"{path.name}:{c.lineno} get_pg_conn() outside `with`"


def test_code_imports_only_the_sdk_the_standard_library_and_itself():
    allowed_own = {p.stem for p in (ROOT / "src").glob("*.py")}
    allowed_third = {"fastapi", "httpx", "psycopg2", "nousviz_sdk"}
    for path in CODE:
        for node in ast.walk(ast.parse(path.read_text())):
            names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                     else [node.module] if isinstance(node, ast.ImportFrom) and node.module else [])
            for name in names:
                top = name.split(".")[0]
                assert top in sys.stdlib_module_names or top in allowed_third or top in allowed_own, \
                    f"{path.name}: import {name}"
                assert top not in {"apps", "core", "plugins"}


def test_all_sql_is_parameterised():
    for path in CODE:
        _, calls = calls_in(path)
        for c in calls:
            if getattr(c.func, "attr", None) in ("execute", "executemany", "execute_values") and c.args:
                sql = c.args[1] if getattr(c.func, "attr", None) == "execute_values" and len(c.args) > 1 else c.args[0]
                assert not isinstance(sql, ast.JoinedStr), f"{path.name}:{c.lineno} f-string SQL"
                assert not (isinstance(sql, ast.BinOp) and isinstance(sql.op, (ast.Mod, ast.Add))), \
                    f"{path.name}:{c.lineno} SQL built by string operation"
                assert not (isinstance(sql, ast.Call) and getattr(sql.func, "attr", "") == "format"), \
                    f"{path.name}:{c.lineno} .format() SQL"


def sql_texts():
    for path in CODE:
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and re.search(
                    r"\b(SELECT|INSERT INTO|UPDATE|DELETE FROM)\b", node.value):
                yield path.name, node.value
    for d in MANIFEST["dashboards"]:
        for panel in yaml.safe_load((ROOT / d["file"]).read_text())["panels"]:
            yield d["file"], panel["query"]
    for q in yaml.safe_load((ROOT / "insights.yaml").read_text())["queries"]:
        yield "insights.yaml", q["sql"]


def test_sql_touches_only_declared_tables():
    pattern = re.compile(r"\b(?:FROM|JOIN|INTO|(?<!DO )UPDATE)\s+([a-z_][a-z0-9_]*)", re.I)   # not ON CONFLICT DO UPDATE SET
    found = {(src, t.lower()) for src, text in sql_texts() for t in pattern.findall(text)}
    assert found, "no SQL found, the scan is broken"
    unknown = {(s, t) for s, t in found if t not in DECLARED | CORE_TABLES_USED}
    assert not unknown, unknown


# ── migrations ───────────────────────────────────────────────────────────────

def test_every_up_migration_has_a_down_migration():
    assert UP and {m.stem + "_down" for m in UP} == {m.stem for m in DOWN}


def test_migrations_are_idempotent_in_form():
    for m in UP:
        text = m.read_text()
        assert len(re.findall(r"CREATE TABLE", text)) == len(re.findall(r"CREATE TABLE IF NOT EXISTS", text))
        assert len(re.findall(r"CREATE INDEX", text)) == len(re.findall(r"CREATE INDEX IF NOT EXISTS", text))
    for m in DOWN:
        text = m.read_text()
        assert len(re.findall(r"DROP TABLE", text)) == len(re.findall(r"DROP TABLE IF EXISTS", text))
        assert set(re.findall(r"DROP TABLE IF EXISTS\s+(\w+)", text)) >= DECLARED


def test_no_table_shadows_a_core_table():
    assert not DECLARED & CORE_TABLES


# ── end to end ───────────────────────────────────────────────────────────────

db = pytest.mark.skipif(not base.DSN, reason="set HS_TEST_DSN to run the database checks")


def run_sql(files):
    import psycopg2
    conn = psycopg2.connect(base.DSN)
    try:
        cur = conn.cursor()
        for f in files:
            cur.execute(f.read_text())
        conn.commit()
    finally:
        conn.close()


def plugin_tables() -> set[str]:
    import psycopg2
    conn = psycopg2.connect(base.DSN)
    try:
        cur = conn.cursor()
        cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' "
                    "AND table_name LIKE 'hubspot\\_%'")
        return {r[0] for r in cur.fetchall()}
    finally:
        conn.close()


@db
def test_fresh_install_uninstall_and_reinstall_cycle():
    run_sql(DOWN)                                              # start from an empty database
    assert plugin_tables() == set()
    run_sql(UP)                                                # fresh install
    assert plugin_tables() == DECLARED
    run_sql(UP)                                                # a repeated migration changes nothing and does not fail
    assert plugin_tables() == DECLARED
    run_sql(DOWN)                                              # uninstall with remove_data=true
    assert plugin_tables() == set()
    run_sql(DOWN)                                              # and again: still clean
    run_sql(UP)                                                # reinstall
    assert plugin_tables() == DECLARED


@db
def test_health_check_returns_200_in_a_real_fastapi_app():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import api.routes as routes
    run_sql(DOWN)
    run_sql(UP)
    app = FastAPI()
    app.include_router(routes.router, prefix="/api")
    client = TestClient(app)
    reply = client.get(f"/api/plugins/{SLUG}/health-check")
    assert reply.status_code == 200
    body = reply.json()
    assert body["ok"] is True and body["plugin"] == SLUG and body["version"] == MANIFEST["version"]
    assert set(body["rows"]) == {"deals", "companies", "contacts", "stages"}


@db
def test_action_routes_refuse_anonymous_callers():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import api.routes as routes
    app = FastAPI()
    app.include_router(routes.router, prefix="/api")
    client = TestClient(app)
    for path in ("test-connection", "sync-now", "full-resync"):
        assert client.post(f"/api/plugins/{SLUG}/{path}").status_code == 401, path


@db
def test_health_check_reports_a_failure_not_a_crash_when_tables_are_missing():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import api.routes as routes
    run_sql(DOWN)
    app = FastAPI()
    app.include_router(routes.router, prefix="/api")
    assert TestClient(app).get(f"/api/plugins/{SLUG}/health-check").status_code == 500
    run_sql(UP)


# ── how well the plugin explains its data (SDK semantics) ────────────────────

def semantics(command: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-I", "-m", "nousviz_sdk.semantics", command, str(ROOT)],
                          capture_output=True, text=True, cwd=str(ROOT))


def test_semantics_check_is_clean():
    done = semantics("check")
    if "No module named nousviz_sdk" in done.stderr:
        pytest.skip("the real nousviz_sdk is not installed")
    assert done.returncode == 0 and "0 error(s), 0 warning(s)" in done.stdout, done.stdout[-800:]


def test_semantic_score_is_high():
    done = semantics("score")
    if "No module named nousviz_sdk" in done.stderr:
        pytest.skip("the real nousviz_sdk is not installed")
    score = int(re.search(r"Semantic score:\s*(\d+)/100", done.stdout).group(1))
    assert score == 100, done.stdout[-800:]


def test_insight_cards_are_well_formed():
    queries = yaml.safe_load((ROOT / "insights.yaml").read_text())["queries"]
    ids = [q["id"] for q in queries]
    assert queries and len(ids) == len(set(ids))
    for q in queries:
        assert q.get("fallback_empty") is True and q["label"] and q["description"], q["id"]
        assert q["severity"] in {"critical", "warning", "info", "good", "tip"}, q["id"]


# ── the repository itself ────────────────────────────────────────────────────

def test_no_secrets_or_tool_labels_are_committed():
    risky = re.compile(r"(pat-[a-z]{2,3}\d?-[0-9a-f-]{20,}|Bearer\s+[A-Za-z0-9_\-]{30,}|-----BEGIN [A-Z ]*PRIVATE KEY)")
    labels = re.compile(r"claude|anthropic|co-authored-by|generated with", re.I)
    for path in ROOT.rglob("*"):
        if not path.is_file() or ".git" in path.parts or "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        if path.name == "test_checklist.py":
            continue                                           # this file names the words it looks for
        text = path.read_text(errors="ignore")
        assert not risky.search(text), f"possible secret in {path.relative_to(ROOT)}"
        assert not labels.search(text), f"tool label in {path.relative_to(ROOT)}"
