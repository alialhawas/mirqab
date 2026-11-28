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

WHATSAPP = ('SELECT w."ContactId", w."ProviderId" FROM "WhatsAppMessages" AS w WHERE w."WorkspaceId" = $1 '
            'AND w."ChannelId" = $2 AND w."CreationTime" >= $3 AND NOT w."FromMe" AND NOT w."IsGroupMessage" '
            'AND NOT w."IsTest"')
WHATSAPP_TYPES = {("WhatsAppMessages", c): t for c, t in (
    ("Id", "uuid"), ("WorkspaceId", "uuid"), ("ChannelId", "uuid"), ("ContactId", "uuid"),
    ("ProviderId", "character varying(64)"), ("CreationTime", "timestamp with time zone"), ("FromMe", "boolean"),
    ("IsGroupMessage", "boolean"), ("IsTest", "boolean"), ("Body", "text"))}
WHATSAPP_INDEX = "IX_WhatsAppMessages_InboundLookup"
WHATSAPP_CANDIDATE = ('CREATE INDEX CONCURRENTLY "WhatsAppMessages_WorkspaceId_ChannelId_CreationTime_partial" ON '
                      '"WhatsAppMessages" ("WorkspaceId", "ChannelId", "CreationTime") INCLUDE ("ContactId", '
                      '"ProviderId") WHERE NOT "FromMe" AND NOT "IsGroupMessage" AND NOT "IsTest";')
WHATSAPP_STATISTICS = ('CREATE STATISTICS "WhatsAppMessages_WorkspaceId_ChannelId_stats" (dependencies) ON '
                       '"WorkspaceId", "ChannelId" FROM "public"."WhatsAppMessages";')

SUGGESTIONS = ('SELECT c."Id", c."ContactId", c."CreationTime" FROM "CallContactSuggestions" AS c '
               'INNER JOIN "Calls" AS c0 ON c."CallId" = c0."Id" WHERE c."WorkspaceId" = $1 '
               'AND c0."WorkspaceId" = $1 AND c0."ChannelId" = $2 AND c0."UserId" = $3 AND c."Status" = $4 '
               'ORDER BY c."CreationTime" DESC, c."Id" DESC LIMIT 20')
SUGGESTION_TYPES = {
    **{("CallContactSuggestions", c): "uuid" for c in ("Id", "WorkspaceId", "CallId", "ContactId")},
    ("CallContactSuggestions", "Status"): "text",
    ("CallContactSuggestions", "CreationTime"): "timestamp with time zone",
    **{("Calls", c): "uuid" for c in ("Id", "WorkspaceId", "ChannelId", "UserId")},
}
CALLS_STATISTICS = ('CREATE STATISTICS "Calls_WorkspaceId_ChannelId_UserId_stats" (dependencies) ON "WorkspaceId", '
                    '"ChannelId", "UserId" FROM "public"."Calls";')


def whatsapp(stats=None, types=WHATSAPP_TYPES, **index_kw):
    tables = TableIndex([TableInfo(**table_row(1, "WhatsAppMessages", 40_000_000))])
    ix = index_info(1, 1, "WhatsAppMessages", WHATSAPP_INDEX, ["WorkspaceId", "ChannelId", "ContactId", "CreationTime"],
                    predicate='(NOT "FromMe")', **index_kw)
    plan = PlanResult(plan=normalize_plan(plan_fixture("whatsapp_inbound_lookup.json")), method=PLACEHOLDER_PLAN)
    s = stmt(WHATSAPP, 30_000, 12.0, 4_200, rows_per_call=3)
    return diagnose(s, "SELECT", plan, tables, SETTINGS, {ix.name: ix}, types, stats)


def suggestions(stats):
    tables = TableIndex([TableInfo(**table_row(1, "CallContactSuggestions", 6_000_000)),
                         TableInfo(**table_row(2, "Calls", 9_000_000))])
    found = [index_info(1, 1, "CallContactSuggestions", "IX_CallContactSuggestions_CallId", ["CallId"],
                        unique=True),
             index_info(2, 2, "Calls", "IX_Calls_WorkspaceId_ChannelId_UserId",
                        ["WorkspaceId", "ChannelId", "UserId"])]
    plan = PlanResult(plan=normalize_plan(plan_fixture("call_contact_suggestions_join.json")),
                      method=PLACEHOLDER_PLAN)
    s = stmt(SUGGESTIONS, 8_000, 90.0, 24_000, rows_per_call=20)
    return diagnose(s, "SELECT", plan, tables, SETTINGS, {ix.name: ix for ix in found}, SUGGESTION_TYPES, stats)


def suggestion_stats(extended=()):
    def col(table, column, n_distinct, top):
        return (table, column), ColumnStat("public", table, column, 0.0, n_distinct, top)

    return PlannerStats(dict([col("CallContactSuggestions", "Status", 3, 0.589),
                              col("CallContactSuggestions", "WorkspaceId", 900, 0.04),
                              col("Calls", "WorkspaceId", 900, 0.04), col("Calls", "ChannelId", 40, 0.08),
                              col("Calls", "UserId", 12_000, 0.002)]), list(extended))


def test_whatsapp_candidate_orders_equality_then_range_with_include_and_full_predicate():
    d = whatsapp(PlannerStats(extended=[]))
    assert d.code == "index_then_filter"
    assert d.candidate_index == WHATSAPP_CANDIDATE
    assert ("The range on CreationTime cannot narrow the scan because ContactId comes before it in "
            f"{WHATSAPP_INDEX}, and the statement has no condition on ContactId.") in d.explanation
    assert "The candidate includes ContactId and ProviderId" in d.explanation


def test_whatsapp_suggests_dependencies_statistics_with_the_planner_estimate():
    d = whatsapp(PlannerStats(extended=[]))
    assert d.statistics is not None
    assert d.statistics.sql == WHATSAPP_STATISTICS
    assert d.statistics.columns == ["WorkspaceId", "ChannelId"] and d.statistics.estimated_rows == 3
    assert ("The planner estimates 3 rows from WhatsAppMessages for WorkspaceId and ChannelId together."
            in d.explanation)
    assert "Mirqab cannot see the real count on production; the staging trial measures it." in d.explanation


@pytest.mark.parametrize("kinds", [["f"], ["d"], ["d", "f", "m"]])
def test_existing_dependencies_or_ndistinct_statistics_cover_the_columns(kinds):
    covered = ExtendedStat("public", "WhatsAppMessages", "s1", ["ChannelId", "WorkspaceId", "ContactId"], kinds)
    assert whatsapp(PlannerStats(extended=[covered])).statistics is None


def test_mcv_only_or_partial_statistics_do_not_cover():
    mcv = ExtendedStat("public", "WhatsAppMessages", "s1", ["WorkspaceId", "ChannelId"], ["m"])
    part = ExtendedStat("public", "WhatsAppMessages", "s2", ["WorkspaceId", "ContactId"], ["f"])
    assert whatsapp(PlannerStats(extended=[mcv, part])).statistics.sql == WHATSAPP_STATISTICS


def test_no_statistics_candidate_when_extended_statistics_could_not_be_read():
    assert whatsapp(PlannerStats()).statistics is None
    assert whatsapp(None).statistics is None


def test_include_is_left_out_when_a_type_is_wide_or_unknown():
    wide = {**WHATSAPP_TYPES, ("WhatsAppMessages", "ProviderId"): "text"}
    assert " INCLUDE " not in whatsapp(types=wide).candidate_index
    unknown = {k: v for k, v in WHATSAPP_TYPES.items() if k[1] != "ProviderId"}
    assert " INCLUDE " not in whatsapp(types=unknown).candidate_index
    assert whatsapp(types=None).candidate_index == WHATSAPP_CANDIDATE.replace(
        ' INCLUDE ("ContactId", "ProviderId")', "")


def test_join_names_the_unselective_filter_and_the_selective_outer_column():
    d = suggestions(suggestion_stats())
    assert d.code == "join_then_filter"
    assert "Status does not narrow the rows: its most common value covers 59% of CallContactSuggestions." \
        in d.explanation
    assert ("Options: copy Calls.UserId onto CallContactSuggestions and index (WorkspaceId, UserId, Status, "
            "CreationTime DESC, Id DESC), so one index on CallContactSuggestions finds the rows without the join."
            in d.explanation)
    assert d.statistics is not None and d.statistics.sql == CALLS_STATISTICS
    assert "The planner estimates 2 rows from Calls for WorkspaceId, ChannelId and UserId together." in d.explanation


def test_join_without_a_selective_outer_column_says_so_generically():
    stats = suggestion_stats()
    stats.columns[("Calls", "UserId")] = ColumnStat("public", "Calls", "UserId", 0.0, 50, 0.05)
    d = suggestions(stats)
    assert "Status does not narrow the rows" in d.explanation
    assert ("Options: keep a copy on CallContactSuggestions of the column of Calls that selects the rows, so one "
            "index covers both.") in d.explanation


def test_join_falls_back_to_the_old_sentence_without_stats():
    d = suggestions(PlannerStats())
    assert "does not narrow" not in d.explanation
    assert ("Options: keep a copy of the filtered column on Calls so one index covers both, or rewrite the query to "
            "start from CallContactSuggestions when the filter is selective.") in d.explanation
    assert d.statistics is None


def test_few_distinct_values_also_count_as_unselective():
    stats = suggestion_stats()
    stats.columns[("CallContactSuggestions", "Status")] = ColumnStat("public", "CallContactSuggestions", "Status",
                                                                      0.0, 3, None)
    assert "Status does not narrow the rows: it has only 3 distinct values in CallContactSuggestions." \
        in suggestions(stats).explanation


def test_candidate_sql_with_include_round_trips_through_split_candidate():
    parts = split_candidate(WHATSAPP_CANDIDATE)
    assert parts.columns == ["WorkspaceId", "ChannelId", "CreationTime"]
    assert parts.include == ["ContactId", "ProviderId"]
    assert parts.predicate == 'NOT "FromMe" AND NOT "IsGroupMessage" AND NOT "IsTest"'


@pytest.mark.parametrize("bad", [
    WHATSAPP_CANDIDATE.replace('INCLUDE ("ContactId", "ProviderId")', 'INCLUDE ("ContactId", "WorkspaceId")'),
    WHATSAPP_CANDIDATE.replace('INCLUDE ("ContactId", "ProviderId")', 'INCLUDE ("ContactId", "ContactId")'),
    WHATSAPP_CANDIDATE.replace('INCLUDE ("ContactId", "ProviderId")', "INCLUDE ()"),
    WHATSAPP_CANDIDATE.replace('INCLUDE ("ContactId", "ProviderId")', 'INCLUDE (lower("ContactId"))'),
    WHATSAPP_CANDIDATE.replace(' WHERE', ' INCLUDE ("Body") WHERE'),
    WHATSAPP_CANDIDATE.replace('INCLUDE', 'include'),
])
def test_split_candidate_refuses_any_other_include_form(bad):
    with pytest.raises(UnsafeQueryError):
        split_candidate(bad)


def test_an_index_with_a_superset_of_the_include_columns_is_equivalent():
    keys = ["WorkspaceId", "ChannelId", "CreationTime"]
    predicate = 'NOT "FromMe" AND NOT "IsGroupMessage" AND NOT "IsTest"'
    wanted = ["ContactId", "ProviderId"]
    assert same_shape("btree", False, keys, predicate, keys, predicate, ["ContactId", "ProviderId", "Body"], wanted)
    assert same_shape("btree", False, keys, predicate, keys, predicate, ["ContactId", "ProviderId"], wanted)
    assert not same_shape("btree", False, keys, predicate, keys, predicate, ["ContactId"], wanted)
    assert same_shape("btree", False, keys, predicate, keys, predicate, ["ContactId"], [])


def test_candidate_index_sql_places_include_before_the_predicate():
    assert candidate_index_sql("t", ["a"], "b IS NULL", ["c"]) == (
        "CREATE INDEX CONCURRENTLY t_a_partial ON t (a) INCLUDE (c) WHERE b IS NULL;")


def test_statistics_sql_and_name_limit():
    assert candidate_statistics_sql("sales", "Calls", ["A", "B"]) == (
        'CREATE STATISTICS "Calls_A_B_stats" (dependencies) ON "A", "B" FROM "sales"."Calls";')
    long = statistics_name("T" * 40, ["Column" + str(i) * 10 for i in range(4)])
    assert len(long) <= 63
    assert split_statistics(candidate_statistics_sql("public", "T" * 40, ["Column" + "x" * 30, "Other" + "y" * 30]))


@pytest.mark.parametrize("bad", [
    CALLS_STATISTICS.replace("(dependencies)", "(ndistinct)"),
    CALLS_STATISTICS.replace("(dependencies) ", ""),
    CALLS_STATISTICS.replace(";", "; DROP TABLE x;"),
    CALLS_STATISTICS.replace('"Calls_WorkspaceId_ChannelId_UserId_stats"', '"evil"'),
    CALLS_STATISTICS.replace(', "ChannelId", "UserId"', ""),
    CALLS_STATISTICS.replace('"ChannelId"', '"WorkspaceId"'),
    CALLS_STATISTICS.replace('"WorkspaceId",', '(lower("WorkspaceId")),'),
    CALLS_STATISTICS.replace('"public"."Calls"', '"Calls"'),
    CALLS_STATISTICS + "\n",
    "/* x */ " + CALLS_STATISTICS,
])
def test_split_statistics_refuses_anything_but_the_generated_text(bad):
    with pytest.raises(UnsafeQueryError):
        split_statistics(bad)


def test_extended_stats_parses_kinds_and_columns():
    from fakes import FakeSource

    rows = [{"schema": "public", "table_name": "Calls", "name": "s1", "kinds": "{d,f}",
             "columns": '["WorkspaceId", "ChannelId"]'}]
    found = extended_stats(FakeSource({"extended_stats": rows}, []), ["Calls"])
    assert found == [ExtendedStat("public", "Calls", "s1", ["WorkspaceId", "ChannelId"], ["d", "f"])]


def test_index_rows_without_include_columns_still_load():
    row = index_row(1, 1, "t", "ix", ["a"])
    assert "include_columns" not in row


def test_the_trial_and_hypopg_build_the_include_form():
    from mirqab import hypothetical as H
    from mirqab import trial as T

    text = T.parse_candidate(WHATSAPP_CANDIDATE).statement("mirqab_trial_00000000", "public").as_string(None)
    assert text == ('CREATE INDEX CONCURRENTLY "mirqab_trial_00000000" ON "public"."WhatsAppMessages" ("WorkspaceId", '
                    '"ChannelId", "CreationTime") INCLUDE ("ContactId", "ProviderId") WHERE NOT "FromMe" AND NOT '
                    '"IsGroupMessage" AND NOT "IsTest"')
    T.check_trial_write(text)
    assert f"$mirqab${WHATSAPP_CANDIDATE}$mirqab$" in H.create_sql("public", WHATSAPP_CANDIDATE)


def test_trial_equivalence_needs_the_include_columns():
    from fakes import existing_index_row

    from mirqab import trial as T

    candidate = T.parse_candidate(WHATSAPP_CANDIDATE)
    keys = ["WorkspaceId", "ChannelId", "CreationTime"]
    predicate = '((NOT "FromMe") AND (NOT "IsGroupMessage") AND (NOT "IsTest"))'
    wider = existing_index_row("ix_wide", keys, predicate, include=["ContactId", "ProviderId", "Body"])
    narrow = existing_index_row("ix_narrow", keys, predicate, include=["ContactId"])
    assert T.equivalent_index([narrow], candidate) is None
    assert T.equivalent_index([narrow, wider], candidate) == "ix_wide"


def test_followup_equivalence_needs_the_include_columns():
    from mirqab.followups import equivalent_index, stored_indexes

    keys = ["WorkspaceId", "ChannelId", "CreationTime"]
    predicate = '((NOT "FromMe") AND (NOT "IsGroupMessage") AND (NOT "IsTest"))'
    ix = index_info(1, 1, "WhatsAppMessages", "ix", keys, predicate=predicate)
    parts = split_candidate(WHATSAPP_CANDIDATE)
    assert equivalent_index(stored_indexes([ix]), parts) is None
    ix.include = ["ProviderId", "ContactId"]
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
