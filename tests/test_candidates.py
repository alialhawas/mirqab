from datetime import UTC

import pytest
from fakes import index_row, plan_fixture, table_row
from test_classify import index_info, stmt

from mirqab.analyze.indexmatch import same_shape, split_candidate, split_statistics
from mirqab.analyze.params import ColumnType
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
    return diagnose(s, "SELECT", plan, tables, SETTINGS, {(ix.schema, ix.name): ix}, types, stats)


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
    return diagnose(s, "SELECT", plan, tables, SETTINGS, {(ix.schema, ix.name): ix for ix in found}, SUGGESTION_TYPES,
                    stats)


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


# --- casts on columns ----------------------------------------------------------------------------------------------

ORDER_TYPES = {("orders", c): t for c, t in (
    ("id", "uuid"), ("tenant_id", "uuid"), ("status", "character varying(20)"), ("note", "text"), ("kind", "bigint"),
    ("day", "date"), ("code", "character(3)"), ("created_at", "timestamp with time zone"))}


def scan_orders(filter_, types=ORDER_TYPES, query="SELECT * FROM orders WHERE x = $1", tables=None, **node):
    data = {"Node Type": "Seq Scan", "Relation Name": "orders", "Alias": "orders", "Filter": filter_, "Plan Rows": 5,
            **node}
    found = tables or [TableInfo(**table_row(1, "orders", 2_000_000))]
    indexes = [index_info(1, 1, "orders", "orders_tenant_idx", ["tenant_id"])]
    return diagnose(stmt(query, 1_000, 200.0, 30_000), "SELECT", PlanResult(plan=data), TableIndex(found), SETTINGS,
                    {(ix.schema, ix.name): ix for ix in indexes}, types)


OPAQUE_CASTS = {
    "timestamptz to date": ("((created_at)::date = $1)", ORDER_TYPES),
    "timestamptz to date, a range": ("((created_at)::date >= $1)", ORDER_TYPES),
    "timestamptz to date, type unknown": ("((created_at)::date = $1)", None),
    "uuid to text": ("((id)::text = $1)", ORDER_TYPES),
    "bigint to text to varchar": ("(((kind)::text)::character varying = $1)", ORDER_TYPES),
    "char to text": ("((code)::text = $1)", ORDER_TYPES),
    "varchar cut to a length": ("((status)::character varying(5) = $1)", ORDER_TYPES),
    "a cast compared with another column": ("(day = (created_at)::date)", ORDER_TYPES),
    "a function": ("(lower(note) = $1)", ORDER_TYPES),
}
USABLE_CASTS = {
    "varchar to text, a constant": ("((status)::text = 'open'::text)", ORDER_TYPES, "(status) WHERE status = 'open';"),
    "varchar to text, a parameter": ("((status)::text = $1)", ORDER_TYPES, "(status);"),
    "text to varchar": ("((note)::character varying = $1)", ORDER_TYPES, "(note);"),
    "own type": ("((created_at)::timestamp with time zone >= $1)", ORDER_TYPES, "(created_at);"),
    "to text, type unknown": ("((status)::text = $1)", None, "(status);"),
    "beside a cast that hides its column": ("((tenant_id = $1) AND ((created_at)::date = $2))", ORDER_TYPES,
                                            "(tenant_id);"),
}


@pytest.mark.parametrize("filter_, types", OPAQUE_CASTS.values(), ids=OPAQUE_CASTS)
def test_a_cast_that_a_plain_index_cannot_serve_gives_no_candidate(filter_, types):
    d = scan_orders(filter_, types)
    assert (d.code, d.candidate_index, d.candidate_scan) == ("seq_scan_big_table", None, None)
    assert "expression index" in d.explanation and "is the likely fix" not in d.explanation


@pytest.mark.parametrize("filter_, types, target", USABLE_CASTS.values(), ids=USABLE_CASTS)
def test_a_cast_that_keeps_the_index_usable_keeps_the_candidate(filter_, types, target):
    assert scan_orders(filter_, types).candidate_index.endswith(f" ON orders {target}")


@pytest.mark.parametrize("filter_, candidate", [
    ("((created_at)::date = $2)", None),
    ("(created_at >= $2)", "CREATE INDEX CONCURRENTLY orders_tenant_id_created_at_idx "
                           "ON orders (tenant_id, created_at);"),
])
def test_a_filter_with_a_cast_does_not_suggest_the_index_already_used(filter_, candidate):
    d = scan_orders(filter_, **{"Node Type": "Index Scan", "Index Name": "orders_tenant_idx",
                                "Index Cond": "(tenant_id = $1)"})
    assert (d.code, d.candidate_index) == ("index_then_filter", candidate)
    assert ("expression index" in d.explanation) == (candidate is None)


DOMAIN_TYPES = {**ORDER_TYPES, ("orders", "status"): ColumnType("order_status", "character varying(20)"),
                ("orders", "note"): ColumnType("sales.note", "text"),
                ("orders", "kind"): ColumnType("kind_id", "bigint"),
                ("orders", "code"): ColumnType("code3", "character(3)"), ("orders", "mood"): "mood",
                ("orders", "feeling"): ColumnType("feeling", "mood")}


@pytest.mark.parametrize("filter_, target", [
    pytest.param("((tenant_id = $1) AND ((status)::text = $2) AND (created_at > $3))",
                 "(tenant_id, status, created_at);", id="over varchar"),
    pytest.param("((note)::text = $1)", "(note);", id="over text"),
    pytest.param("((kind)::bigint = $1)", "(kind);", id="over bigint"),
    pytest.param("((kind)::bigint = 5)", "(kind) WHERE kind = 5;", id="over bigint, a constant"),
    pytest.param("((code)::bpchar = $1)", "(code);", id="over char"),
    pytest.param("((feeling)::mood = $1)", "(feeling);", id="over an enum"),
    pytest.param("((mood)::text = $1)", None, id="an enum as text"),
    pytest.param("((feeling)::text = $1)", None, id="over an enum, as text"),
    pytest.param("((kind)::text = $1)", None, id="over bigint, as text"),
])
def test_a_domain_column_follows_the_cast_rule_of_its_base_type(filter_, target):
    found = scan_orders(filter_, DOMAIN_TYPES).candidate_index
    assert found is None if target is None else found.endswith(f" ON orders {target}")


@pytest.mark.parametrize("type_, included", [
    pytest.param(ColumnType("order_note", "text"), False, id="over text"),
    pytest.param(ColumnType("kind_id", "bigint"), True, id="over bigint"),
])
def test_a_domain_column_is_included_only_when_its_base_type_is_narrow(type_, included):
    d = scan_orders("(tenant_id = $1)", {**ORDER_TYPES, ("orders", "note"): type_},
                    query="SELECT note FROM orders WHERE tenant_id = $1")
    assert (" INCLUDE (note)" in d.candidate_index) == included


LIMITED_FILTERS = {
    "every condition is a key column": ("((tenant_id = $1) AND (created_at >= $2))", 5.0),
    "a list of values": ("(tenant_id = ANY ($1))", 5.0),
    "both ends of the range": ("((created_at >= $1) AND (created_at < $2))", 5.0),
    "the rest is the partial-index condition": ("((tenant_id = $1) AND ((status)::text = 'open'::text))", 5.0),
    "a pattern": ("((tenant_id = $1) AND (note ~~ $2))", None),
    "a cast that hides its column": ("((tenant_id = $1) AND ((created_at)::date = $2))", None),
    "a second range column": ("((tenant_id = $1) AND (created_at >= $2) AND (kind > $3))", None),
    "an OR": ("((tenant_id = $1) AND ((kind = $2) OR (id = $3)))", None),
    "a second column in the same condition": ("((tenant_id = $1) AND (kind = length(note)))", None),
}


@pytest.mark.parametrize("filter_, cap", LIMITED_FILTERS.values(), ids=LIMITED_FILTERS)
def test_a_limit_caps_the_rows_only_when_the_candidate_serves_every_condition(filter_, cap):
    scan = {"Node Type": "Seq Scan", "Relation Name": "orders", "Alias": "orders", "Filter": filter_,
            "Plan Rows": 900, "Parent Relationship": "Outer"}
    d = scan_orders(None, **{"Node Type": "Limit", "Relation Name": None, "Plan Rows": 5, "Plans": [scan]})
    assert d.candidate_index is not None and d.candidate_scan.row_cap == cap


@pytest.mark.parametrize("filter_, cap", [("(created_at >= $2)", 5.0), ("(note ~~ $2)", None)])
def test_a_limit_above_an_index_scan_with_a_filter_the_candidate_does_not_serve_caps_nothing(filter_, cap):
    scan = {"Node Type": "Index Scan", "Relation Name": "orders", "Alias": "orders", "Index Name": "orders_tenant_idx",
            "Index Cond": "(tenant_id = $1)", "Filter": filter_, "Plan Rows": 900, "Parent Relationship": "Outer"}
    d = scan_orders(None, **{"Node Type": "Limit", "Relation Name": None, "Plan Rows": 5, "Plans": [scan]})
    assert d.code == "index_then_filter" and d.candidate_scan.row_cap == cap


# --- one table name in two schemas ---------------------------------------------------------------------------------

ARCHIVE_ORDERS = TableInfo(**table_row(1, "orders", 500_000, schema="archive"))
PUBLIC_ORDERS = TableInfo(**table_row(2, "orders", 2_000_000))
BACKUP_ORDERS = TableInfo(**table_row(3, "orders", 10, schema="backup"))
REF_INDEX = "CREATE INDEX CONCURRENTLY orders_customer_ref_idx ON {} (customer_ref);"


SCHEMA_CASES = {
    "qualified": ("archive.orders", [ARCHIVE_ORDERS, PUBLIC_ORDERS], "archive.orders", None),
    "qualified with public": ("public.orders", [ARCHIVE_ORDERS, PUBLIC_ORDERS], "orders", None),
    "only in another schema": ("orders", [ARCHIVE_ORDERS], "archive.orders", None),
    "not qualified": ("orders", [ARCHIVE_ORDERS, PUBLIC_ORDERS], "orders", None),
    "not qualified, a small copy elsewhere": ("orders", [BACKUP_ORDERS, PUBLIC_ORDERS], "orders", None),
    "not qualified, none in public": ("orders", [BACKUP_ORDERS, ARCHIVE_ORDERS], None, "archive, backup"),
    "in both schemas": ("archive.orders a JOIN public.orders", [ARCHIVE_ORDERS, PUBLIC_ORDERS], None,
                        "archive, public"),
    "in both schemas, one not qualified": ("archive.orders a JOIN orders", [ARCHIVE_ORDERS, PUBLIC_ORDERS], None,
                                           "archive, public"),
    "public twice": ("public.orders a JOIN orders", [ARCHIVE_ORDERS, PUBLIC_ORDERS], "orders", None),
}


@pytest.mark.parametrize("name, tables, target, ambiguous", SCHEMA_CASES.values(), ids=SCHEMA_CASES)
def test_the_statement_decides_which_schema_the_table_is_in(name, tables, target, ambiguous):
    d = scan_orders("(customer_ref = $1)", query=f"SELECT * FROM {name} WHERE customer_ref = $1", tables=tables)
    assert d.code == "seq_scan_big_table"
    assert (d.candidate_table, d.candidate_index) == (target, target and REF_INDEX.format(target))
    assert ("several schemas" in d.explanation) == (target is None)
    assert ambiguous is None or f"several schemas ({ambiguous})" in d.explanation
    assert ("500k rows" in d.explanation) == (target == "archive.orders")


def test_an_index_scan_on_an_ambiguous_table_gives_no_candidate():
    d = scan_orders("(customer_ref = $2)", query="SELECT * FROM orders WHERE tenant_id = $1 AND customer_ref = $2",
                    tables=[ARCHIVE_ORDERS, BACKUP_ORDERS],
                    **{"Node Type": "Index Scan", "Index Name": "orders_tenant_idx", "Index Cond": "(tenant_id = $1)"})
    assert (d.code, d.candidate_table, d.candidate_index) == ("index_then_filter", None, None)
    assert "several schemas (archive, backup)" in d.explanation


def test_the_used_index_is_read_from_the_schema_of_the_scanned_table():
    indexes = [index_info(1, 1, "orders", "orders_ref_idx", ["ref"], schema="archive"),
               index_info(2, 2, "orders", "orders_ref_idx", ["ref"], unique=True)]
    data = {"Node Type": "Index Scan", "Relation Name": "orders", "Alias": "orders", "Index Name": "orders_ref_idx",
            "Index Cond": "(ref = $1)", "Filter": "(customer_ref = $2)", "Plan Rows": 5}
    codes = {}
    for schema in ("archive", "public"):
        s = stmt(f"SELECT * FROM {schema}.orders WHERE ref = $1 AND customer_ref = $2", 1_000, 200.0, 30_000)
        codes[schema] = diagnose(s, "SELECT", PlanResult(plan=data), TableIndex([ARCHIVE_ORDERS, PUBLIC_ORDERS]),
                                 SETTINGS, {(ix.schema, ix.name): ix for ix in indexes}).code
    assert codes == {"archive": "index_then_filter", "public": "heavy_read"}
