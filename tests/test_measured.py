import json
from dataclasses import replace

import pytest
from fakes import TRIAL_STATS, demo_source, plan_fixture
from typer.testing import CliRunner

from mirqab import cli, export, llm, measure
from mirqab.analyze import measured as M
from mirqab.analyze.plans import build_tree
from mirqab.config import Config, ConfigError, ReviewSettings, load_config, save_config
from mirqab.models import RUN_FAILED, RUN_MEASURED, RUN_SKIPPED, Finding
from mirqab.pipeline import build_review
from mirqab.production_run import MEASURED_PREFIX, called_functions, check_production_select
from mirqab.report_deck import render_deck
from mirqab.report_html import render_html
from mirqab.report_markdown import render_markdown
from mirqab.report_slack import MANUAL_EXPLAIN, render_slack
from mirqab.sources.base import SourceError, UnsafeQueryError
from mirqab.sources.metabase import MEASURED_RUN_REFUSAL
from mirqab.state import StateStore

SAMPLED = "SAMPLED-LITERAL-7Q"
SAMPLED_TIME = "1987-06-05 04:03:02.010203+00"
LEDGER_STATS = {"schema": "public", "table_name": "ledger_entries", "column_name": "created_at", "common_value": None,
                "middle_bound": "1980-01-01 00:00:00+00", "upper_quarter_bound": SAMPLED_TIME,
                "last_bound": "1999-01-01 00:00:00+00"}
HEAVY = MEASURED_PREFIX + "SELECT tenant_id"
ORDERS = MEASURED_PREFIX + "SELECT * FROM orders"
SUBPLANS = MEASURED_PREFIX + "SELECT o.id, (SELECT count(*)"


def output(name: str) -> dict:
    return plan_fixture(name)[0]


def tree(name: str):
    return build_tree(output(name)["Plan"])


def by_label(nodes):
    return {(n.node, n.relation, n.relationship): n for n in nodes}


# --- exclusive blocks --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["measured_nested_loop.json", "measured_initplan.json", "measured_initplan_pg15.json",
                                  "measured_cte.json", "measured_index_only.json", "measured_seq_spill.json",
                                  "measured_orders_subplans.json", "measured_orders_seq_scan.json"])
def test_exclusive_blocks_add_up_to_the_root_and_none_is_negative(name):
    nodes = M.breakdown(tree(name))
    assert sum(n.blocks for n in nodes) == pytest.approx(M.totals(output(name)).blocks)
    assert all(n.blocks >= 0 for n in nodes)


def test_nested_loop_inner_side_is_counted_over_all_its_loops():
    nodes = by_label(M.breakdown(tree("measured_nested_loop.json")))
    inner = nodes[("Index Scan", "ShippingPartners", None)]
    assert (inner.loops, inner.blocks, inner.blocks_per_loop, inner.rows_per_loop, inner.rows) == (27000, 81000, 3, 1,
                                                                                                    27000)
    assert inner.index == "PK_ShippingPartners" and inner.rows_removed_by_filter == 0
    assert nodes[("Index Scan", "Channels", None)].blocks == 12500
    assert nodes[("Nested Loop", None, None)].blocks == 0 and nodes[("Aggregate", None, None)].blocks == 0


@pytest.mark.parametrize("name", ["measured_initplan.json", "measured_initplan_pg15.json"])
def test_initplan_used_below_the_node_it_hangs_from_is_not_counted_twice(name):
    nodes = by_label(M.breakdown(tree(name)))
    assert nodes[("Index Scan", "customers", "InitPlan")].blocks == 4
    assert nodes[("Seq Scan", "orders", None)].blocks == 1200
    assert nodes[("Nested Loop", None, None)].blocks == 0
    assert nodes[("Index Scan", "order_items", None)].blocks == 48


def test_cte_blocks_belong_to_the_cte_not_to_the_scan_that_pulls_it():
    nodes = by_label(M.breakdown(tree("measured_cte.json")))
    assert nodes[("Index Scan", "events", "InitPlan")].blocks == 420
    assert nodes[("CTE Scan", None, None)].blocks == 0 and nodes[("Hash", None, None)].blocks == 0
    assert nodes[("Hash Join", None, None)].blocks == 0
    assert nodes[("Seq Scan", "users", None)].blocks == 300


def test_subplans_are_subtracted_from_the_node_they_run_in():
    nodes = M.breakdown(tree("measured_orders_subplans.json"))
    assert nodes[0].node == "Index Scan" and nodes[0].blocks == 44
    assert [n.blocks for n in nodes if n.relation == "order_items"] == [120, 160, 160]
    assert [n.relationship for n in nodes if n.node == "Aggregate"] == ["SubPlan"] * 3


def test_top_nodes_are_the_three_largest_and_any_other_with_a_tenth():
    nodes = M.breakdown(tree("measured_initplan.json"))
    assert [(n.node, n.relation) for n in M.top_nodes(nodes)] == [("Seq Scan", "orders"),
                                                                  ("Index Scan", "order_items"),
                                                                  ("Index Scan", "customers")]
    shares = [M.MeasuredNode("Seq Scan", f"t{i}", blocks=b, share_pct=b) for i, b in enumerate([30, 25, 20, 15, 6, 4])]
    assert [n.relation for n in M.top_nodes(shares)] == ["t0", "t1", "t2", "t3"]


def test_plan_without_buffers_has_no_blocks_and_no_top_nodes():
    t = M.totals(output("measured_no_buffers.json"))
    assert (t.ms, t.blocks, t.blocks_read, t.rows) == (220.0, None, None, 12)
    nodes = M.breakdown(tree("measured_no_buffers.json"))
    assert M.top_nodes(nodes) == []
    assert [o.kind for o in M.observations(tree("measured_no_buffers.json"), nodes, t)] == ["filter_after_read"]


# --- observations -----------------------------------------------------------------------------------------------


def observations(name):
    root = tree(name)
    return M.observations(root, M.breakdown(root), M.totals(output(name)))


def test_repeated_probe_names_the_node_its_loops_and_blocks_per_loop():
    [probe] = observations("measured_nested_loop.json")
    assert probe.kind == "repeated_probe"
    assert probe.sentence == ("87% of the blocks are an Index Scan on ShippingPartners using "
                              "PK_ShippingPartners, run 27,000 times, 3 blocks each.")
    assert probe.short == "87% of blocks are an Index Scan on ShippingPartners run 27,000 times."


def test_filter_spill_and_disk_are_named_with_their_numbers():
    found = {o.kind: o.sentence for o in observations("measured_seq_spill.json")}
    assert found == {
        "filter_after_read": "A Seq Scan on orders reads 2,000,000 rows and its filter removes 1,990,000 of them to "
                             "return 10,000 rows.",
        "spill": "A Sort spills to disk (external merge, 11.7 MB on disk): it does not fit in work_mem.",
        "disk_bound": "Most of the time is reading from disk: 800 ms of 1.0 s, 60,000 blocks read from disk.",
    }
    t = M.totals(output("measured_seq_spill.json"))
    assert (t.io_ms, t.temp_blocks, t.blocks_read) == (800.0, 3000.0, 60000.0)


def test_disk_bound_without_track_io_timing_uses_the_blocks():
    found = {o.kind: o.sentence for o in observations("measured_orders_seq_scan.json")}
    assert found["disk_bound"] == ("Most blocks came from disk: 58,200 of 60,000. The time spent reading is not known "
                                   "(track_io_timing is off).")
    assert found["filter_after_read"].startswith("A Seq Scan on orders reads 2,000,001 rows over 3 loops")


def test_index_only_scan_visiting_the_heap():
    [heap] = observations("measured_index_only.json")
    assert heap.kind == "heap_fetches"
    assert heap.sentence.startswith("The Index Only Scan on events using events_tenant_id_created_at_idx still visits "
                                    "the table for 4,100 of 5,000 rows (82%)")


def test_a_small_cheap_plan_has_no_observation():
    assert observations("measured_cte.json") == [] and observations("measured_orders_subplans.json") == []


# --- the measured plan against the generic one --------------------------------------------------------------------


def finding(rule: str, table: str | None, generic: str, candidate: str | None = None) -> Finding:
    f = Finding(rank=1, statement=None, kind="SELECT", tables=[], caller="", share_pct=1.0, diagnosis=rule,
                headline="", explanation="", reason="", candidate_index=candidate, consequences=None)
    f.diagnosed_table, f.generic_plan = table, output(generic)["Plan"]
    return f


def test_seq_scan_rule_and_candidate_not_supported_when_production_uses_an_index():
    f = finding("seq_scan_big_table", "orders", "orders_seq_scan.json", "CREATE INDEX ON orders (customer_id)")
    m = measure.analyse(output("measured_index_scan.json"), f)
    assert [d.sentence for d in m.disagreements] == [
        "With sampled values the planner uses an Index Scan on orders using orders_status_created_at_idx, not a Seq "
        "Scan on orders as in the generic plan."]
    assert (m.rule_supported, m.candidate_supported) == (False, False)
    assert f.candidate_index == "CREATE INDEX ON orders (customer_id)" and f.diagnosis == "seq_scan_big_table"


def test_same_access_path_supports_the_rule():
    f = finding("seq_scan_big_table", "orders", "orders_seq_scan.json", "CREATE INDEX ON orders (customer_id)")
    m = measure.analyse(output("measured_orders_seq_scan.json"), f)
    assert m.disagreements == [] and (m.rule_supported, m.candidate_supported) == (True, True)


def test_sort_before_limit_without_the_sort_is_not_supported():
    f = finding("sort_before_limit", "orders", "measured_seq_spill.json")
    m = measure.analyse(output("measured_index_scan.json"), f)
    assert m.rule_supported is False and m.candidate_supported is None
    assert m.disagreements[-1].table is None
    assert "does not sort every matching row before the limit" in m.disagreements[-1].sentence


def test_rules_that_do_not_read_the_access_path_only_report_the_difference():
    f = finding("heavy_read", "orders", "orders_seq_scan.json")
    m = measure.analyse(output("measured_index_scan.json"), f)
    assert len(m.disagreements) == 1 and (m.rule_supported, m.candidate_supported) == (None, None)


# --- settings -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("line, message", [('measure_findings = "some"', '"off", "unexplained" or "all"'),
                                           ("measure_timeout_ms = 0", "positive whole number"),
                                           ("measure_timeout_ms = 1.5", "positive whole number"),
                                           ("measure_max_mean_ms = -1", "positive number"),
                                           ("measure_max_mean_ms = true", "positive number")])
def test_invalid_measure_settings_are_refused(tmp_path, line, message):
    path = tmp_path / "config.toml"
    path.write_text(f'source_type = "postgres"\n[review]\n{line}\n')
    with pytest.raises(ConfigError, match=message):
        load_config(path, env={})


def test_measure_settings_default_off_and_round_trip(tmp_path):
    assert ReviewSettings().measure_findings == "off"
    path = tmp_path / "config.toml"
    save_config(Config(source_type="postgres", review=ReviewSettings(measure_findings="all", measure_timeout_ms=500,
                                                                     measure_max_mean_ms=250.5)), path)
    review = load_config(path, env={}).review
    assert (review.measure_findings, review.measure_timeout_ms, review.measure_max_mean_ms) == ("all", 500, 250.5)


# --- the runner ---------------------------------------------------------------------------------------------------


def source(extra=(), **kw):
    s = demo_source(**kw)
    s.responses.update(trial_stats=[*TRIAL_STATS, LEDGER_STATS], trial_reltuples=[], compare_functions=[])
    s.explains = [*extra, (HEAVY, plan_fixture("measured_nested_loop.json")),
                  (ORDERS, plan_fixture("measured_orders_seq_scan.json")),
                  (SUBPLANS, plan_fixture("measured_orders_subplans.json")), *s.explains]
    return s


def review(mode="all", src=None, **settings):
    cfg = Config(source_type="postgres", postgres_dsn="x", review=ReviewSettings(measure_findings=mode, **settings))
    return build_review(src or source(), cfg, StateStore(":memory:"))


def measured(src):
    return [q for q in src.queries if q.startswith("EXPLAIN (ANALYZE")]


def by_rule(r):
    return {f.diagnosis: f for f in r.findings}


def test_off_runs_nothing_and_measures_nothing():
    src = source()
    r = review("off", src)
    assert measured(src) == [] and all(f.measured is None for f in r.findings)
    heavy = by_rule(r)["heavy_read"]
    assert "Run EXPLAIN (ANALYZE, BUFFERS) on a copy with real parameter values." in heavy.explanation


def test_unexplained_measures_only_findings_no_rule_explains():
    src = source()
    r = review("unexplained", src)
    assert [f.diagnosis for f in r.findings if f.measured is not None] == ["heavy_read"]
    assert len(measured(src)) == 1 and measured(src)[0].startswith(HEAVY)
    assert src.measured_timeouts == [10_000]


def test_all_measures_every_finding_once_in_rank_order():
    src = source()
    r = review("all", src, measure_timeout_ms=1234)
    assert all(f.measured is not None for f in r.findings)
    statuses = {f.diagnosis: f.measured.status for f in r.findings}
    assert statuses == {"index_then_filter": RUN_SKIPPED, "seq_scan_big_table": RUN_MEASURED,
                        "high_frequency": RUN_SKIPPED, "repeated_subquery": RUN_MEASURED,
                        "sort_before_limit": RUN_SKIPPED, "heavy_read": RUN_MEASURED, "lock_wait": RUN_SKIPPED}
    sent = measured(src)
    assert len(sent) == 3
    assert all(q.startswith(p) for q, p in zip(sent, (ORDERS, SUBPLANS, HEAVY), strict=True))
    assert src.measured_timeouts == [1234] * 3


def test_skip_reasons():
    rules = by_rule(review())
    assert rules["index_then_filter"].measured.reason == ("only a plain SELECT runs on production, and this is an "
                                                          "UPDATE")
    assert rules["high_frequency"].measured.reason.startswith("no sample value for $1 (Users.Id) in production's "
                                                              "statistics")
    assert rules["high_frequency"].measured.summary.startswith("skipped (no sample value for $1")


def test_mean_time_above_the_ceiling_is_skipped():
    heavy = by_rule(review("unexplained", measure_max_mean_ms=500))["heavy_read"]
    assert heavy.measured.status == RUN_SKIPPED
    assert heavy.measured.reason == "takes 900 ms per call, above the 500 ms ceiling of measure_max_mean_ms"
    assert heavy.measured.summary == "skipped (takes 900 ms per call, above the 500 ms ceiling of measure_max_mean_ms)."


def test_metabase_refuses_every_run_before_anything_is_sent():
    src = source()
    src.measured_run_refusal = MEASURED_RUN_REFUSAL
    r = review("all", src)
    assert measured(src) == [] and src.measured_timeouts == []
    assert {f.measured.reason for f in r.findings} == {MEASURED_RUN_REFUSAL}


def test_timeout_fails_one_finding_and_the_next_is_still_measured():
    src = source([(ORDERS, SourceError("canceling statement due to statement timeout"))])
    rules = by_rule(review("all", src, measure_timeout_ms=2500))
    assert rules["seq_scan_big_table"].measured.status == RUN_FAILED
    assert rules["seq_scan_big_table"].measured.reason == "timed out on production after 2,500 ms"
    assert rules["repeated_subquery"].measured.status == RUN_MEASURED
    assert rules["heavy_read"].measured.status == RUN_MEASURED


def test_an_error_on_production_fails_the_finding_without_its_message():
    src = source([(HEAVY, SourceError(f"invalid input syntax for type timestamp: \"{SAMPLED_TIME}\""))])
    heavy = by_rule(review("unexplained", src))["heavy_read"]
    assert heavy.measured.status == RUN_FAILED
    assert heavy.measured.reason == "failed on production with the sample values"
    assert "Run EXPLAIN (ANALYZE, BUFFERS) on a copy" in heavy.explanation


def test_an_unexpected_error_never_fails_the_review():
    src = source([(HEAVY, RuntimeError("boom"))])
    r = review("all", src)
    assert by_rule(r)["heavy_read"].measured.status == RUN_FAILED
    assert by_rule(r)["heavy_read"].measured.reason == "Mirqab could not read the result (RuntimeError)"
    assert by_rule(r)["seq_scan_big_table"].measured.status == RUN_MEASURED


def test_the_guard_refusal_is_a_skip():
    src = source()
    r = review("off", src)
    heavy = by_rule(r)["heavy_read"]
    heavy.statement = replace(heavy.statement, query="SELECT pg_sleep(1), tenant_id FROM ledger_entries "
                                                     "WHERE created_at > $1")
    m = measure.measure(heavy, src, ReviewSettings(measure_findings="all"),
                        {("ledger_entries", "created_at"): "timestamp with time zone"})
    assert m.status == RUN_SKIPPED and m.reason.startswith("the guard refused it: ")
    assert measured(src) == []


def test_leading_comments_are_dropped_before_the_run():
    src = source()
    review("all", src)
    assert all(not q.removeprefix(MEASURED_PREFIX).startswith("/*") for q in measured(src))


def test_measured_heavy_read_says_what_was_measured():
    heavy = by_rule(review("unexplained"))["heavy_read"]
    m = heavy.measured
    assert (m.status, m.ms, m.blocks, m.blocks_read, m.rows) == (RUN_MEASURED, 61.4, 93500, 3500, 1)
    assert m.sample_values == "most common values and histogram bounds from production's pg_stats"
    assert heavy.headline == "reads many blocks per call; measured on production"
    assert heavy.explanation.endswith("Mirqab ran it once on production with EXPLAIN (ANALYZE, BUFFERS) and sampled "
                                      "values. 87% of the blocks are an Index Scan on ShippingPartners using "
                                      "PK_ShippingPartners, run 27,000 times, 3 blocks each.")
    assert m.summary == "87% of blocks are an Index Scan on ShippingPartners run 27,000 times."
    assert m.caveat == ("One run with one set of parameter values sampled from production's statistics, not the "
                        "statement's average: this run read 93,500 blocks against an average of 90,000 per call.")


def test_reports_show_the_measured_run():
    r = review("all")
    markdown = render_markdown(r)
    assert "Measured on production:\n\n- Run: 61 ms, 93,500 blocks (3,500 from disk) against 90,000 per call on " \
           "average, 1 row returned." in markdown
    assert ("| Index Scan on ShippingPartners using PK_ShippingPartners | 81,000 | 87% | 27,000 | 1 "
            "| 0 |  |") in markdown
    assert "Measured on production: skipped (only a plain SELECT runs on production, and this is an UPDATE)." \
           in markdown
    slack = render_slack(r)
    summary = slack.summary_message()
    assert "• *Measured:* 87% of blocks are an Index Scan on ShippingPartners run 27,000 times." in summary
    assert "none proposed; no known pattern matched. See what the run on production measured." in summary
    assert MANUAL_EXPLAIN not in summary
    assert any("*Measured on production*" in m for m in slack.thread_messages())
    html = render_html(r)
    assert "<h4>Measured on production</h4>" in html and "None: measured on production" in html
    assert "<strong>Measured:</strong> 87% of blocks are an Index Scan on ShippingPartners" in render_deck(r)


def test_measured_run_round_trips_through_the_json_document():
    r = review("all")
    doc = export.review_to_dict(r)
    heavy = next(f for f in doc["findings"] if f["rule"] == "heavy_read")["measured"]
    assert heavy["status"] == "measured" and heavy["nodes"][0]["blocks"] == 81000
    assert heavy["observations"][0]["kind"] == "repeated_probe"
    assert export.review_to_dict(export.review_from_dict(json.loads(export.dumps(doc)))) == doc


def test_sampled_values_and_plan_conditions_never_leave_mirqab():
    r = review("all")
    texts = [export.dumps(export.review_to_dict(r)), render_markdown(r), render_html(r), render_deck(r),
             json.dumps(llm.evidence(r)), render_slack(r).summary_message(), *render_slack(r).thread_messages()]
    for text in texts:
        assert SAMPLED not in text and SAMPLED_TIME not in text and "4711" not in text
        assert "Index Cond" not in text and "Rows Removed by Filter\"" not in text


def test_the_sampled_value_was_sent_to_production():
    src = source()
    review("unexplained", src)
    assert SAMPLED_TIME in measured(src)[0]


def test_dry_run_measures_like_a_real_run(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    save_config(Config(source_type="postgres", review=ReviewSettings(measure_findings="unexplained")), config)
    monkeypatch.setenv("MIRQAB_POSTGRES_DSN", "postgresql://reader:pw@db.internal:5432/shop")
    src = source()
    monkeypatch.setattr(cli, "make_source", lambda cfg: src)
    result = CliRunner().invoke(cli.app, ["run", "--dry-run", "--no-llm", "--config", str(config), "--state",
                                          str(tmp_path / "state.db"), "--output", str(tmp_path / "r.md")])
    assert result.exit_code == 0, result.output
    assert ("Measured runs on production run in a dry run too: on for findings no rule explains: one EXPLAIN "
            "(ANALYZE, BUFFERS) of each SELECT, timeout 10,000 ms, skipped above 2.0 s per call.") in result.output
    assert len(measured(src)) == 1
    assert "Measured on production:" in (tmp_path / "r.md").read_text()


def test_a_candidate_the_measured_plan_does_not_use_is_marked_next_to_it():
    r = review("all", source([(ORDERS, plan_fixture("measured_index_scan.json"))]))
    f = by_rule(r)["seq_scan_big_table"]
    assert f.candidate_index and (f.measured.rule_supported, f.measured.candidate_supported) == (False, False)
    sentence = ("With sampled values the planner uses an Index Scan on orders using orders_status_created_at_idx, "
                "not a Seq Scan on orders as in the generic plan.")
    markdown = render_markdown(r)
    assert f"```\n\nNot supported by the measured plan: {sentence}" in markdown
    assert "Not supported by the measured plan." in render_slack(r).summary_message()
    short = render_slack(r, "short").summary.splitlines()
    i = short.index("*2. orders · 20%*")
    assert short[i + 1] == ("• *Change:* add a partial index on orders (customer_id) "
                            "(not supported by the measured plan)")
    assert "Not supported by the measured plan: With sampled values" in render_html(r)
    doc = next(d for d in export.review_to_dict(r)["findings"] if d["rule"] == "seq_scan_big_table")
    assert doc["candidate_index"] == f.candidate_index and doc["measured"]["candidate_supported"] is False
    assert doc["measured"]["disagreements"] == [{"table": "orders", "planned": "Seq Scan",
                                                 "measured": "Index Scan using orders_status_created_at_idx",
                                                 "sentence": sentence}]


def test_caveat_says_when_the_sampled_values_are_not_typical():
    f = by_rule(review("unexplained"))["heavy_read"]
    f.measured.blocks = 270_000
    assert measure.caveat(f.measured, f).endswith("against an average of 90,000 per call. That is 3 times the "
                                                  "average, so these values are not typical.")
    f.measured.blocks = 1_000
    assert measure.caveat(f.measured, f).endswith("That is under half the average, so these values are not typical.")


def test_check_and_init_show_the_measured_runs_setting():
    from mirqab import onboarding

    assert onboarding.measure_text(ReviewSettings()) == ('off (set [review] measure_findings to "unexplained" or '
                                                         '"all")')
    rows = dict(onboarding.summary_rows(Config(source_type="postgres", postgres_dsn="postgresql://r@h/db",
                                               review=ReviewSettings(measure_findings="all"))))
    assert rows["Measured runs"] == ("on for every finding: one EXPLAIN (ANALYZE, BUFFERS) of each SELECT, timeout "
                                     "10,000 ms, skipped above 2.0 s per call")


# --- function calls in the production guard ------------------------------------------------------------------------


@pytest.mark.parametrize("sql, found", [
    ("SELECT écrire(id) FROM t", [(None, "écrire")]),
    ("SELECT public.écrire(id) FROM t", [("public", "écrire")]),
    ("SELECT données.écrire(id) FROM t", [("données", "écrire")]),
    ("SELECT €(id), a€b(id) FROM t", [(None, "€"), (None, "a€b")]),
    ("SELECT ran\u212a(id), li\u212ae(id) FROM t", [(None, "ran\u212a"), (None, "li\u212ae")]),
    ("SELECT LOWER(a), x::é(3) FROM t AS é(a)", [(None, "lower")]),
], ids=["unqualified", "qualified", "non-ASCII schema", "symbols", "letters that only fold to ASCII", "not calls"])
def test_function_names_follow_postgresql_identifiers(sql, found):
    assert called_functions(sql) == found


@pytest.mark.parametrize("name", ["écrire", "public.écrire", "ran\u212a", "li\u212ae"])
def test_a_function_with_a_non_ascii_name_never_runs_on_production(name):
    with pytest.raises(UnsafeQueryError):
        check_production_select(f"SELECT {name}(id) FROM t")
