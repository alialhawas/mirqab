import json
import re

import pytest
from fakes import FakeHypopg, demo_source, hypopg_row
from typer.testing import CliRunner

from mirqab import cli, collect, export, llm
from mirqab import hypothetical as H
from mirqab.analyze.plans import candidate_index_sql
from mirqab.config import Config, ConfigError, load_config, save_config
from mirqab.models import HypotheticalResult
from mirqab.pipeline import build_review
from mirqab.report_markdown import (
    hypothetical_clause,
    hypothetical_line,
    projection_clause,
    render_markdown,
    summary_reason,
)
from mirqab.report_slack import SLACK_LIMIT, render_finding, render_slack
from mirqab.sources.base import SourceError, UnsafeQueryError, check_read_only
from mirqab.sources.metabase import MetabaseSource
from mirqab.sources.postgres import PostgresSource
from mirqab.state import StateStore

PRESENCE = 'CREATE INDEX CONCURRENTLY "UserPresenceSessions_ConnectionId_partial" ON "UserPresenceSessions" ' \
           '("ConnectionId") WHERE "DisconnectedAt" IS NULL;'
ORDERS = "CREATE INDEX CONCURRENTLY orders_customer_id_partial ON orders (customer_id) WHERE status = 'open';"
SIZE = 120 * 2**20


def review_with(hypopg: FakeHypopg | None = None, row: dict | None = None, cfg: Config | None = None, *,
                one_session: bool = True, **kw):
    source = demo_source()
    source.one_session = one_session
    source.responses["hypopg"] = [row or hypopg_row("1.4.5")] if not isinstance(row, Exception) else row
    source.hypopg = hypopg
    review = build_review(source, cfg or Config(), StateStore(":memory:"), **kw)
    for sql in source.queries:
        assert "CREATE EXTENSION" not in sql.upper() and "hypopg_reset" not in sql
    return review, source


def by_table(review):
    return {f.tables[0]: f for f in review.findings if f.candidate_index}


def hypopg_statements(source):
    return [q for q in source.queries if ".hypopg_" in q]


# --- detection ------------------------------------------------------------------------------------------------


def test_installed_hypopg_is_used_and_noted_nowhere():
    review, _ = review_with(FakeHypopg())
    assert review.hypopg.installed_version == "1.4.5" and review.hypopg.used and review.hypopg.note == ""
    assert not any("hypopg" in n for n in review.notes)
    summary = H.HypopgSummary(installed_version="1.4.5", available_version="1.4.5", schema="ext")
    assert H.check_text(summary, "shop", True) == (
        "hypopg 1.4.5 installed (schema ext); each candidate index and drop candidate is checked with the production "
        "planner")
    assert review.hypopg.suggestion == ""
    assert H.check_text(summary, "shop", False) == (
        'hypopg 1.4.5 installed (schema ext); hypothetical indexes are turned off ([review] hypothetical_indexes '
        '= "off").')


def test_available_but_not_installed_asks_an_administrator():
    review, source = review_with(FakeHypopg(), row=hypopg_row(available="1.4.5"))
    note = ("hypopg 1.4.5 is available on shop but not installed. Ask an administrator to run CREATE EXTENSION "
            "hypopg; Mirqab never installs it.")
    assert review.hypopg.note == note and not review.hypopg.used
    assert not any("hypopg" in n for n in review.notes)
    assert review.hypopg.suggestion.endswith("Mirqab never installs or updates it.")
    assert {f.hypothetical.status for f in by_table(review).values()} == {"not_run"}
    assert {f.hypothetical.reason for f in by_table(review).values()} == {"hypopg is not installed"}
    assert hypopg_statements(source) == []
    assert H.check_text(review.hypopg, "shop", True) == ("not installed (hypopg 1.4.5 is available on shop); see the "
                                                         "suggestion below")


def test_unavailable_names_who_installs_the_package():
    review, source = review_with(FakeHypopg(), row=hypopg_row())
    note = "hypopg is not available on shop; the server package must be installed by whoever runs the server."
    assert review.hypopg.note == note and note not in review.notes
    assert "install the hypopg package for PostgreSQL 17" in review.hypopg.suggestion
    assert review.hypopg.installed_version is None and review.hypopg.available_version is None
    assert hypopg_statements(source) == []


def test_turned_off_in_the_config_or_for_one_run():
    cfg = Config()
    cfg.review.hypothetical_indexes = "off"
    review, source = review_with(FakeHypopg(), cfg=cfg)
    assert review.hypopg.note == H.OFF_CONFIG and H.OFF_CONFIG not in review.notes
    assert {f.hypothetical.status for f in by_table(review).values()} == {"not_run"}
    assert hypopg_statements(source) == []
    review, source = review_with(FakeHypopg(), hypothetical=False)
    assert review.hypopg.note == H.OFF_RUN and hypopg_statements(source) == []
    assert review.hypopg.installed_version == "1.4.5" and not review.hypopg.used


def test_a_failed_detection_is_a_note_not_a_failure():
    review, source = review_with(FakeHypopg(), row=SourceError("permission denied for view pg_available_extensions"))
    assert review.hypopg.note == ("Could not check whether hypopg is installed: permission denied for view "
                                  "pg_available_extensions")
    assert review.hypopg.note in review.notes and hypopg_statements(source) == []
    assert review.findings


def test_config_accepts_only_auto_or_off(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[review]\nhypothetical_indexes = "off"\n')
    assert not load_config(path, env={}).review.hypothetical_enabled()
    path.write_text('[review]\nhypothetical_indexes = "on"\n')
    with pytest.raises(ConfigError, match='must be "auto" or "off"'):
        load_config(path, env={})
    assert load_config(tmp_path / "missing.toml", env={}).review.hypothetical_indexes == "auto"


# --- each status ----------------------------------------------------------------------------------------------


def test_would_use_and_would_not_use_with_costs_and_size():
    review, source = review_with(FakeHypopg(uses=("orders",)))
    orders, presence = by_table(review)["orders"], by_table(review)["UserPresenceSessions"]
    assert orders.hypothetical == HypotheticalResult("would_use", cost_before=orders.plan_cost, cost_after=8.4,
                                                     index_bytes=SIZE, plan_node="Bitmap Index Scan", plan_rows=40.0)
    assert orders.plan_cost == 61230.77
    assert presence.hypothetical.status == "would_not_use" and presence.hypothetical.index_bytes is None
    assert presence.hypothetical.reason == ""
    assert presence.hypothetical.cost_before == presence.hypothetical.cost_after == presence.plan_cost
    assert source.hypopg.live == {} and source.hypopg.dropped == [13630, 13631]
    assert hypopg_statements(source) == [
        f'SELECT pg_backend_pid() AS pid, indexrelid, indexname FROM "public".hypopg_create_index($mirqab${PRESENCE}'
        "$mirqab$)",
        'SELECT pg_backend_pid() AS pid, CASE WHEN pg_backend_pid() = 4242 THEN "public".hypopg_relation_size(13630) '
        "END AS bytes",
        'SELECT pg_backend_pid() AS pid, CASE WHEN pg_backend_pid() = 4242 THEN "public".hypopg_drop_index(13630) '
        "END AS dropped",
        f'SELECT pg_backend_pid() AS pid, indexrelid, indexname FROM "public".hypopg_create_index($mirqab${ORDERS}'
        "$mirqab$)",
        'SELECT pg_backend_pid() AS pid, CASE WHEN pg_backend_pid() = 4242 THEN "public".hypopg_relation_size(13631) '
        "END AS bytes",
        'SELECT pg_backend_pid() AS pid, CASE WHEN pg_backend_pid() = 4242 THEN "public".hypopg_drop_index(13631) '
        "END AS dropped",
        'SELECT pg_backend_pid() AS pid, "public".hypopg_hide_index(13) AS hidden',
        'SELECT pg_backend_pid() AS pid, CASE WHEN pg_backend_pid() = 4242 THEN "public".hypopg_unhide_index(13) '
        "END AS unhidden",
    ]
    explains = [q for q in source.queries if q.startswith("EXPLAIN")]
    assert all("ANALYZE" not in q for q in explains)


def test_the_extension_schema_qualifies_every_call():
    review, source = review_with(FakeHypopg(), row=hypopg_row("1.4.5", schema="Ext Tools"))
    assert all('"Ext Tools".hypopg_' in q for q in hypopg_statements(source))
    assert by_table(review)["orders"].hypothetical.status == "would_use"


def test_a_statement_that_cannot_be_planned_is_untested_and_the_index_is_still_dropped():
    review, source = review_with(FakeHypopg(fail={"explain": SourceError("canceling statement due to timeout")}))
    for f in by_table(review).values():
        assert f.hypothetical.status == "untested"
        assert f.hypothetical.reason.startswith("the statement could not be planned (")
    assert source.hypopg.live == {} and source.hypopg.dropped == [13630, 13631]


def test_the_drop_runs_even_when_planning_raises(monkeypatch):
    hypopg = FakeHypopg()

    def explode(*args, **kwargs):
        raise RuntimeError("planner crashed")

    review, _ = review_with(None)
    monkeypatch.setattr(collect, "plan_statement", explode)
    source = demo_source()
    source.responses["hypopg"] = [hypopg_row("1.4.5")]
    source.hypopg = hypopg
    f = by_table(review)["orders"]
    with pytest.raises(RuntimeError):
        H.ask_planner(source, collect.server_info(source), f, {}, "public")
    assert hypopg.dropped == [13630] and hypopg.live == {}


def test_a_failed_create_is_untested_and_needs_no_drop():
    review, source = review_with(FakeHypopg(fail={"create": SourceError("permission denied for function "
                                                                         "hypopg_create_index")}))
    for f in by_table(review).values():
        assert f.hypothetical == HypotheticalResult(
            "untested", reason="hypopg could not create the index (permission denied for function hypopg_create_index)")
    assert not any("hypopg_drop_index" in q for q in source.queries)
    assert review.hypopg.used


def test_an_invalidated_index_is_untested():
    review, _ = review_with(FakeHypopg(uses=(), size=None))
    assert by_table(review)["orders"].hypothetical.reason.startswith("hypopg invalidated the hypothetical index")


def test_a_plan_with_another_sessions_hypothetical_index_is_untested():
    f = review_with(FakeHypopg(uses=()))[0].findings[0]
    plan = collect.PlanResult(plan={"Node Type": "Index Scan", "Index Name": "<99>btree_orders_status",
                                    "Total Cost": 3.0})
    result = H.classify(plan, "<13630>btree_orders_customer_id", "orders", 10.0, True, 1, True)
    assert result == HypotheticalResult("untested", reason="the plan used another hypothetical index of that "
                                                            "database session")
    assert f.hypothetical is not None


# --- Metabase: separate requests, possibly separate sessions ----------------------------------------------------


def test_metabase_pid_mismatch_is_untested_and_cleanup_retries_in_the_right_session():
    hypopg = FakeHypopg(uses=(), pids=[1, 2, 2, 1])
    review, source = review_with(hypopg)
    presence, orders = by_table(review)["UserPresenceSessions"], by_table(review)["orders"]
    assert presence.hypothetical == HypotheticalResult("untested", reason="Metabase used different database sessions")
    assert orders.hypothetical.status == "would_not_use"
    assert hypopg.dropped == [13630, 13631] and hypopg.live == {}
    drops = [q for q in hypopg_statements(source) if "hypopg_drop_index(13630)" in q]
    assert len(drops) == 2 and all("pg_backend_pid() = 1 " in q for q in drops)


def test_through_metabase_would_not_use_says_the_plans_session_is_unproven():
    review, _ = review_with(FakeHypopg(uses=("orders",)), one_session=False)
    presence, orders = by_table(review)["UserPresenceSessions"], by_table(review)["orders"]
    assert presence.hypothetical.status == "would_not_use"
    assert presence.hypothetical.reason == "through Metabase the session of the plan cannot be proven"
    assert orders.hypothetical.status == "would_use" and orders.hypothetical.reason == ""
    line = ("Production planner (hypothetical index): would not use it (through Metabase the plan's session cannot "
            "be proven).")
    assert line in render_markdown(review)
    assert f"*{line.replace(':', ':*', 1)}" in render_finding(presence, review)
    assert "• *Tests:* Production planner: would not use it.\n" in render_slack(review).summary_message()
    doc = export.review_to_dict(review)
    assert next(f["hypothetical"] for f in doc["findings"] if f["rank"] == presence.rank)["reason"] == (
        "through Metabase the session of the plan cannot be proven")
    review, _ = review_with(FakeHypopg(uses=()), one_session=False)
    assert by_table(review)["orders"].hypothetical.reason == "through Metabase the session of the plan cannot be proven"
    review, _ = review_with(FakeHypopg(uses=(), pids=[1, 2, 2, 1]), one_session=False)
    assert by_table(review)["UserPresenceSessions"].hypothetical.reason == H.OTHER_SESSION


def test_only_metabase_shares_sessions():
    assert MetabaseSource.one_session is False and PostgresSource.one_session is True


def test_a_plan_that_uses_the_index_proves_the_session_even_when_the_pids_differ():
    review, _ = review_with(FakeHypopg(uses=("orders", "UserPresenceSessions"), pids=[1, 2, 2, 1]))
    presence = by_table(review)["UserPresenceSessions"]
    assert presence.hypothetical.status == "would_use" and presence.hypothetical.index_bytes is None


def test_an_index_that_cannot_be_dropped_stops_the_remaining_findings():
    hypopg = FakeHypopg(uses=(), pids=[1, 2])
    review, source = review_with(hypopg)
    presence, orders = by_table(review)["UserPresenceSessions"], by_table(review)["orders"]
    assert presence.hypothetical.reason == H.OTHER_SESSION
    assert orders.hypothetical == HypotheticalResult("untested", reason=H.LINGERING)
    assert sum("hypopg_create_index" in q for q in source.queries) == 1
    assert sum("hypopg_drop_index" in q for q in source.queries) == H.DROP_ATTEMPTS


def test_a_drop_error_keeps_would_use_but_stops_the_rest():
    review, _ = review_with(FakeHypopg(uses=("UserPresenceSessions",), fail={"drop": SourceError("HTTP 502")}))
    presence, orders = by_table(review)["UserPresenceSessions"], by_table(review)["orders"]
    assert presence.hypothetical.status == "would_use"
    assert orders.hypothetical.reason == H.LINGERING
    review, _ = review_with(FakeHypopg(uses=(), fail={"drop": SourceError("HTTP 502")}))
    assert by_table(review)["UserPresenceSessions"].hypothetical.reason == ("could not drop the hypothetical index "
                                                                           "(HTTP 502)")


# --- the guard ------------------------------------------------------------------------------------------------

BUILT = [
    H.create_sql("public", ORDERS),
    H.create_sql("public", PRESENCE),
    H.size_sql("public", 4242, 13630),
    H.drop_sql("public", 4242, 13630),
    H.drop_sql("Ext Tools", 1, 9_999_999_999),
]

REFUSED_HYPOPG = [
    "SELECT hypopg_reset()",
    "SELECT public.hypopg_reset()",
    'SELECT "hypopg_reset"()',
    "SELECT hypopg_reset_index()",
    "SELECT * FROM hypopg_create_index('CREATE INDEX ON orders (customer_id)')",
    "SELECT * FROM public.hypopg_create_index($$CREATE INDEX ON orders (customer_id)$$)",
    "SELECT public.hypopg_drop_index(13630)",
    "SELECT hypopg_relation_size(13630)",
    "SELECT hypopg_hide_index(16400)",
    "SELECT * FROM hypopg()",
    "SELECT * FROM hypopg_list_indexes",
    BUILT[0].replace(ORDERS, "CREATE INDEX ON orders (customer_id)"),
    BUILT[0].replace(ORDERS, ORDERS.replace(";", "; DROP TABLE orders;")),
    BUILT[0].replace(ORDERS, ORDERS.replace("orders_customer_id_partial", "evil")),
    BUILT[0].replace(ORDERS, "SELECT 1"),
    BUILT[0] + "; SELECT public.hypopg_reset()",
    BUILT[0] + " UNION SELECT 1, 2, 'x'",
    BUILT[0].replace("hypopg_create_index", "hypopg_reset"),
    BUILT[2].replace("hypopg_relation_size", "hypopg_reset"),
    BUILT[3].replace("hypopg_drop_index", "hypopg_unhide_all_indexes"),
    BUILT[3].replace("END AS dropped", "ELSE public.hypopg_reset() END AS dropped"),
    BUILT[3].replace("= 4242", "= 0"),
    BUILT[3].replace("(13630)", "(13630 + 1)"),
    BUILT[3].replace("4242", "pg_backend_pid()"),
    BUILT[3].replace('"public"', "public"),
    BUILT[3] + ";",
    " " + BUILT[3],
    "SELECT pg_terminate_backend(1)",
    "DELETE FROM orders",
    "SELECT 1",
]


@pytest.mark.parametrize("sql", BUILT)
def test_the_built_statements_pass_only_the_dedicated_check(sql):
    H.check_statement(sql)
    with pytest.raises(UnsafeQueryError, match="hypopg"):
        check_read_only(sql)


@pytest.mark.parametrize("sql", REFUSED_HYPOPG)
def test_anything_else_is_refused_by_both_checks(sql):
    with pytest.raises(UnsafeQueryError):
        H.check_statement(sql)
    source = demo_source()
    with pytest.raises(UnsafeQueryError):
        source.query_hypothetical(sql)
    if re.search(r'hypopg\w*"?\s*\(', sql):
        with pytest.raises(UnsafeQueryError):
            source.query(sql)
    assert source.queries == []


@pytest.mark.parametrize("candidate", [
    ORDERS + "\n",
    candidate_index_sql("orders", ["status"], "status = '$mirqab$'"),
    candidate_index_sql("orders", ["status"], "status = U&'\\0441'"),
    "DROP TABLE orders;",
    "",
])
def test_a_candidate_that_cannot_be_quoted_is_refused(candidate):
    with pytest.raises(UnsafeQueryError):
        H.create_sql("public", candidate)


@pytest.mark.parametrize(("pid", "oid"), [(0, 1), (1, 0), (-1, 1), (1, 10**10)])
def test_pids_and_oids_must_be_positive(pid, oid):
    with pytest.raises(UnsafeQueryError):
        H.drop_sql("public", pid, oid)
    with pytest.raises(UnsafeQueryError):
        H.size_sql("public", pid, oid)


def test_a_literal_in_the_predicate_is_dollar_quoted_unchanged():
    candidate = candidate_index_sql("orders", ["customer_id"], "status = 'o''x'")
    sql = H.create_sql("public", candidate)
    H.check_statement(sql)
    assert f"$mirqab${candidate}$mirqab$" in sql


# --- rendering, JSON, LLM ----------------------------------------------------------------------------------------


def test_markdown_shows_the_planner_line_before_the_trial_block():
    review, _ = review_with(FakeHypopg(uses=("orders",)))
    markdown = render_markdown(review)
    assert ("Production planner (hypothetical index): would use it, estimated cost 61,231 → 8.4, estimated size "
            "120.0 MB.") in markdown
    assert "Production planner (hypothetical index): would not use it." in markdown
    assert "Planner: would use it." in markdown and "Planner: would not use it." in markdown


def test_slack_summary_clause_and_thread_line():
    review, _ = review_with(FakeHypopg(uses=("orders",), pids=[1, 2, 2, 1]))
    report = render_slack(review)
    summary = report.summary_message()
    orders, presence = by_table(review)["orders"], by_table(review)["UserPresenceSessions"]
    assert (f"• *Problem:* {orders.reason}\n• *Change:* add a partial index on orders (customer_id).\n"
            "• *Tests:* Production planner: would use it.\n• *Expected saving:* ~20% of database time.\n") in summary
    assert (f"• *Problem:* {presence.reason}\n• *Change:* add a partial index on UserPresenceSessions (ConnectionId).\n"
            "• *Tests:* Production planner: could not ask.\n• *Expected saving:* not counted: neither the production "
            "planner nor staging tested the index.\n") in summary
    assert len(summary) <= SLACK_LIMIT
    for banned in ("!", "fix", "Fix"):
        assert banned not in summary
    detail = render_finding(orders, review)
    assert ("*Production planner (hypothetical index):* would use it, estimated cost 61,231 → 8.4, estimated size "
            "120.0 MB.") in detail
    assert detail.index("Production planner") > detail.index("What to try")
    assert ("*Production planner (hypothetical index):* could not ask: Metabase used different database sessions."
            in render_finding(presence, review))


def test_not_run_renders_nothing_and_none_has_no_clause():
    not_run = HypotheticalResult("not_run", reason="turned off")
    assert hypothetical_line(not_run) == "" and hypothetical_clause(not_run) == ""
    assert hypothetical_line(None) == "" and hypothetical_clause(None) == ""
    assert hypothetical_clause(HypotheticalResult("untested", reason="x")) == ""
    review, _ = review_with(FakeHypopg(), hypothetical=False)
    assert "Production planner" not in render_markdown(review)
    assert all(summary_reason(f) == " ".join(filter(None, [f.reason, projection_clause(f)]))
               for f in review.findings if f.trial is None)


def test_json_carries_the_result_and_the_summary():
    review, _ = review_with(FakeHypopg(uses=("orders",)))
    doc = export.review_to_dict(review)
    orders = next(f for f in doc["findings"] if f["tables"] == ["orders"] and f["candidate_index"])
    assert orders["hypothetical"] == {"status": "would_use", "reason": None, "cost_before": 61230.77,
                                      "cost_after": 8.4, "index_bytes": SIZE, "plan_node": "Bitmap Index Scan"}
    assert doc["hypopg"] == {"installed_version": "1.4.5", "available_version": "1.4.5", "used": True, "note": None,
                             "suggestion": None}
    assert all(f["hypothetical"] is None for f in doc["findings"] if f["candidate_index"] is None)
    review, _ = review_with(FakeHypopg(), row=hypopg_row())
    doc = json.loads(export.dumps(export.review_to_dict(review)))
    assert doc["hypopg"]["used"] is False and doc["hypopg"]["note"].startswith("hypopg is not available on shop")
    assert doc["hypopg"]["suggestion"].startswith("Mirqab would ask the production planner")
    assert {f["hypothetical"]["status"] for f in doc["findings"] if f["hypothetical"]} == {"not_run"}


def test_llm_evidence_includes_the_planner_result():
    review, _ = review_with(FakeHypopg(uses=("orders",)))
    planner = [i["production_planner_with_hypothetical_index"] for i in llm.evidence(review)["findings"]
               if "production_planner_with_hypothetical_index" in i]
    assert {"status": "would_use", "reason": None, "estimated_cost_before": 61230.8, "estimated_cost_after": 8.4,
            "estimated_index_size": "120.0 MB", "plan_node": "Bitmap Index Scan"} in planner
    assert any(p["status"] == "would_not_use" for p in planner)


# --- CLI --------------------------------------------------------------------------------------------------------


@pytest.fixture
def env(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    save_config(Config(source_type="postgres"), config)
    monkeypatch.setenv("MIRQAB_POSTGRES_DSN", "postgresql://reader:pw@db.internal:5432/shop")
    sources = []

    def make(cfg):
        source = demo_source()
        source.responses["hypopg"] = [hypopg_row("1.4.5")]
        source.hypopg = FakeHypopg()
        sources.append(source)
        return source

    monkeypatch.setattr(cli, "make_source", make)
    return tmp_path, config, sources


def test_run_no_hypothetical_turns_it_off_for_one_run(env):
    tmp, config, sources = env
    args = ["run", "--dry-run", "--no-slack", "--config", str(config), "--state", str(tmp / "s.db"),
            "--output", str(tmp / "r.md")]
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    assert "Production planner (hypothetical index): would use it" in (tmp / "r.md").read_text()
    result = CliRunner().invoke(cli.app, args + ["--no-hypothetical"])
    assert result.exit_code == 0, result.output
    assert "Production planner" not in (tmp / "r.md").read_text()
    assert hypopg_statements(sources[-1]) == []


def test_check_shows_the_hypopg_row(env, monkeypatch):
    tmp, config, _ = env
    result = CliRunner().invoke(cli.app, ["check", "--config", str(config), "--state", str(tmp / "s.db")])
    assert result.exit_code == 0, result.output
    assert "Hypothetical indexes" in result.output and "hypopg 1.4.5 installed (schema public)" in result.output

    def available(cfg):
        source = demo_source()
        source.responses["hypopg"] = [hypopg_row(available="1.4.5")]
        return source

    monkeypatch.setattr(cli, "make_source", available)
    result = CliRunner(env={"COLUMNS": "400"}).invoke(cli.app, ["check", "--config", str(config), "--state",
                                                                str(tmp / "s.db")])
    assert result.exit_code == 0, result.output
    assert "not installed (hypopg 1.4.5 is available on shop); see the suggestion below" in result.output
    assert "Suggested: install hypopg" in result.output
    assert "An administrator runs once on shop: `CREATE EXTENSION hypopg;` (hypopg 1.4.5 is available" in result.output
    assert "Mirqab never installs or updates it." in result.output
