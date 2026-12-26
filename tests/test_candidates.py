from datetime import UTC

import pytest
from fakes import index_row, plan_fixture, table_row
from test_classify import index_info, stmt

from mirqab.analyze.indexmatch import same_shape, split_candidate, split_statistics
from mirqab.analyze.plans import candidate_index_sql, candidate_statistics_sql, normalize_plan, statistics_name
from mirqab.analyze.statements import PlannerStats, TableIndex, diagnose
from mirqab.collect import extended_stats
from mirqab.config import ReviewSettings
from mirqab.models import PLACEHOLDER_PLAN, ColumnStat, ExtendedStat, PlanResult, TableInfo
from mirqab.sources.base import UnsafeQueryError

SETTINGS = ReviewSettings()

SHIPMENTS = ('SELECT w."BuyerId", w."CarrierId" FROM "ShipmentEvents" AS w WHERE w."StoreId" = $1 '
            'AND w."RegionId" = $2 AND w."CreatedAt" >= $3 AND NOT w."IsLocal" AND NOT w."IsBatch" '
            'AND NOT w."IsTest"')
SHIPMENTS_TYPES = {("ShipmentEvents", c): t for c, t in (
    ("Id", "uuid"), ("StoreId", "uuid"), ("RegionId", "uuid"), ("BuyerId", "uuid"),
    ("CarrierId", "character varying(64)"), ("CreatedAt", "timestamp with time zone"), ("IsLocal", "boolean"),
    ("IsBatch", "boolean"), ("IsTest", "boolean"), ("Body", "text"))}
SHIPMENTS_INDEX = "IX_ShipmentEvents_InboundLookup"
SHIPMENTS_CANDIDATE = ('CREATE INDEX CONCURRENTLY "ShipmentEvents_StoreId_RegionId_CreatedAt_partial" ON '
                      '"ShipmentEvents" ("StoreId", "RegionId", "CreatedAt") INCLUDE ("BuyerId", '
                      '"CarrierId") WHERE NOT "IsBatch" AND NOT "IsLocal" AND NOT "IsTest";')
SHIPMENTS_STATISTICS = ('CREATE STATISTICS "ShipmentEvents_StoreId_RegionId_stats" (dependencies) ON '
                       '"StoreId", "RegionId" FROM "public"."ShipmentEvents";')

SUGGESTIONS = ('SELECT c."Id", c."BuyerId", c."CreatedAt" FROM "SaleItems" AS c '
               'INNER JOIN "Sales" AS c0 ON c."SaleId" = c0."Id" WHERE c."StoreId" = $1 '
               'AND c0."StoreId" = $1 AND c0."RegionId" = $2 AND c0."UserId" = $3 AND c."Status" = $4 '
               'ORDER BY c."CreatedAt" DESC, c."Id" DESC LIMIT 20')
SUGGESTION_TYPES = {
    **{("SaleItems", c): "uuid" for c in ("Id", "StoreId", "SaleId", "BuyerId")},
    ("SaleItems", "Status"): "text",
    ("SaleItems", "CreatedAt"): "timestamp with time zone",
    **{("Sales", c): "uuid" for c in ("Id", "StoreId", "RegionId", "UserId")},
}
CALLS_STATISTICS = ('CREATE STATISTICS "Sales_StoreId_RegionId_UserId_stats" (dependencies) ON "StoreId", '
                    '"RegionId", "UserId" FROM "public"."Sales";')


def shipments(stats=None, types=SHIPMENTS_TYPES, **index_kw):
    tables = TableIndex([TableInfo(**table_row(1, "ShipmentEvents", 40_000_000))])
    ix = index_info(1, 1, "ShipmentEvents", SHIPMENTS_INDEX, ["StoreId", "RegionId", "BuyerId", "CreatedAt"],
                    predicate='(NOT "IsLocal")', **index_kw)
    plan = PlanResult(plan=normalize_plan(plan_fixture("shipments_inbound_lookup.json")), method=PLACEHOLDER_PLAN)
    s = stmt(SHIPMENTS, 30_000, 12.0, 4_200, rows_per_call=3)
    return diagnose(s, "SELECT", plan, tables, SETTINGS, {ix.name: ix}, types, stats)


def suggestions(stats):
    tables = TableIndex([TableInfo(**table_row(1, "SaleItems", 6_000_000)),
                         TableInfo(**table_row(2, "Sales", 9_000_000))])
    found = [index_info(1, 1, "SaleItems", "IX_SaleItems_SaleId", ["SaleId"],
                        unique=True),
             index_info(2, 2, "Sales", "IX_Sales_StoreId_RegionId_UserId",
                        ["StoreId", "RegionId", "UserId"])]
    plan = PlanResult(plan=normalize_plan(plan_fixture("sale_items_join.json")),
                      method=PLACEHOLDER_PLAN)
    s = stmt(SUGGESTIONS, 8_000, 90.0, 24_000, rows_per_call=20)
    return diagnose(s, "SELECT", plan, tables, SETTINGS, {ix.name: ix for ix in found}, SUGGESTION_TYPES, stats)


def suggestion_stats(extended=()):
    def col(table, column, n_distinct, top):
        return (table, column), ColumnStat("public", table, column, 0.0, n_distinct, top)

    return PlannerStats(dict([col("SaleItems", "Status", 3, 0.589),
                              col("SaleItems", "StoreId", 900, 0.04),
                              col("Sales", "StoreId", 900, 0.04), col("Sales", "RegionId", 40, 0.08),
                              col("Sales", "UserId", 12_000, 0.002)]), list(extended))


def test_shipments_candidate_orders_equality_then_range_with_include_and_full_predicate():
    d = shipments(PlannerStats(extended=[]))
    assert d.code == "index_then_filter"
    assert d.candidate_index == SHIPMENTS_CANDIDATE
    assert ("The range on CreatedAt cannot narrow the scan because BuyerId comes before it in "
            f"{SHIPMENTS_INDEX}, and the statement has no condition on BuyerId.") in d.explanation
    assert "The candidate includes BuyerId and CarrierId" in d.explanation


def test_shipments_suggests_dependencies_statistics_with_the_planner_estimate():
    d = shipments(PlannerStats(extended=[]))
    assert d.statistics is not None
    assert d.statistics.sql == SHIPMENTS_STATISTICS
    assert d.statistics.columns == ["StoreId", "RegionId"] and d.statistics.estimated_rows == 3
    assert ("The planner estimates 3 rows from ShipmentEvents for StoreId and RegionId together."
            in d.explanation)
    assert "Mirqab cannot see the real count on production; the staging trial measures it." in d.explanation


@pytest.mark.parametrize("kinds", [["f"], ["d"], ["d", "f", "m"]])
def test_existing_dependencies_or_ndistinct_statistics_cover_the_columns(kinds):
    covered = ExtendedStat("public", "ShipmentEvents", "s1", ["RegionId", "StoreId", "BuyerId"], kinds)
    assert shipments(PlannerStats(extended=[covered])).statistics is None


def test_mcv_only_or_partial_statistics_do_not_cover():
    mcv = ExtendedStat("public", "ShipmentEvents", "s1", ["StoreId", "RegionId"], ["m"])
    part = ExtendedStat("public", "ShipmentEvents", "s2", ["StoreId", "BuyerId"], ["f"])
    assert shipments(PlannerStats(extended=[mcv, part])).statistics.sql == SHIPMENTS_STATISTICS


def test_no_statistics_candidate_when_extended_statistics_could_not_be_read():
    assert shipments(PlannerStats()).statistics is None
    assert shipments(None).statistics is None


def test_include_is_left_out_when_a_type_is_wide_or_unknown():
    wide = {**SHIPMENTS_TYPES, ("ShipmentEvents", "CarrierId"): "text"}
    assert " INCLUDE " not in shipments(types=wide).candidate_index
    unknown = {k: v for k, v in SHIPMENTS_TYPES.items() if k[1] != "CarrierId"}
    assert " INCLUDE " not in shipments(types=unknown).candidate_index
    assert shipments(types=None).candidate_index == SHIPMENTS_CANDIDATE.replace(
        ' INCLUDE ("BuyerId", "CarrierId")', "")


def test_join_names_the_unselective_filter_and_the_selective_outer_column():
    d = suggestions(suggestion_stats())
    assert d.code == "join_then_filter"
    assert "Status does not narrow the rows: its most common value covers 59% of SaleItems." \
        in d.explanation
    assert ("Options: copy Sales.UserId onto SaleItems and index (StoreId, UserId, Status, "
            "CreatedAt DESC, Id DESC), so one index on SaleItems finds the rows without the join."
            in d.explanation)
    assert d.statistics is not None and d.statistics.sql == CALLS_STATISTICS
    assert "The planner estimates 2 rows from Sales for StoreId, RegionId and UserId together." in d.explanation


def test_join_without_a_selective_outer_column_says_so_generically():
    stats = suggestion_stats()
    stats.columns[("Sales", "UserId")] = ColumnStat("public", "Sales", "UserId", 0.0, 50, 0.05)
    d = suggestions(stats)
    assert "Status does not narrow the rows" in d.explanation
    assert ("Options: keep a copy on SaleItems of the column of Sales that selects the rows, so one "
            "index covers both.") in d.explanation


def test_join_falls_back_to_the_old_sentence_without_stats():
    d = suggestions(PlannerStats())
    assert "does not narrow" not in d.explanation
    assert ("Options: keep a copy of the filtered column on Sales so one index covers both, or rewrite the query to "
            "start from SaleItems when the filter is selective.") in d.explanation
    assert d.statistics is None


def test_few_distinct_values_also_count_as_unselective():
    stats = suggestion_stats()
    stats.columns[("SaleItems", "Status")] = ColumnStat("public", "SaleItems", "Status",
                                                                      0.0, 3, None)
    assert "Status does not narrow the rows: it has only 3 distinct values in SaleItems." \
        in suggestions(stats).explanation


def test_candidate_sql_with_include_round_trips_through_split_candidate():
    parts = split_candidate(SHIPMENTS_CANDIDATE)
    assert parts.columns == ["StoreId", "RegionId", "CreatedAt"]
    assert parts.include == ["BuyerId", "CarrierId"]
    assert parts.predicate == 'NOT "IsBatch" AND NOT "IsLocal" AND NOT "IsTest"'


@pytest.mark.parametrize("bad", [
    SHIPMENTS_CANDIDATE.replace('INCLUDE ("BuyerId", "CarrierId")', 'INCLUDE ("BuyerId", "StoreId")'),
    SHIPMENTS_CANDIDATE.replace('INCLUDE ("BuyerId", "CarrierId")', 'INCLUDE ("BuyerId", "BuyerId")'),
    SHIPMENTS_CANDIDATE.replace('INCLUDE ("BuyerId", "CarrierId")', "INCLUDE ()"),
    SHIPMENTS_CANDIDATE.replace('INCLUDE ("BuyerId", "CarrierId")', 'INCLUDE (lower("BuyerId"))'),
    SHIPMENTS_CANDIDATE.replace(' WHERE', ' INCLUDE ("Body") WHERE'),
    SHIPMENTS_CANDIDATE.replace('INCLUDE', 'include'),
])
def test_split_candidate_refuses_any_other_include_form(bad):
    with pytest.raises(UnsafeQueryError):
        split_candidate(bad)


def test_an_index_with_a_superset_of_the_include_columns_is_equivalent():
    keys = ["StoreId", "RegionId", "CreatedAt"]
    predicate = 'NOT "IsBatch" AND NOT "IsLocal" AND NOT "IsTest"'
    wanted = ["BuyerId", "CarrierId"]
    assert same_shape("btree", False, keys, predicate, keys, predicate, ["BuyerId", "CarrierId", "Body"], wanted)
    assert same_shape("btree", False, keys, predicate, keys, predicate, ["BuyerId", "CarrierId"], wanted)
    assert not same_shape("btree", False, keys, predicate, keys, predicate, ["BuyerId"], wanted)
    assert same_shape("btree", False, keys, predicate, keys, predicate, ["BuyerId"], [])


def test_candidate_index_sql_places_include_before_the_predicate():
    assert candidate_index_sql("t", ["a"], "b IS NULL", ["c"]) == (
        "CREATE INDEX CONCURRENTLY t_a_partial ON t (a) INCLUDE (c) WHERE b IS NULL;")


def test_statistics_sql_and_name_limit():
    assert candidate_statistics_sql("sales", "Sales", ["A", "B"]) == (
        'CREATE STATISTICS "Sales_A_B_stats" (dependencies) ON "A", "B" FROM "sales"."Sales";')
    long = statistics_name("T" * 40, ["Column" + str(i) * 10 for i in range(4)])
    assert len(long) <= 63
    assert split_statistics(candidate_statistics_sql("public", "T" * 40, ["Column" + "x" * 30, "Other" + "y" * 30]))


@pytest.mark.parametrize("bad", [
    CALLS_STATISTICS.replace("(dependencies)", "(ndistinct)"),
    CALLS_STATISTICS.replace("(dependencies) ", ""),
    CALLS_STATISTICS.replace(";", "; DROP TABLE x;"),
    CALLS_STATISTICS.replace('"Sales_StoreId_RegionId_UserId_stats"', '"evil"'),
    CALLS_STATISTICS.replace(', "RegionId", "UserId"', ""),
    CALLS_STATISTICS.replace('"RegionId"', '"StoreId"'),
    CALLS_STATISTICS.replace('"StoreId",', '(lower("StoreId")),'),
    CALLS_STATISTICS.replace('"public"."Sales"', '"Sales"'),
    CALLS_STATISTICS + "\n",
    "/* x */ " + CALLS_STATISTICS,
])
def test_split_statistics_refuses_anything_but_the_generated_text(bad):
    with pytest.raises(UnsafeQueryError):
        split_statistics(bad)


def test_extended_stats_parses_kinds_and_columns():
    from fakes import FakeSource

    rows = [{"schema": "public", "table_name": "Sales", "name": "s1", "kinds": "{d,f}",
             "columns": '["StoreId", "RegionId"]'}]
    found = extended_stats(FakeSource({"extended_stats": rows}, []), ["Sales"])
    assert found == [ExtendedStat("public", "Sales", "s1", ["StoreId", "RegionId"], ["d", "f"])]


def test_index_rows_without_include_columns_still_load():
    row = index_row(1, 1, "t", "ix", ["a"])
    assert "include_columns" not in row


def test_the_trial_and_hypopg_build_the_include_form():
    from mirqab import hypothetical as H
    from mirqab import trial as T

    text = T.parse_candidate(SHIPMENTS_CANDIDATE).statement("mirqab_trial_00000000", "public").as_string(None)
    assert text == ('CREATE INDEX CONCURRENTLY "mirqab_trial_00000000" ON "public"."ShipmentEvents" ("StoreId", '
                    '"RegionId", "CreatedAt") INCLUDE ("BuyerId", "CarrierId") WHERE NOT "IsBatch" AND NOT '
                    '"IsLocal" AND NOT "IsTest"')
    T.check_trial_write(text)
    assert f"$mirqab${SHIPMENTS_CANDIDATE}$mirqab$" in H.create_sql("public", SHIPMENTS_CANDIDATE)


def test_trial_equivalence_needs_the_include_columns():
    from fakes import existing_index_row

    from mirqab import trial as T

    candidate = T.parse_candidate(SHIPMENTS_CANDIDATE)
    keys = ["StoreId", "RegionId", "CreatedAt"]
    predicate = '((NOT "IsLocal") AND (NOT "IsBatch") AND (NOT "IsTest"))'
    wider = existing_index_row("ix_wide", keys, predicate, include=["BuyerId", "CarrierId", "Body"])
    narrow = existing_index_row("ix_narrow", keys, predicate, include=["BuyerId"])
    assert T.equivalent_index([narrow], candidate) is None
    assert T.equivalent_index([narrow, wider], candidate) == "ix_wide"


def test_followup_equivalence_needs_the_include_columns():
    from mirqab.followups import equivalent_index, stored_indexes

    keys = ["StoreId", "RegionId", "CreatedAt"]
    predicate = '((NOT "IsLocal") AND (NOT "IsBatch") AND (NOT "IsTest"))'
    ix = index_info(1, 1, "ShipmentEvents", "ix", keys, predicate=predicate)
    parts = split_candidate(SHIPMENTS_CANDIDATE)
    assert equivalent_index(stored_indexes([ix]), parts) is None
    ix.include = ["CarrierId", "BuyerId"]
    assert equivalent_index(stored_indexes([ix]), parts).name == "ix"


# --- index usage window ----------------------------------------------------------------------------------


def test_usage_window_since_reset_lower_bound_or_unknown():
    from datetime import datetime, timedelta

    from mirqab.analyze.indexes import usage_window
    from mirqab.models import USAGE_LOWER_BOUND, USAGE_SINCE_RESET, USAGE_UNKNOWN
    from mirqab.report_markdown import usage_window_text

    now = datetime(2026, 11, 27, tzinfo=UTC)
    oldest = datetime(2026, 9, 21, tzinfo=UTC)
    ixs = [index_info(1, 1, "t", "a", ["a"], last_scan=oldest), index_info(2, 1, "t", "b", ["b"]),
           index_info(3, 1, "t", "c", ["c"], last_scan=now - timedelta(days=1))]
    w = usage_window(ixs, None, now, True)
    assert (w.kind, w.since, round(w.days)) == (USAGE_LOWER_BOUND, oldest, 67)
    assert usage_window_text(w).startswith("Index usage counts cover at least 67 days (since 2026-09-21")
    reset = now - timedelta(days=12)
    w = usage_window(ixs, reset, now, True)
    assert (w.kind, round(w.days)) == (USAGE_SINCE_RESET, 12)
    assert "since the index usage statistics (pg_stat_database) were reset on" in usage_window_text(w)
    assert "treat the unused list as provisional" in usage_window_text(w, 30)
    assert "provisional" not in usage_window_text(usage_window(ixs, now - timedelta(days=40), now, True), 30)
    assert usage_window(ixs, None, now, False).kind == USAGE_UNKNOWN
    assert usage_window([], None, now, True).kind == USAGE_UNKNOWN
