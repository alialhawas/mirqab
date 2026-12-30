import json

import pytest
from client_fixtures import full_review, statistics_review
from fakes import FakeSource, plan_fixture
from test_trial import ORDERS, finding, review_with, trial_cfg
from test_trial_statistics import AFTER, BEFORE, run, stats_finding, stats_trial  # noqa: F401

from mirqab import collect
from mirqab import hypothetical as H
from mirqab import projection as P
from mirqab import trial as T
from mirqab.analyze.plans import build_tree, candidate_index_sql, estimated_loops, limit_cap, parse_condition
from mirqab.index_summary import finding_summary
from mirqab.models import (
    STATS_CONFIRMED,
    TRIAL_CONFIRMED,
    TRIAL_NOT_USED,
    TRIAL_SMALL_GAIN,
    UNPROVEN_SESSION,
    CandidateScan,
    ColumnStat,
    Dependency,
    HypotheticalResult,
    Measurement,
    PlanResult,
    ProductionFacts,
    Projection,
    StatisticsCandidate,
    StatisticsTrial,
    TableInfo,
    TrialResult,
)
from mirqab.report_markdown import projection_clause, projection_sentence, projection_total_text, render_markdown
from mirqab.report_slack import render_finding, render_slack
from mirqab.sources.base import SourceError, check_read_only

INDEX = candidate_index_sql("orders", ["customer_id"])
RANGE_INDEX = candidate_index_sql("orders", ["customer_id", "created_at"])
PER_DAY = 126_000 * 140.0 / 3_600_000 / 14


def table(rows: float = 2_400_000, pages: int = 40_000, visible: int = 40_000) -> TableInfo:
    return TableInfo(3, "public", "orders", rows, pages, visible, 0, 0, 0, int(rows), 0, 0, 0, 0, 0, 1, 0, 100)


def facts(rows: float = 2_400_000, **columns: ColumnStat) -> ProductionFacts:
    info = table(rows)
    return ProductionFacts({"orders": info, "public.orders": info}, {("orders", c): s for c, s in columns.items()})


def stat(column: str, null_frac=0.0, n_distinct=None, top_freq=None, width=8.0, values=None, freqs=None):
    return ColumnStat("public", "orders", column, null_frac, n_distinct, top_freq, width, values, freqs)


def index_finding(candidate=INDEX, scan=None, hypothetical=None, trial=None, **columns):
    f = finding(ORDERS, candidate)
    f.facts = facts(**(columns or {"customer_id": stat("customer_id", n_distinct=60_000)}))
    f.candidate_scan = scan or CandidateScan("orders", ["customer_id"])
    f.hypothetical, f.trial = hypothetical, trial
    return f


def f_with(p: Projection):
    f = finding(ORDERS, None)
    f.index_projection = p
    return f


def confirmed(blocks=24.0, rows=20.0, index_bytes=2_200_000) -> TrialResult:
    t = TrialResult(TRIAL_CONFIRMED, measured_after=Measurement(blocks, 0.3, 3), index_bytes=index_bytes)
    t.index_rows, t.index_loops = rows, 1.0
    return t


# --- selectivity ---------------------------------------------------------------------------------------------


def test_equality_selectivity_follows_the_planner():
    assert P.eq_selectivity(stat("c", null_frac=0.2, n_distinct=2_000), 1_000_000) == pytest.approx(0.8 / 2_000)
    assert P.eq_selectivity(stat("c", n_distinct=-0.01), 1_000_000) == pytest.approx(1 / 10_000)
    assert P.eq_selectivity(stat("c", n_distinct=10, top_freq=0.05), 1_000_000) == pytest.approx(0.05)
    assert P.eq_selectivity(stat("c", n_distinct=1), 1_000) == 1.0
    assert P.eq_selectivity(None, 1_000_000) == 0.005
    assert P.eq_selectivity(stat("c"), 1_000_000) == pytest.approx(1 / 200)


def test_range_selectivity_uses_the_planner_defaults():
    assert P.range_selectivity(False) == pytest.approx(1 / 3)
    assert P.range_selectivity(True) == 0.005


def test_partial_index_terms_from_pg_stats():
    stats = {"DisconnectedAt": stat("DisconnectedAt", null_frac=0.3),
             "IsLocal": stat("IsLocal", n_distinct=2, values=["f", "t"], freqs=[0.9, 0.1]),
             "status": stat("status", null_frac=0.01, n_distinct=12, values=["closed", "open"], freqs=[0.7, 0.25]),
             "kind": stat("kind", n_distinct=12, values=["a", "b"], freqs=[0.5, 0.3])}
    rows = 1_000_000.0

    def sel(term):
        return P.term_selectivity(term, stats.get, rows)

    assert sel('"DisconnectedAt" IS NULL') == pytest.approx(0.3)
    assert sel('"DisconnectedAt" IS NOT NULL') == pytest.approx(0.7)
    assert sel('"IsLocal"') == pytest.approx(0.1)
    assert sel('NOT "IsLocal"') == pytest.approx(0.9)
    assert sel('"IsLocal" IS FALSE') == pytest.approx(0.9)
    assert sel("status = 'open'") == pytest.approx(0.25)
    assert sel("status <> 'open'") == pytest.approx(1 - 0.25 - 0.01)
    assert sel("kind = 'z'") == pytest.approx((1 - 0.8) / 10)
    assert sel("unknown_column = 1") is None
    assert sel("status > 'a'") is None
    assert P.predicate_selectivity("status = 'open' AND \"DisconnectedAt\" IS NULL", stats.get, rows) == \
        (pytest.approx(0.075), True)
    assert P.predicate_selectivity("status = 'open' AND other = 1", stats.get, rows) == (pytest.approx(0.25), False)
    assert P.predicate_selectivity(None, stats.get, rows) == (1.0, True)


def test_btree_tuples_per_page_and_height():
    assert P.tuples_per_page(8) == 366
    assert P.tuples_per_page(16) == 262
    assert P.tuples_per_page(8, fill=0.7) == 285
    assert P.tree_height(1, 285) == 1
    assert P.tree_height(285, 285) == 2
    assert P.tree_height(100_000, 300) == 4


# --- functional dependencies ------------------------------------------------------------------------------------


def test_dependency_selectivity_matches_hand_computed_values():
    full, used = P.dependency_selectivity({"a": 0.01, "b": 0.1}, [Dependency(["a"], "b", 1.0)])
    assert full == pytest.approx(0.01) and used == [Dependency(["a"], "b", 1.0)]
    half, _ = P.dependency_selectivity({"a": 0.01, "b": 0.1}, [Dependency(["a"], "b", 0.5)])
    assert half == pytest.approx(0.01 * (0.5 + 0.5 * 0.1))
    wider, _ = P.dependency_selectivity({"a": 0.2, "b": 0.05}, [Dependency(["a"], "b", 1.0)])
    assert wider == pytest.approx(0.05)
    none, used = P.dependency_selectivity({"a": 0.01, "b": 0.1}, [Dependency(["a"], "c", 1.0)])
    assert none == pytest.approx(0.001) and used == []


def test_the_widest_dependency_is_applied_first_and_implied_columns_once():
    deps = [Dependency(["a"], "b", 0.9), Dependency(["a", "b"], "c", 0.8), Dependency(["b"], "c", 1.0)]
    value, used = P.dependency_selectivity({"a": 0.01, "b": 0.1, "c": 0.5}, deps)
    assert used == [Dependency(["a", "b"], "c", 0.8), Dependency(["a"], "b", 0.9)]
    b = 0.9 + 0.1 * 0.1
    c = 0.8 + 0.2 * 0.5
    assert value == pytest.approx(0.01 * b * c)


def test_pg_dependencies_are_parsed_in_both_formats():
    names = {"1": "a", "2": "b", "3": "c"}
    old = '{"1 => 2": 1.000000, "1, 2 => 3": 0.950000, "-1 => 2": 0.500000}'
    assert T.parse_dependencies(old, names) == [Dependency(["a"], "b", 1.0), Dependency(["a", "b"], "c", 0.95)]
    new = '[{"attributes": [2], "dependency": 1, "degree": 0.8}, {"attributes": [-1], "dependency": 1, "degree": 1}]'
    assert T.parse_dependencies(new, names) == [Dependency(["b"], "a", 0.8)]
    assert T.parse_dependencies("", names) == [] and T.parse_dependencies("[oops", names) == []


# --- candidate index ---------------------------------------------------------------------------------------------


def test_planner_rows_and_staging_calibration():
    f = index_finding(hypothetical=HypotheticalResult("would_use", index_bytes=8192 * 1000, plan_node="Index Scan",
                                                      plan_rows=40.0), trial=confirmed())
    p = P.project_index(f)
    assert p.basis == "production planner + staging calibration; rows: production planner" and p.confidence == "normal"
    assert p.counted and p.not_counted_reason is None
    assert p.blocks_per_row == pytest.approx((24 - 2) / 20)
    assert p.blocks_per_call_before == 25_000 and p.blocks_per_call_after == pytest.approx(40 * 1.1 + 3)
    assert p.share_saved_pct == pytest.approx(20 * (1 - 47 / 25_000))
    assert p.hours_per_day_saved == pytest.approx(PER_DAY * (1 - 47 / 25_000))
    assert p.rows_estimate_after == 40.0 and not p.ceiling and p.reason == ""


def test_statistics_only_selectivity_with_a_default_range():
    f = index_finding(RANGE_INDEX, CandidateScan("orders", ["customer_id"], "created_at"),
                      customer_id=stat("customer_id", n_distinct=60_000), created_at=stat("created_at", n_distinct=-1))
    p = P.project_index(f)
    rows = 2_400_000 / 60_000 / 3
    assert p.rows_estimate_after == pytest.approx(rows)
    assert p.blocks_per_row == pytest.approx(1 + 1 / 262)
    assert p.blocks_per_call_after == pytest.approx(rows * (1 + 1 / 262) + 3)
    assert p.basis == "production statistics only; rows: production statistics" and p.confidence == "low"
    assert not p.counted and p.not_counted_reason == "untested"
    assert "The production planner was not asked" in p.reason
    assert "The range on created_at uses the planner's default for an unknown range (one third of the rows)." \
        in p.reason
    assert p.reason.endswith("Low confidence: neither the production planner nor staging measured it.")


def test_missing_statistics_use_the_planner_default_and_say_so():
    f = index_finding(other=stat("other"))
    p = P.project_index(f)
    assert p.rows_estimate_after == pytest.approx(2_400_000 * 0.005)
    assert "Production has no statistics for customer_id" in p.reason


def test_a_partial_index_counts_its_condition_and_an_index_only_scan_reads_few_blocks():
    candidate = candidate_index_sql("orders", ["customer_id"], "status = 'open'", ["total"])
    f = index_finding(candidate, customer_id=stat("customer_id", n_distinct=60_000),
                      status=stat("status", n_distinct=3, values=["open"], freqs=[0.1]), total=stat("total"))
    p = P.project_index(f)
    assert p.rows_estimate_after == pytest.approx(2_400_000 / 60_000 * 0.1)
    assert p.blocks_per_row == pytest.approx(1 / 262)
    assert "index-only scan" in p.reason


def test_a_limit_right_above_the_scan_caps_the_rows():
    f = index_finding(scan=CandidateScan("orders", ["customer_id"], row_cap=5.0),
                      customer_id=stat("customer_id", n_distinct=10))
    p = P.project_index(f)
    assert p.rows_estimate_after == 5.0 and "The LIMIT stops the scan at 5 rows." in p.reason


def test_the_saving_is_clamped_to_the_statement_share():
    f = index_finding(customer_id=stat("customer_id", n_distinct=1))
    f.statement.shared_blks_hit = f.statement.calls * 10
    p = P.project_index(f)
    assert p.blocks_per_call_after > 10 and p.share_saved_pct == 0.0 and p.hours_per_day_saved == 0.0
    tiny = index_finding(hypothetical=HypotheticalResult("would_use", plan_rows=0.0))
    assert P.project_index(tiny).share_saved_pct <= tiny.share_pct
    assert P.clamp(1.5) == 1.0 and P.clamp(-0.1) == 0.0


def test_the_planner_would_not_use_it_so_nothing_is_saved():
    p = P.project_index(index_finding(hypothetical=HypotheticalResult("would_not_use")))
    assert (p.share_saved_pct, p.hours_per_day_saved, p.basis) == (0.0, 0.0, "production planner")
    assert projection_sentence(p) == "saves nothing · basis: production planner. It would not use the index."


def test_an_unproven_planner_answer_still_projects_and_says_why():
    f = index_finding(hypothetical=HypotheticalResult("would_not_use", reason=UNPROVEN_SESSION))
    p = P.project_index(f)
    assert p.share_saved_pct > 0 and p.basis == "production statistics only; rows: production statistics"
    assert not p.counted and p.not_counted_reason == "untested"
    assert "production planner's answer cannot be proven" in p.reason
    assert projection_clause(f_with(p)) == "Not counted: neither the production planner nor staging tested the index."


@pytest.mark.parametrize("hypothetical", [None, HypotheticalResult("not_run", reason="hypopg is not installed"),
                                          HypotheticalResult("would_not_use", reason=UNPROVEN_SESSION)])
def test_unused_on_staging_without_a_planner_answer_is_shown_but_not_counted(hypothetical):
    f = index_finding(hypothetical=hypothetical, trial=TrialResult(TRIAL_NOT_USED))
    f.index_projection = p = P.project_index(f)
    assert not p.counted and p.share_saved_pct > 0 and p.blocks_per_call_after < p.blocks_per_call_before
    assert p.not_counted_reason == "staging_not_used"
    sentence = projection_sentence(p)
    assert sentence.startswith("not counted. If production used it: ~")
    blocks = P.fmt.num(p.blocks_per_call_after)
    assert f" · blocks per call 25,000 → ~{blocks} · basis: production statistics only; rows: production statistics." \
        in sentence
    if hypothetical is not None and hypothetical.status == "would_not_use":
        assert "through Metabase the production planner's answer cannot be proven" in p.reason
    else:
        assert p.reason.startswith("Staging's planner did not use it; installing hypopg lets the production planner "
                                   "decide.")
    assert "this assumes production would" not in p.reason
    assert projection_clause(f) == "Not counted: staging did not use the index."
    f.option = "Rewrite the query."
    f.option_projection = P.project_option(f)
    assert projection_clause(f) == "Not counted: staging did not use the index. Expected up to 20% saved."
    t = P.total(review_with(f))
    assert (t.share_saved_pct, t.estimated) == (0, 0)
    assert (t.ceiling_share_pct, t.ceilings) == (20, 1)
    from mirqab.export import review_to_dict
    doc = review_to_dict(review_with(f))
    assert doc["findings"][0]["index_projection"]["counted"] is False


def test_the_production_planner_saying_yes_counts_whatever_staging_said():
    f = index_finding(hypothetical=HypotheticalResult("would_use", index_bytes=8192, plan_rows=4.0),
                      trial=TrialResult(TRIAL_NOT_USED))
    f.index_projection = p = P.project_index(f)
    assert p.counted and p.basis == "production planner only; rows: production planner"
    assert "Staging did not use the index; this assumes production would." in p.reason
    assert P.total(review_with(f)).share_saved_pct == pytest.approx(p.share_saved_pct)
    assert projection_clause(f).startswith("Expected ~")


def test_staging_calibration_without_the_planner_and_few_rows_are_low_confidence():
    p = P.project_index(index_finding(trial=confirmed(blocks=8.0, rows=3.0, index_bytes=None)))
    assert p.basis == "production statistics + staging calibration; rows: production statistics" and p.counted
    assert p.blocks_per_row == pytest.approx((8 - 2) / 3)
    assert p.confidence == "low" and "staging read only 3 rows per call through the index" in p.reason


def test_loops_multiply_the_rows_and_the_descent():
    f = index_finding(hypothetical=HypotheticalResult("would_use", index_bytes=8192, plan_rows=2.0, loops=11.0),
                      trial=confirmed())
    p = P.project_index(f)
    assert p.rows_estimate_after == 22.0 and p.blocks_per_call_after == pytest.approx(22 * 1.1 + 11)


@pytest.mark.parametrize("cost_before, cost_after, after, share, confidence", [
    pytest.param(1_000_000, 970_000, 24_250, 0.6, "low", id="another scan keeps most of the cost"),
    pytest.param(1_000_000, 600_000, 15_000, 8.0, "low", id="disagree by more than two"),
    pytest.param(1_000_000, 480_000, 12_000, 10.4, "normal", id="disagree by less than two"),
    pytest.param(1_000_000, 100, 47, 19.9624, "normal", id="planner supports the block model"),
    pytest.param(1_000_000, 1_200_000, 25_000, 0.0, "low", id="cost rises"),
    pytest.param(None, 970_000, 47, 19.9624, "normal", id="cost before unknown"),
    pytest.param(0, 0, 47, 19.9624, "normal", id="cost before zero"),
])
def test_the_saving_never_exceeds_the_planners_cost_change(cost_before, cost_after, after, share, confidence):
    f = index_finding(hypothetical=HypotheticalResult("would_use", cost_before=cost_before, cost_after=cost_after,
                                                      index_bytes=8192 * 1000, plan_node="Index Scan", plan_rows=40.0),
                      trial=confirmed())
    f.index_projection = p = P.project_index(f)
    assert p.blocks_per_call_after == pytest.approx(after)
    assert p.share_saved_pct == pytest.approx(share) and p.confidence == confidence and p.counted
    assert P.total(review_with(f)).share_saved_pct == pytest.approx(share)
    assert ("planner's cost" in p.reason) is (after > 47)


def measured(status=TRIAL_CONFIRMED, before=25_000.0, after=24.0, rows=2_400_000.0, timed_out=False) -> TrialResult:
    t = confirmed(blocks=after)
    t.status, t.trial_rows, t.production_rows = status, rows, 2_400_000.0
    t.measured_before = None if before is None else Measurement(before, 900.0, 3, timed_out=timed_out)
    return t


@pytest.mark.parametrize("trial, cost_after, after, share, confidence", [
    pytest.param(measured(), 970_000, 47, 19.9624, "normal", id="measured on a representative table"),
    pytest.param(measured(), 100, 47, 19.9624, "normal", id="measured, the planner agrees"),
    pytest.param(measured(before=1_000.0, after=970.0, rows=240_000.0), 100, 24_250, 0.6, "normal",
                 id="another scan remains on staging"),
    pytest.param(measured(rows=5_000.0), 970_000, 24_250, 0.6, "low", id="staging table too small"),
    pytest.param(measured(status=TRIAL_SMALL_GAIN), 970_000, 24_250, 0.6, "low", id="not confirmed"),
    pytest.param(measured(before=None), 970_000, 24_250, 0.6, "low", id="no run without the index"),
    pytest.param(measured(timed_out=True), 970_000, 24_250, 0.6, "low", id="run without the index timed out"),
])
def test_a_representative_staging_measurement_bounds_the_saving_instead_of_the_planners_cost(
        trial, cost_after, after, share, confidence):
    f = index_finding(hypothetical=HypotheticalResult("would_use", cost_before=1_000_000, cost_after=cost_after,
                                                      index_bytes=8192 * 1000, plan_node="Index Scan", plan_rows=40.0),
                      trial=trial)
    p = P.project_index(f)
    assert p.blocks_per_call_after == pytest.approx(after)
    assert p.share_saved_pct == pytest.approx(share) and p.confidence == confidence and p.counted


def test_a_block_model_far_below_the_planners_saving_is_low_confidence():
    f = index_finding(hypothetical=HypotheticalResult("would_use", cost_before=1_000_000, cost_after=100,
                                                      index_bytes=8192 * 1000, plan_rows=18_000.0), trial=confirmed())
    p = P.project_index(f)
    assert p.blocks_per_call_after == pytest.approx(18_000 * 1.1 + 3) and p.confidence == "low"


def planned(scan_filter=None, limit=None, rows=10, cost_after=1.0):
    node = {"Node Type": "Index Scan", "Parent Relationship": "Outer", "Relation Name": "orders",
            "Index Name": "<1>btree_orders", "Index Cond": "(customer_id = $1)", "Plan Rows": rows,
            "Total Cost": cost_after}
    if scan_filter:
        node["Filter"] = scan_filter
    plan = node if limit is None else {"Node Type": "Limit", "Plan Rows": limit, "Total Cost": cost_after,
                                       "Plans": [node]}
    return H.classify(PlanResult(plan=plan), "<1>btree_orders", "orders", 1_000_000.0, True, 8192 * 1000, True)


NOTE = "(note ~~ $2)"


@pytest.mark.parametrize("hypothetical, column, rows, confidence, reason", [
    pytest.param(planned(), "customer_id", 10, "normal", None, id="no filter"),
    pytest.param(planned(NOTE), "customer_id", 10_000, "normal", None, id="filter, statistics on the key"),
    pytest.param(planned(NOTE), "other", 10, "low", "underestimated_rows", id="filter, no statistics on the key"),
    pytest.param(planned(NOTE, rows=12_000), "customer_id", 12_000, "normal", None, id="never below the rows returned"),
    pytest.param(planned(limit=5, rows=900), "customer_id", 5, "normal", None, id="limit, no filter"),
    pytest.param(planned(NOTE, limit=5, rows=900), "customer_id", 10_000, "normal", None, id="limit above a filter"),
    pytest.param(planned(NOTE, limit=5, rows=900), "other", 5, "low", "underestimated_rows",
                 id="limit above a filter, no statistics"),
])
def test_rows_a_filter_discards_are_read_through_the_index(hypothetical, column, rows, confidence, reason):
    f = index_finding(hypothetical=hypothetical, **{column: stat(column, n_distinct=240)})
    f.index_projection = p = P.project_index(f)
    assert p.rows_estimate_after == pytest.approx(rows)
    assert p.blocks_per_call_after == pytest.approx(rows * (1 + 1 / P.tuples_per_page(8)) + 3)
    assert (p.confidence, p.counted, p.not_counted_reason) == (confidence, reason is None, reason)
    assert P.total(review_with(f)).estimated == (reason is None)


def test_a_filtered_scan_saves_no_more_than_its_rows_and_cost_allow():
    f = index_finding(hypothetical=planned(NOTE, cost_after=620_000.0), customer_id=stat("customer_id", n_distinct=240))
    p = P.project_index(f)
    assert p.blocks_per_call_after == pytest.approx(15_500) and p.share_saved_pct == pytest.approx(20 * 0.38)


@pytest.mark.parametrize("staging, production, confidence", [
    pytest.param(500, 100_000_000, "low", id="far too small"),
    pytest.param(5_000, 6_000, "low", id="under 10,000 rows"),
    pytest.param(200_000, 2_400_000, "low", id="under a tenth"),
    pytest.param(240_000, 2_400_000, "normal", id="a tenth"),
])
def test_calibration_on_a_small_staging_table_is_low_confidence(staging, production, confidence):
    trial = confirmed(blocks=32.0, rows=500.0)
    trial.measured_before = Measurement(5_200.0, 210.0, 3)
    trial.trial_rows, trial.production_rows = staging, production
    f = index_finding(trial=trial, hypothetical=HypotheticalResult("would_use", index_bytes=8192 * 1000,
                                                                   plan_rows=5_000.0))
    p = P.project_index(f)
    assert p.blocks_per_call_after == pytest.approx(303) and p.confidence == confidence
    assert ("too small to project savings" in finding_summary(f)) is (confidence == "low")


@pytest.mark.parametrize("before, status, existing_used", [
    pytest.param(Measurement(5_200.0, 210.0, 3), "untested", None, id="measured without the index"),
    pytest.param(Measurement(runs=3, timed_out=True), "untested", None, id="timed out without it too"),
    pytest.param(None, "already_present", True, id="the index was already there"),
])
def test_a_statement_that_timed_out_with_the_index_on_staging_is_not_counted(before, status, existing_used):
    trial = TrialResult(status, measured_before=before, measured_after=Measurement(runs=3, timed_out=True),
                        existing_used=existing_used)
    f = index_finding(hypothetical=HypotheticalResult("would_use", index_bytes=8192, plan_rows=4.0), trial=trial)
    f.index_projection = p = P.project_index(f)
    assert (p.counted, p.not_counted_reason) == (False, "staging_no_gain") and "time limit" in p.reason
    t = P.total(review_with(f))
    assert (t.share_saved_pct, t.estimated) == (0, 0)


# --- which rows, and what is counted -----------------------------------------------------------------------------

PAIR = candidate_index_sql("orders", ["a", "b"])


def pair_finding(estimated=1.0, dependencies=None, table="orders", hypothetical=None, trial=None):
    f = index_finding(PAIR, CandidateScan("orders", ["a", "b"]), hypothetical, trial,
                      a=stat("a", n_distinct=100), b=stat("b", n_distinct=1_000))
    stats = StatisticsTrial(STATS_CONFIRMED, trial_rows=50_000, staging_distinct={"a": 40, "b": 400},
                            dependencies=[Dependency(["b"], "a", 1.0)] if dependencies is None else dependencies)
    f.statistics = StatisticsCandidate("public", table, ["a", "b"], "CREATE STATISTICS …", estimated, trial=stats)
    f.statistics.projection = P.project_statistics(f)
    return f


def test_rows_corrected_by_staging_dependencies_win_over_a_lower_planner_estimate():
    f = pair_finding(hypothetical=HypotheticalResult("would_use", index_bytes=8192, plan_rows=24.0), trial=confirmed())
    p = P.project_index(f)
    assert p.rows_estimate_after == pytest.approx(2_400_000 / 1_000)
    assert p.basis == "production planner + staging calibration; rows: production statistics corrected by staging " \
                      "dependencies"
    assert p.counted and p.not_counted_reason is None
    planner = P.project_index(pair_finding(dependencies=[Dependency(["b"], "a", 0.0)], trial=confirmed(),
                              hypothetical=HypotheticalResult("would_use", index_bytes=8192, plan_rows=4_000.0)))
    assert planner.rows_estimate_after == 4_000.0 and planner.basis.endswith("; rows: production planner")


def test_a_known_underestimate_without_corrected_rows_is_a_range_and_not_counted():
    f = pair_finding(dependencies=[], hypothetical=HypotheticalResult("would_use", index_bytes=8192, plan_rows=1.0),
                     trial=confirmed())
    f.index_projection = p = P.project_index(f)
    assert not p.counted and p.not_counted_reason == "underestimated_rows" and p.share_saved_pct > 0
    assert projection_sentence(p).startswith(
        "not counted: the planner's row estimate for this scan is known to be too low, so the saving cannot be "
        f"estimated yet · blocks per call ~{P.fmt.num(p.blocks_per_call_after)} to 25,000 · basis: production planner "
        "+ staging calibration; rows: production planner.")
    assert projection_clause(f) == "Not counted: the row estimate is known to be too low. Expected up to 20% saved."
    t = P.total(review_with(f))
    assert (t.estimated, t.not_counted) == (0, {"underestimated_rows": 1})
    assert projection_total_text(t) == (
        "No saving can be counted yet: the row estimate is known to be too low (1 finding); see each finding. "
        f"Suggestions Mirqab cannot estimate (code or schema changes, new statistics) could save up to 20% "
        f"(~{P.fmt.hours(PER_DAY)}/day).")
    assert projection_total_text(t, short=True) == ("No saving can be counted yet: the row estimate is known to be too "
                                                    "low; see each finding. Up to 20% from options Mirqab cannot test.")
    other = pair_finding(dependencies=[], table="customers", trial=confirmed(),
                         hypothetical=HypotheticalResult("would_use", index_bytes=8192, plan_rows=1.0))
    assert P.project_index(other).counted


@pytest.mark.parametrize("before, after, reason", [(7.0, 10.0, None), (10.0, 12.0, "staging_no_gain"),
                                                     (900.0, 1_200.0, "staging_no_gain"),
                                                     (3.0, 4.0, None), (900.0, 500.0, None)])
def test_staging_that_measured_no_gain_is_not_counted(before, after, reason):
    trial = TrialResult(TRIAL_SMALL_GAIN, measured_before=Measurement(before, 1.0, 3),
                        measured_after=Measurement(after, 1.0, 3))
    f = index_finding(hypothetical=HypotheticalResult("would_use", index_bytes=8192, plan_rows=4.0), trial=trial)
    f.index_projection = p = P.project_index(f)
    assert p.not_counted_reason == reason and p.counted is (reason is None)
    if reason:
        pair = f"{P.fmt.num(before)} → {P.fmt.num(after)} blocks per call"
        assert p.reason.startswith(f"Staging measured no gain ({pair}).")
        assert projection_sentence(p).startswith("not counted. Estimate: ~")
        assert projection_clause(f) == "Not counted: staging measured no gain."


def test_staging_use_counts_only_without_a_production_planner_answer():
    p = P.project_index(index_finding(hypothetical=HypotheticalResult("not_run", reason="hypopg is not installed"),
                                      trial=confirmed()))
    assert p.counted and p.basis == "production statistics + staging calibration; rows: production statistics"


# --- statistics ------------------------------------------------------------------------------------------------


def stats_projection(degree=1.0, estimated=1.0, trial_rows=50_000.0, distinct=None, dependencies=None):
    f = finding(ORDERS, None)
    f.facts = facts(1_000_000, a=stat("a", n_distinct=100), b=stat("b", n_distinct=1_000))
    trial = StatisticsTrial(STATS_CONFIRMED, trial_rows=trial_rows,
                            dependencies=[Dependency(["b"], "a", degree)] if dependencies is None else dependencies,
                            staging_distinct=distinct if distinct is not None else {"a": 40, "b": 400})
    f.statistics = StatisticsCandidate("public", "orders", ["a", "b"], "CREATE STATISTICS …", estimated, trial=trial)
    return f, P.project_statistics(f)


def test_statistics_estimate_with_production_selectivities():
    _, p = stats_projection()
    assert (p.rows_estimate_before, p.rows_estimate_after) == (1.0, pytest.approx(1_000))
    assert p.ceiling and p.share_saved_pct == 20.0 and p.hours_per_day_saved == pytest.approx(PER_DAY)
    assert p.basis == "staging dependencies + production statistics" and p.confidence == "normal"
    assert projection_sentence(p) == (
        f"up to 20% of database time (~{P.fmt.hours(PER_DAY)}/day), the statement's share; confirmed by the first "
        "review after it is deployed · basis: staging dependencies + production statistics. With these statistics "
        "the production planner would estimate ~1,000 rows instead of 1.")
    assert stats_projection(degree=0.5)[1].rows_estimate_after == pytest.approx(1_000_000 * 0.001 * 0.505)
    assert stats_projection(estimated=5.0)[1].rows_estimate_after == pytest.approx(500)


def test_statistics_that_barely_move_the_estimate_save_nothing():
    _, p = stats_projection(degree=0.0, estimated=10.0)
    assert not p.ceiling and p.share_saved_pct == 0.0 and p.rows_estimate_after == pytest.approx(10)
    assert "less than 2×" in p.reason


def test_statistics_low_confidence_cases():
    _, small = stats_projection(trial_rows=500)
    assert small.confidence == "low" and "the staging table has 500 rows" in small.reason
    _, constant = stats_projection(distinct={"a": 1.0, "b": 400})
    assert constant.confidence == "low" and "a has one distinct value on staging" in constant.reason


def test_statistics_without_measured_dependencies_are_a_ceiling():
    _, p = stats_projection(dependencies=[])
    assert p.ceiling and p.basis == "statement share" and p.rows_estimate_after is None
    assert p.share_saved_pct == 20.0 and "did not measure the dependencies" in p.reason


# --- options and the total -------------------------------------------------------------------------------------


def test_code_options_are_the_statement_share():
    f = finding(ORDERS, None)
    f.option = "Reduce the number of calls: cache the result, poll less often, or batch."
    p = P.project_option(f)
    assert p.ceiling and p.share_saved_pct == 20.0 and p.basis == "statement share"
    assert projection_sentence(p) == (f"up to 20% of database time (~{P.fmt.hours(PER_DAY)}/day): the statement's "
                                      "whole share. Mirqab cannot apply or test a code change.")


def projected(share, index=None, statistics=None, option=None):
    f = finding(ORDERS, None)
    f.share_pct = share
    f.index_projection = Projection("index", index, index / 10, "x") if index is not None else None
    if statistics is not None:
        f.statistics = StatisticsCandidate("public", "orders", ["a", "b"], "", 1.0)
        f.statistics.projection = Projection("statistics", statistics, statistics / 10, "x", ceiling=True)
    f.option_projection = Projection("option", option, option / 10, "x", ceiling=True) if option is not None else None
    return f


def test_the_total_takes_the_largest_estimate_per_finding_and_ceilings_apart():
    review = review_with(projected(30, index=10, statistics=30, option=25), projected(8, option=8),
                         projected(5, index=4), projected(2))
    t = P.total(review)
    assert (t.share_saved_pct, t.estimated) == (pytest.approx(14), 2)
    assert (t.ceiling_share_pct, t.ceilings) == (pytest.approx(20 + 8), 2)
    assert t.hours_per_day_saved == pytest.approx(1.4) and t.ceiling_hours_per_day == pytest.approx(2.8)
    assert projection_clause(review.findings[0]) == "Expected ~10% saved."
    assert projection_clause(review.findings[1]) == "Expected up to 8.0% saved."
    assert projection_clause(review.findings[3]) == ""
    assert projection_total_text(t, short=True) == "Expected if all are applied: ~14%, up to 28% more from options " \
                                                   "Mirqab cannot test."


def test_overlapping_suggestions_are_not_added():
    review = review_with(projected(30, index=10, statistics=5, option=5))
    t = P.total(review)
    assert (t.share_saved_pct, t.ceiling_share_pct, t.ceilings) == (10, 0, 0)
    assert projection_total_text(t) == "Expected if every suggestion is applied: ~10% of database time (~1.0 h/day)."


# --- rendering and JSON -----------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def reviews():
    return full_review(), statistics_review()


def test_markdown_and_slack_show_the_projection(reviews):
    full, stats = reviews
    markdown = render_markdown(full)
    assert projection_total_text(full.projection) in markdown
    assert markdown.index("Expected if every suggestion is applied") < markdown.index("1. **")
    orders = next(f for f in full.findings if f.tables == ["orders"])
    line = ("Expected on production: saves ~19% of database time (~21 min/day) · blocks per call 25,000 → ~115 · "
            "basis: production planner + staging calibration; rows: production planner. "
            "Capped at the 99.5% of the statement's blocks that staging measured the index to save.")
    assert line in markdown
    assert markdown.index(line) > markdown.index("Tested on") and "Expected ~19% saved." in markdown
    assert f"*Expected on production:* {projection_sentence(orders.index_projection)}" in render_finding(orders, full)
    summary = render_slack(full).summary_message()
    assert summary.splitlines()[2] == ("• Expected saving if all are applied: ~19% of database time, plus up to 16% "
                                       "from changes Mirqab cannot test.")
    stats_md = render_markdown(stats)
    assert "With these statistics the production planner would estimate ~19 rows instead of 2." in stats_md
    assert "Mirqab cannot apply or test a code change." in stats_md
    assert "2. **SELECT on ShipmentEvents**" in stats_md
    assert "Not counted: staging did not use the index. Expected up to 33% saved." in stats_md
    assert "Expected on production: not counted. If production used it: ~33% of database time" in stats_md
    assert "• *Expected saving:* not counted: staging did not use the index" in render_slack(stats).summary_message()
    assert stats.projection.share_saved_pct == 0 and stats.projection.estimated == 0


def test_json_carries_every_projection(reviews):
    from mirqab.export import review_to_dict

    full, stats = reviews
    doc = review_to_dict(full)
    assert doc["projection"]["share_saved_pct"] == round(full.projection.share_saved_pct, 3)
    orders = next(f for f in doc["findings"] if f["tables"] == ["orders"])
    assert orders["index_projection"]["basis"] == "production planner + staging calibration; rows: production planner"
    assert orders["index_projection"]["not_counted_reason"] is None
    assert orders["index_projection"]["blocks_per_call_after"] == 115.385 and orders["option"] is None
    frequent = next(f for f in doc["findings"] if f["rule"] == "high_frequency")
    assert frequent["option"]["projection"]["ceiling"] is True and frequent["index_projection"] is None
    calls = review_to_dict(stats)["findings"][0]["statistics"]
    assert calls["projection"]["rows_estimate_after"] == pytest.approx(18.75)
    assert calls["trial"]["dependencies"] == [{"columns": ["RegionId"], "column": "StoreId", "degree": 1.0},
                                              {"columns": ["UserId"], "column": "StoreId", "degree": 1.0}]


# --- inputs: trial, pg_stats, plans ------------------------------------------------------------------------------


def test_the_statistics_trial_reads_the_dependencies_before_the_drop(stats_trial):  # noqa: F811
    review, _, db = run(stats_trial, stats_finding(), statistics_plans=(BEFORE, AFTER))
    t = review.findings[0].statistics.trial
    assert t.dependencies == [Dependency(["status"], "customer_id", 1.0)]
    assert t.staging_distinct == {"customer_id": pytest.approx(100_000), "status": pytest.approx(100_000)}
    read = next(i for i, s in enumerate(db.statements) if "/* mirqab:trial_dependencies */" in s)
    drop = next(i for i, s in enumerate(db.statements) if s.startswith("DROP STATISTICS"))
    assert read < drop
    check_read_only(db.statements[read])


def test_a_failed_dependency_read_does_not_fail_the_trial(stats_trial):  # noqa: F811
    review, _, _ = run(stats_trial, stats_finding(), statistics_plans=(BEFORE, AFTER),
                       fail={"trial_dependencies": SourceError("permission denied for pg_statistic_ext")})
    t = review.findings[0].statistics.trial
    assert t.status == STATS_CONFIRMED and t.dependencies == []
    assert review.findings[0].statistics.projection.basis == "statement share"


def test_the_index_trial_records_the_rows_read_through_the_index(monkeypatch):
    from fakes import FakeTrialDatabase, demo_source

    monkeypatch.setattr(T, "open_trial", lambda dsn, settings: FakeTrialDatabase(settings=settings, index_rows=7.0))
    review = review_with(finding())
    T.run_trials(review, trial_cfg(), demo_source())
    t = review.findings[0].trial
    assert t.status == TRIAL_CONFIRMED and (t.index_rows, t.index_loops) == (7.0, 1.0)


def test_pg_stats_read_stays_read_only_and_reads_common_values_only_where_needed():
    sql = collect.column_stats_sql({"orders"}, {"customer_id", "status"}, {"status"})
    check_read_only(sql)
    assert "CASE WHEN s.attname IN ('status') THEN array_to_json(s.most_common_vals::text::text[])::text END" in sql
    assert "most_common_vals" not in collect.column_stats_sql({"orders"}, {"customer_id"})
    row = {"schema": "public", "table_name": "orders", "column_name": "status", "inherited": False, "null_frac": 0.0,
           "n_distinct": 3.0, "top_freq": 0.7, "avg_width": 5.0, "common_values": json.dumps(["closed", "open"]),
           "common_freqs": "[0.7, 0.25]"}
    got = collect.column_stats(FakeSource({"column_stats": [row]}), {"orders": {"status"}}, {"status"})
    s = got[("orders", "status")]
    assert (s.avg_width, s.common_values, s.common_freqs) == (5.0, ["closed", "open"], [0.7, 0.25])


def test_loops_limits_and_two_sided_ranges_from_the_plan():
    root = build_tree(plan_fixture("sale_items_join.json")[0]["Plan"])
    inner = next(n for n in root.walk() if n.relation == "SaleItems")
    assert estimated_loops(inner) == 2.0
    plan = {"Node Type": "Limit", "Plan Rows": 5, "Plans": [
        {"Node Type": "Index Scan", "Parent Relationship": "Outer", "Relation Name": "orders", "Plan Rows": 900}]}
    assert limit_cap(next(n for n in build_tree(plan).walk() if n.type == "Index Scan")) == 5.0
    plan["Plans"][0]["Node Type"] = "Bitmap Index Scan"
    assert limit_cap(next(n for n in build_tree(plan).walk() if n.type == "Bitmap Index Scan")) is None
    for between in ("Subquery Scan", "Result"):
        for filter_, cap in ({}, 5.0), ({"Filter": "(x.rank < 10)"}, None):
            wrapped = {"Node Type": "Limit", "Plan Rows": 5, "Plans": [
                {"Node Type": between, "Parent Relationship": "Outer", **filter_, "Plans": [
                    {"Node Type": "Index Scan", "Parent Relationship": "Outer", "Relation Name": "orders"}]}]}
            assert limit_cap(next(n for n in build_tree(wrapped).walk() if n.type == "Index Scan")) == cap
    sort = {"Node Type": "Limit", "Plan Rows": 5, "Plans": [{"Node Type": "Sort", "Parent Relationship": "Outer",
            "Plans": [{"Node Type": "Seq Scan", "Parent Relationship": "Outer", "Relation Name": "orders"}]}]}
    assert limit_cap(next(n for n in build_tree(sort).walk() if n.type == "Seq Scan")) is None
    assert parse_condition("((created_at >= $1) AND (created_at < $2))").range_bounds == {"created_at": 2}
    assert parse_condition("(created_at BETWEEN $1 AND $2)").range_bounds == {"created_at": 2}
    assert parse_condition("(created_at >= $1)").range_bounds == {"created_at": 1}
