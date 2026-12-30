import json
import os
import re
import signal

import psycopg
import pytest
from fakes import TRIAL_STATS, TRIAL_TABLES, FakeTrialDatabase, demo_source, existing_index_row, instance_row
from typer.testing import CliRunner

from mirqab import cli, export, fmt, llm
from mirqab import trial as T
from mirqab.analyze.params import param_uses
from mirqab.analyze.plans import candidate_index_sql
from mirqab.config import Config, TrialSettings, load_config, save_config
from mirqab.models import (
    TRIAL_CONFIRMED,
    TRIAL_NOT_USED,
    TRIAL_SMALL_GAIN,
    TRIAL_UNTESTED,
    Finding,
    IndexInfo,
    Measurement,
    PeriodStatement,
    PlanSummary,
    ProductionFacts,
    Review,
    TableFact,
    TrialResult,
    TrialSummary,
)
from mirqab.report_markdown import analyze_advice, render_markdown, trial_result_sentence
from mirqab.report_slack import render_finding, render_report_details, render_summary
from mirqab.sources.base import UnsafeQueryError

ORDERS = "SELECT * FROM orders WHERE customer_id = $1 AND status = $2"
ORDERS_INDEX = candidate_index_sql("orders", ["customer_id", "status"])
PRESENCE = ('UPDATE "CheckoutSessions" AS u SET "EndReason" = $1, "DisconnectedAt" = $2 '
            'WHERE u."ConnectionId" = $3 AND u."DisconnectedAt" IS NULL')
PRESENCE_INDEX = candidate_index_sql("CheckoutSessions", ["ConnectionId"], '"DisconnectedAt" IS NULL')
TRIAL_DSN = "postgresql://mirqab_trial:stagingSECRET99@staging.internal:5432/staging"


def finding(query: str = ORDERS, candidate: str | None = ORDERS_INDEX, rank: int = 1, rows: float = 2_400_000,
            table: str = "orders") -> Finding:
    stmt = PeriodStatement("app", str(rank), 126_000, 126_000 * 140.0, 126_000, 126_000 * 25_000, 0, 0.0, query, 14)
    return Finding(rank=rank, statement=stmt, kind=query.split()[0].upper(), tables=[table], caller="",
                   share_pct=20.0, diagnosis="seq_scan_big_table", headline="reads a whole big table",
                   explanation="It reads everything.", reason="Scans all ~2.4M rows of orders: 25,000 blocks per call.",
                   candidate_index=candidate, table_facts=[TableFact(table, rows, 900 * 2**20)])


def review_with(*findings: Finding) -> Review:
    from fakes import NOW

    return Review(database="shop", source_name="fake://demo", server_version="17.2", generated_at=NOW, period=None,
                  findings=list(findings))


def trial_cfg(**kw) -> Config:
    return Config(source_type="postgres", postgres_dsn="postgresql://reader:pw@db/shop", trial_dsn=TRIAL_DSN,
                  trial=TrialSettings(confirmed_not_production=True, **kw))


@pytest.fixture
def fake_trial(monkeypatch):
    made: list[FakeTrialDatabase] = []
    options: dict = {}

    def opener(dsn, settings):
        db = FakeTrialDatabase(settings=settings, **options)
        made.append(db)
        return db

    monkeypatch.setattr(T, "open_trial", opener)
    return made, options


# --- configuration ---------------------------------------------------------------------------------------


def test_trial_config_round_trip_env_secret_and_redaction(tmp_path):
    cfg = trial_cfg(runs=5, statement_timeout_ms=10_000, build_timeout_s=120)
    path = save_config(cfg, tmp_path / "c.toml")
    text = path.read_text()
    assert "[trial]" in text and "confirmed_not_production = true" in text and "runs = 5" in text
    assert load_config(path, env={}) == cfg
    env_dsn = "postgresql://other:envSECRET123@staging.internal/staging"
    cfg.trial.confirmed_target = "staging.internal:5432/staging"
    loaded = load_config(save_config(cfg, path), env={"MIRQAB_TRIAL_DSN": env_dsn})
    assert loaded.trial_dsn == env_dsn and loaded.trial_configured()
    assert env_dsn in loaded.secrets() and "envSECRET123" in loaded.secrets()
    assert "stagingSECRET99" not in cli.to_toml(cfg, include_secrets=False)
    defaults = load_config(tmp_path / "missing.toml", env={})
    assert defaults.trial == TrialSettings() and not defaults.trial_configured()
    assert (defaults.trial.runs, defaults.trial.statement_timeout_ms, defaults.trial.build_timeout_s) == (3, 30000, 600)


def test_unconfirmed_trial_is_not_written_and_unknown_keys_fail(tmp_path):
    path = save_config(Config(source_type="postgres", trial_dsn=TRIAL_DSN), tmp_path / "c.toml")
    assert "[trial]" not in path.read_text()
    assert not load_config(path, env={"MIRQAB_TRIAL_DSN": TRIAL_DSN}).trial_configured()
    path.write_text("[trial]\nrun = 3\n")
    with pytest.raises(cli.ConfigError, match="run"):
        load_config(path, env={})


# --- same-instance guard ---------------------------------------------------------------------------------


def test_same_instance_rules():
    a = instance_row()
    assert T.same_instance(a, dict(a))
    assert T.same_instance(a, instance_row(addr=None, port=None))
    assert T.same_instance(a, instance_row(addr="192.168.1.20"))
    assert not T.same_instance(a, instance_row(db="staging"))
    assert not T.same_instance(a, instance_row(started="2026-11-01 00:00:00.000001"))
    clone_a = instance_row(system_identifier="7300000000000000001")
    clone_b = instance_row(system_identifier="7300000000000000001", started="2026-10-02 09:00:00.5")
    assert not T.same_instance(clone_a, clone_b)
    assert not T.same_instance(instance_row(started=None), instance_row(started=None))


def test_compare_instances_refuses_the_reviewed_database_and_warns_on_a_shared_server():
    db = FakeTrialDatabase(responses={"instance": [instance_row()]})
    assert T.compare_instances(demo_source(), db).problem == T.SAME_DATABASE
    db = FakeTrialDatabase(responses={"instance": [instance_row(db="staging")]})
    result = T.compare_instances(demo_source(), db)
    assert result.problem == "" and result.shared_server
    assert "same PostgreSQL server" in result.warnings[0]
    result = T.compare_instances(demo_source(), FakeTrialDatabase())
    assert result.problem == "" and not result.shared_server and result.warnings == []


def test_reviewed_source_error_refuses_the_trial():
    source = demo_source()
    source.responses["instance"] = cli.SourceError("boom")
    assert T.compare_instances(source, FakeTrialDatabase()).problem.startswith("could not compare it")


SYSTEM = "7300000000000000001"


def cluster(system: str | None = SYSTEM, timeline: int | None = 3, lsn: str | None = "16/B374D848") -> dict:
    return {"system_identifier": system, "timeline": timeline, "lsn": lsn}


@pytest.mark.parametrize("standby, trial, allowed", [
    pytest.param(cluster(), cluster(system="7300000000000000002"), True, id="another cluster"),
    pytest.param(cluster(), cluster(system="7300000000000000002", timeline=None, lsn=None), True,
                 id="another cluster, nothing else known"),
    pytest.param(cluster(), cluster(timeline=4, lsn="16/A0000000"), True,
                 id="a promoted copy the standby has replayed past"),
    pytest.param(cluster(), cluster(timeline=4), False, id="newer timeline, at the same position"),
    pytest.param(cluster(), cluster(timeline=4, lsn="17/0"), False,
                 id="newer timeline and ahead: its primary after a failover"),
    pytest.param(cluster(), cluster(timeline=4, lsn=None), False, id="newer timeline, position unknown"),
    pytest.param(cluster(timeline=10), cluster(timeline=9, lsn="17/0"), True, id="older timeline than the standby"),
    pytest.param(cluster(), cluster(lsn="16/B374D847"), True, id="one byte behind the standby"),
    pytest.param(cluster(lsn="100/0"), cluster(lsn="FF/FFFFFFFF"), True, id="behind, where text order is not"),
    pytest.param(cluster(), cluster(), False, id="at the same position"),
    pytest.param(cluster(), cluster(lsn="16/C0000000"), False, id="ahead: its primary"),
    pytest.param(cluster(lsn="FF/0"), cluster(lsn="100/0"), False, id="ahead, where text order is not"),
    pytest.param(cluster(system=None), cluster(), False, id="reviewed identifier unknown"),
    pytest.param(cluster(), cluster(system=None), False, id="trial identifier unknown"),
    pytest.param(cluster(timeline=None), cluster(lsn="1/0"), False, id="timeline unknown"),
    pytest.param(cluster(lsn=None), cluster(), False, id="replay position unknown"),
    pytest.param(cluster(), cluster(lsn="garbage"), False, id="unreadable position"),
    pytest.param(cli.SourceError("permission denied"), cluster(), False, id="reviewed side refuses the query"),
    pytest.param(cluster(), T.TrialError("permission denied"), False, id="trial side refuses the query"),
])
def test_a_reviewed_standby_needs_proof_that_the_trial_is_not_its_primary(fake_trial, standby, trial, allowed):
    made, options = fake_trial
    order = []
    source = demo_source()

    def rows(side, value):
        def answer():
            order.append(side)
            if isinstance(value, Exception):
                raise value
            return [value]
        return answer

    source.responses["instance"] = [instance_row(in_recovery=True)]
    source.responses["standby_position"] = rows("reviewed", standby)
    options["responses"] = {"trial_position": rows("trial", trial)}
    review = review_with(finding())
    summary = T.run_trials(review, trial_cfg(), source)
    assert order in (["reviewed", "trial"], ["reviewed"])
    if allowed:
        assert summary.reason == "" and summary.tested == 1 and len(made[0].created) == 1
    else:
        assert made[0].created == [] and summary.tested == 0
        assert "primary" in summary.reason and review.findings[0].trial.reason == summary.reason


def test_a_reviewed_primary_is_not_asked_for_its_position():
    source, db = demo_source(), FakeTrialDatabase()
    assert T.compare_instances(source, db).problem == ""
    assert not any("position" in q for q in source.queries + db.statements)


# --- what the trial connection accepts -------------------------------------------------------------------


def test_the_trial_session_reads_string_literals_as_the_statement_guard_does():
    db = FakeTrialDatabase()
    db._prepare()
    assert "SET standard_conforming_strings = on" in db.statements


def test_candidate_is_accepted_and_renamed():
    db = FakeTrialDatabase()
    name = db.create_trial_index(PRESENCE_INDEX)
    assert re.fullmatch(r"mirqab_trial_[0-9a-f]{8}", name)
    assert db.created == [f'CREATE INDEX CONCURRENTLY "{name}" ON "public"."CheckoutSessions" ("ConnectionId") '
                          'WHERE "DisconnectedAt" IS NULL']
    db.drop_trial_index(name)
    assert db.dropped == [name]
    assert [s for s in db.statements if s.startswith(("SET default", "CREATE", "DROP"))] == [
        "SET default_transaction_read_only = off", db.created[0], "SET default_transaction_read_only = on",
        "SET default_transaction_read_only = off", f'DROP INDEX CONCURRENTLY IF EXISTS "public"."{name}"',
        "SET default_transaction_read_only = on"]


BAD_CANDIDATES = [
    "DROP TABLE orders;",
    ORDERS_INDEX.replace(";", "; DROP TABLE orders;"),
    ORDERS_INDEX.replace("CONCURRENTLY ", ""),
    ORDERS_INDEX.replace("INDEX", "UNIQUE INDEX"),
    ORDERS_INDEX.replace("(customer_id", "USING gin (customer_id"),
    ORDERS_INDEX.replace("orders_customer_id_status_idx", "evil"),
    ORDERS_INDEX + "\n",
    "CREATE INDEX CONCURRENTLY orders_lower_idx ON orders (lower(status));",
    "/* x */ " + ORDERS_INDEX,
    candidate_index_sql("pg_catalog.pg_class", ["oid"]),
    candidate_index_sql("orders", ["status"], "pg_terminate_backend(1) IS NULL"),
    candidate_index_sql("orders", ["status"], "status = (SELECT 1)"),
    candidate_index_sql("orders", ["status"], "o.status = 'open'"),
    candidate_index_sql("orders", ["status"], "status IN ('a', 'b')"),
    candidate_index_sql("orders", ["status"], "status = 'a'\nDROP TABLE orders"),
    candidate_index_sql("orders", ["status"], "status = U&'\\0441'"),
    candidate_index_sql("orders", ["status"], 'U&"status" = 1'),
    candidate_index_sql("orders", ["status"], "status = U&'d!0061t' UESCAPE '!'"),
    "ALTER TABLE orders ADD COLUMN x int;",
    "",
]


@pytest.mark.parametrize("bad", BAD_CANDIDATES)
def test_anything_but_a_candidate_is_refused(bad):
    db = FakeTrialDatabase()
    with pytest.raises(UnsafeQueryError):
        db.create_trial_index(bad)
    assert db.created == []
    assert not any(s.startswith(("CREATE", "DROP", "ALTER")) for s in db.statements)


def test_a_literal_in_the_predicate_is_quoted_by_psycopg():
    candidate = T.parse_candidate(candidate_index_sql("orders", ["customer_id"], "status = 'o''x'"))
    text = candidate.statement("mirqab_trial_00000000", "public").as_string(None)
    assert text == ('CREATE INDEX CONCURRENTLY "mirqab_trial_00000000" ON "public"."orders" ("customer_id") '
                    "WHERE \"status\" = 'o''x'")


def test_index_on_a_view_or_missing_table_is_refused():
    db = FakeTrialDatabase()
    TRIAL_TABLES["a_view"] = {**TRIAL_TABLES["orders"], "name": "a_view", "relkind": "v"}
    try:
        with pytest.raises(UnsafeQueryError, match="not a table"):
            db.create_trial_index(candidate_index_sql("a_view", ["status"]))
        with pytest.raises(UnsafeQueryError, match="not a table"):
            db.create_trial_index(candidate_index_sql("nope", ["status"]))
    finally:
        del TRIAL_TABLES["a_view"]
    assert db.created == []


@pytest.mark.parametrize("name", ["orders_pkey", "mirqab_trial_", "mirqab_trial_ABCDEF12", "mirqab_trial_1234567",
                                  'mirqab_trial_12345678"; DROP TABLE orders; --', "x.mirqab_trial_12345678"])
def test_drop_refuses_other_names(name):
    db = FakeTrialDatabase()
    with pytest.raises(UnsafeQueryError):
        db.drop_trial_index(name)
    assert not any(s.startswith("DROP") for s in db.statements)


@pytest.mark.parametrize("sql", ["DROP TABLE orders", "UPDATE orders SET status = 'x'", "SELECT 1; DELETE FROM orders",
                                 "CREATE INDEX x ON orders (status)", "SELECT nextval('s')",
                                 "SELECT * FROM orders FOR UPDATE", "EXPLAIN ANALYZE DELETE FROM orders"])
def test_query_refuses_anything_that_writes(sql):
    db = FakeTrialDatabase()
    with pytest.raises(UnsafeQueryError):
        db.query(sql)
    assert db.statements == []


@pytest.mark.parametrize("sql", ["DELETE FROM orders", "SHOW work_mem", "EXPLAIN SELECT 1", "VACUUM orders",
                                 "WITH d AS (DELETE FROM orders RETURNING 1) SELECT * FROM d"])
def test_explain_accepts_only_a_select(sql):
    db = FakeTrialDatabase()
    for analyze in (False, True):
        with pytest.raises(UnsafeQueryError):
            db.explain(sql, analyze=analyze)
    assert db.statements == []


def test_write_path_refuses_anything_but_trial_ddl():
    db = FakeTrialDatabase()
    with pytest.raises(UnsafeQueryError):
        db._write(psycopg.sql.SQL("DROP TABLE orders"))
    with pytest.raises(UnsafeQueryError):
        db._write(psycopg.sql.SQL('DROP INDEX CONCURRENTLY IF EXISTS "public"."orders_pkey"'))
    assert db.statements == []


def test_the_write_allowlist_refuses_a_unicode_escape_inside_a_trial_index():
    text = ('CREATE INDEX CONCURRENTLY "mirqab_trial_00000000" ON "public"."orders" ("status") '
            "WHERE \"status\" = U&'d!0061t' UESCAPE '!'")
    with pytest.raises(UnsafeQueryError, match="Unicode escape"):
        T.check_trial_write(text)
    T.check_trial_write(text.replace("U&'d!0061t' UESCAPE '!'", "'U&''x'''"))


# --- sample values ---------------------------------------------------------------------------------------


TYPES = {("orders", "customer_id"): "bigint", ("orders", "status"): "character varying(20)",
         ("orders", "created_at"): "timestamp with time zone", ("orders", "flag"): "boolean",
         ("CheckoutSessions", "ConnectionId"): "text"}


def samples(sql: str, rows_per_call: float | None = 12.0, stats=None):
    db = FakeTrialDatabase(responses={"trial_stats": stats} if stats is not None else None)
    return T.sample_values(db, sql, TYPES, rows_per_call)


def test_sample_values_for_each_comparison_kind():
    s = samples("SELECT * FROM orders WHERE customer_id = $1 AND status = $2 AND customer_id = ANY($3) "
                "AND status IN ($4) AND customer_id >= $5 AND customer_id < $6 AND $7 LIMIT $8 OFFSET $9")
    assert s.missing == []
    assert s.values == {
        1: "CAST('4711' AS bigint)",
        2: "CAST('open' AS character varying(20))",
        3: "ARRAY[CAST('4711' AS bigint)]",
        4: "CAST('open' AS character varying(20))",
        5: "CAST('3000' AS bigint)",
        6: "CAST('3999' AS bigint)",
        7: "true",
        8: "12",
        9: "0",
    }
    assert s.describe() == ("the most common values and histogram bounds on the trial database; no sampled row of "
                            "orders has customer_id and status all set, so they were chosen one by one")


def test_reversed_comparison_and_between_use_the_matching_bound():
    s = samples("SELECT * FROM orders WHERE $1 > customer_id AND customer_id BETWEEN $2 AND $3")
    assert s.values == {1: "CAST('3999' AS bigint)", 2: "CAST('3000' AS bigint)", 3: "CAST('3999' AS bigint)"}


def test_equality_without_common_values_uses_the_middle_of_the_histogram():
    s = samples('SELECT 1 FROM "CheckoutSessions" AS u WHERE u."ConnectionId" = $1 AND u."DisconnectedAt" IS NULL')
    assert s.values == {1: "CAST('conn-500' AS text)"} and s.from_histogram


def test_only_common_values_are_described_as_such():
    s = samples("SELECT * FROM orders WHERE status = $1")
    assert s.values == {1: "CAST('open' AS character varying(20))"}
    assert s.describe() == "the most common values on the trial database"


def test_values_are_quoted_as_literals():
    stats = [{"schema": "public", "table_name": "orders", "column_name": "status",
              "common_value": "x'); DROP TABLE orders; --", "middle_bound": None, "upper_quarter_bound": None,
              "last_bound": None}]
    s = samples("SELECT * FROM orders WHERE status = $1", stats=stats)
    assert s.values == {1: "CAST('x''); DROP TABLE orders; --' AS character varying(20))"}


def test_parameters_without_a_sample_are_reported():
    s = samples("SELECT * FROM orders WHERE created_at > $1 AND flag = $2 AND lower(status) = $3 AND customer_id = $4",
                stats=[])
    assert s.missing == [1, 2, 3, 4] and s.values == {} and s.describe() == ""
    s = samples("SELECT * FROM orders WHERE created_at > $1 AND customer_id = $2")
    assert s.missing == [1] and 2 in s.values


def test_param_uses_keep_columns_and_kinds():
    uses = param_uses("SELECT * FROM orders o WHERE o.customer_id <= $1 AND $2::bigint = o.customer_id", TYPES)
    assert (uses[1].kind, uses[1].table, uses[1].column) == ("upper", "orders", "customer_id")
    assert (uses[2].kind, uses[2].type_, uses[2].column_type) == ("equal", "BIGINT", "bigint")


# --- classification ---------------------------------------------------------------------------------------


def test_classification():
    m = Measurement
    assert T.classify(False, m(5000, 10, 3), m(10, 1, 3), 100, 1) == TRIAL_NOT_USED
    assert T.classify(True, m(5000, 10, 3), m(2500, 5, 3), 100, 99) == TRIAL_CONFIRMED
    assert T.classify(True, m(5000, 10, 3), m(2600, 5, 3), 100, 1) == TRIAL_SMALL_GAIN
    assert T.classify(True, m(0, 1, 3), m(0, 1, 3), 100, 1) == TRIAL_SMALL_GAIN
    assert T.classify(True, None, None, 100, 50) == TRIAL_CONFIRMED
    assert T.classify(True, None, None, 100, 60) == TRIAL_SMALL_GAIN
    assert T.classify(True, m(runs=3, timed_out=True), m(12, 1, 3), 100, 99) == TRIAL_CONFIRMED
    assert T.classify(True, m(5000, 10, 3), m(runs=3, timed_out=True), 100, 10) == TRIAL_UNTESTED
    assert T.classify(True, m(5000, 10, 3), None, 100, 10) == TRIAL_UNTESTED
    assert T.classify(True, m(runs=3, timed_out=True), m(runs=3, timed_out=True), 100, 10) == TRIAL_UNTESTED
    assert T.classify(True, m(runs=3, timed_out=True), None, 100, 10) == TRIAL_UNTESTED
    assert T.classify(False, m(5000, 10, 3), m(runs=3, timed_out=True), 100, 10) == TRIAL_NOT_USED


def test_rows_the_scan_filters_out_count_as_read_through_the_index(monkeypatch):
    class Filtered(FakeTrialDatabase):
        def _plan(self, analyze):
            rows = super()._plan(analyze)
            if analyze and self.current:
                root = T.build_tree(rows[0]["QUERY PLAN"][0]["Plan"])
                node = next(n for n in root.walk() if n.data.get("Index Name"))
                node.data.update({"Actual Rows": 2.0, "Actual Loops": 3, "Rows Removed by Filter": 498})
            return rows

    monkeypatch.setattr(T, "open_trial", lambda dsn, settings: Filtered(settings=settings))
    review = review_with(finding())
    T.run_trials(review, trial_cfg(), demo_source())
    t = review.findings[0].trial
    assert (t.index_rows, t.index_loops) == (1_500.0, 3.0)


def test_a_statement_that_times_out_with_the_index_is_not_confirmed(monkeypatch):
    class TimesOutWithTheIndex(FakeTrialDatabase):
        def _plan(self, analyze):
            if analyze and self.current:
                raise T.TrialTimeout("canceling statement due to statement timeout", "QueryCanceled")
            return super()._plan(analyze)

    db = TimesOutWithTheIndex()
    monkeypatch.setattr(T, "open_trial", lambda dsn, settings: db)
    review = review_with(finding())
    T.run_trials(review, trial_cfg(), demo_source())
    t = review.findings[0].trial
    assert t.status == TRIAL_UNTESTED and t.measured_before.blocks == 5200 and t.measured_after.timed_out
    assert db.existing == set()
    _, detail, markdown = rendered(t)
    lead = detail.split("*Tested on staging*\n")[1].split("\n")[0]
    assert "with the index" in lead and "time limit" in lead and "cost" not in lead
    assert "Trial: confirmed" not in markdown


# --- a whole trial against the fake database ------------------------------------------------------------------


def test_run_trials_confirms_and_drops_every_index(fake_trial):
    made, _ = fake_trial
    review = review_with(finding(), finding(PRESENCE, PRESENCE_INDEX, 2, 3_100_000, "CheckoutSessions"),
                         finding(candidate=None, rank=3))
    summary = T.run_trials(review, trial_cfg(), demo_source())
    db = made[0]
    assert summary.reason == "" and summary.tested == 2 and summary.candidates == 2
    assert (summary.database, summary.role, summary.host) == ("staging", "mirqab_trial", "staging.internal:5432")
    first = review.findings[0].trial
    assert first.status == TRIAL_CONFIRMED and first.measured
    assert (first.measured_before.blocks, first.measured_after.blocks) == (5200, 24)
    assert first.plan_before.node == "Seq Scan" and first.plan_after.index == "the trial index"
    assert first.index_bytes == 2_200_000 and first.build_seconds is not None
    assert first.trial_rows == 2_000_000 and first.production_rows == 2_400_000
    assert review.findings[2].trial is None
    assert len(db.created) == 2 and db.existing == set() and db.closed
    assert sorted(db.dropped) == sorted(re.search(r'"(mirqab_trial_\w+)"', c).group(1) for c in db.created)
    assert len(db.analyzed) == 2 * 2 * 4
    assert all("SELECT 1 FROM" in a or "SELECT * FROM orders" in a for a in db.analyzed)
    assert not any("UPDATE" in s for s in db.statements)
    order = [s.split()[0] for s in db.statements if s.startswith(("CREATE", "DROP"))]
    assert order == ["CREATE", "DROP", "CREATE", "DROP"]


def test_run_trials_drops_leftovers_first(fake_trial):
    made, options = fake_trial
    options["leftovers"] = ["mirqab_trial_deadbeef"]
    summary = T.run_trials(review_with(finding()), trial_cfg(), demo_source())
    assert made[0].dropped[0] == "mirqab_trial_deadbeef"
    assert summary.warnings == ["Dropped 1 trial index left by an earlier run."]


def test_index_not_used_and_small_gain(fake_trial):
    _, options = fake_trial
    options["use_index"] = False
    review = review_with(finding())
    T.run_trials(review, trial_cfg(), demo_source())
    assert review.findings[0].trial.status == TRIAL_NOT_USED
    options.update(use_index=True, after=(3000, 100.0))
    review = review_with(finding())
    T.run_trials(review, trial_cfg(), demo_source())
    assert review.findings[0].trial.status == TRIAL_SMALL_GAIN


def test_missing_sample_compares_plans_only(fake_trial):
    made, options = fake_trial
    options["responses"] = {"trial_stats": []}
    review = review_with(finding())
    T.run_trials(review, trial_cfg(), demo_source())
    t = review.findings[0].trial
    assert t.status == TRIAL_CONFIRMED and not t.measured and t.missing_samples == [1, 2]
    assert made[0].analyzed == []


def test_untestable_findings_say_why(fake_trial):
    review = review_with(
        finding(candidate=candidate_index_sql("missing_table", ["a"])),
        finding(candidate=candidate_index_sql("orders", ["customer_id", "nope"]), rank=2),
        finding("INSERT INTO orders SELECT * FROM orders WHERE customer_id = $1", rank=3),
        finding("SELECT * FROM orders WHERE customer_id = $1 FOR UPDATE", rank=4),
    )
    summary = T.run_trials(review, trial_cfg(), demo_source())
    reasons = [f.trial.reason for f in review.findings]
    assert all(f.trial.status == TRIAL_UNTESTED for f in review.findings)
    assert reasons[0] == "table missing_table does not exist on the trial database"
    assert reasons[1] == "column nope of orders does not exist on the trial database"
    assert reasons[2] == "a INSERT statement cannot be turned into a SELECT"
    assert reasons[3].startswith("the statement cannot run as a read-only SELECT")
    assert summary.tested == 0 and summary.reason == ""


def test_a_role_without_ownership_is_reported(fake_trial):
    TRIAL_TABLES["orders"]["owns"] = False
    try:
        review = review_with(finding())
        T.run_trials(review, trial_cfg(), demo_source())
    finally:
        TRIAL_TABLES["orders"]["owns"] = True
    assert review.findings[0].trial.reason == "role mirqab_trial does not own orders on the trial database"


@pytest.mark.parametrize("stage", ["analyze_after", "explain_after", "trial_index_size", "create"])
def test_a_failure_does_not_fail_the_run_and_the_index_is_dropped(fake_trial, stage):
    made, options = fake_trial
    options["fail"] = {stage: T.TrialTimeout("canceling statement due to statement timeout", "QueryCanceled")
                       if stage == "create" else T.TrialError(f"{stage} broke", "InternalError")}
    review = review_with(finding(), finding(rank=2))
    summary = T.run_trials(review, trial_cfg(), demo_source())
    db = made[0]
    assert db.existing == set() and db.current is None and db.closed
    assert len(db.dropped) == len(db.created) == 2
    t = review.findings[0].trial
    if stage == "analyze_after":
        assert t.status == TRIAL_UNTESTED
        assert t.reason == "the statement failed on the trial database with the sample values (InternalError)"
    elif stage == "create":
        assert t.reason == "canceling statement due to statement timeout"
    else:
        assert t.reason == f"{stage} broke"
    assert summary.tested == 0 and summary.reason == ""


def test_failure_messages_do_not_carry_sample_values(fake_trial):
    _, options = fake_trial
    options["fail"] = {"analyze_before": T.TrialError('invalid input syntax for type bigint: "4711"',
                                                      "InvalidTextRepresentation")}
    review = review_with(finding())
    T.run_trials(review, trial_cfg(), demo_source())
    assert "4711" not in review.findings[0].trial.reason
    assert "InvalidTextRepresentation" in review.findings[0].trial.reason


@pytest.mark.parametrize("responses, reason", [
    ({"trial_server": [{"version_num": 170002, "version": "17.2", "database": "staging", "role": "r",
                        "in_recovery": True}]}, "standby"),
    ({"instance": [instance_row()]}, T.SAME_DATABASE),
    ({"trial_tables": [{"total": 12, "indexable": 0}]}, "can index none of the 12 user tables"),
])
def test_session_problems_mark_every_finding_and_create_nothing(fake_trial, responses, reason):
    made, options = fake_trial
    options["responses"] = responses
    review = review_with(finding(), finding(rank=2))
    summary = T.run_trials(review, trial_cfg(), demo_source())
    assert reason in summary.reason
    assert all(f.trial.status == TRIAL_UNTESTED and reason in f.trial.reason for f in review.findings)
    assert made[0].created == [] and made[0].closed


def test_another_running_trial_blocks_this_one(fake_trial):
    _, options = fake_trial
    options["fail"] = {"locked": True}
    summary = T.run_trials(review_with(finding()), trial_cfg(), demo_source())
    assert summary.reason == "another Mirqab trial is running on this database"


def test_connection_failure_is_redacted(monkeypatch):
    def refuse(dsn, settings):
        raise T.TrialError(f"could not connect to the trial database: bad password in {dsn}")

    monkeypatch.setattr(T, "open_trial", refuse)
    review = review_with(finding())
    summary = T.run_trials(review, trial_cfg(), demo_source())
    assert "stagingSECRET99" not in summary.reason and "could not connect" in summary.reason
    assert review.findings[0].trial.status == TRIAL_UNTESTED


def test_placeholder_plans_on_older_trial_servers(fake_trial):
    made, options = fake_trial
    options["responses"] = {"trial_server": [{"version_num": 150004, "version": "15.4", "database": "staging",
                                              "role": "mirqab_trial", "in_recovery": False}]}
    review = review_with(finding())
    T.run_trials(review, trial_cfg(), demo_source())
    explains = [s for s in made[0].statements if s.startswith("EXPLAIN") and "ANALYZE" not in s]
    assert explains and all(s.startswith("EXPLAIN (FORMAT JSON) ") and "(SELECT NULL::bigint)" in s
                            for s in explains)
    assert review.findings[0].trial.status == TRIAL_CONFIRMED


# --- reports ------------------------------------------------------------------------------------------------


def result(status: str, **kw) -> TrialResult:
    base = dict(database="staging", trial_rows=2_000_000, production_rows=2_400_000, build_seconds=1.24,
                index_bytes=2_200_000, plan_before=PlanSummary("Seq Scan", None, 7629),
                plan_after=PlanSummary("Index Scan", "the trial index", 8.4, True),
                measured_before=Measurement(5200, 210.0, 3), measured_after=Measurement(24, 0.3, 3),
                sample_values="the most common values on the trial database")
    base.update(kw)
    return TrialResult(status, **base)


def rendered(t: TrialResult) -> tuple[str, str, str]:
    f = finding()
    f.trial = t
    review = review_with(f)
    return render_summary(review), render_finding(f, review), render_markdown(review)


def test_confirmed_rendering():
    summary, detail, markdown = rendered(result(TRIAL_CONFIRMED))
    assert ("• *Problem:* Scans all ~2.4M rows of orders: 25,000 blocks per call.\n• *Change:* add an index on orders "
            "(customer_id, status).\n• *Tests:* Staging: used, and it helps (5,200 → 24 blocks per call).") in summary
    block = detail.split("*Tested on staging*\n")[1].split("\n\n")[0]
    assert block == (
        "• Result: The planner uses the index, and blocks per call fall from 5,200 to 24.\n"
        "• Planner: Seq Scan, cost 7,629 → Index Scan using the trial index, cost 8.4\n"
        "• Measured: 5,200 → 24 blocks per call · 210 ms → 0.3 ms · median of 3 runs with the most common values "
        "on the trial database\n"
        "• Index: built in 1.2 s · 2.1 MB on the trial database")
    assert detail.index("*What to try*") < detail.index("*Tested on staging*") < detail.index("*Statement*")
    assert "Tested on staging:\n\n- Result: The planner uses the index, and blocks per call fall from 5,200 to 24." \
           in markdown
    assert "— Scans all ~2.4M rows of orders: 25,000 blocks per call. Trial: confirmed, 5,200 → 24 blocks." \
           in markdown


def test_small_trial_table_adds_the_size_note():
    _, detail, markdown = rendered(result(TRIAL_CONFIRMED, trial_rows=50_000))
    note = ("The trial table has 50k rows; production has ~2.4M. This shows the index is used, not how much time "
            "production saves.")
    assert f"• {note}" in detail and f"- {note}" in markdown


def test_unmeasured_small_gain_not_used_and_untested_rendering():
    summary, detail, _ = rendered(result(TRIAL_CONFIRMED, measured_before=None, measured_after=None,
                                         missing_samples=[2], sample_values=""))
    assert "• *Tests:* Staging: used, and it helps (estimated cost 7,629 → 8.4)." in summary
    assert "• Result: The planner uses the index, and the estimated cost falls from 7,629 to 8.4." in detail
    assert ("• Measured: not measured: no sample value for $2 in the trial database's statistics, so only the plans "
            "are compared") in detail
    summary, detail, _ = rendered(result(TRIAL_SMALL_GAIN, measured_after=Measurement(3000, 150.0, 3)))
    assert "• *Tests:* Staging: used, small gain (5,200 → 3,000 blocks per call)." in summary
    assert "but blocks per call fall by less than half (5,200 to 3,000)" in detail
    summary, detail, _ = rendered(result(TRIAL_NOT_USED, plan_after=PlanSummary("Seq Scan", None, 7629)))
    assert "• *Tests:* Staging: not used." in summary
    assert "• Result: The planner does not use the index on the trial database." in detail
    summary, detail, markdown = rendered(TrialResult(TRIAL_UNTESTED, reason="table orders does not exist on the "
                                                                            "trial database", database="staging"))
    assert "• *Tests:* Staging: could not test." in summary
    assert detail.split("*Tested on staging*\n")[1].split("\n\n")[0] == (
        "• Result: Could not test: table orders does not exist on the trial database.")
    assert "- Result: Could not test: table orders does not exist on the trial database." in markdown
    for text in (summary,):
        for banned in ("!", "fix", "Fix", "|", "#", "\n "):
            assert banned not in text


def test_timed_out_rendering():
    _, detail, _ = rendered(result(TRIAL_CONFIRMED, measured_before=Measurement(runs=3, timed_out=True)))
    assert "• Result: The planner uses the index. Without it, the statement ran past the time limit." in detail
    assert ("• Measured: without the index, the statement ran past the time limit · with it 24 blocks per call, "
            "0.3 ms · median of 3 runs") in detail


def test_report_details_has_a_staging_trial_line():
    from mirqab.models import TrialSummary

    review = review_with(finding())
    review.trial = TrialSummary("staging", "staging.internal:5432", "mirqab_trial", 3, 2)
    text = render_report_details(review)
    assert "*Staging trial*\n• staging at staging.internal:5432 as mirqab_trial · 2 of 3 candidate indexes tested" \
           in text
    review.trial = TrialSummary(host="staging.internal:5432", reason="skipped in a dry run (add --trial to include it)")
    assert ("*Staging trial*\n• Did not run: skipped in a dry run (add --trial to include it) "
            "(staging.internal:5432)") in render_report_details(review)
    assert "- Staging trial: Did not run" in render_markdown(review)


def test_llm_evidence_has_only_status_and_numbers():
    f = finding()
    f.trial = result(TRIAL_CONFIRMED, reason="secret table detail")
    item = llm.finding_evidence(f)["staging_trial"]
    assert item == {"status": "confirmed", "blocks_per_call_before": 5200.0, "blocks_per_call_after": 24.0,
                    "ms_before": 210.0, "ms_after": 0.3, "estimated_cost_before": 7629.0,
                    "estimated_cost_after": 8.4}
    assert "staging_trial" not in llm.finding_evidence(finding())


# --- command line ---------------------------------------------------------------------------------------


@pytest.fixture
def run_env(tmp_path, monkeypatch, fake_trial):
    config = tmp_path / "config.toml"
    save_config(Config(source_type="postgres", slack_method="bot", slack_channel="C0123", slack_style="full",
                       trial=TrialSettings(confirmed_not_production=True,
                                           confirmed_target="staging.internal:5432/staging")), config)
    monkeypatch.setenv("MIRQAB_POSTGRES_DSN", "postgresql://reader:hunter2hunter2@db.internal:5432/shop")
    monkeypatch.setenv("MIRQAB_SLACK_TOKEN", "xoxb-9999-8888-TOPSECRETTOKEN")
    monkeypatch.setenv("MIRQAB_TRIAL_DSN", TRIAL_DSN)
    monkeypatch.setattr(cli, "make_source", lambda cfg: demo_source())
    made, _ = fake_trial
    return tmp_path, config, made


def flat(text: str) -> str:
    return " ".join(text.split())


def run_args(tmp, config, *extra):
    return ["run", "--config", str(config), "--state", str(tmp / "s.db"), "--output", str(tmp / "r.md"), *extra]


def test_dry_run_skips_the_trial_unless_asked(run_env):
    tmp, config, made = run_env
    result = CliRunner().invoke(cli.app, run_args(tmp, config, "--dry-run"))
    assert result.exit_code == 0, result.output
    assert made == []
    assert "Staging trial skipped in a dry run; add --trial to include it." in result.output
    assert "• Did not run: skipped in a dry run (add --trial to include it)" in result.output
    result = CliRunner().invoke(cli.app, run_args(tmp, config, "--dry-run", "--trial"))
    assert result.exit_code == 0, result.output
    assert len(made) == 1 and made[0].created and made[0].existing == set()
    assert "*Tested on staging*" in result.output
    assert "• *Tests:* Staging: used, and it helps (5,200 → 24 blocks per call)." in result.output
    assert "stagingSECRET99" not in result.output


def test_normal_run_tests_by_default_and_no_trial_turns_it_off(run_env):
    tmp, config, made = run_env
    result = CliRunner().invoke(cli.app, run_args(tmp, config, "--no-slack"))
    assert result.exit_code == 0, result.output
    assert len(made) == 1 and "Tested 2 of 2 candidate indexes on staging." in result.output
    assert "Tested on staging:" in (tmp / "r.md").read_text()
    result = CliRunner().invoke(cli.app, run_args(tmp, config, "--no-slack", "--no-trial"))
    assert result.exit_code == 0 and len(made) == 1
    assert "Staging trial: Did not run: turned off with --no-trial" in (tmp / "r.md").read_text()


def test_trial_errors_never_fail_the_run(run_env, monkeypatch):
    tmp, config, made = run_env

    def broken(dsn, settings):
        raise RuntimeError("connection reset")

    monkeypatch.setattr(T, "open_trial", broken)
    result = CliRunner().invoke(cli.app, run_args(tmp, config, "--dry-run", "--trial"))
    assert result.exit_code == 0, result.output
    assert "Staging trial did not run: connection reset" in result.output
    assert "• *Tests:* Staging: could not test." in result.output


def test_unconfigured_trial_is_silent_unless_asked(run_env, tmp_path):
    tmp, config, made = run_env
    save_config(Config(source_type="postgres", slack_method="bot", slack_channel="C0123"), config)
    result = CliRunner().invoke(cli.app, run_args(tmp, config, "--dry-run"))
    assert result.exit_code == 0 and "Staging trial" not in result.output and made == []
    result = CliRunner().invoke(cli.app, run_args(tmp, config, "--dry-run", "--trial"))
    assert result.exit_code == 0 and "Staging trial skipped: it is not configured." in result.output


def test_check_shows_the_trial_row(run_env, fake_trial):
    tmp, config, _ = run_env
    _, options = fake_trial
    args = ["check", "--config", str(config), "--state", str(tmp / "s.db")]
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    assert ("Staging trial ready: database staging at staging.internal:5432 as mirqab_trial, can index 38 of 40 "
            "tables") in flat(result.output)
    options["responses"] = {"instance": [instance_row()]}
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 0
    assert "problem: the trial database is the database being reviewed" in flat(result.output)
    save_config(Config(source_type="postgres", slack_method="bot", slack_channel="C0123"), config)
    result = CliRunner().invoke(cli.app, args)
    assert re.search(r"Staging trial\s+not configured", result.output)


# --- init -----------------------------------------------------------------------------------------------


@pytest.fixture
def init_env(tmp_path, monkeypatch, fake_trial):
    monkeypatch.setattr(cli, "make_source", lambda cfg: demo_source())
    for var in ("MIRQAB_POSTGRES_DSN", "MIRQAB_SLACK_TOKEN", "MIRQAB_CONFIG", "MIRQAB_TRIAL_DSN"):
        monkeypatch.delenv(var, raising=False)
    made, options = fake_trial
    return tmp_path / "config.toml", made, options


BASE_ANSWERS = ["postgres", "postgresql://reader:hunter2hunter2@db.internal:5432/shop", "", "none", "none"]


def test_init_interactive_trial_step(init_env):
    path, made, _ = init_env
    answers = BASE_ANSWERS + ["y", "", "staging.internal", "5432", "staging", "mirqab_trial", "stagingSECRET99", "y",
                              "14", "y"]
    result = CliRunner().invoke(cli.app, ["init", "--config", str(path)], input="\n".join(answers) + "\n")
    assert result.exit_code == 0, result.output
    out = result.output
    assert "4/5 Staging trial (optional)" in out
    assert "creates one temporary index on that database" in out and "never production" in out
    assert "only a table owner can create an index" in out
    assert "Test suggested indexes on a staging database? [y/N]" in out
    assert "Staging endpoint (host)" in out and "Password or token (hidden)" in out
    assert re.search(r"Separate from the reviewed database\s+yes, a different PostgreSQL server", out)
    assert re.search(r"Tables it can index\s+38 of 40 user tables", out)
    assert ("Mirqab will create and drop temporary indexes on database staging at staging.internal:5432. Confirm "
            "this is not a production database [y/N]") in out
    assert "stagingSECRET99" not in out
    cfg = load_config(path, env={})
    assert cfg.trial_configured()
    assert cfg.trial_dsn == "postgresql://mirqab_trial:stagingSECRET99@staging.internal:5432/staging"
    assert made[0].created == [] and made[0].closed


def test_init_without_confirmation_does_not_save_the_trial(init_env):
    path, _, _ = init_env
    answers = BASE_ANSWERS + ["y", TRIAL_DSN, "n", "14", "y"]
    result = CliRunner().invoke(cli.app, ["init", "--config", str(path)], input="\n".join(answers) + "\n")
    assert result.exit_code == 0, result.output
    assert "The staging trial was not saved." in result.output
    cfg = load_config(path, env={})
    assert not cfg.trial_configured() and cfg.trial_dsn == "" and cfg.source_type == "postgres"


def test_init_refuses_a_trial_role_that_owns_nothing(init_env):
    path, _, options = init_env
    options["responses"] = {"trial_tables": [{"total": 12, "indexable": 0}]}
    answers = BASE_ANSWERS + ["y", TRIAL_DSN, "14", "y"]
    result = CliRunner().invoke(cli.app, ["init", "--config", str(path)], input="\n".join(answers) + "\n")
    assert result.exit_code == 0, result.output
    assert "The staging trial was not saved: role mirqab_trial can index none of the 12 user tables" in flat(
        result.output)
    assert "Confirm this is not a production database" not in result.output
    assert not load_config(path, env={}).trial_configured()


def test_init_refuses_the_reviewed_database_as_trial(init_env):
    path, _, options = init_env
    options["responses"] = {"instance": [instance_row()]}
    answers = BASE_ANSWERS + ["y", TRIAL_DSN, "14", "y"]
    result = CliRunner().invoke(cli.app, ["init", "--config", str(path)], input="\n".join(answers) + "\n")
    assert result.exit_code == 0, result.output
    assert "the trial database is the database being reviewed" in flat(result.output)
    assert not load_config(path, env={}).trial_configured()


def test_init_yes_needs_trial_flag_and_env(init_env, monkeypatch):
    path, made, _ = init_env
    monkeypatch.setenv("MIRQAB_POSTGRES_DSN", "postgresql://reader:hunter2hunter2@db.internal:5432/shop")
    base = ["init", "--yes", "--config", str(path), "--source", "postgres", "--slack-method", "none"]
    result = CliRunner().invoke(cli.app, base + ["--trial"])
    assert result.exit_code == 2 and "--yes --trial needs MIRQAB_TRIAL_DSN" in result.output
    assert not path.exists()
    monkeypatch.setenv("MIRQAB_TRIAL_DSN", TRIAL_DSN)
    result = CliRunner().invoke(cli.app, base)
    assert result.exit_code == 0 and made == []
    assert "Staging trial: not configured." in result.output
    assert not load_config(path, env={}).trial.confirmed_not_production
    result = CliRunner().invoke(cli.app, base + ["--trial"])
    assert result.exit_code == 0, result.output
    assert "Staging trial on: database staging at staging.internal:5432 (confirmed by --trial)." in flat(result.output)
    text = path.read_text()
    assert "confirmed_not_production = true" in text and "stagingSECRET99" not in text
    assert "MIRQAB_TRIAL_DSN is read from the environment" in result.output
    assert load_config(path).trial_configured()
    result = CliRunner().invoke(cli.app, base)
    assert result.exit_code == 0 and "Staging trial: kept as configured." in result.output
    assert load_config(path, env={}).trial.confirmed_not_production
    result = CliRunner().invoke(cli.app, base + ["--no-trial"])
    assert result.exit_code == 0 and "Staging trial: off." in result.output
    assert "[trial]" not in path.read_text() and not load_config(path).trial_configured()


def test_init_yes_trial_with_a_bad_database_saves_the_rest_and_fails(init_env, monkeypatch):
    path, _, options = init_env
    options["responses"] = {"instance": [instance_row()]}
    monkeypatch.setenv("MIRQAB_POSTGRES_DSN", "postgresql://reader:hunter2hunter2@db.internal:5432/shop")
    monkeypatch.setenv("MIRQAB_TRIAL_DSN", TRIAL_DSN)
    result = CliRunner().invoke(cli.app, ["init", "--yes", "--config", str(path), "--source", "postgres",
                                          "--slack-method", "none", "--trial"])
    assert result.exit_code == 1
    assert "the staging trial was not saved: the trial database is the database being reviewed" in flat(result.output)
    cfg = load_config(path, env={})
    assert cfg.source_type == "postgres" and not cfg.trial.confirmed_not_production


def test_schedule_mentions_the_trial_secret(run_env):
    tmp, config, _ = run_env
    result = CliRunner().invoke(cli.app, ["schedule", "--config", str(config)])
    assert "MIRQAB_TRIAL_DSN: ${{ secrets.MIRQAB_TRIAL_DSN }}" in result.output
    assert "stagingSECRET99" not in result.output



def test_init_keeps_a_configured_trial_when_enter_is_pressed(init_env):
    path, _, _ = init_env
    save_config(trial_cfg(), path)
    answers = BASE_ANSWERS + ["", "", "y", "14", "y"]
    result = CliRunner().invoke(cli.app, ["init", "--config", str(path)], input="\n".join(answers) + "\n")
    assert result.exit_code == 0, result.output
    assert "Test suggested indexes on a staging database? [Y/n]" in result.output
    cfg = load_config(path, env={})
    assert cfg.trial_configured() and cfg.trial_dsn == TRIAL_DSN
    answers = BASE_ANSWERS + ["n", "14", "y"]
    result = CliRunner().invoke(cli.app, ["init", "--config", str(path)], input="\n".join(answers) + "\n")
    assert result.exit_code == 0 and "The staging trial is turned off." in result.output
    assert not load_config(path, env={}).trial_configured()


# --- an equivalent index already on the trial database ---------------------------------------------------------


OPEN_INDEX = "IX_CheckoutSessions_ConnectionId_Open"


@pytest.mark.parametrize("ours, theirs", [
    ('"DisconnectedAt" IS NULL', '("DisconnectedAt" IS NULL)'),
    ('"DisconnectedAt"   IS   NULL', '(("DisconnectedAt" IS NULL))'),
    ("status = 'open'", "((status)::text = 'open'::text)"),
    ("status = 'open' AND flag", "(flag AND ((status)::text = 'open'::text))"),
    ('"status" = 5', "(status = 5)"),
    ("x = -1", "(x = '-1'::integer)"),
    ("NOT flag", "(NOT flag)"),
])
def test_predicates_match_after_normalising(ours, theirs):
    assert T.normalize_predicate(ours) == T.normalize_predicate(theirs)


@pytest.mark.parametrize("ours, theirs", [
    ('"DisconnectedAt" IS NULL', '("DisconnectedAt" IS NOT NULL)'),
    ('"Status" = 1', "(status = 1)"),
    ("status = 'open'", "((status)::text = 'closed'::text)"),
    ("status = 'open'", "((status)::text = 'open'::text) OR flag"),
    ('"DisconnectedAt" IS NULL', None),
])
def test_different_predicates_do_not_match(ours, theirs):
    assert T.normalize_predicate(ours) != T.normalize_predicate(theirs)


def test_equivalent_index_needs_same_method_columns_order_and_predicate():
    candidate = T.parse_candidate(PRESENCE_INDEX)
    match = existing_index_row(OPEN_INDEX, ["ConnectionId"], '("DisconnectedAt" IS NULL)')
    assert T.equivalent_index([match], candidate) == OPEN_INDEX
    assert T.equivalent_index([{**match, "default_opclasses": None}], candidate) == OPEN_INDEX
    open_ = '("DisconnectedAt" IS NULL)'
    for other in (existing_index_row("full", ["ConnectionId"]),
                  existing_index_row("hash", ["ConnectionId"], open_, method="hash"),
                  existing_index_row("two", ["ConnectionId", "UserId"], open_),
                  existing_index_row("expr", ["ConnectionId"], open_, expressions=True),
                  existing_index_row("pattern", ["ConnectionId"], open_, default_opclasses=False),
                  existing_index_row("closed", ["ConnectionId"], '("DisconnectedAt" IS NOT NULL)')):
        assert T.equivalent_index([other], candidate) is None
    plain = T.parse_candidate(candidate_index_sql("orders", ["customer_id", "status"]))
    assert T.equivalent_index([existing_index_row("orders_cs", ["customer_id", "status"])], plain) == "orders_cs"
    assert T.equivalent_index([existing_index_row("orders_sc", ["status", "customer_id"])], plain) is None


@pytest.mark.parametrize("columns, options, found", [
    pytest.param(["customer_id", "status"], [0, 0], True, id="default order"),
    pytest.param(["customer_id", "status"], [0, 3], True, id="second column descending"),
    pytest.param(["customer_id", "status"], [3, 3], True, id="both descending"),
    pytest.param(["customer_id", "status"], [0, 1], False, id="second column descending, nulls last"),
    pytest.param(["customer_id", "status"], [2, 0], False, id="nulls first"),
    pytest.param(["customer_id"], [3], True, id="one column reads both ways"),
])
def test_an_index_in_another_sort_order_is_not_the_candidate(columns, options, found):
    row = {**existing_index_row("ix", columns), "sort_options": json.dumps(options)}
    candidate = T.parse_candidate(candidate_index_sql("orders", columns))
    assert T.equivalent_index([row], candidate) == ("ix" if found else None)


def presence_finding() -> Finding:
    return finding(PRESENCE, PRESENCE_INDEX, 2, 3_100_000, "CheckoutSessions")


def test_an_equivalent_existing_index_is_not_built_again(fake_trial):
    made, options = fake_trial
    options["existing_indexes"] = {"CheckoutSessions": [
        existing_index_row("IX_CheckoutSessions_UserId", ["UserId"], equivalent=False),
        existing_index_row(OPEN_INDEX, ["ConnectionId"], '("DisconnectedAt" IS NULL)')]}
    review = review_with(finding(), presence_finding())
    summary = T.run_trials(review, trial_cfg(), demo_source())
    db = made[0]
    assert summary.tested == 2 and summary.reason == ""
    assert len(db.created) == 1 and '"orders"' in db.created[0]
    t = review.findings[1].trial
    assert t.status == T.TRIAL_ALREADY_PRESENT and t.existing_index == OPEN_INDEX and t.existing_used
    assert t.plan_before is None and t.measured_before is None
    assert t.plan_after.index == OPEN_INDEX and t.measured_after.blocks == 24
    assert t.build_seconds is None and t.index_bytes is None
    summary_text, detail, markdown = rendered(t)
    assert "• *Tests:* Staging: already has this index." in summary_text
    block = detail.split("*Tested on staging*\n")[1].split("\n\n")[0]
    assert block == (
        f"• Result: The trial database already has this index under the name {OPEN_INDEX}, so Mirqab did not build "
        "another. The planner uses that index for this statement.\n"
        f"• Planner: Index Scan using {OPEN_INDEX}, cost 8.4\n"
        "• Measured: 24 blocks per call · 0.3 ms · median of 3 runs with the most common values and histogram "
        "bounds on the trial database")
    assert f"- Result: The trial database already has this index under the name {OPEN_INDEX}" in markdown


def test_an_existing_index_the_planner_ignores_is_reported(fake_trial):
    _, options = fake_trial
    options.update(use_index=False, existing_indexes={"CheckoutSessions": [
        existing_index_row(OPEN_INDEX, ["ConnectionId"], '("DisconnectedAt" IS NULL)')]})
    TRIAL_TABLES["CheckoutSessions"]["owns"] = False
    try:
        review = review_with(presence_finding())
        T.run_trials(review, trial_cfg(), demo_source())
    finally:
        TRIAL_TABLES["CheckoutSessions"]["owns"] = True
    t = review.findings[0].trial
    assert t.status == T.TRIAL_ALREADY_PRESENT and t.existing_used is False
    assert t.plan_after.node == "Seq Scan"
    assert trial_result_sentence(t).endswith("The planner does not use that index for this statement.")


def test_a_similar_but_different_index_does_not_stop_the_trial(fake_trial):
    made, options = fake_trial
    options["existing_indexes"] = {"CheckoutSessions": [
        existing_index_row("IX_CheckoutSessions_ConnectionId", ["ConnectionId"], equivalent=False)]}
    review = review_with(presence_finding())
    T.run_trials(review, trial_cfg(), demo_source())
    assert review.findings[0].trial.status == TRIAL_CONFIRMED and len(made[0].created) == 1


# --- wording when the numbers do not fall ------------------------------------------------------------------------


@pytest.mark.parametrize("before, after, sentence, clause", [
    (900, 1200, "The planner uses the index, but blocks per call rise from 900 to 1,200.",
     "Staging: used, no gain (900 → 1,200 blocks per call)."),
    (300, 300, "The planner uses the index, but blocks per call are unchanged (300).",
     "Staging: used, no gain (300 → 300 blocks per call)."),
    (5200, 3000, "The planner uses the index, but blocks per call fall by less than half (5,200 to 3,000).",
     "Staging: used, small gain (5,200 → 3,000 blocks per call)."),
    (1, 2, "The planner uses the index, but the statement is already cheap on the trial database (1 → 2 blocks per "
           "call), so the test cannot show a difference.",
     "Staging: used, but the statement is already cheap there (1 → 2 blocks per call)."),
    (4, 1, "The planner uses the index, but the statement is already cheap on the trial database (4 → 1 block per "
           "call), so the test cannot show a difference.",
     "Staging: used, but the statement is already cheap there (4 → 1 block per call)."),
])
def test_measured_wording_follows_the_numbers(before, after, sentence, clause):
    summary, detail, _ = rendered(result(TRIAL_SMALL_GAIN, measured_before=Measurement(before, 1.0, 3),
                                         measured_after=Measurement(after, 1.0, 3)))
    assert f"• Result: {sentence}" in detail
    assert clause in summary


@pytest.mark.parametrize("before, after, sentence, clause", [
    (100, 120, "The planner uses the index, but the estimated cost rises from 100 to 120.",
     "Staging: used, no gain (estimated cost 100 → 120)."),
    (100, 100, "The planner uses the index, but the estimated cost is unchanged (100).",
     "Staging: used, no gain (estimated cost 100 → 100)."),
    (100, 70, "The planner uses the index, but the estimated cost falls by less than half (100 to 70).",
     "Staging: used, small gain (estimated cost 100 → 70)."),
    (3.2, 4.1, "The planner uses the index, but the statement is already cheap on the trial database (estimated "
               "cost 3.2 → 4.1), so the test cannot show a difference.",
     "Staging: used, but the statement is already cheap there (estimated cost 3.2 → 4.1)."),
])
def test_cost_wording_follows_the_numbers(before, after, sentence, clause):
    t = result(TRIAL_SMALL_GAIN, measured_before=None, measured_after=None, plan_before=PlanSummary("Seq Scan", None,
                                                                                                    before),
               plan_after=PlanSummary("Index Scan", "the trial index", after, True))
    summary, detail, _ = rendered(t)
    assert f"• Result: {sentence}" in detail
    assert clause in summary


def test_tiny_numbers_are_never_confirmed():
    m = Measurement
    assert T.classify(True, m(4, 1, 3), m(1, 1, 3), 100, 99) == TRIAL_SMALL_GAIN
    assert T.classify(True, m(12, 1, 3), m(2, 1, 3), 100, 99) == TRIAL_CONFIRMED
    assert T.classify(True, None, None, 8, 3) == TRIAL_SMALL_GAIN


def test_the_staging_case_one_to_two_blocks(fake_trial):
    _, options = fake_trial
    options.update(before=(1, 0.05), after=(2, 0.06), cost=(8.3, 8.4))
    review = review_with(presence_finding())
    T.run_trials(review, trial_cfg(), demo_source())
    t = review.findings[0].trial
    assert t.status == TRIAL_SMALL_GAIN
    summary, detail, _ = rendered(t)
    assert "Staging: used, but the statement is already cheap there (1 → 2 blocks per call)." in summary
    assert "fall by less than half" not in detail
    assert "• Measured: 1 → 2 blocks per call · 0.05 ms → 0.06 ms" in detail


# --- tables without statistics ---------------------------------------------------------------------------------


def test_a_table_without_statistics_gets_the_analyze_advice(fake_trial):
    made, options = fake_trial
    options["responses"] = {"trial_stats": [r for r in TRIAL_STATS if r["table_name"] != "CheckoutSessions"]}
    review = review_with(presence_finding())
    T.run_trials(review, trial_cfg(), demo_source())
    t = review.findings[0].trial
    assert t.missing_samples == [1] and t.unanalyzed_tables == ["CheckoutSessions"]
    assert t.status == TRIAL_CONFIRMED and not t.measured
    _, detail, markdown = rendered(t)
    advice = ('Table CheckoutSessions has no statistics on the trial database. Run ANALYZE "CheckoutSessions" '
              "there and try again.")
    assert f"• Measured: not measured, so only the plans are compared\n• {advice}" in detail
    assert f"- {advice}" in markdown
    assert not any("ANALYZE" in s and not s.startswith("EXPLAIN") for s in made[0].statements)


def test_an_empty_analysed_table_is_not_called_unanalysed(fake_trial):
    _, options = fake_trial
    options["responses"] = {"trial_stats": [r for r in TRIAL_STATS if r["table_name"] != "CheckoutSessions"]}
    TRIAL_TABLES["CheckoutSessions"]["reltuples"] = 0.0
    try:
        review = review_with(presence_finding())
        T.run_trials(review, trial_cfg(), demo_source())
    finally:
        TRIAL_TABLES["CheckoutSessions"]["reltuples"] = 3_000_000.0
    t = review.findings[0].trial
    assert t.missing_samples == [1] and t.unanalyzed_tables == []
    assert "no sample value for $1" in rendered(t)[1]


def test_analyze_advice_for_several_tables():
    assert analyze_advice(["orders", "Users"]) == ('Tables orders and Users have no statistics on the trial database. '
                                                   'Run ANALYZE "orders", "Users" there and try again.')
    assert analyze_advice([]) == ""


# --- singular and plural ------------------------------------------------------------------------------------


def test_counts_read_correctly():
    assert fmt.change(153, 1, "block") == "153 → 1 block"
    assert fmt.change(1, 2, "block") == "1 → 2 blocks"
    assert fmt.count(1.0, "block per call", "blocks per call") == "1 block per call"
    assert fmt.count(0.5, "block") == "0.5 blocks"
    summary, detail, _ = rendered(result(TRIAL_CONFIRMED, measured_before=Measurement(153, 2.0, 1),
                                         measured_after=Measurement(1, 0.1, 1)))
    assert "Staging: used, and it helps (153 → 1 block per call)." in summary
    assert "• Measured: 153 → 1 block per call · 2 ms → 0.1 ms · median of 1 run with" in detail
    _, detail, _ = rendered(result(TRIAL_CONFIRMED, measured_before=Measurement(runs=3, timed_out=True),
                                   measured_after=Measurement(1, 0.1, 3)))
    assert "with it 1 block per call, 0.1 ms" in detail
    _, detail, _ = rendered(result(TRIAL_CONFIRMED, trial_rows=1, production_rows=2_400_000))
    assert "The trial table has 1 row; production has ~2.4M." in detail


def test_trial_reasons_and_checks_count_correctly(fake_trial):
    _, options = fake_trial
    review = review_with(finding(candidate=candidate_index_sql("orders", ["nope", "gone"])),
                         finding(candidate=candidate_index_sql("orders", ["nope"]), rank=2))
    T.run_trials(review, trial_cfg(), demo_source())
    assert review.findings[0].trial.reason == "columns nope, gone of orders do not exist on the trial database"
    assert review.findings[1].trial.reason == "column nope of orders does not exist on the trial database"
    db = FakeTrialDatabase(responses={"trial_tables": [{"total": 1, "indexable": 0}]})
    check = T.inspect(db, demo_source())
    assert "can index none of the 1 user table;" in check.problem
    db = FakeTrialDatabase(responses={"trial_tables": [{"total": 1, "indexable": 1}]})
    assert ("Tables it can index", "1 of 1 user table") in T.inspect(db, demo_source()).rows


# --- the trial tables' indexes against production's, the build wait, missing samples ----------------------------


def production_indexes(*specs) -> ProductionFacts:
    from fakes import index_row

    rows = [index_row(i, 3, "orders", name, columns, unique=unique)
            for i, (name, columns, unique) in enumerate(specs, start=1)]
    return ProductionFacts(indexes={"orders": [IndexInfo(**{**r, "columns": json.loads(r["columns"]),
                                                             "opclasses": json.loads(r["opclasses"])})
                                               for r in rows]})


def test_staging_indexes_are_compared_with_production_by_definition_not_name(fake_trial):
    _, options = fake_trial
    options["existing_indexes"] = {"orders": [existing_index_row("ix_orders_status", ["status"]),
                                              existing_index_row("orders_pkey_staging", ["id"], equivalent=False)]}
    f = finding()
    f.facts = production_indexes(("orders_pkey", ["id"], True), ("orders_customer_idx", ["customer_id"], False))
    review = review_with(f)
    T.run_trials(review, trial_cfg(), demo_source())
    d = f.trial.schema_difference
    assert (d.tables, d.staging_only, d.production_only, d.plan_uses) == (
        ["orders"], ["ix_orders_status"], ["orders_customer_idx"], ["ix_orders_status"])
    sentence = ("Staging's plan uses ix_orders_status, which production does not have, so staging plans this "
                "statement differently. Indexes on orders: 1 only on staging, 1 only on production.")
    assert f"• Schema: {sentence}" in render_finding(f, review)
    assert f"- Schema: {sentence}" in render_markdown(review)
    from mirqab.export import review_to_dict

    assert review_to_dict(review)["findings"][0]["trial"]["schema_difference"] == {
        "tables": ["orders"], "staging_only": ["ix_orders_status"], "production_only": ["orders_customer_idx"],
        "plan_uses": ["ix_orders_status"], "sentence": sentence}


def test_matching_indexes_or_an_unknown_production_list_give_no_schema_sentence(fake_trial):
    _, options = fake_trial
    options["existing_indexes"] = {"orders": [existing_index_row("orders_pkey_staging", ["id"], equivalent=False)]}
    same, unknown = finding(), finding(rank=2)
    same.facts = production_indexes(("orders_pkey", ["id"], True))
    review = review_with(same, unknown)
    T.run_trials(review, trial_cfg(), demo_source())
    assert same.trial.schema_difference.staging_only == same.trial.schema_difference.production_only == []
    assert "Schema:" not in render_finding(same, review)
    assert unknown.trial.schema_difference is None


def test_index_key_ignores_names_and_compares_other_methods_by_definition():
    btree = T.index_key("btree", False, ["a"], ["b"], '("x" IS NULL)', None)
    assert btree == T.index_key("btree", False, ["a"], ["b"], "x IS NULL", "CREATE INDEX other ON t (a)")
    assert btree != T.index_key("btree", False, ["a"], [], "x IS NULL", None)
    gin = 'CREATE INDEX "ix_one" ON public.t USING gin (tags)'
    assert T.index_key("gin", False, ["tags"], [], None, gin) == \
        T.index_key("gin", False, ["tags"], [], None, gin.replace('"ix_one"', "ix_two"))


def test_index_key_tells_sort_orders_apart():
    def key(columns, options):
        return T.index_key("btree", False, columns, [], None, None, options)

    assert key(["a", "b"], [0, 0]) == key(["a", "b"], []) != key(["a", "b"], [0, 1])
    assert key(["a", "b"], [0, 0]) != key(["a", "b"], [0, 3])
    assert key(["a"], [3]) == key(["a"], [0])


def test_the_driving_scan_is_not_found_by_a_cast_an_index_cannot_serve():
    def scan(filter_, alias, rows):
        return {"Node Type": "Seq Scan", "Relation Name": "orders", "Alias": alias, "Filter": filter_,
                "Plan Rows": rows}

    output = {"Plan": {"Node Type": "Nested Loop", "Plans": [
        scan("(((id)::text = 'x'::text) AND (status = 'open'::text))", "a", 7),
        scan("((id = 5) AND (status = 'open'::text))", "b", 9)]}}
    assert T._rows_of(output, "orders", ["id", "status"], {"id": "uuid", "status": "text"}) == (9.0, None)


def test_waiting_seconds_add_up_the_waiting_phases():
    samples = [(0.0, "initializing"), (0.5, "waiting for writers before build"), (1.0, "waiting for writers before "
               "build"), (1.5, "building index: scanning table"), (2.0, None)]
    assert T.waiting_seconds(samples, 2.2) == pytest.approx(1.0)
    assert T.waiting_seconds([(0.0, "waiting for old snapshots")], 0.4) == pytest.approx(0.4)


def test_the_build_wait_is_reported_and_exported(fake_trial):
    from mirqab.export import review_to_dict
    from mirqab.report_markdown import build_text

    _, options = fake_trial
    options["build_wait"] = 185.0
    f = finding()
    review = review_with(f)
    T.run_trials(review, trial_cfg(), demo_source())
    assert f.trial.build_wait_seconds == 185.0
    assert review_to_dict(review)["findings"][0]["trial"]["build_wait_s"] == 185.0
    assert build_text(187.2, 185.0) == ("built in 187.2 s (185 s of it waiting for other transactions on the trial "
                                        "database to finish)")
    assert build_text(1.2, 0.2) == build_text(1.2, None) == "built in 1.2 s"
    assert "(185 s of it waiting for other transactions on the trial database to finish)" in render_finding(f, review)


def test_build_wait_is_none_when_polling_cannot_connect():
    watch = T.BuildWait("postgresql://nobody@127.0.0.1:1/none", 123, poll=0.01).start()
    assert watch.stop() is None


def test_missing_samples_name_their_columns_and_tables_without_statistics():
    assert fmt.missing_samples([3, 4], {3: "Events.OccurredAtUtc", 4: "Events.OccurredAtUtc"}, ["Events"]) == (
        "no sample value for $3 and $4 (Events.OccurredAtUtc) in the trial database's statistics; Events has no "
        "statistics on the trial database")
    assert fmt.missing_samples([2, 5], {2: "orders.status"}) == (
        "no sample value for $2 (orders.status) and $5 in the trial database's statistics")
    _, detail, _ = rendered(result(TRIAL_CONFIRMED, measured_before=None, measured_after=None, missing_samples=[2],
                                   missing_columns={2: "orders.status"}, sample_values=""))
    assert ("• Measured: not measured: no sample value for $2 (orders.status) in the trial database's statistics, so "
            "only the plans are compared") in detail


def test_the_summary_counts_distinct_statistics_candidates():
    from mirqab.report_markdown import trial_summary_text

    summary = TrialSummary(database="staging", host="h", candidates=2, tested=2, statistics=6, statistics_tested=5,
                           statistics_distinct=4)
    assert trial_summary_text(summary) == ("staging at h · 2 of 2 candidate indexes tested · 6 statistics candidates "
                                           "(4 distinct) · 5 tested")
    summary.statistics_distinct = 6
    assert trial_summary_text(summary).endswith("· 6 statistics candidates · 5 tested")


@pytest.mark.parametrize("relation", [
    'FROM (SELECT o.customer_id FROM orders o) AS q',
    'FROM items i JOIN LATERAL (SELECT o.customer_id FROM orders o WHERE i.id = o.id LIMIT 1) AS q ON true',
])
def test_derived_filters_reuse_statistics_only_for_direct_projected_columns(relation):
    statement = f"SELECT count(*) {relation} WHERE q.customer_id = $1"
    assert samples(statement).values == {1: "CAST('4711' AS bigint)"}
    computed = statement.replace("o.customer_id", "o.customer_id + 1 AS customer_id")
    assert samples(computed).missing == [1]


# --- the confirmation belongs to one database -----------------------------------------------------------------


@pytest.mark.parametrize("confirmed_target", ["staging.internal:5432/staging", ""])
def test_an_environment_dsn_that_was_not_confirmed_is_refused_and_explained(run_env, monkeypatch, confirmed_target):
    tmp, config, made = run_env
    save_config(Config(source_type="postgres", trial_dsn=TRIAL_DSN,
                       trial=TrialSettings(confirmed_not_production=True, confirmed_target=confirmed_target)), config)
    monkeypatch.setenv("MIRQAB_TRIAL_DSN", "postgresql://mirqab_trial:prodSECRET77@prod.internal:5432/shop")
    result = CliRunner().invoke(cli.app, run_args(tmp, config, "--no-slack", "--json"))
    assert result.exit_code == 0, result.output
    assert made == []
    doc = json.loads(result.stdout)
    outputs = [doc["trial"]["reason"], flat(result.stderr), (tmp / "r.md").read_text()]
    assert all(f["trial"]["status"] == "untested" for f in doc["findings"] if f["candidate_index"])
    for command in ("check", "status"):
        shown = CliRunner(env={"COLUMNS": "400"}).invoke(cli.app, [command, "--config", str(config), "--state",
                                                                   str(tmp / "s.db")])
        outputs.append(flat(shown.output))
    for text in outputs:
        assert "prod.internal:5432/shop" in text and "mirqab init --trial" in text
        assert "prodSECRET77" not in text
    assert made == []
    result = CliRunner().invoke(cli.app, run_args(tmp, config, "--no-slack", "--no-trial"))
    assert result.exit_code == 0 and "prod.internal" not in result.output


def test_init_confirms_the_database_it_checked(init_env, monkeypatch):
    path, _, _ = init_env
    answers = BASE_ANSWERS + ["y", TRIAL_DSN, "y", "14", "n"]
    result = CliRunner().invoke(cli.app, ["init", "--config", str(path)], input="\n".join(answers) + "\n")
    assert result.exit_code == 0, result.output
    assert load_config(path, env={}).trial_dsn == ""
    assert load_config(path, env={"MIRQAB_TRIAL_DSN": TRIAL_DSN}).trial_configured()
    assert not load_config(path, env={"MIRQAB_TRIAL_DSN": TRIAL_DSN.replace("staging.", "prod.")}).trial_configured()


# --- a clean-up that fails ------------------------------------------------------------------------------------


class StuckTrial(FakeTrialDatabase):
    """DROP fails `failures` times, as when an old transaction outlasts the timeout."""

    failures = 1000

    def _execute(self, text):
        if text.startswith("DROP ") and self.failures:
            self.failures -= 1
            self.statements.append(text)
            raise T.TrialTimeout("canceling statement due to statement timeout", "QueryCanceled")
        return super()._execute(text)


def stuck(monkeypatch, failures: int = 1000, **options) -> StuckTrial:
    db = StuckTrial(**options)
    db.failures = failures
    monkeypatch.setattr(T, "open_trial", lambda dsn, settings: db)
    return db


@pytest.mark.parametrize("fail", [None, "create"])
def test_an_index_that_cannot_be_dropped_is_reported_and_stops_the_session(monkeypatch, fail):
    db = stuck(monkeypatch, fail={fail: T.TrialTimeout("canceling statement")} if fail else None)
    review = review_with(finding(), finding(rank=2), finding(PRESENCE, PRESENCE_INDEX, rank=3,
                                                             table="CheckoutSessions"))
    summary = T.run_trials(review, trial_cfg(), demo_source())
    [name] = db.existing
    assert len(db.created) == 1 and db.closed
    statement = f'DROP INDEX CONCURRENTLY IF EXISTS "public"."{name}";'
    [warning] = summary.warnings
    assert name in warning and statement in warning
    for f in review.findings[1:]:
        assert f.trial.status == TRIAL_UNTESTED and name in f.trial.reason
    assert statement in render_markdown(review) and statement in render_report_details(review)
    assert statement in export.review_to_dict(review)["trial"]["warnings"][0]


def test_a_drop_that_works_the_second_time_leaves_no_warning_but_ends_the_session(monkeypatch):
    db = stuck(monkeypatch, failures=1)
    review = review_with(finding(), finding(rank=2))
    summary = T.run_trials(review, trial_cfg(), demo_source())
    assert db.existing == set() and len(db.created) == 1 and summary.warnings == []
    assert review.findings[1].trial.status == TRIAL_UNTESTED and "not tested" in review.findings[1].trial.reason


def test_a_leftover_that_cannot_be_dropped_is_named_and_nothing_is_built(monkeypatch):
    db = stuck(monkeypatch, leftovers=["mirqab_trial_deadbeef"])
    summary = T.run_trials(review_with(finding()), trial_cfg(), demo_source())
    assert db.created == [] and db.existing == {"mirqab_trial_deadbeef"}
    assert any('"public"."mirqab_trial_deadbeef";' in w for w in summary.warnings)


def test_statistics_that_cannot_be_dropped_are_reported_and_stop_the_session(monkeypatch):
    from fakes import statistics_plan

    from mirqab.analyze.plans import candidate_statistics_sql
    from mirqab.models import StatisticsCandidate

    db = stuck(monkeypatch, statistics_plans=(statistics_plan("Index Scan", 1, 9_000, 5_200, 210.0),
                                              statistics_plan("Seq Scan", 8_500, 9_000, 1_100, 40.0)))
    first, second = finding(candidate=None), finding(rank=2)
    first.statistics = StatisticsCandidate("public", "orders", ["customer_id", "status"],
                                           candidate_statistics_sql("public", "orders", ["customer_id", "status"]), 1.0)
    summary = T.run_trials(review_with(first, second), trial_cfg(), demo_source())
    [(schema, name)] = db.statistics
    assert db.created == [] and second.trial.status == TRIAL_UNTESTED and name in second.trial.reason
    [warning] = summary.warnings
    assert f'DROP STATISTICS IF EXISTS "{schema}"."{name}";' in warning


# --- termination ----------------------------------------------------------------------------------------------


class TerminatedTrial(FakeTrialDatabase):
    """Sends this process SIGTERM when the first statement that starts with `at` arrives, once an index exists."""

    at = ""

    def _execute(self, text):
        self._terminate(text)
        return super()._execute(text)

    def _execute_read_only(self, text, timeout_ms):
        self._terminate(text)
        return super()._execute_read_only(text, timeout_ms)

    def _terminate(self, text):
        if self.at and self.existing and text.startswith(self.at):
            self.at = ""
            os.kill(os.getpid(), signal.SIGTERM)


@pytest.mark.skipif(os.name != "posix", reason="needs POSIX signals")
@pytest.mark.parametrize("at", ["EXPLAIN (ANALYZE", "DROP INDEX"])
def test_sigterm_during_a_trial_drops_the_index(run_env, monkeypatch, at):
    tmp, config, _ = run_env
    db = TerminatedTrial()
    db.at = at
    monkeypatch.setattr(T, "open_trial", lambda dsn, settings: db)
    before = signal.getsignal(signal.SIGTERM)
    result = CliRunner().invoke(cli.app, run_args(tmp, config, "--no-slack"))
    assert result.exit_code == 143
    assert len(db.created) == 1 and len(db.dropped) == 1 and db.existing == set() and db.closed
    assert signal.getsignal(signal.SIGTERM) == before


@pytest.mark.skipif(os.name != "posix", reason="needs POSIX signals")
def test_sigterm_while_the_connection_closes_still_drops_the_index():
    db = TerminatedTrial()
    db.create_trial_index(ORDERS_INDEX)
    db.at = "DROP INDEX"
    with pytest.raises(SystemExit) as stopped, cli.exit_on_sigterm():
        db.close()
    assert stopped.value.code == 143 and db.existing == set()


def test_exit_on_sigterm_does_nothing_outside_the_main_thread():
    import threading

    before, ran = signal.getsignal(signal.SIGTERM), []

    def work():
        with cli.exit_on_sigterm():
            ran.append(signal.getsignal(signal.SIGTERM))

    thread = threading.Thread(target=work)
    thread.start()
    thread.join()
    assert ran == [before]
