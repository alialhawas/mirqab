import re

import psycopg
import pytest
from fakes import FakeTrialDatabase, demo_source, statistics_plan
from test_trial import ORDERS, ORDERS_INDEX, finding, review_with, trial_cfg

from mirqab import export
from mirqab import trial as T
from mirqab.analyze.plans import candidate_statistics_sql
from mirqab.models import (
    STATS_CONFIRMED,
    STATS_NOT_REPRODUCED,
    STATS_PLAN_UNCHANGED,
    STATS_SMALL_GAIN,
    STATS_UNTESTED,
    StatisticsCandidate,
)
from mirqab.report_markdown import render_markdown
from mirqab.report_slack import render_finding
from mirqab.sources.base import UnsafeQueryError, check_read_only

STATS_SQL = candidate_statistics_sql("public", "orders", ["customer_id", "status"])
BEFORE = statistics_plan("Index Scan", 1, 9_000, 5_200, 210.0)
AFTER = statistics_plan("Seq Scan", 8_500, 9_000, 1_100, 40.0)


def stats_finding(candidate: str | None = None, sql: str = STATS_SQL):
    f = finding(ORDERS, candidate)
    f.statistics = StatisticsCandidate("public", "orders", ["customer_id", "status"], sql, 1.0)
    return f


# --- the write guard -------------------------------------------------------------------------------------


def test_statistics_are_created_in_the_table_schema_and_the_table_analyzed():
    db = FakeTrialDatabase()
    schema, name = db.create_trial_statistics(STATS_SQL)
    assert schema == "public" and re.fullmatch(r"mirqab_trial_[0-9a-f]{8}", name)
    assert db.statistics_created == [f'CREATE STATISTICS "public"."{name}" (dependencies) ON "customer_id", '
                                     '"status" FROM "public"."orders"']
    assert db.tables_analyzed == ['ANALYZE "public"."orders"']
    db.drop_trial_statistics(schema, name, ("public", "orders"))
    assert db.statistics_dropped == [name] and db.statistics == set()
    writes = [s for s in db.statements if s.startswith(("SET default", "CREATE", "DROP", "ANALYZE"))]
    on, off = "SET default_transaction_read_only = on", "SET default_transaction_read_only = off"
    assert writes == [off, db.statistics_created[0], on, off, 'ANALYZE "public"."orders"', on,
                      off, f'DROP STATISTICS IF EXISTS "public"."{name}"', on, off, 'ANALYZE "public"."orders"', on]


BAD_STATISTICS = [
    STATS_SQL.replace("(dependencies)", "(ndistinct)"),
    STATS_SQL.replace(";", "; DROP TABLE orders;"),
    STATS_SQL.replace('"orders_customer_id_status_stats"', '"evil"'),
    STATS_SQL.replace(', "status"', ""),
    STATS_SQL + "\n",
    candidate_statistics_sql("pg_catalog", "pg_class", ["oid", "relname"]),
    ORDERS_INDEX,
    "ANALYZE orders;",
    "",
]


@pytest.mark.parametrize("bad", BAD_STATISTICS)
def test_anything_but_a_statistics_candidate_is_refused(bad):
    db = FakeTrialDatabase()
    with pytest.raises(UnsafeQueryError):
        db.create_trial_statistics(bad)
    assert not any(s.startswith(("CREATE", "DROP", "ANALYZE")) for s in db.statements)


@pytest.mark.parametrize("name", ["orders_stats", "mirqab_trial_ABCDEF12", 'mirqab_trial_12345678"; DROP TABLE x'])
def test_drop_statistics_refuses_other_names(name):
    db = FakeTrialDatabase()
    with pytest.raises(UnsafeQueryError):
        db.drop_trial_statistics("public", name)
    assert db.statements == []


ALLOWED = [
    'CREATE STATISTICS "public"."mirqab_trial_0123abcd" (dependencies) ON "a", "b" FROM "public"."t"',
    'DROP STATISTICS IF EXISTS "public"."mirqab_trial_0123abcd"',
    'ANALYZE "public"."t"',
    'CREATE INDEX CONCURRENTLY "mirqab_trial_0123abcd" ON "public"."t" ("a") INCLUDE ("b") WHERE "c" IS NULL',
]

REFUSED = [
    'CREATE STATISTICS "public"."orders_stats" (dependencies) ON "a", "b" FROM "public"."t"',
    'CREATE STATISTICS "public"."mirqab_trial_0123abcd" (ndistinct) ON "a", "b" FROM "public"."t"',
    'CREATE STATISTICS "public"."mirqab_trial_0123abcd" (dependencies, mcv) ON "a", "b" FROM "public"."t"',
    'CREATE STATISTICS "public"."mirqab_trial_0123abcd" (dependencies) ON "a" FROM "public"."t"',
    'CREATE STATISTICS "public"."mirqab_trial_0123abcd" (dependencies) ON (a + 1), "b" FROM "public"."t"',
    'CREATE STATISTICS "mirqab_trial_0123abcd" (dependencies) ON "a", "b" FROM "public"."t"',
    'CREATE STATISTICS "public"."mirqab_trial_0123abcd" (dependencies) ON "a", "b" FROM "public"."t"; DROP TABLE t',
    'DROP STATISTICS "public"."mirqab_trial_0123abcd"',
    'DROP STATISTICS IF EXISTS "public"."orders_stats"',
    'DROP STATISTICS IF EXISTS "public"."mirqab_trial_0123abcd" CASCADE',
    'ANALYZE',
    'ANALYZE "t"',
    'ANALYZE VERBOSE "public"."t"',
    'ANALYZE "public"."t" ("a")',
    'ANALYZE "public"."t"; DROP TABLE t',
    'VACUUM ANALYZE "public"."t"',
]


@pytest.mark.parametrize("text", ALLOWED)
def test_the_trial_guard_accepts_only_the_trial_shapes(text):
    T.check_trial_write(text)


@pytest.mark.parametrize("text", REFUSED)
def test_the_trial_guard_refuses_unknown_shapes(text):
    db = FakeTrialDatabase()
    with pytest.raises(UnsafeQueryError):
        T.check_trial_write(text)
    with pytest.raises(UnsafeQueryError):
        db._write(psycopg.sql.SQL(text))
    assert db.statements == []


@pytest.mark.parametrize("text", ALLOWED + [STATS_SQL])
def test_the_reviewed_database_guard_refuses_every_trial_write(text):
    with pytest.raises(UnsafeQueryError):
        check_read_only(text)


# --- the flow --------------------------------------------------------------------------------------------


@pytest.fixture
def stats_trial(monkeypatch):
    made: list[FakeTrialDatabase] = []
    options: dict = {}

    def opener(dsn, settings):
        db = FakeTrialDatabase(settings=settings, **options)
        made.append(db)
        return db

    monkeypatch.setattr(T, "open_trial", opener)
    return made, options


def run(stats_trial, *findings, **options):
    made, opts = stats_trial
    opts.update(options)
    review = review_with(*findings)
    summary = T.run_trials(review, trial_cfg(), demo_source())
    return review, summary, made[0]


def test_a_changed_plan_with_half_the_blocks_is_confirmed_and_always_cleaned_up(stats_trial):
    review, summary, db = run(stats_trial, stats_finding(), statistics_plans=(BEFORE, AFTER))
    t = review.findings[0].statistics.trial
    assert t.status == STATS_CONFIRMED and t.tested
    assert (t.estimate_before, t.estimate_after, t.actual_before, t.actual_after) == (1, 8_500, 9_000, 9_000)
    assert t.plan_changed is True
    assert (t.measured_before.blocks, t.measured_after.blocks) == (5_200, 1_100)
    assert t.sample_values and t.missing_samples == []
    assert summary.statistics == 1 and summary.statistics_tested == 1 and summary.candidates == 0
    assert len(db.statistics_created) == 1 and db.statistics == set() and db.closed
    assert db.tables_analyzed == ['ANALYZE "public"."orders"'] * 2
    order = [s.split()[0] for s in db.statements if s.startswith(("CREATE", "DROP", "ANALYZE", "EXPLAIN"))]
    first_create, drop = order.index("CREATE"), order.index("DROP")
    assert order[first_create:first_create + 2] == ["CREATE", "ANALYZE"] and order[drop + 1] == "ANALYZE"


def test_an_unchanged_plan_and_a_small_gain(stats_trial):
    review, _, _ = run(stats_trial, stats_finding(), statistics_plans=(BEFORE, BEFORE))
    assert review.findings[0].statistics.trial.status == STATS_PLAN_UNCHANGED
    slower = statistics_plan("Seq Scan", 8_500, 9_000, 4_000, 150.0)
    made, opts = stats_trial
    made.clear()
    review, _, _ = run(stats_trial, stats_finding(), statistics_plans=(BEFORE, slower))
    assert review.findings[0].statistics.trial.status == STATS_SMALL_GAIN


def test_index_and_statistics_candidates_are_tested_on_the_same_finding(stats_trial):
    review, summary, db = run(stats_trial, stats_finding(ORDERS_INDEX), statistics_plans=(BEFORE, AFTER))
    f = review.findings[0]
    assert f.trial is not None and f.statistics.trial.tested
    assert summary.candidates == 1 and summary.statistics == 1
    assert db.existing == set() and db.statistics == set()


@pytest.mark.parametrize("stage", ["analyze_table", "create_statistics"])
def test_a_failure_still_drops_the_statistics_and_analyzes_again(stats_trial, stage):
    review, summary, db = run(stats_trial, stats_finding(), statistics_plans=(BEFORE, AFTER),
                              fail={stage: RuntimeError(f"{stage} broke")})
    t = review.findings[0].statistics.trial
    assert t.status == STATS_UNTESTED and stage in t.reason
    assert db.statistics == set() and len(db.statistics_dropped) == 1
    assert db.tables_analyzed[-1] == 'ANALYZE "public"."orders"'
    assert summary.statistics_tested == 0


def test_leftover_trial_statistics_are_dropped_first(stats_trial):
    review, summary, db = run(stats_trial, stats_finding(), statistics_plans=(BEFORE, AFTER),
                              stale_statistics=[("public", "mirqab_trial_deadbeef")])
    assert db.statistics_dropped[0] == "mirqab_trial_deadbeef"
    assert "Dropped 1 trial statistics object left by an earlier run." in summary.warnings
    assert db.tables_analyzed.count('ANALYZE "public"."orders"') == 2


def test_untestable_statistics_say_why(stats_trial):
    from fakes import TRIAL_TABLES

    TRIAL_TABLES["orders"]["owns"] = False
    try:
        review, _, db = run(stats_trial, stats_finding(), statistics_plans=(BEFORE, AFTER))
    finally:
        TRIAL_TABLES["orders"]["owns"] = True
    t = review.findings[0].statistics.trial
    assert t.status == STATS_UNTESTED and "does not own" in t.reason
    assert db.statistics_created == []


def test_missing_table_column_or_existing_statistics_are_untested(stats_trial):
    other = candidate_statistics_sql("public", "nope", ["a", "b"])
    review, _, _ = run(stats_trial, stats_finding(sql=other), statistics_plans=(BEFORE, AFTER))
    assert "does not exist on the trial database" in review.findings[0].statistics.trial.reason
    stats_trial[0].clear()
    missing = candidate_statistics_sql("public", "orders", ["customer_id", "ghost"])
    review, _, _ = run(stats_trial, stats_finding(sql=missing), statistics_plans=(BEFORE, AFTER))
    assert "column ghost of orders does not exist" in review.findings[0].statistics.trial.reason
    stats_trial[0].clear()
    existing = [{"schema": "public", "table_name": "orders", "name": "orders_deps", "kinds": "{f}",
                 "columns": '["customer_id", "status"]'}]
    review, _, db = run(stats_trial, stats_finding(), statistics_plans=(BEFORE, AFTER),
                        responses={"extended_stats": existing})
    assert "already has extended statistics orders_deps" in review.findings[0].statistics.trial.reason
    assert db.statistics_created == []


def test_session_problems_mark_statistics_untested(stats_trial):
    review, summary, db = run(stats_trial, stats_finding(), fail={"locked": True})
    assert summary.reason and review.findings[0].statistics.trial.status == STATS_UNTESTED
    assert db.statistics_created == []


def test_the_result_is_rendered_in_markdown_slack_and_json(stats_trial):
    review, _, _ = run(stats_trial, stats_finding(), statistics_plans=(BEFORE, AFTER))
    f = review.findings[0]
    md = render_markdown(review)
    assert STATS_SQL in md and "Statistics tested on staging:" in md
    assert "Consequences: No write cost" in md
    assert "the planner's estimate for orders moves from 1 to 8,500 rows (actual 9,000 rows per loop)" in md
    assert "statistics candidate" in md
    slack = render_finding(f)
    assert "*Statistics candidate*" in slack and "Statistics tested on staging" in slack
    data = export.review_to_dict(review)["findings"][0]["statistics"]
    assert data["sql"] == STATS_SQL and data["columns"] == ["customer_id", "status"]
    assert data["trial"]["status"] == "confirmed"
    assert (data["trial"]["estimate_before"], data["trial"]["estimate_after"]) == (1, 8_500)
    assert data["trial"]["plan_changed"] is True
    assert export.review_to_dict(review)["trial"]["statistics_tested"] == 1


# --- joint sample values ---------------------------------------------------------------------------------


SAMPLE_TYPES = {("orders", "customer_id"): "bigint", ("orders", "status"): "character varying(20)",
                ("orders", "created_at"): "timestamp with time zone",
                **{("CallContactSuggestions", c): "uuid" for c in ("Id", "WorkspaceId", "CallId", "ContactId")},
                ("CallContactSuggestions", "Status"): "text",
                **{("Calls", c): "uuid" for c in ("Id", "WorkspaceId", "ChannelId", "UserId")}}


def test_related_equality_columns_are_sampled_together_from_one_common_row():
    db = FakeTrialDatabase(responses={"trial_joint_sample": [{"v0": "17", "v1": "closed", "n": 40}]})
    s = T.sample_values(db, "SELECT * FROM orders WHERE customer_id = $1 AND status = $2 AND customer_id < $3",
                        SAMPLE_TYPES, 10)
    assert s.values[1] == "CAST('17' AS bigint)" and s.values[2] == "CAST('closed' AS character varying(20))"
    assert s.values[3] == "CAST('3999' AS bigint)"
    assert s.describe() == ("the most common combination of customer_id and status in sampled rows of orders and "
                            "the most common values and histogram bounds on the trial database")
    alone = FakeTrialDatabase(responses={"trial_joint_sample": [{"v0": "17", "v1": "closed", "n": 40}]})
    assert T.sample_values(alone, "SELECT * FROM orders WHERE customer_id = $1 AND status = $2", SAMPLE_TYPES,
                           10).describe() == ("the most common combination of customer_id and status in sampled rows "
                                              "of orders on the trial database")
    [query] = db.joint_samples
    check_read_only(query)
    assert query.startswith("/* mirqab:trial_joint_sample */")
    assert 'FROM "public"."orders" WHERE "customer_id" IS NOT NULL AND "status" IS NOT NULL LIMIT 5000' in query
    assert "GROUP BY 1, 2" in query and "ORDER BY n DESC" in query and query.endswith("LIMIT 1")
    assert query not in db.analyzed


def test_a_parameter_shared_across_tables_keeps_one_value():
    def answer():
        text = db.joint_samples[-1]
        if '"public"."Calls"' in text:
            return [{"v0": "w-1", "v1": "ch-1", "v2": "u-1", "n": 9}]
        assert "\"WorkspaceId\" = CAST('w-1' AS uuid)" in text and '"Status" IS NOT NULL' in text
        return [{"v0": "Pending", "n": 5}]

    db = FakeTrialDatabase(responses={"trial_joint_sample": answer})
    query = ('SELECT c."Id" FROM "CallContactSuggestions" AS c INNER JOIN "Calls" AS c0 ON c."CallId" = c0."Id" '
             'WHERE c."WorkspaceId" = $1 AND c0."WorkspaceId" = $1 AND c0."ChannelId" = $2 AND c0."UserId" = $3 '
             'AND c."Status" = $4')
    s = T.sample_values(db, query, SAMPLE_TYPES, 20)
    assert s.values == {1: "CAST('w-1' AS uuid)", 2: "CAST('ch-1' AS uuid)", 3: "CAST('u-1' AS uuid)",
                        4: "CAST('Pending' AS text)"}
    assert len(db.joint_samples) == 2 and s.missing == []
    assert s.describe().startswith("the most common combination of WorkspaceId, ChannelId and UserId in sampled rows "
                                   "of Calls and the most common combination of WorkspaceId and Status")


@pytest.mark.parametrize("responses, fail", [({"trial_joint_sample": []}, None),
                                             (None, {"trial_joint_sample": T.TrialTimeout("canceled")})])
def test_without_a_joint_row_values_are_chosen_one_by_one_and_the_description_says_so(responses, fail):
    db = FakeTrialDatabase(responses=responses, fail=fail)
    s = T.sample_values(db, "SELECT * FROM orders WHERE customer_id = $1 AND status = $2", SAMPLE_TYPES, 10)
    assert s.values == {1: "CAST('4711' AS bigint)", 2: "CAST('open' AS character varying(20))"}
    assert s.describe().endswith("; no sampled row of orders has customer_id and status all set, so they were "
                                 "chosen one by one")


def test_a_single_equality_column_is_not_sampled_jointly():
    db = FakeTrialDatabase()
    T.sample_values(db, "SELECT * FROM orders WHERE customer_id = $1 AND created_at > $2", SAMPLE_TYPES, 10)
    assert db.joint_samples == []


# --- plan unchanged: was the misestimate there at all? -----------------------------------------------------


def unchanged(estimate, actual, plan_changed=False):
    from mirqab.models import Measurement, StatisticsTrial

    return StatisticsTrial(STATS_UNTESTED, estimate_before=estimate, actual_before=actual, plan_changed=plan_changed,
                           measured_before=Measurement(5_000, 50.0, 3), measured_after=Measurement(4_900, 49.0, 3))


@pytest.mark.parametrize("estimate, actual, status", [
    (844, 899, STATS_NOT_REPRODUCED),
    (500, 1_000, STATS_NOT_REPRODUCED),
    (1_000, 500, STATS_NOT_REPRODUCED),
    (1, 9, STATS_NOT_REPRODUCED),
    (0, 10, STATS_NOT_REPRODUCED),
    (499, 1_000, STATS_PLAN_UNCHANGED),
    (1, 9_000, STATS_PLAN_UNCHANGED),
    (2_400, 3, STATS_NOT_REPRODUCED),
    (2_643, 1, STATS_NOT_REPRODUCED),
    (0, 11, STATS_PLAN_UNCHANGED),
    (None, 900, STATS_PLAN_UNCHANGED),
    (844, None, STATS_PLAN_UNCHANGED),
])
def test_an_unchanged_plan_is_not_reproduced_unless_staging_underestimates(estimate, actual, status):
    assert T.classify_statistics(unchanged(estimate, actual)) == status


def test_a_changed_plan_is_judged_by_blocks_whatever_the_estimate():
    assert T.classify_statistics(unchanged(844, 899, plan_changed=True)) == STATS_SMALL_GAIN


def test_not_reproduced_wording():
    from mirqab.report_markdown import statistics_clause, statistics_result_sentence

    t = unchanged(844, 899)
    t.status, t.estimate_after, t.actual_after = STATS_NOT_REPRODUCED, 899, 899
    c = StatisticsCandidate("public", "Calls", ["WorkspaceId", "ChannelId"], STATS_SQL, 1.0, trial=t)
    assert statistics_result_sentence(c, t) == (
        "Staging does not underestimate this scan (844 estimated, 899 actual rows per loop), so the trial cannot "
        "show whether the statistics help; production estimates 1 row.")
    assert statistics_clause(c) == "Statistics trial: staging does not show the misestimate."
    c.estimated_rows = None
    assert statistics_result_sentence(c, t).endswith("whether the statistics help.")


def test_the_flow_reports_not_reproduced_when_staging_estimates_well(stats_trial):
    well = statistics_plan("Index Scan", 844, 899, 5_200, 21.0)
    review, _, _ = run(stats_trial, stats_finding(), statistics_plans=(well, well))
    t = review.findings[0].statistics.trial
    assert t.status == STATS_NOT_REPRODUCED and t.tested
    assert "Statistics trial: staging does not show the misestimate." in render_markdown(review)
    assert export.review_to_dict(review)["findings"][0]["statistics"]["trial"]["status"] == "not_reproduced"


def test_missing_samples_name_the_columns_and_the_table_without_statistics(stats_trial):
    from fakes import TRIAL_STATS

    stats = [r for r in TRIAL_STATS if r["table_name"] != "orders"]
    review, summary, _ = run(stats_trial, stats_finding(), stats_finding(), responses={"trial_stats": stats})
    t = review.findings[0].statistics.trial
    assert t.status == STATS_UNTESTED and t.unanalyzed_tables == ["orders"]
    assert t.reason == ("no sample value for $1 (orders.customer_id) and $2 (orders.status) in the trial database's "
                        "statistics; orders has no statistics on the trial database, so the estimate cannot be "
                        "compared with the actual rows")
    assert (summary.statistics, summary.statistics_distinct) == (2, 1)
    assert export.review_to_dict(review)["findings"][0]["statistics"]["trial"]["unanalyzed_tables"] == ["orders"]
