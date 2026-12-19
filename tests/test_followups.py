import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jsonschema
import pytest
from client_fixtures import full_review
from fakes import (
    DAYS,
    NOW,
    ORDERS_PR,
    PRESENCE_PR,
    PREVIOUS_AT,
    SOURCE_KEY,
    demo_indexes,
    demo_source,
    index_row,
    previous_indexes,
    previous_review,
    remember_previous,
    stored_finding,
)
from typer.testing import CliRunner

from mirqab import cli, export, fmt, llm
from mirqab import followups as F
from mirqab import hypothetical as H
from mirqab.analyze.indexmatch import split_candidate
from mirqab.analyze.plans import candidate_index_sql
from mirqab.collect import indexes as collect_indexes
from mirqab.collect import server_info
from mirqab.config import Config, ConfigError, save_config
from mirqab.models import (
    DECISION_DECLINED,
    DECISION_PR,
    FOLLOWUP_APPLIED,
    FOLLOWUP_DECLINED,
    FOLLOWUP_IN_PROGRESS,
    FOLLOWUP_OPEN,
    FOLLOWUP_STOPPED,
    RESULT_IMPROVED,
    RESULT_MIXED,
    RESULT_NO_CLEAR_CHANGE,
    RESULT_TOO_EARLY,
    RESULT_WORSE,
    Decision,
    Followup,
    PerCall,
    PeriodStatement,
    StatsReset,
    StoredReview,
    StoredWrite,
)
from mirqab.pipeline import build_review
from mirqab.report_markdown import (
    followup_bullets,
    followup_intro,
    followup_sentence,
    render_markdown,
    reset_note,
    result_text,
)
from mirqab.report_slack import MORE_IN_THREAD, SLACK_LIMIT, pr_link, render_slack
from mirqab.sources import source_name
from mirqab.state import SCHEMA, StateStore, pick_previous_review

CFG = Config(source_type="postgres", postgres_dsn="x")
SCHEMA_DOC = json.loads((Path(__file__).resolve().parent.parent / "docs" / "review.schema.json").read_text())
DSN = "postgresql://reader:hunter2hunter2@db.internal:5432/shop"


def review_with_history(source=None, previous: StoredReview | None = None, decisions: dict | None = None):
    store = StateStore(":memory:")
    remember_previous(store, previous, decisions)
    review = build_review(source or demo_source(), CFG, store)
    return review, store


def by_rank(review):
    return {fu.previous_rank: fu for fu in review.followups}


# --- storage --------------------------------------------------------------------------------------------------


def test_review_round_trip(tmp_path):
    store = StateStore(tmp_path / "state.db")
    stored = previous_review()
    review_id = store.add_review(stored)
    loaded = store.load_review(review_id)
    assert loaded.source_key == SOURCE_KEY and loaded.generated_at == PREVIOUS_AT
    assert loaded.period_start == PREVIOUS_AT - timedelta(days=DAYS) and loaded.period_end == PREVIOUS_AT
    assert loaded.findings == stored.findings
    assert sorted(loaded.writes, key=lambda w: w.queryid) == stored.writes
    assert loaded.indexes == stored.indexes and {ix.name for ix in loaded.indexes} == \
        {ix.name for ix in previous_indexes()}
    assert store.latest_review(SOURCE_KEY).id == review_id and store.latest_review("other") is None
    assert store.find_finding("fake://demo", "106")[1].label == "GetCurrentUser"
    assert store.find_finding("fake://demo", "999") is None and store.find_finding("fake://other", "106") is None
    legacy = store.add_review(previous_review(indexes=None))
    assert store.load_review(legacy).indexes is None
    empty = store.add_review(previous_review(indexes=[]))
    assert store.load_review(empty).indexes == []


def test_every_review_stores_its_findings_and_reviewed_writes():
    store = StateStore(":memory:")
    review = build_review(demo_source(), CFG, store)
    stored = store.latest_review(SOURCE_KEY)
    assert stored.generated_at == review.generated_at and stored.period_start == review.period.start
    assert [(f.rank, f.queryid, f.label, f.rule) for f in stored.findings] == \
        [(f.rank, f.statement.queryid, f.label, f.diagnosis) for f in review.findings]
    first = stored.findings[0]
    assert first.candidate_index == review.findings[0].candidate_index
    assert first.tables == ["UserPresenceSessions"] and first.blocks_per_call == pytest.approx(507)
    assert {(w.queryid, w.target) for w in stored.writes} == {("101", "UserPresenceSessions"),
                                                              ("107", "UserPresenceSessions"), ("102", "Stages")}
    assert stored.indexes == demo_indexes()
    assert "IX_UserPresenceSessions_ConnectionId" in {ix.name for ix in stored.indexes}
    assert "orders_created_at_idx" not in {ix.name for ix in stored.indexes}
    assert review.followups == [] and review.previous_review is None


def test_remember_false_stores_nothing():
    store = StateStore(":memory:")
    build_review(demo_source(), CFG, store, remember=False)
    assert store.reviews() == []


def test_a_stopped_review_is_not_stored():
    store = StateStore(":memory:")
    source = demo_source()
    source.responses["extension"] = []
    assert build_review(source, CFG, store).stopped
    assert store.reviews() == []


def test_an_existing_state_db_gains_the_new_tables(tmp_path):
    path = tmp_path / "state.db"
    old = SCHEMA.split("CREATE TABLE IF NOT EXISTS reviews")[0]
    conn = sqlite3.connect(path)
    conn.executescript(old)
    conn.execute("INSERT INTO snapshots (source_key, taken_at) VALUES ('k', '2026-11-01T00:00:00+00:00')")
    conn.commit()
    conn.close()
    store = StateStore(path)
    tables = {r[0] for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"reviews", "review_findings", "review_writes", "review_indexes", "decisions"} <= tables
    assert [m.id for m in store.list("k")] == [1]
    store.add_review(previous_review())
    store.close()
    assert len(StateStore(path).reviews()) == 1


def test_decisions_are_kept_per_source_until_cleared():
    store = StateStore(":memory:")
    store.set_decision("a", "1", Decision(DECISION_DECLINED, reason="no"))
    store.set_decision("a", "1", Decision(DECISION_PR, pr_url="https://example.test/pr/1"))
    assert store.decisions("a")["1"].kind == DECISION_PR and store.decisions("b") == {}
    assert store.clear_decision("a", "1") and not store.clear_decision("a", "1")
    assert store.decisions("a") == {}


def test_the_previous_review_is_the_latest_one_made_before_this_period():
    start = NOW - timedelta(days=14)
    reviews = [StoredReview(i, SOURCE_KEY, at, at - timedelta(days=14), at) for i, at in enumerate([
        start - timedelta(days=14), start, start + timedelta(hours=20), start + timedelta(days=3)])]
    tolerance = F.PREVIOUS_REVIEW_TOLERANCE
    assert pick_previous_review(reviews, start, NOW, tolerance).id == 2
    assert pick_previous_review(reviews[:2], start, NOW, tolerance).id == 1
    assert pick_previous_review(reviews[3:], start, NOW, tolerance) is None


def test_a_review_made_inside_the_current_period_is_not_followed_up():
    store = StateStore(":memory:")
    build_review(demo_source(), CFG, store)
    review = build_review(demo_source(NOW + timedelta(hours=2)), CFG, store)
    assert review.followups == []


# --- statuses -------------------------------------------------------------------------------------------------


def test_each_status_against_the_demo_database():
    review, _ = review_with_history()
    fu = by_rank(review)
    assert [fu[r].status for r in range(1, 7)] == [FOLLOWUP_APPLIED, FOLLOWUP_APPLIED, FOLLOWUP_DECLINED,
                                                   FOLLOWUP_OPEN, FOLLOWUP_IN_PROGRESS, FOLLOWUP_OPEN]
    assert fu[1].index == "IX_UserPresenceSessions_ConnectionId" and fu[1].decision.pr_url == PRESENCE_PR
    assert fu[2].index == "orders_customer_id_idx" and fu[2].decision is None
    assert fu[3].decision.reason == "cached in app instead" and fu[3].index is None
    assert fu[5].decision.pr_url == ORDERS_PR and fu[5].index is None
    assert all(f.previous_review_at == PREVIOUS_AT for f in review.followups)
    assert review.previous_review.generated_at == PREVIOUS_AT


def test_a_statement_that_no_longer_runs_is_stopped():
    gone = stored_finding(1, 999, "SELECT * FROM invoices WHERE customer_id = $1", "seq_scan_big_table", 50.0, 9000)
    review, _ = review_with_history(previous=previous_review(findings=[gone]), decisions={})
    (item,) = review.followups
    assert item.status == FOLLOWUP_STOPPED and item.result is None and item.after is None
    assert item.before == PerCall(50.0, 9000)


def test_a_statement_listed_as_inactive_is_stopped():
    stopped = by_rank(full_review())[4]
    assert stopped.label == "SELECT on events" and stopped.status == FOLLOWUP_STOPPED and stopped.result is None


def test_an_applied_index_whose_statement_stopped_has_no_result_and_no_revert():
    gone = stored_finding(1, 999, "SELECT * FROM orders WHERE customer_id = $1", "seq_scan_big_table", 50.0, 9000,
                          candidate_index_sql("orders", ["customer_id"]))
    review, _ = review_with_history(previous=previous_review(findings=[gone]), decisions={})
    (item,) = review.followups
    assert item.status == FOLLOWUP_APPLIED and item.result is None and item.revert_sql is None


def test_an_index_that_already_existed_at_the_previous_review_is_not_applied():
    previous = previous_review(indexes=demo_indexes())
    fu = by_rank(review_with_history(previous=previous)[0])
    note = "an equivalent index (IX_UserPresenceSessions_ConnectionId) already existed at the previous review"
    assert fu[1].status == FOLLOWUP_IN_PROGRESS and fu[1].index is None and fu[1].notes == [note]
    assert fu[1].revert_sql is None and fu[1].read_ms_saved_per_day is None
    assert fu[2].status == FOLLOWUP_OPEN and fu[2].result == RESULT_IMPROVED
    assert fu[2].notes == ["an equivalent index (orders_customer_id_idx) already existed at the previous review"]
    reply = next(d for d in render_slack(review_with_history(previous=previous)[0]).details
                 if d.startswith("*Since the last review*"))
    assert f"• Note: {note}" in reply


def test_an_index_new_since_the_previous_review_is_applied_without_a_note():
    fu = by_rank(review_with_history()[0])
    assert fu[1].status == FOLLOWUP_APPLIED and fu[1].notes == [] and fu[2].notes == []


def test_a_previous_review_without_an_index_list_cannot_tell_whether_the_index_is_new():
    fu = by_rank(review_with_history(previous=previous_review(indexes=None))[0])
    assert fu[1].status == FOLLOWUP_APPLIED and fu[2].status == FOLLOWUP_APPLIED
    assert fu[1].notes == [F.UNKNOWN_IF_NEW_NOTE] and fu[3].notes == []
    assert "cannot tell whether this index is new" in F.UNKNOWN_IF_NEW_NOTE


def test_applied_wins_over_a_decision_and_a_pr_without_the_index_is_in_progress():
    review, _ = review_with_history(decisions={"104": Decision(DECISION_DECLINED, reason="later"),
                                               "102": Decision(DECISION_PR, pr_url="https://example.test/pr/9")})
    fu = by_rank(review)
    assert fu[2].status == FOLLOWUP_APPLIED and fu[2].decision.reason == "later"
    assert fu[6].status == FOLLOWUP_IN_PROGRESS


# --- the equivalent index on the reviewed database ------------------------------------------------------------


def reviewed_indexes(*rows):
    source = demo_source()
    source.responses["indexes"] = list(rows)
    return F.stored_indexes(collect_indexes(source, server_info(source)))


def test_equivalent_index_needs_same_table_schema_columns_and_condition():
    partial = split_candidate(candidate_index_sql("UserPresenceSessions", ["ConnectionId"], '"DisconnectedAt" IS NULL'))
    rows = [index_row(1, 1, "UserPresenceSessions", "full", ["ConnectionId"]),
            index_row(2, 1, "UserPresenceSessions", "open", ["ConnectionId"], predicate='("DisconnectedAt" IS NULL)')]
    assert F.equivalent_index(reviewed_indexes(*rows), partial).name == "open"
    assert [ix.predicate for ix in reviewed_indexes(*rows)] == ["", '"DisconnectedAt" IS NULL']
    assert F.equivalent_index(reviewed_indexes(rows[0]), partial) is None
    invalid = index_row(3, 1, "UserPresenceSessions", "broken", ["ConnectionId"], valid=False,
                        predicate='("DisconnectedAt" IS NULL)')
    assert F.equivalent_index(reviewed_indexes(invalid), partial) is None and reviewed_indexes(invalid) == []
    plain = split_candidate(candidate_index_sql("orders", ["customer_id", "status"]))
    for other in (index_row(4, 3, "orders", "order", ["status", "customer_id"]),
                  index_row(5, 3, "orders", "expr", ["customer_id", "status"], expressions=True),
                  index_row(6, 3, "other", "table", ["customer_id", "status"])):
        assert F.equivalent_index(reviewed_indexes(other), plain) is None
    elsewhere = {**index_row(7, 3, "orders", "sales", ["customer_id", "status"]), "schema": "sales"}
    assert F.equivalent_index(reviewed_indexes(elsewhere), plain) is None
    qualified = split_candidate(candidate_index_sql("sales.orders", ["customer_id", "status"]))
    assert F.equivalent_index(reviewed_indexes(elsewhere), qualified).name == "sales"
    hashed = {**index_row(8, 3, "orders", "hashed", ["customer_id", "status"]), "method": "hash"}
    assert F.equivalent_index(reviewed_indexes(hashed), plain) is None
    pattern = index_row(9, 3, "orders", "pattern", ["customer_id", "status"],
                        opclasses=["int8_ops", "text_pattern_ops"])
    assert F.equivalent_index(reviewed_indexes(pattern), plain) is None


# --- result verdicts ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("before, after, expected", [
    ((100.0, 1000.0), (40.0, 1000.0), RESULT_IMPROVED),
    ((100.0, 1000.0), (100.0, 400.0), RESULT_IMPROVED),
    ((10.0, 100.0), (5.0, 100.0), RESULT_IMPROVED),
    ((10.0, 100.0), (5.1, 100.0), RESULT_NO_CLEAR_CHANGE),
    ((100.0, 1000.0), (40.0, 1300.0), RESULT_MIXED),
    ((100.0, 1000.0), (80.0, 1300.0), RESULT_WORSE),
    ((100.0, 1000.0), (200.0, 700.0), RESULT_MIXED),
    ((100.0, 1000.0), (200.0, 800.0), RESULT_WORSE),
    ((100.0, 1000.0), (200.0, 2000.0), RESULT_WORSE),
    ((100.0, 200.0), (40.0, 260.0), RESULT_NO_CLEAR_CHANGE),
    ((0.6, 4.0), (1.4, 4.0), RESULT_NO_CLEAR_CHANGE),
    ((2.0, 4.0), (3.0, 4.0), RESULT_WORSE),
    ((10.0, 100.0), (12.0, 100.0), RESULT_NO_CLEAR_CHANGE),
    ((10.0, 400.0), (10.0, 500.0), RESULT_WORSE),
    ((10.0, 400.0), (10.0, 499.0), RESULT_NO_CLEAR_CHANGE),
    ((0.0, 0.0), (0.0, 0.0), RESULT_NO_CLEAR_CHANGE),
])
def test_verdict_thresholds_and_absolute_minimums(before, after, expected):
    assert F.verdict(PerCall(*before), PerCall(*after)) == expected


def test_verdict_constants_are_the_documented_ones():
    assert (F.IMPROVED_FALL, F.WORSE_RISE, F.WORSE_MIN_MS, F.WORSE_MIN_BLOCKS) == (0.5, 0.25, 1.0, 100.0)
    assert F.WRITES_SLOWER_RISE == 0.25


def test_results_against_the_demo_database():
    fu = by_rank(review_with_history()[0])
    assert (fu[1].result, fu[1].before, fu[1].after) == (RESULT_WORSE, PerCall(12.0, 480), PerCall(36.0, 507))
    assert fu[2].result == RESULT_IMPROVED and fu[2].after == PerCall(40.0, 400)
    assert {fu[r].result for r in (3, 4, 5)} == {RESULT_NO_CLEAR_CHANGE}
    assert (fu[6].result, fu[6].before, fu[6].after) == (RESULT_MIXED, PerCall(1_000.0, 60), PerCall(1_454.0, 30))
    assert fu[6].status == FOLLOWUP_OPEN and fu[6].revert_sql is None


# --- write cost and revert ------------------------------------------------------------------------------------


ORDERS = split_candidate(candidate_index_sql("orders", ["customer_id"]))


def write(queryid, calls, mean_ms, target="orders", days=14.0):
    return StoredWrite("app", queryid, target, calls, calls * mean_ms, days)


def test_write_cost_compares_writes_on_the_same_table_that_ran_in_both_periods():
    before = [write("1", 14_000, 2.0), write("2", 14_000, 1.0), write("3", 14_000, 5.0, target="events"),
              write("9", 14_000, 1.0)]
    after = [write("1", 14_000, 3.0), write("2", 14_000, 1.0), write("3", 14_000, 50.0, target="events"),
             write("4", 14_000, 100.0)]
    cost = F.write_cost(before, after, ORDERS, ("app", "9"))
    assert cost.statements == 2 and cost.table == "orders"
    assert cost.before_ms_per_day == pytest.approx(3_000) and cost.after_ms_per_day == pytest.approx(4_000)
    assert cost.before_mean_ms == pytest.approx(1.5) and cost.after_mean_ms == pytest.approx(2.0)
    assert F.write_cost(before, [write("4", 1, 1.0)], ORDERS, ("app", "9")) is None


def test_more_traffic_alone_does_not_make_writes_slower():
    cost = F.write_cost([write("1", 140_000, 1.0)], [write("1", 1_400_000, 1.0)], ORDERS, ("app", "x"))
    assert cost.after_ms_per_day == cost.before_ms_per_day and not F.writes_slower(cost)


def test_writes_slower_needs_a_quarter_more_time_and_a_minute_a_day():
    slower = F.write_cost([write("1", 14_000_000, 1.0)], [write("1", 14_000_000, 1.25)], ORDERS, ("app", "x"))
    assert F.writes_slower(slower)
    small = F.write_cost([write("1", 14_000_000, 1.0)], [write("1", 14_000_000, 1.24)], ORDERS, ("app", "x"))
    assert not F.writes_slower(small)
    cheap = F.write_cost([write("1", 14_000, 0.05)], [write("1", 14_000, 0.5)], ORDERS, ("app", "x"))
    assert cheap.after_ms_per_day < F.WRITES_SLOWER_MIN_MS_PER_DAY and not F.writes_slower(cheap)
    assert not F.writes_slower(None)


def test_writes_target_matching_respects_the_schema():
    assert F._writes_to("orders", ORDERS) and F._writes_to("public.orders", ORDERS)
    assert not F._writes_to("sales.orders", ORDERS) and not F._writes_to("order_items", ORDERS)


def improved_with_slower_writes(writes_per_day: float):
    """Finding 1 improved from 80 to 36 ms per call; the other write on its table went from 0.1 to 0.5 ms per call
    at `writes_per_day` calls a day in the previous period."""
    calls = writes_per_day * DAYS
    previous = previous_review(findings=[previous_review().findings[0]],
                               writes=[StoredWrite("app", "107", "UserPresenceSessions", calls, calls * 0.1, DAYS)])
    previous.findings[0].mean_ms, previous.findings[0].blocks_per_call = 80.0, 5_000
    review, _ = review_with_history(previous=previous, decisions={})
    (item,) = review.followups
    statement = next(s for s in review.findings if s.statement.queryid == "101").statement
    assert item.result == RESULT_IMPROVED and item.writes_slower and item.writes.statements == 1
    assert item.read_ms_saved_per_day == pytest.approx((80.0 - statement.mean_ms) * statement.calls_per_day)
    assert item.write_ms_added_per_day == pytest.approx(0.4 * writes_per_day)
    return review, item


def test_slower_writes_without_a_revert_when_the_reads_saved_more():
    review, item = improved_with_slower_writes(2_000_000)
    assert item.read_ms_saved_per_day > item.write_ms_added_per_day and item.revert_sql is None
    net = item.read_ms_saved_per_day - item.write_ms_added_per_day
    assert f"; net: {fmt.hours(net / 3_600_000)} saved per day." in render_slack(review).summary
    assert "revert" not in render_slack(review).summary
    bullets = dict(followup_bullets(item))
    assert bullets["Writes on UserPresenceSessions"].startswith("slower: 1 other write statement, 0.1 → 0.5 ms")
    assert (f"; net: {fmt.hours(net / 3_600_000)} saved per day (the statement's reads save "
            f"{fmt.hours(item.read_ms_saved_per_day / 3_600_000)}, the writes add 13 min)"
            ) in bullets["Writes on UserPresenceSessions"]
    doc = export.review_to_dict(review)["followups"][0]
    assert doc["write_ms_added_per_day"] == 800_000.0 and doc["revert_sql"] is None


def test_slower_writes_suggest_a_revert_when_they_cost_more_than_the_reads_saved():
    review, item = improved_with_slower_writes(20_000_000)
    assert item.write_ms_added_per_day > item.read_ms_saved_per_day
    assert item.revert_sql == 'DROP INDEX CONCURRENTLY IF EXISTS "public"."IX_UserPresenceSessions_ConnectionId";'
    assert "writes on UserPresenceSessions slower, 0.1 → 0.5 ms per call; revert suggested." in \
        render_slack(review).summary
    assert "added per day" in dict(followup_bullets(item))["Writes on UserPresenceSessions"]


@pytest.mark.parametrize("before, after, result, deciding", [
    ((44.0, 6_254.0), (19.0, 8_201.0), RESULT_MIXED, ["ms", "blocks"]),
    ((10.0, 400.0), (30.0, 200.0), RESULT_MIXED, ["blocks", "ms"]),
    ((10.0, 400.0), (30.0, 400.0), RESULT_WORSE, ["ms"]),
    ((10.0, 400.0), (10.0, 800.0), RESULT_WORSE, ["blocks"]),
    ((10.0, 400.0), (30.0, 800.0), RESULT_WORSE, ["ms", "blocks"]),
    ((84.0, 4_732.0), (26.0, 5_443.0), RESULT_IMPROVED, ["ms"]),
    ((10.0, 400.0), (4.0, 100.0), RESULT_IMPROVED, ["ms", "blocks"]),
    ((10.0, 400.0), (9.0, 410.0), RESULT_NO_CLEAR_CHANGE, []),
])
def test_judge_names_the_deciding_metrics(before, after, result, deciding):
    assert F.judge(PerCall(*before), PerCall(*after)) == (result, deciding)


def test_verdict_constants_for_mixed_and_too_early():
    assert (F.MIXED_FALL, F.FOLLOWUP_MIN_DAYS) == (0.25, 3.0)


def followup(before, after, result, status=FOLLOWUP_OPEN, **kw):
    kw.setdefault("current_rank", 1)
    return Followup("x", "1", "app", 1, NOW, status, result=result, before=PerCall(*before), after=PerCall(*after),
                    **kw)


@pytest.mark.parametrize("fu, text", [
    (followup((44.0, 6_254.0), (19.0, 8_201.0), RESULT_MIXED),
     "mixed: time per call fell 44 → 19 ms (−57%) but blocks per call rose 6,254 → 8,201 (+31%)"),
    (followup((84.0, 4_732.0), (26.0, 5_443.0), RESULT_IMPROVED),
     "improved: time per call 84 → 26 ms (−69%); blocks per call 4,732 → 5,443 (+15%)"),
    (followup((44.0, 6_254.0), (50.0, 8_201.0), RESULT_WORSE),
     "worse: blocks per call 6,254 → 8,201 (+31%); time per call 44 → 50 ms (+14%)"),
    (followup((44.0, 6_254.0), (44.0, 8_201.0), RESULT_WORSE),
     "worse: blocks per call 6,254 → 8,201 (+31%); time per call 44 → 44 ms (0%)"),
    (followup((44.0, 0.0), (45.0, 0.0), RESULT_NO_CLEAR_CHANGE),
     "no clear change: time per call 44 → 45 ms (+2.3%); blocks per call 0 → 0"),
    (followup((44.0, 6_254.0), (19.0, 8_201.0), RESULT_TOO_EARLY, after_days=2.5),
     "too early to judge: 2.5 days of data, less than the 3 days needed; time per call 44 → 19 ms (−57%); blocks "
     "per call 6,254 → 8,201 (+31%)"),
    (followup((44.0, 6_254.0), (19.0, 8_201.0), RESULT_TOO_EARLY, after_days=2.7, after_since=NOW),
     "too early to judge: 2.7 days of data since the previous review, less than the 3 days needed; time per call "
     "44 → 19 ms (−57%); blocks per call 6,254 → 8,201 (+31%)"),
    (followup((100.0, 400.0), (58.0, 300.0), RESULT_NO_CLEAR_CHANGE),
     "no clear change: time per call 100 → 58 ms (−42%); blocks per call 400 → 300 (−25%); improved needs a fall "
     "of at least 50%"),
])
def test_result_text_puts_the_deciding_metric_first(fu, text):
    assert result_text(fu) == text


def test_open_and_applied_sentences_name_the_deciding_metric():
    mixed = followup((44.0, 6_254.0), (19.0, 8_201.0), RESULT_MIXED)
    assert followup_sentence(mixed) == ("still open, mixed: time per call fell 44 → 19 ms (−57%) but blocks per call "
                                        "rose 6,254 → 8,201 (+31%).")
    improved = followup((84.0, 4_732.0), (26.0, 5_443.0), RESULT_IMPROVED, FOLLOWUP_APPLIED)
    assert followup_sentence(improved) == ("index applied, improved: time per call 84 → 26 ms (−69%); blocks per call "
                                           "4,732 → 5,443 (+15%).")
    worse = followup((44.0, 6_254.0), (44.0, 8_201.0), RESULT_WORSE)
    assert followup_sentence(worse).startswith("still open, and worse: blocks per call 6,254 → 8,201 (+31%)")


def test_too_early_without_a_reset_says_only_how_much_data_there_is():
    previous = previous_review(findings=[previous_review().findings[0]])
    statement = PeriodStatement("app", "101", 10_000, 10_000 * 36.0, 10_000, 5_070_000, 0, 0.0, "UPDATE x", 2.0)
    (item,) = F.follow_up(previous, {}, [statement], frozenset(), [], [], None)
    assert item.result == RESULT_TOO_EARLY and item.after_days == 2.0 and item.reset_at is None
    assert result_text(item).startswith("too early to judge: 2 days of data, less than the 3 days needed; time per "
                                        "call 12 → 36 ms (+200%)")
    long = PeriodStatement("app", "101", 10_000, 10_000 * 36.0, 10_000, 5_070_000, 0, 0.0, "UPDATE x", 3.0)
    assert F.follow_up(previous, {}, [long], frozenset(), [], [], None)[0].result == RESULT_WORSE


@pytest.mark.parametrize("result, slower, saved, added, expected", [
    (RESULT_MIXED, False, None, None, False),
    (RESULT_MIXED, True, 1000.0, 1001.0, True),
    (RESULT_TOO_EARLY, False, None, None, False),
    (RESULT_TOO_EARLY, True, -5.0, 0.0, False),
    (RESULT_WORSE, False, None, None, True),
    (RESULT_IMPROVED, True, 1000.0, 999.0, False),
    (RESULT_IMPROVED, True, 1000.0, 1000.0, False),
    (RESULT_IMPROVED, True, 1000.0, 1001.0, True),
    (RESULT_NO_CLEAR_CHANGE, True, -5.0, 0.0, True),
    (RESULT_IMPROVED, False, 1000.0, 5000.0, False),
    (RESULT_IMPROVED, True, None, 5000.0, False),
])
def test_revert_rule(result, slower, saved, added, expected):
    fu = Followup("x", "1", "app", 1, NOW, FOLLOWUP_APPLIED, result=result, writes_slower=slower,
                  read_ms_saved_per_day=saved, write_ms_added_per_day=added)
    assert F.revert_suggested(fu) is expected


def test_revert_sql_quotes_identifiers():
    ix = reviewed_indexes({**index_row(1, 1, 'we"ird', 'my "idx"', ["a"]), "schema": "Sales"})[0]
    assert F.revert_sql(ix) == 'DROP INDEX CONCURRENTLY IF EXISTS "Sales"."my ""idx""";'


def test_worse_suggests_a_revert_and_improved_or_unapplied_do_not():
    fu = by_rank(review_with_history()[0])
    assert fu[1].revert_suggested and not fu[1].writes_slower
    assert fu[1].revert_sql == 'DROP INDEX CONCURRENTLY IF EXISTS "public"."IX_UserPresenceSessions_ConnectionId";'
    assert not any(fu[r].revert_suggested for r in range(2, 7))


# --- reports --------------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def history():
    return review_with_history()[0]


def test_slack_summary_block_is_short_and_ordered(history):
    report = render_slack(history)
    summary = report.summary_message()
    block = summary.split("*Since the last review*\n", 1)[1].split("\n\n", 1)[0].splitlines()
    assert block[0] == ("• UPDATE on UserPresenceSessions: index applied, worse: time per call 12 → 36 ms (+200%); "
                        "blocks per call 480 → 507 (+5.6%); revert suggested.")
    assert block[-1] == f"• +{len(history.followups) - len(block) + 1}{MORE_IN_THREAD}"
    suggestion = H.slack_suggestion(history.hypopg)
    assert suggestion in summary.splitlines()
    assert len(summary) <= SLACK_LIMIT and summary.count("• *Problem:* ") == len(history.findings)
    assert summary.index("*Since the last review*") > summary.index("*7. ")
    assert summary.index("*Since the last review*") < summary.index("*Indexes*")
    assert "• *Pull request:* <https://github.com/example/shop/pull/42|PR #42>" in summary.splitlines()
    for banned in ("fix", "Fix", "!", "DROP INDEX", "https://"):
        assert banned not in re.sub(r"<https://[^|>]+\|PR #\d+>", "", summary)


def test_slack_summary_shows_up_to_three_when_there_is_room():
    previous = previous_review()
    previous.findings = previous.findings[:4]
    store = StateStore(":memory:")
    remember_previous(store, previous)
    cfg = Config(source_type="postgres", postgres_dsn="x")
    cfg.review.max_findings = 1
    summary = render_slack(build_review(demo_source(), cfg, store)).summary
    block = summary.split("*Since the last review*\n", 1)[1].split("\n\n", 1)[0].splitlines()
    assert block == [
        "• UPDATE on UserPresenceSessions: index applied, worse: time per call 12 → 36 ms (+200%); "
        "blocks per call 480 → 507 (+5.6%); revert suggested.",
        "• route=/api/orders controller=orders action=index: index applied, improved: time per call 600 → 40 ms "
        "(−93%) and blocks per call 18,000 → 400 (−98%).",
        "• GetCurrentUser: declined (cached in app instead).",
        f"• +1{MORE_IN_THREAD}",
    ]


def test_slack_thread_reply_has_the_detail_and_the_revert_sql(history):
    report = render_slack(history)
    (reply,) = [d for d in report.details if d.startswith("*Since the last review*")]
    assert report.details.index(reply) == 1 + len(history.findings)
    assert "*UPDATE on UserPresenceSessions · index applied*" in reply
    assert "• Result: worse: time per call 12 → 36 ms (+200%); blocks per call 480 → 507 (+5.6%)" in reply
    assert ('```DROP INDEX CONCURRENTLY IF EXISTS "public"."IX_UserPresenceSessions_ConnectionId";```\n'
            "If this index came from a pull request, revert that pull request instead. Recorded pull request: "
            f"{PRESENCE_PR}") in reply
    assert "*GetCurrentUser · declined*" in reply and "• Decision: declined: cached in app instead" in reply
    assert f"• Decision: pull request {ORDERS_PR}" in reply
    assert "• Result: improved: time per call 600 → 40 ms (−93%) and blocks per call 18,000 → 400 (−98%)" in reply
    assert ("• Result: mixed: blocks per call fell 60 → 30 (−50%) but time per call rose 1.0 s → 1.5 s (+45%)"
            in reply)
    assert "fix" not in reply.lower().replace("prefix", "")
    for message in report.thread_messages():
        assert len(message) <= SLACK_LIMIT


def test_webhook_says_below_instead_of_the_thread(history):
    text = render_slack(history).webhook_message("r.md")
    assert MORE_IN_THREAD not in text and " more below." in text


def test_stopped_followup_sentence_and_detail():
    review = full_review()
    report = render_slack(review)
    reply = next(d for d in report.details if d.startswith("*Since the last review*"))
    assert ("*SELECT on events · no longer runs*\n• Previous review: finding 4 on 2026-11-07, queryid 105\n"
            "• The statement no longer runs. Its replacement, if any, has a new queryid and cannot be matched "
            "automatically.") in reply


def test_markdown_section(history):
    markdown = render_markdown(history)
    section = markdown.split("## Since the last review\n", 1)[1].split("\n## ", 1)[0]
    assert section.startswith("\nWhat happened to the findings of the review of 2026-11-07 (2026-10-24 to "
                              "2026-11-07).")
    assert "### UPDATE on UserPresenceSessions: index applied" in section
    assert ('```sql\nDROP INDEX CONCURRENTLY IF EXISTS "public"."IX_UserPresenceSessions_ConnectionId";\n```'
            in section)
    assert "### GetCurrentUser: declined" in section and "- Decision: declined: cached in app instead" in section
    assert "### SELECT on orders: change in progress" in section
    assert markdown.index("## Since the last review") < markdown.index("## Findings")


def test_no_previous_review_shows_nothing():
    review = build_review(demo_source(), CFG, StateStore(":memory:"))
    report = render_slack(review)
    assert "Since the last review" not in report.summary
    assert not any("Since the last review" in d for d in report.details)
    assert "Since the last review" not in render_markdown(review)
    assert export.review_to_dict(review)["followups"] == []


# --- a statistics reset and too little data -------------------------------------------------------------------


RESET = NOW - timedelta(hours=22)


def review_after_reset(postmaster_start=None):
    source = demo_source(scale=22 / 24 / DAYS, stats_reset=RESET)
    if postmaster_start is not None:
        source.responses["settings"][0]["postmaster_start"] = postmaster_start
    return review_with_history(source)[0]


def test_too_early_after_a_reset_keeps_the_status_and_suggests_no_revert():
    review = review_after_reset()
    fu = by_rank(review)
    running = [f for f in review.followups if f.after is not None]
    assert running and {f.result for f in running} == {RESULT_TOO_EARLY}
    assert all(f.reset_at == RESET and f.after_days == pytest.approx(22 / 24) for f in running)
    assert [fu[r].status for r in range(1, 7)] == [FOLLOWUP_APPLIED, FOLLOWUP_APPLIED, FOLLOWUP_DECLINED,
                                                   FOLLOWUP_OPEN, FOLLOWUP_IN_PROGRESS, FOLLOWUP_OPEN]
    assert not any(f.revert_suggested for f in review.followups)
    assert followup_sentence(fu[1]) == (
        "index applied, too early to judge: 22 hours of data since the statement statistics were reset on 2026-11-21 "
        "08:00 UTC, less than the 3 days needed; time per call 12 → 36 ms (+200%); blocks per call 480 → 507 (+5.6%).")
    assert review.reset_since_previous == StatsReset(RESET, pytest.approx(22 / 24), True, False)


def test_a_reset_after_the_previous_review_adds_one_note_to_the_section():
    review = review_after_reset()
    note = ("The statement statistics (pg_stat_statements) were reset on 2026-11-21 08:00 UTC, after the previous "
            "review's period ended, so this comparison uses 22 hours of data since then. Results are judged once at "
            "least 3 days have accumulated.")
    assert reset_note(review) == note
    section = render_markdown(review).split("## Since the last review\n", 1)[1].split("\n## ", 1)[0]
    assert section.count(note) == 1 and section.index(note) < section.index("### ")
    reply = next(d for d in render_slack(review).details if d.startswith("*Since the last review*"))
    assert f"_{note}_" in reply and reply.index(note) < reply.index("• Previous review")
    data = llm.evidence(review)
    assert data["since_last_review_note"] == note
    assert data["since_last_review"][0]["result"] == "too_early"
    assert data["since_last_review"][0]["result_sentence"].startswith("too early to judge: 22 hours of data since")
    assert export.review_to_dict(review)["followups"][0]["result"] == "too_early"


def test_the_note_says_the_server_restarted_when_it_started_at_the_reset():
    restarted = review_after_reset(postmaster_start=RESET + timedelta(minutes=2))
    assert reset_note(restarted).startswith(
        "The server restarted and the statement statistics (pg_stat_statements) were reset on 2026-11-21 08:00 UTC")
    assert restarted.reset_since_previous.server_restarted
    later = review_after_reset(postmaster_start=RESET + timedelta(minutes=10))
    assert reset_note(later).startswith("The statement statistics (pg_stat_statements) were reset on")


def test_no_note_without_a_reset_after_the_previous_review():
    previous = previous_review(at=NOW - timedelta(days=DAYS - 1))
    review = review_with_history(previous=previous)[0]
    assert review.followups and review.reset_since_previous is None and reset_note(review) == ""
    section = render_markdown(review).split("## Since the last review", 1)[1]
    assert "statistics (pg_stat_statements) were reset" not in section
    assert "since_last_review_note" not in llm.evidence(review)


def test_a_reset_note_with_enough_data_does_not_hold_the_results_back():
    review = review_with_history()[0]
    assert reset_note(review) == ("The statement statistics (pg_stat_statements) were reset on 2026-11-08 06:00 UTC, "
                                  "after the previous review's period ended, so this comparison uses 14 days of data "
                                  "since then.")
    assert RESULT_TOO_EARLY not in {f.result for f in review.followups}


# --- UTC ------------------------------------------------------------------------------------------------------


RIYADH = timezone(timedelta(hours=3))


def test_aware_times_print_in_utc_and_naive_ones_as_utc():
    late = datetime(2026, 11, 25, 1, 30, tzinfo=RIYADH)
    assert fmt.day(late) == "2026-11-24" and fmt.when(late) == "2026-11-24 22:30 UTC"
    assert fmt.day(datetime(2026, 11, 25, 1, 30)) == "2026-11-25"
    assert fmt.when(datetime(2026, 11, 25, 1, 30)) == "2026-11-25 01:30 UTC"
    assert fmt.day(None) == "never" and fmt.when(None) == "never"


def test_the_report_prints_utc_for_a_server_clock_ahead_of_utc():
    now = datetime(2026, 11, 22, 1, 30, tzinfo=RIYADH)
    store = StateStore(":memory:")
    remember_previous(store, previous_review(at=datetime(2026, 11, 7, 1, 0, tzinfo=RIYADH)))
    review = build_review(demo_source(now), CFG, store)
    markdown = render_markdown(review)
    assert "- Period: 2026-11-07 to 2026-11-21 (14 days)" in markdown
    assert "- Generated: 2026-11-21 22:30 UTC" in markdown
    assert followup_intro(review).startswith("What happened to the findings of the review of 2026-11-06 "
                                             "(2026-10-23 to 2026-11-06).")
    assert "- Previous review: finding 1 on 2026-11-06, queryid 101" in markdown
    assert reset_note(review).startswith("The statement statistics (pg_stat_statements) were reset on 2026-11-07 "
                                         "22:30 UTC")
    assert render_slack(review).summary.startswith("*Mirqab review: shop* · 2026-11-07 to 2026-11-21 (14 days)")
    assert llm.evidence(review)["period"]["start"] == "2026-11-07"


def test_change_pct_and_hours():
    assert (fmt.change_pct(84, 26), fmt.change_pct(4_732, 5_443), fmt.change_pct(1, 1)) == ("−69%", "+15%", "0%")
    assert fmt.change_pct(0, 5) == "" and fmt.change_pct(100, 105.6) == "+5.6%"
    assert (fmt.duration(22 / 24), fmt.duration(1 / 24), fmt.duration(5.5 / 24)) == ("22 hours", "1 hour",
                                                                                      "5.5 hours")


# --- JSON and LLM ---------------------------------------------------------------------------------------------


def test_json_followups(history):
    doc = export.review_to_dict(history)
    jsonschema.Draft202012Validator(SCHEMA_DOC).validate(json.loads(json.dumps(doc)))
    first = doc["followups"][0]
    assert first == {
        "label": "UPDATE on UserPresenceSessions", "queryid": "101", "previous_rank": 1,
        "previous_review_at": "2026-11-07T06:00:00Z", "current_rank": 1, "status": "applied",
        "index": "IX_UserPresenceSessions_ConnectionId",
        "decision": {"kind": "pr", "reason": None, "pr_url": PRESENCE_PR, "decided_at": "2026-11-09T06:00:00Z"},
        "result": "worse",
        "before": {"mean_ms": 12.0, "blocks_per_call": 480.0}, "after": {"mean_ms": 36.0, "blocks_per_call": 507.0},
        "after_since": "2026-11-08T06:00:00Z", "writes_slower": False,
        "read_ms_saved_per_day": first["read_ms_saved_per_day"], "write_ms_added_per_day": 4150.0,
        "revert_sql": 'DROP INDEX CONCURRENTLY IF EXISTS "public"."IX_UserPresenceSessions_ConnectionId";',
        "notes": [],
    }
    assert first["read_ms_saved_per_day"] < 0
    assert doc["followups"][1]["write_ms_added_per_day"] is None and doc["followups"][1]["read_ms_saved_per_day"] > 0
    assert doc["followups"][2]["read_ms_saved_per_day"] is None
    declined = doc["followups"][2]
    assert declined["decision"] == {"kind": "declined", "reason": "cached in app instead", "pr_url": None,
                                    "decided_at": "2026-11-09T06:00:00Z"}


def test_llm_evidence_has_the_followups_without_the_revert_sql(history):
    data = llm.evidence(history)
    first = data["since_last_review"][0]
    assert first["status"] == "applied" and first["result"] == "worse" and first["revert_suggested"]
    assert first["per_call_before"] == {"mean_ms": 12.0, "blocks_per_call": 480.0}
    assert "DROP INDEX" not in json.dumps(data)
    assert data["since_last_review"][2]["decision"] == "declined: cached in app instead"
    assert "since_last_review" not in llm.evidence(build_review(demo_source(), CFG, StateStore(":memory:")))


def test_llm_overview_with_a_drop_index_is_dropped(history):
    text = json.dumps({"overview": "Run DROP INDEX CONCURRENTLY on the new index.", "findings": [
        {"id": 1, "what_it_does": "a", "why_slow": "b", "what_to_try": "c", "watch_out": "d"}]})
    result = llm.parse_answer(text, history, "m")
    assert result.overview == "" and 1 in result.findings


# --- mirqab decide and dry runs -------------------------------------------------------------------------------


@pytest.fixture
def configured(tmp_path, monkeypatch):
    save_config(Config(source_type="postgres"), tmp_path / "config.toml")
    monkeypatch.setenv("MIRQAB_POSTGRES_DSN", DSN)
    monkeypatch.setattr(cli, "source_name", lambda cfg: "fake://demo")
    return tmp_path


@pytest.fixture
def state(configured):
    path = configured / "state.db"
    store = StateStore(path)
    store.add_review(previous_review())
    store.close()
    return path


def decide(state, *args):
    return CliRunner().invoke(cli.app, ["decide", *args, "--config", str(state.parent / "config.toml"),
                                        "--state", str(state)])


def test_decide_by_rank_and_by_queryid(state):
    result = decide(state, "3", "--declined", "cached in app instead")
    assert result.exit_code == 0, result.output
    assert result.output == ("Recorded for finding 3 of the review of 2026-11-07 (GetCurrentUser, queryid 106, "
                             "database shop): declined (cached in app instead). It applies to later reviews until "
                             "`mirqab decide 106 --clear`.\n")
    result = decide(state, "103", "--pr", ORDERS_PR)
    assert result.exit_code == 0, result.output
    assert f"(SELECT on orders, queryid 103, database shop): change in progress ({ORDERS_PR})" in result.output
    decisions = StateStore(state).decisions(SOURCE_KEY)
    assert decisions["106"].kind == DECISION_DECLINED and decisions["106"].reason == "cached in app instead"
    assert decisions["103"].kind == DECISION_PR and decisions["103"].pr_url == ORDERS_PR


def test_decide_clear(state):
    decide(state, "106", "--declined", "no")
    result = decide(state, "3", "--clear")
    assert result.exit_code == 0 and result.output.startswith("Cleared the decision for finding 3")
    result = decide(state, "3", "--clear")
    assert result.exit_code == 0 and result.output.startswith("No decision was recorded for finding 3")
    assert StateStore(state).decisions(SOURCE_KEY) == {}


@pytest.mark.parametrize("args", [["3"], ["3", "--clear", "--pr", "x"], ["3", "--declined", "  "]])
def test_decide_needs_exactly_one_choice(state, args):
    result = decide(state, *args)
    assert result.exit_code == 2


def test_decide_uses_the_configured_source(state, monkeypatch):
    other = previous_review(at=PREVIOUS_AT + timedelta(days=1), findings=[
        stored_finding(1, 900, "SELECT * FROM invoices WHERE customer_id = $1", "seq_scan_big_table", 50.0, 9000)])
    other.source_key = "postgres://billing.internal:5432/billing#billing"
    store = StateStore(state)
    store.add_review(other)
    store.close()
    result = decide(state, "1", "--declined", "kept")
    assert result.exit_code == 0, result.output
    assert "(UPDATE on UserPresenceSessions, queryid 101, database shop)" in result.output
    assert decide(state, "900", "--declined", "x").exit_code == 1
    monkeypatch.setattr(cli, "source_name", lambda cfg: "postgres://billing.internal:5432/billing")
    result = decide(state, "1", "--pr", ORDERS_PR)
    assert result.exit_code == 0, result.output
    assert "(SELECT on invoices, queryid 900, database billing)" in result.output
    assert decide(state, "101", "--clear").exit_code == 1
    store = StateStore(state)
    assert store.decisions(SOURCE_KEY)["101"].reason == "kept" and "900" not in store.decisions(SOURCE_KEY)
    assert store.decisions(other.source_key)["900"].pr_url == ORDERS_PR


def test_source_name_comes_from_the_config_without_connecting():
    assert source_name(Config(source_type="postgres", postgres_dsn=DSN)) == "postgres://db.internal:5432/shop"
    metabase = Config(source_type="metabase", metabase_url="https://mb.example.test/", metabase_api_key="k",
                      metabase_database_id=3)
    assert source_name(metabase) == "metabase:https://mb.example.test/db/3"
    with pytest.raises(ConfigError):
        source_name(Config(source_type="postgres"))


def test_decide_unknown_finding_or_empty_state(state, tmp_path):
    result = decide(state, "77", "--declined", "x")
    assert result.exit_code == 1 and "no stored review of fake://demo has finding 77" in result.output
    result = decide(tmp_path / "empty.db", "1", "--declined", "x")
    assert result.exit_code == 1 and "not by a dry run" in result.output


@pytest.fixture
def env(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    save_config(Config(source_type="postgres"), config)
    monkeypatch.setenv("MIRQAB_POSTGRES_DSN", DSN)
    monkeypatch.setattr(cli, "make_source", lambda cfg: demo_source())
    return tmp_path, config


def run(tmp, config, *extra):
    return CliRunner().invoke(cli.app, ["run", "--config", str(config), "--state", str(tmp / "s.db"),
                                        "--output", str(tmp / "r.md"), "--no-llm", *extra])


def test_dry_run_does_not_store_the_review_and_a_real_run_does(env):
    tmp, config = env
    assert run(tmp, config, "--dry-run").exit_code == 0
    assert StateStore(tmp / "s.db").reviews() == []
    assert run(tmp, config, "--no-slack").exit_code == 0
    assert len(StateStore(tmp / "s.db").reviews()) == 1


def test_a_recorded_decision_shows_in_the_next_review(env, monkeypatch):
    tmp, config = env
    monkeypatch.setattr(cli, "source_name", lambda cfg: "fake://demo")
    store = StateStore(tmp / "s.db")
    store.add_review(previous_review())
    store.close()
    result = CliRunner().invoke(cli.app, ["decide", "1", "--pr", PRESENCE_PR, "--config", str(config),
                                          "--state", str(tmp / "s.db")])
    assert result.exit_code == 0, result.output
    result = run(tmp, config, "--dry-run")
    assert result.exit_code == 0, result.output
    assert ("\n*1. UserPresenceSessions · 46%*\n• *Change:* add a partial index on UserPresenceSessions "
            f"(ConnectionId)\n• *Pull request:* {pr_link(PRESENCE_PR)}\n\n") in result.output
    assert f"- Decision: pull request {PRESENCE_PR}" in (tmp / "r.md").read_text()


# --- a previous review whose period overlaps this one -------------------------------------------------------------


OVERLAP_RESET = NOW - timedelta(days=3.6)
OVERLAP_PREVIOUS = OVERLAP_RESET + timedelta(hours=22)


def overlapping_reviews():
    store = StateStore(":memory:")
    first = build_review(demo_source(OVERLAP_PREVIOUS, scale=22 / 24 / DAYS, stats_reset=OVERLAP_RESET), CFG, store)
    review = build_review(demo_source(NOW, scale=3.6 / DAYS, stats_reset=OVERLAP_RESET), CFG, store)
    return first, review


def test_an_overlapping_previous_review_is_compared_with_the_window_since_it():
    _, review = overlapping_reviews()
    assert review.period.first_run and review.period.start == OVERLAP_RESET
    assert review.previous_review.period_end == OVERLAP_PREVIOUS
    assert review.followup_since == OVERLAP_PREVIOUS
    running = [fu for fu in review.followups if fu.after is not None]
    assert running and {fu.result for fu in running} == {RESULT_TOO_EARLY}
    assert all(fu.after_since == OVERLAP_PREVIOUS and fu.after_days == pytest.approx(3.6 - 22 / 24) for fu in running)
    assert result_text(running[0]).startswith("too early to judge: 2.7 days of data since the previous review, less "
                                              "than the 3 days needed;")
    assert followup_intro(review).endswith(
        f"that review's period ({fmt.when(OVERLAP_RESET)} to {fmt.when(OVERLAP_PREVIOUS)}), then since that review "
        f"({fmt.when(OVERLAP_PREVIOUS)} to {fmt.when(NOW)}).")
    review.followup_since = None
    assert followup_intro(review).endswith(f"then this period ({fmt.when(OVERLAP_RESET)} to {fmt.when(NOW)}), which "
                                           "includes it.")
    doc = export.review_to_dict(review)
    jsonschema.Draft202012Validator(SCHEMA_DOC).validate(json.loads(json.dumps(doc)))
    assert {f["after_since"] for f in doc["followups"] if f["after"]} == {export._iso(OVERLAP_PREVIOUS)}


def test_followups_name_their_rank_in_this_review_and_new_findings_are_marked():
    _, review = overlapping_reviews()
    ranks = {(f.statement.rolname, f.statement.queryid): f.rank for f in review.findings}
    for fu in review.followups:
        assert fu.current_rank == ranks.get((fu.rolname, fu.queryid))
    earlier = {(f.rolname, f.queryid) for f in review.previous_review.findings}
    assert all(f.new == ((f.statement.rolname, f.statement.queryid) not in earlier) for f in review.findings)
    gone = Followup("SELECT on x", "999", "app", 7, NOW, FOLLOWUP_OPEN, result=RESULT_NO_CLEAR_CHANGE,
                    before=PerCall(10.0, 100.0), after=PerCall(9.0, 90.0))
    assert followup_sentence(gone) == "no longer among the top findings, no clear change."
    assert ("This review", "no longer among the top findings; its current numbers are in the result") \
        in followup_bullets(gone)
    gone.current_rank = 3
    assert followup_sentence(gone) == "still open, no clear change."
    assert ("This review", "finding 3") in followup_bullets(gone)
    with_new = review_with_history()[0]
    marked = [f for f in with_new.findings if f.new]
    assert marked and all(f.new is not None for f in with_new.findings)
    markdown = render_markdown(with_new)
    assert f"{marked[0].rank}. **{marked[0].label}** (new) — " in markdown
    assert f"*{marked[0].rank}. " in render_slack(with_new).summary and " · new*" in render_slack(with_new).summary
    assert build_review(demo_source(), CFG, StateStore(":memory:")).findings[0].new is None


# --- announcing a pull request in the review's thread ---------------------------------------------------------------


@pytest.fixture
def bot_state(configured, monkeypatch):
    from fakes import FakeSlack

    from mirqab.slack import BotTransport

    save_config(Config(source_type="postgres", slack_method="bot", slack_channel="C0123ABCD"),
                configured / "config.toml")
    monkeypatch.setenv("MIRQAB_SLACK_TOKEN", "xoxb-1111-2222-ANNOUNCE")
    slack = FakeSlack()
    monkeypatch.setattr(cli, "BotTransport", lambda token, channel: BotTransport(token, channel,
                                                                                 transport=slack.transport))
    path = configured / "state.db"
    store = StateStore(path)
    review_id = store.add_review(previous_review())
    store.close()
    return path, review_id, slack


def test_decide_announce_posts_the_pull_request_in_the_thread_once(bot_state):
    path, review_id, slack = bot_state
    store = StateStore(path)
    store.save_thread(review_id, "C0999THREAD", "1699999999.000100")
    store.close()
    result = decide(path, "5", "--pr", ORDERS_PR, "--announce")
    assert result.exit_code == 0, result.output
    assert "Posted it in the review's Slack thread." in result.output
    assert [(m["channel"], m["thread_ts"], m["text"]) for m in slack.messages] == [
        ("C0999THREAD", "1699999999.000100", f"Pull request for finding 5 (orders): {ORDERS_PR}")]
    again = decide(path, "5", "--pr", ORDERS_PR, "--announce")
    assert again.exit_code == 0 and len(slack.messages) == 1
    assert "not announced again" in again.stderr
    other = decide(path, "5", "--pr", PRESENCE_PR, "--announce")
    assert other.exit_code == 0 and len(slack.messages) == 2


def test_decide_announce_notes_why_it_could_not_post_and_still_records(bot_state, configured, monkeypatch):
    import httpx

    from mirqab.slack import BotTransport

    path, review_id, slack = bot_state
    result = decide(path, "5", "--pr", ORDERS_PR, "--announce")
    assert result.exit_code == 0 and slack.messages == []
    assert "has no stored Slack thread" in result.stderr
    assert StateStore(path).decisions(SOURCE_KEY)["103"].pr_url == ORDERS_PR
    store = StateStore(path)
    store.save_thread(review_id, "C0123ABCD", "1699999999.000100")
    store.close()
    monkeypatch.setattr(cli, "BotTransport", lambda token, channel: BotTransport(token, channel, transport=(
        httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": False, "error": "not_in_channel"})))))
    refused = decide(path, "5", "--pr", PRESENCE_PR, "--announce")
    assert refused.exit_code == 0 and "not announced in Slack: " in refused.stderr
    assert "not_in_channel" in refused.stderr and not StateStore(path).announced(review_id, "103", PRESENCE_PR)
    save_config(Config(source_type="postgres", slack_method="webhook",
                       slack_webhook_url="https://hooks.slack.com/services/T/B/X"), configured / "config.toml")
    webhook = decide(path, "5", "--pr", PRESENCE_PR, "--announce")
    assert webhook.exit_code == 0 and "needs [slack] method = \"bot\"" in webhook.stderr
    assert decide(path, "5", "--declined", "no", "--announce").exit_code == 2


def test_a_posted_review_keeps_its_thread(tmp_path, monkeypatch):
    from fakes import FakeSlack

    import mirqab
    from mirqab import api
    from mirqab.slack import BotTransport

    slack = FakeSlack()
    monkeypatch.setattr(api, "BotTransport", lambda token, channel: BotTransport(token, channel,
                                                                                 transport=slack.transport))
    store = StateStore(tmp_path / "s.db")
    review = build_review(demo_source(), Config(), store, remember=True)
    store.close()
    assert review.stored_id is not None
    cfg = Config(slack_method="bot", slack_token="xoxb-1", slack_channel="C1")
    mirqab.post_to_slack(review, cfg, state_path=tmp_path / "s.db")
    assert StateStore(tmp_path / "s.db").thread(review.stored_id) == ("C0123ABCD", "1700000000.000001")


def test_decide_announce_includes_stored_index_comparisons_once(bot_state):
    from contextlib import closing

    from mirqab.models import HypotheticalResult, Measurement, TrialResult

    path, review_id, slack = bot_state
    with closing(StateStore(path)) as store:
        review = build_review(demo_source(), CFG, StateStore(":memory:"))
        review.stored_id = review_id
        f = next(f for f in review.findings if f.statement.queryid == "103")
        f.hypothetical = HypotheticalResult("would_use", cost_before=2.66, cost_after=2.28)
        f.trial = TrialResult("confirmed", trial_rows=167, production_rows=957130,
                              measured_before=Measurement(35), measured_after=Measurement(2))
        store.save_index_summaries(review)
        store.save_thread(review_id, "C0999THREAD", "1699999999.000100")
    for _ in range(2):
        assert decide(path, "5", "--pr", ORDERS_PR, "--announce").exit_code == 0
    assert len(slack.messages) == 1
    text = slack.messages[0]["text"]
    assert text.startswith(f"Pull request for finding 5 (orders): {ORDERS_PR}")
    assert "2.66 → 2.28 (14.3% lower)" in text and "35 → 2 (94.3% lower)" in text
    assert "too small to project savings" in text
