import json

import pytest
from fakes import (
    EVENTS_JOIN,
    EVENTS_SORT,
    ORDERS_SEQ,
    ORDERS_SUBPLANS,
    PRESENCE_INSERT,
    PRESENCE_READ,
    PRESENCE_UPDATE,
    STAGES_UPDATE,
    USERS_PK,
    index_row,
    plan_fixture,
    table_row,
)

from mirqab.analyze.plans import build_tree, normalize_plan, parse_condition, repeated_lookups
from mirqab.analyze.statements import TableIndex, build_consequences, diagnose, select_scope
from mirqab.collect import to_list
from mirqab.config import ReviewSettings
from mirqab.models import (
    PLACEHOLDER_PLAN,
    REWRITE_REPEATED_LOOKUP,
    REWRITE_START_FROM_FILTERED_TABLE,
    IndexInfo,
    PeriodStatement,
    PlanResult,
    RewriteCandidate,
    TableInfo,
)

SETTINGS = ReviewSettings()
DAYS = 14.0


def stmt(query, calls_per_day, mean_ms, blocks_per_call, rows_per_call=1.0, role="app", qid="1"):
    calls = int(calls_per_day * DAYS)
    blocks = int(calls * blocks_per_call)
    return PeriodStatement(role, qid, calls, calls * mean_ms, int(calls * rows_per_call), blocks, 0, 0.0, query, DAYS)


def tables():
    rows = [table_row(1, "CheckoutSessions", 3_100_000), table_row(2, "Stages", 40_000),
            table_row(3, "orders", 2_400_000), table_row(4, "order_items", 9_000_000),
            table_row(5, "events", 12_000_000), table_row(6, "Users", 50_000)]
    return [TableInfo(**{k: v for k, v in r.items()}) for r in rows]


def plan(name):
    return PlanResult(plan=normalize_plan(plan_fixture(name)))


def kind_of(query):
    from mirqab.analyze.sqltext import analyze_sql

    return analyze_sql(query).kind


def run(query, s, plan_result):
    return diagnose(s, kind_of(query), plan_result, TableIndex(tables()), SETTINGS)


def test_case_a_presence_update_is_index_then_filter_with_partial_index():
    s = stmt(PRESENCE_UPDATE, 83_000, 36.0, 507)
    d = run(PRESENCE_UPDATE, s, plan("presence_update.json"))
    assert d.code == "index_then_filter"
    assert d.code != "lock_wait"
    assert 'ON "CheckoutSessions" ("ConnectionId") WHERE "DisconnectedAt" IS NULL' in d.candidate_index
    assert d.candidate_index.startswith("CREATE INDEX CONCURRENTLY ")
    assert "IX_CheckoutSessions_ConnectionId" in d.explanation


def test_index_then_filter_states_only_what_is_measured():
    from mirqab.analyze.statements import HEADLINES

    s = stmt(PRESENCE_UPDATE, 83_000, 36.0, 507)
    d = run(PRESENCE_UPDATE, s, plan("presence_update.json"))
    assert HEADLINES["index_then_filter"] == "reads many rows through an index to return few"
    assert "then the filter \"DisconnectedAt\" IS NULL is checked on each of them. Each call reads 507 blocks " \
           "to return 1 row." in d.explanation
    assert "helps only if the filter is what removes the rows" in d.explanation
    assert "column order" in d.explanation
    for claim in ("thrown away", "most of them", "discard"):
        assert claim not in d.explanation


def test_case_b_stages_update_is_lock_wait():
    s = stmt(STAGES_UPDATE, 150, 1454.0, 30)
    d = run(STAGES_UPDATE, s, plan("stages_update.json"))
    assert d.code == "lock_wait"
    assert d.candidate_index is None
    assert "an index will not help" in d.explanation


def test_lock_wait_needs_a_write_statement():
    s = stmt(USERS_PK, 1000, 500.0, 10)
    assert run(USERS_PK, s, plan("users_pk.json")).code != "lock_wait"


@pytest.mark.parametrize("read_ms_share, code", [
    (140 / 150, "review_manually"), (0.5, "review_manually"), (0.4, "lock_wait"), (0.0, "lock_wait"),
], ids=["mostly disk reads", "half disk reads", "mostly not disk", "no I/O timing"])
def test_a_write_that_reads_from_disk_does_not_wait_on_locks(read_ms_share, code):
    s = stmt("DELETE FROM sessions WHERE id = $1", 1_000, 150.0, 150)
    s.read_time = s.total_exec_time * read_ms_share
    assert run(s.query, s, None).code == code


def test_a_disk_bound_write_is_diagnosed_from_its_plan():
    s = stmt(PRESENCE_UPDATE, 1_000, 150.0, 150)
    s.read_time = s.total_exec_time * 0.93
    d = run(PRESENCE_UPDATE, s, plan("presence_update.json"))
    assert d.code == "index_then_filter" and d.candidate_index is not None


def test_repeated_subquery():
    s = stmt(ORDERS_SUBPLANS, 12_000, 40.0, 400)
    d = run(ORDERS_SUBPLANS, s, plan("orders_repeated_subplans.json"))
    assert d.code == "repeated_subquery"
    assert d.n == 3
    assert d.candidate_index is None
    assert d.rewrite == RewriteCandidate(REWRITE_REPEATED_LOOKUP, "The plan runs the same lookup on order_items 3 "
                                         "times per call; one join or one subquery reads it once.")


def test_only_rewrite_advice_becomes_a_rewrite_candidate():
    assert run(ORDERS_SEQ, stmt(ORDERS_SEQ, 9_000, 140.0, 25_000), plan("orders_seq_scan.json")).rewrite is None
    d = run(STAGES_UPDATE, stmt(STAGES_UPDATE, 150, 1454.0, 30), plan("stages_update.json"))
    assert d.code == "lock_wait" and d.rewrite is None


def test_single_subplan_is_not_repeated():
    data = normalize_plan(plan_fixture("orders_repeated_subplans.json"))
    data["Plans"] = data["Plans"][:1]
    assert repeated_lookups(build_tree(data)) is None


def test_seq_scan_on_big_table_with_filter():
    s = stmt(ORDERS_SEQ, 9_000, 140.0, 25_000)
    d = run(ORDERS_SEQ, s, plan("orders_seq_scan.json"))
    assert d.code == "seq_scan_big_table"
    assert d.candidate_index == ("CREATE INDEX CONCURRENTLY orders_customer_id_partial "
                                 "ON orders (customer_id) WHERE status = 'open';")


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
    assert 'ON "CheckoutSessions" ("ConnectionId", "DisconnectedAt");' in d.candidate_index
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
    reader2 = stmt('SELECT count(*) FROM "CheckoutSessions"', 1_500, 30.0, 1000, qid="d")
    unrelated = stmt(STAGES_UPDATE, 150, 1454.0, 30, qid="e")
    rare = stmt('DELETE FROM "CheckoutSessions" WHERE "ConnectedAt" < $1', 1, 50.0, 100, qid="f")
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


def index_info(*args, **kw) -> IndexInfo:
    row = index_row(*args, **kw)
    return IndexInfo(**{**row, "columns": to_list(row["columns"]), "opclasses": to_list(row["opclasses"])})


def join_tables():
    return TableIndex(tables() + [TableInfo(**table_row(7, "TicketEvents", 8_000_000)),
                                  TableInfo(**table_row(8, "Tickets", 1_500_000))])


def join_indexes(unique: bool = True) -> dict[tuple[str, str], IndexInfo]:
    found = [index_info(1, 7, "TicketEvents", "IX_TicketEvents_Channel_SourceType_Timeline",
                        ["StoreId", "RegionId", "SourceType", "CreatedAt", "Id"]),
             index_info(2, 8, "Tickets", "PK_Tickets", ["Id"], unique=unique, primary=unique)]
    return {(ix.schema, ix.name): ix for ix in found}


def join_plan(**changes) -> PlanResult:
    data = normalize_plan(plan_fixture("ticket_events_join.json"))
    data["Plans"][4]["Plans"][1].update(changes)
    return PlanResult(plan=data, method=PLACEHOLDER_PLAN)


JOIN_EXPLANATION = (
    "The plan walks TicketEvents through IX_TicketEvents_Channel_SourceType_Timeline and, for each "
    "row, looks up its Tickets row by PK_Tickets. Only then does it apply the filter "
    '("StoreId" = a parameter) AND ("Status" = a parameter), which is on Tickets. When few rows pass, '
    "it keeps walking: each call reads 11,757 blocks to return 18 rows. No single-table index fixes this, "
    "because the rows are chosen on one table and filtered on the other. Options: keep a copy of the filtered "
    "column on TicketEvents so one index covers both, or rewrite the query to start from Tickets "
    "when the filter is selective.")


def test_join_lookup_by_primary_key_is_join_then_filter():
    s = stmt(EVENTS_JOIN, 5_000, 30.0, 11_757, rows_per_call=18)
    d = diagnose(s, "SELECT", join_plan(), join_tables(), SETTINGS, join_indexes())
    assert d.code == "join_then_filter"
    assert d.candidate_index is None and d.candidate_table is None
    assert d.explanation == JOIN_EXPLANATION
    assert d.rewrite.reason == REWRITE_START_FROM_FILTERED_TABLE
    assert d.rewrite.detail.startswith("Start the query from Tickets, where the filter is")


def test_join_lookup_on_unknown_index_falls_back_to_plan_rows():
    s = stmt(EVENTS_JOIN, 5_000, 30.0, 11_757, rows_per_call=18)
    assert diagnose(s, "SELECT", join_plan(), join_tables(), SETTINGS).code == "join_then_filter"
    d = diagnose(s, "SELECT", join_plan(**{"Plan Rows": 40}), join_tables(), SETTINGS)
    assert d.code == "index_then_filter"
    assert "TicketId" not in d.candidate_index


def test_join_lookup_on_non_unique_index_suggests_own_columns_only():
    s = stmt(EVENTS_JOIN, 5_000, 30.0, 11_757, rows_per_call=18)
    d = diagnose(s, "SELECT", join_plan(), join_tables(), SETTINGS, join_indexes(unique=False))
    assert d.code == "index_then_filter"
    assert d.candidate_index == ('CREATE INDEX CONCURRENTLY "Tickets_Id_StoreId_Status_idx" '
                                 'ON "Tickets" ("Id", "StoreId", "Status");')
    assert '"Id" = c."TicketId"' in d.explanation


def test_join_explanation_without_a_known_outer_side():
    data = normalize_plan(plan_fixture("ticket_events_join.json"))
    inner = data["Plans"][4]["Plans"][1]
    inner.pop("Parent Relationship")
    s = stmt(EVENTS_JOIN, 5_000, 30.0, 11_757, rows_per_call=18)
    d = diagnose(s, "SELECT", PlanResult(plan=inner, method=PLACEHOLDER_PLAN), join_tables(), SETTINGS,
                 join_indexes())
    assert d.code == "join_then_filter"
    assert d.explanation.startswith("The plan walks the rows of another table and, for each row, looks up its "
                                    "Tickets row by PK_Tickets.")
    assert "keep a copy of the filtered column on that table" in d.explanation


def test_unique_lookup_without_a_join_is_not_index_then_filter():
    data = normalize_plan(plan_fixture("users_pk.json"))
    data["Filter"] = '("IsActive" = $2)'
    indexes = {("public", "PK_Users"): index_info(1, 6, "Users", "PK_Users", ["Id"], unique=True, primary=True)}
    big = TableIndex([TableInfo(**table_row(6, "Users", 5_000_000))])
    s = stmt(USERS_PK, 2_000, 50.0, 1_500)
    d = diagnose(s, "SELECT", PlanResult(plan=data), big, SETTINGS, indexes)
    assert d.code == "heavy_read"
    assert d.candidate_index is None


def test_outer_references_never_become_index_columns():
    cond = parse_condition('(("Id" = c."TicketId") AND (c0."Kind" = 3) AND ("Score" > c."Score"))',
                           "c0", "Tickets")
    assert sorted(cond.columns) == ["Id", "Kind", "Score"]
    assert sorted(cond.equality_columns) == ["Id", "Kind"]
    assert cond.join_columns == ["Id"]
    assert parse_condition('("Tickets"."Id" = c."TicketId")', None, "Tickets").columns == ["Id"]
    assert parse_condition('("Id" = c."TicketId")').columns == ["Id", "TicketId"]


def test_seq_scan_candidate_skips_outer_references():
    data = normalize_plan(plan_fixture("orders_seq_scan.json"))
    data["Filter"] = "((customer_id = c.id) AND (status = 'open'::text))"
    s = stmt(ORDERS_SEQ, 9_000, 140.0, 25_000)
    d = run(ORDERS_SEQ, s, PlanResult(plan=data))
    assert d.code == "seq_scan_big_table"
    assert d.candidate_index == ("CREATE INDEX CONCURRENTLY orders_customer_id_partial "
                                 "ON orders (customer_id) WHERE status = 'open';")


def test_to_list_accepts_json_text_and_lists():
    assert to_list('["a", "b"]') == ["a", "b"]
    assert to_list(["a"]) == ["a"]
    assert to_list(None) == []


def test_every_rule_states_its_reason_with_measured_numbers():
    small = TableIndex([t for t in tables() if t.name != "orders"] + [TableInfo(**table_row(3, "orders", 5_000))])
    seq = stmt(ORDERS_SEQ, 9_000, 140.0, 25_000)
    cases = {
        "index_then_filter": run(PRESENCE_UPDATE, stmt(PRESENCE_UPDATE, 83_000, 36.0, 507),
                                 plan("presence_update.json")),
        "join_then_filter": diagnose(stmt(EVENTS_JOIN, 5_000, 30.0, 11_757, rows_per_call=18), "SELECT",
                                     join_plan(), join_tables(), SETTINGS, join_indexes()),
        "lock_wait": run(STAGES_UPDATE, stmt(STAGES_UPDATE, 150, 1454.0, 30), plan("stages_update.json")),
        "repeated_subquery": run(ORDERS_SUBPLANS, stmt(ORDERS_SUBPLANS, 12_000, 40.0, 400),
                                 plan("orders_repeated_subplans.json")),
        "seq_scan_big_table": run(ORDERS_SEQ, seq, plan("orders_seq_scan.json")),
        "sort_before_limit": run(EVENTS_SORT, stmt(EVENTS_SORT, 10_000, 45.0, 3_000, rows_per_call=20),
                                 plan("events_sort_limit.json")),
        "high_frequency": run(USERS_PK, stmt(USERS_PK, 900_000, 0.6, 4), plan("users_pk.json")),
        "heavy_read": diagnose(seq, "SELECT", plan("orders_seq_scan.json"), small, SETTINGS),
        "review_manually": run(USERS_PK, stmt(USERS_PK, 2_000, 5.0, 50), plan("users_pk.json")),
    }
    expected = {
        "index_then_filter": "Index scan reads 507 blocks per call to return 1 row.",
        "join_then_filter": "Filters after a row-by-row join: 11,757 blocks per call for 18 rows.",
        "lock_wait": "Waits on locks: 1.5 s per call, only 30 blocks read.",
        "repeated_subquery": "Runs the same lookup on order_items 3 times per call.",
        "seq_scan_big_table": "Scans all ~2.4M rows of orders: 25,000 blocks per call.",
        "sort_before_limit": "Sorts all matches before the limit: 3,000 blocks per call for 20 rows.",
        "high_frequency": "Called 900,000 times a day at 0.6 ms each.",
        "heavy_read": "Reads 25,000 blocks per call; no known pattern matched.",
        "review_manually": "No known pattern matched: 5 ms and 50 blocks per call.",
    }
    from mirqab.analyze.statements import HEADLINES

    assert set(cases) == set(HEADLINES)
    for code, d in cases.items():
        assert d.code == code
        assert d.reason == expected[code]
        assert len(d.reason) <= 100 and any(ch.isdigit() for ch in d.reason)
    no_plan = run("SELECT sum(x) FROM ledger", stmt("SELECT sum(x) FROM ledger", 400, 900.0, 1),
                  PlanResult(error="permission denied"))
    assert no_plan.reason == "No known pattern matched: 900 ms and 1 block per call."
    heavy = run("SELECT sum(x) FROM ledger", stmt("SELECT sum(x) FROM ledger", 400, 900.0, 90_000),
                PlanResult(error="permission denied"))
    assert heavy.reason == "Reads 90,000 blocks per call; no plan was available."


def test_reason_uses_singular_and_plural_and_stays_short_with_long_names():
    one = stmt(EVENTS_JOIN, 5_000, 30.0, 11_757, rows_per_call=0.77)
    d = diagnose(one, "SELECT", join_plan(), join_tables(), SETTINGS, join_indexes())
    assert d.reason == "Filters after a row-by-row join: 11,757 blocks per call for 0.77 rows."
    long_name = "orders_" + "x" * 60
    renamed = [t for t in tables() if t.name != "orders"] + [TableInfo(**table_row(3, long_name, 2_400_000))]
    data = normalize_plan(plan_fixture("orders_seq_scan.json"))
    for node in [data, *data.get("Plans", [])]:
        if node.get("Relation Name") == "orders":
            node["Relation Name"] = long_name
    d = diagnose(stmt(ORDERS_SEQ, 9_000, 140.0, 25_000), "SELECT", PlanResult(plan=data), TableIndex(renamed),
                 SETTINGS)
    assert d.code == "seq_scan_big_table"
    assert d.reason == "Scans the whole table: 25,000 blocks per call."
