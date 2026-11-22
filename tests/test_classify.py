import json

import pytest
from fakes import (
    EVENTS_SORT,
    ORDERS_SEQ,
    ORDERS_SUBPLANS,
    PRESENCE_INSERT,
    PRESENCE_READ,
    PRESENCE_UPDATE,
    STAGES_UPDATE,
    USERS_PK,
    plan_fixture,
    table_row,
)

from dbreview.analyze.plans import build_tree, normalize_plan, repeated_lookups
from dbreview.analyze.statements import TableIndex, build_consequences, diagnose, select_scope
from dbreview.collect import to_list
from dbreview.config import ReviewSettings
from dbreview.models import PeriodStatement, PlanResult, TableInfo

SETTINGS = ReviewSettings()
DAYS = 14.0


def stmt(query, calls_per_day, mean_ms, blocks_per_call, rows_per_call=1.0, role="app", qid="1"):
    calls = int(calls_per_day * DAYS)
    blocks = int(calls * blocks_per_call)
    return PeriodStatement(role, qid, calls, calls * mean_ms, int(calls * rows_per_call), blocks, 0, 0.0, query, DAYS)


def tables():
    rows = [table_row(1, "UserPresenceSessions", 3_100_000), table_row(2, "Stages", 40_000),
            table_row(3, "orders", 2_400_000), table_row(4, "order_items", 9_000_000),
            table_row(5, "events", 12_000_000), table_row(6, "Users", 50_000)]
    return [TableInfo(**{k: v for k, v in r.items()}) for r in rows]


def plan(name):
    return PlanResult(plan=normalize_plan(plan_fixture(name)))


def kind_of(query):
    from dbreview.analyze.sqltext import analyze_sql

    return analyze_sql(query).kind


def run(query, s, plan_result):
    return diagnose(s, kind_of(query), plan_result, TableIndex(tables()), SETTINGS)


def test_case_a_presence_update_is_index_then_filter_with_partial_index():
    s = stmt(PRESENCE_UPDATE, 83_000, 36.0, 507)
    d = run(PRESENCE_UPDATE, s, plan("presence_update.json"))
    assert d.code == "index_then_filter"
    assert d.code != "lock_wait"
    assert 'ON "UserPresenceSessions" ("ConnectionId") WHERE "DisconnectedAt" IS NULL' in d.candidate_index
    assert d.candidate_index.startswith("CREATE INDEX CONCURRENTLY ")
    assert "IX_UserPresenceSessions_ConnectionId" in d.explanation


def test_case_b_stages_update_is_lock_wait():
    s = stmt(STAGES_UPDATE, 150, 1454.0, 30)
    d = run(STAGES_UPDATE, s, plan("stages_update.json"))
    assert d.code == "lock_wait"
    assert d.candidate_index is None
    assert "an index will not help" in d.explanation


def test_lock_wait_needs_a_write_statement():
    s = stmt(USERS_PK, 1000, 500.0, 10)
    assert run(USERS_PK, s, plan("users_pk.json")).code != "lock_wait"


def test_repeated_subquery():
    s = stmt(ORDERS_SUBPLANS, 12_000, 40.0, 400)
    d = run(ORDERS_SUBPLANS, s, plan("orders_repeated_subplans.json"))
    assert d.code == "repeated_subquery"
    assert d.n == 3
    assert d.candidate_index is None


def test_single_subplan_is_not_repeated():
    data = normalize_plan(plan_fixture("orders_repeated_subplans.json"))
    data["Plans"] = data["Plans"][:1]
    assert repeated_lookups(build_tree(data)) is None


def test_seq_scan_on_big_table_with_filter():
    s = stmt(ORDERS_SEQ, 9_000, 140.0, 25_000)
    d = run(ORDERS_SEQ, s, plan("orders_seq_scan.json"))
    assert d.code == "seq_scan_big_table"
    assert d.candidate_index == ("CREATE INDEX CONCURRENTLY orders_customer_id_status_idx "
                                 "ON orders (customer_id, status);")


def test_seq_scan_on_small_table_is_not_flagged():
    small = [t for t in tables() if t.name != "orders"] + [TableInfo(**table_row(3, "orders", 5_000))]
    s = stmt(ORDERS_SEQ, 9_000, 140.0, 25_000)
    d = diagnose(s, "SELECT", plan("orders_seq_scan.json"), TableIndex(small), SETTINGS)
    assert d.code == "heavy_read"


def test_index_then_filter_composite_when_filter_is_not_constant():
    data = normalize_plan(plan_fixture("presence_update.json"))
    data["Plans"][0]["Filter"] = '("DisconnectedAt" > $4)'
    s = stmt(PRESENCE_UPDATE, 83_000, 36.0, 507)
    d = run(PRESENCE_UPDATE, s, PlanResult(plan=data))
    assert d.code == "index_then_filter"
    assert 'ON "UserPresenceSessions" ("ConnectionId", "DisconnectedAt");' in d.candidate_index
    assert "WHERE" not in d.candidate_index


def test_index_then_filter_needs_many_blocks():
    s = stmt(PRESENCE_UPDATE, 83_000, 1.0, 20)
    assert run(PRESENCE_UPDATE, s, plan("presence_update.json")).code == "high_frequency"


def test_sort_before_limit():
    s = stmt(EVENTS_SORT, 10_000, 45.0, 3_000, rows_per_call=20)
    d = run(EVENTS_SORT, s, plan("events_sort_limit.json"))
    assert d.code == "sort_before_limit"
    assert "created_at DESC" in d.explanation


def test_high_frequency():
    s = stmt(USERS_PK, 900_000, 0.6, 4)
    assert run(USERS_PK, s, plan("users_pk.json")).code == "high_frequency"


def test_heavy_read_without_plan():
    s = stmt("SELECT sum(x) FROM ledger", 400, 900.0, 90_000)
    d = run("SELECT sum(x) FROM ledger", s, PlanResult(error="permission denied"))
    assert d.code == "heavy_read"
    assert "no plan was available" in d.explanation


def test_review_manually():
    s = stmt(USERS_PK, 2_000, 5.0, 50)
    assert run(USERS_PK, s, plan("users_pk.json")).code == "review_manually"


@pytest.mark.parametrize("wrap", [lambda p: p, json.dumps, lambda p: [{"QUERY PLAN": p}],
                                  lambda p: [{"QUERY PLAN": json.dumps(p)}]])
def test_plan_json_arrives_parsed_or_as_string(wrap):
    raw = plan_fixture("presence_update.json")
    assert normalize_plan(wrap(raw))["Node Type"] == "ModifyTable"


def test_consequences_list_writers_and_readers_of_the_same_table():
    finding = stmt(PRESENCE_UPDATE, 83_000, 36.0, 507, qid="a")
    insert = stmt(PRESENCE_INSERT, 83_000, 0.5, 12, qid="b")
    reader = stmt(PRESENCE_READ, 20_000, 2.0, 20, qid="c")
    reader2 = stmt('SELECT count(*) FROM "UserPresenceSessions"', 1_500, 30.0, 1000, qid="d")
    unrelated = stmt(STAGES_UPDATE, 150, 1454.0, 30, qid="e")
    rare = stmt('DELETE FROM "UserPresenceSessions" WHERE "ConnectedAt" < $1', 1, 50.0, 100, qid="f")
    period = [finding, insert, reader, reader2, unrelated, rare]
    scope = select_scope(period, ReviewSettings(min_calls=1000), ["app"])
    total = scope.total_ms
    table = tables()[0]
    c = build_consequences(table, 4, finding, scope, period, lambda s: 100 * s.total_exec_time / total)
    assert [w.kind for w in c.writers] == ["INSERT"]
    assert round(c.writers[0].calls_per_day) == 83_000
    assert [round(r.calls_per_day) for r in c.readers] == [20_000, 1_500]
    assert c.low_volume_statements == 1
    assert c.index_count == 4
    assert c.benefit_upper_bound_pct == pytest.approx(100 * finding.total_exec_time / total)


def test_to_list_accepts_json_text_and_lists():
    assert to_list('["a", "b"]') == ["a", "b"]
    assert to_list(["a"]) == ["a"]
    assert to_list(None) == []
