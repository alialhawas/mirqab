import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import jsonschema
import pytest
from fakes import TRIAL_STATS, FakeSource, FakeTrialDatabase, demo_responses, readonly_row, stmt_row
from psycopg import pq
from typer.testing import CliRunner

import mirqab
from mirqab import api, cli
from mirqab import compare as C
from mirqab import production_run as P
from mirqab import trial as T
from mirqab.compare_report import comparison_to_dict, render_comparison
from mirqab.config import (
    CompareSettings,
    Config,
    ConfigError,
    TrialSettings,
    dsn_target,
    load_config,
    save_config,
    to_toml,
)
from mirqab.models import (
    COMPARE_IMPROVED,
    COMPARE_NOT_EQUIVALENT,
    COMPARE_NOT_IMPROVED,
    COMPARE_UNTESTED,
    RUN_FAILED,
    RUN_MEASURED,
    RUN_OFF,
    RUN_SKIPPED,
    AnswerSet,
    CompareStatement,
    Comparison,
    PlanOutline,
    SideMeasurement,
)
from mirqab.sources.base import Source, SourceError, UnsafeQueryError
from mirqab.sources.metabase import MEASURED_RUN_REFUSAL
from mirqab.sources.postgres import PostgresSource

SCHEMA = json.loads((Path(__file__).resolve().parent.parent / "docs" / "compare.schema.json").read_text())
VALIDATOR = jsonschema.Draft202012Validator(SCHEMA)
QUERYID = "4011225593"
BEFORE = ("SELECT o.id, (SELECT max(i.price) FROM order_items i WHERE i.order_id = o.id) AS top, "
          "(SELECT min(i.price) FROM order_items i WHERE i.order_id = o.id) AS low "
          "FROM orders o WHERE o.customer_id = $1 ORDER BY o.id LIMIT $2")
AFTER = ("SELECT o.id, max(i.price) AS top, min(i.price) AS low FROM orders o "
         "LEFT JOIN order_items i ON i.order_id = o.id WHERE o.customer_id = $1 GROUP BY o.id ORDER BY o.id LIMIT $2")
PRESENCE = ('UPDATE "CheckoutSessions" AS u SET "EndReason" = $1, "DisconnectedAt" = $2 '
            'WHERE u."ConnectionId" = $3 AND u."DisconnectedAt" IS NULL')
TRIAL_DSN = "postgresql://mirqab_trial:stagingSECRET99@staging.internal:5432/staging"
DSN = "postgresql://reader:hunter2hunter2@db.internal:5432/shop"
SAMPLE_VALUES = {"4711", "2000", "3999", "conn-500"}


def plan(node: str, cost: float, *, relation: str = "orders", index: str | None = None, blocks: float | None = None,
         ms: float | None = None, children: list[dict] | None = None, condition: str = "(customer_id = '4711')"):
    data = {"Node Type": node, "Relation Name": relation, "Alias": "o", "Total Cost": cost, "Plan Rows": 10,
            "Filter": condition}
    if index:
        data["Index Name"] = index
    if blocks is not None:
        data |= {"Shared Hit Blocks": int(blocks), "Shared Read Blocks": 0, "Actual Rows": 10, "Actual Loops": 1,
                 "Actual Total Time": ms or 0.0}
    if children:
        data["Plans"] = children
    out = {"Plan": data}
    if ms is not None:
        out["Execution Time"] = ms
    return out


def subplans(blocks=None, ms=None) -> dict:
    inner = [{"Node Type": "Index Scan", "Relation Name": "order_items", "Alias": "i", "Index Name": "order_items_pk",
              "Parent Relationship": "SubPlan", "Total Cost": 4.0, "Index Cond": "(order_id = o.id)"}] * 2
    return plan("Seq Scan", 7629.0, blocks=blocks, ms=ms, children=inner)


def joined(blocks=None, ms=None) -> dict:
    return plan("Index Scan", 8.4, index="orders_customer_id_idx", blocks=blocks, ms=ms)


def prod_source(*, mean_ms: float = 40.0, before_cost: float = 7629.0, after_cost: float = 8.4,
                before: str = BEFORE, generic: bool = True, functions: list[dict] | None = None,
                statement: bool = True, **responses) -> FakeSource:
    rows = demo_responses()
    rows["compare_statement"] = [stmt_row("app", QUERYID, before, 126_000, mean_ms, 5_000, 10)] if statement else []
    rows["trial_stats"] = TRIAL_STATS
    rows["trial_reltuples"] = []
    rows["compare_functions"] = functions or []
    rows.update(responses)
    before_plan, after_plan = subplans(), joined()
    before_plan["Plan"]["Total Cost"], after_plan["Plan"]["Total Cost"] = before_cost, after_cost
    explains = [
        (P.MEASURED_PREFIX + "SELECT o.id, (SELECT max", [subplans(4_900, 180.0)]),
        (P.MEASURED_PREFIX + "SELECT o.id, max(", [joined(30, 0.4)]),
        ("i WHERE i.order_id = o.id) AS top", [before_plan]),
        ("LEFT JOIN order_items", [after_plan]),
        ('UPDATE "CheckoutSessions"', [plan("Update", 50.0, relation="CheckoutSessions")]),
    ]
    return FakeSource(rows, explains, supports_generic_plan=generic)


def answers(*, same: bool = True, rows: tuple[int, int] = (3, 3), ordered_same: bool = True):
    def answer(text: str) -> list[dict]:
        return [{"rows_before": rows[0], "unordered_before": "u", "ordered_before": "o", "rows_after": rows[1],
                 "unordered_after": "u" if same else "v", "ordered_after": "o" if ordered_same else "p"}]
    return answer


def staging_plans() -> dict:
    return {"(SELECT max": (subplans(5_200, 210.0), subplans(5_200, 210.0)),
            "max(i.price) AS top": (joined(24, 0.3), joined(24, 0.3)),
            "CheckoutSessions": (plan("Seq Scan", 900.0, relation="CheckoutSessions", blocks=900,
                                          ms=20.0),) * 2}


@pytest.fixture
def staging(monkeypatch):
    made: list[FakeTrialDatabase] = []
    options: dict = {"responses": {"compare_answer": answers()}, "statistics_plans": staging_plans()}

    def opener(dsn, settings):
        db = FakeTrialDatabase(settings=settings, **options)
        made.append(db)
        return db

    monkeypatch.setattr(T, "open_trial", opener)
    return made, options


def cfg(**compare) -> Config:
    return Config(source_type="postgres", postgres_dsn=DSN, trial_dsn=TRIAL_DSN,
                  trial=TrialSettings(confirmed_not_production=True), compare=CompareSettings(**compare))


def measured_queries(source: FakeSource) -> list[str]:
    return [q for q in source.queries if q.startswith("EXPLAIN (ANALYZE")]


# --- the whole comparison ---------------------------------------------------------------------------------------


def test_an_equivalent_cheaper_rewrite_is_improved(staging):
    made, _ = staging
    source = prod_source()
    c = C.compare(cfg(), source, QUERYID, AFTER)
    assert c.verdict == COMPARE_IMPROVED, c.sentence
    assert c.sentence.startswith("Improved: The same results with 2 sets of sample values; staging blocks per call "
                                 "5,200 → 24 (−100%); production estimated cost 7,629 → 8.4.")
    assert c.before.origin == "pg_stat_statements" and c.before.parameters == [1, 2] and c.after.parameters == [1, 2]
    eq = c.equivalence
    assert eq.equivalent is True and eq.ordered and eq.compares == "rows"
    assert [s.kind for s in eq.sets] == ["most_common", "histogram"]
    assert all(s.equivalent and s.order_matches for s in eq.sets)
    db = made[0]
    assert len(db.answers) == 2 and db.closed and db.created == [] and db.statistics_created == []
    assert all("4711" in a or "2000" in a for a in db.answers)
    assert c.staging.measured and c.staging.runs == 3
    assert (c.staging.before.blocks, c.staging.after.blocks) == (5_200, 24)
    assert c.staging.before.plan.top_node == "Seq Scan" and c.staging.after.plan.indexes == ["orders_customer_id_idx"]
    assert c.production_plan.method == "generic"
    assert c.production_run.status == RUN_MEASURED
    assert (c.production_run.before.blocks, c.production_run.after.blocks) == (4_900, 30)
    assert c.production_run.before.runs == 1
    measured = measured_queries(source)
    assert len(measured) == 2 and all("4711" in q and "LIMIT 10" in q for q in measured)


def test_the_json_document_validates_and_carries_no_sample_values_or_secrets(staging):
    c = C.compare(cfg(), prod_source(), QUERYID, AFTER)
    doc = comparison_to_dict(c)
    VALIDATOR.validate(doc)
    text = json.dumps(doc)
    assert not any(value in text for value in SAMPLE_VALUES)
    assert "hunter2" not in text and "stagingSECRET99" not in text
    assert doc["verdict"] == "improved" and doc["equivalence"]["equivalent"] is True
    assert doc["staging"]["before"]["plan"]["scans"][0] == {"node": "Seq Scan", "relation": "orders", "index": None}
    assert doc["production_run"]["after"]["blocks_per_call"] == 30


def test_markdown_report_for_a_pull_request(staging):
    c = C.compare(cfg(), prod_source(), QUERYID, AFTER)
    text = render_comparison(c)
    assert text.startswith(f"## Mirqab rewrite check: queryid {QUERYID}\n\n**Improved.** The same results")
    assert f"```sql\n{BEFORE}\n```" in text and f"```sql\n{AFTER}\n```" in text
    assert "| Staging blocks per call | 5,200 | 24 |" in text
    assert "| Staging time per call | 210 ms | 0.3 ms |" in text
    assert "| Production estimated cost | 7,629 | 8.4 |" in text
    assert "| Production blocks (one run) | 4,900 | 30 |" in text
    assert "<details><summary>Staging, original</summary>" in text
    assert "-> SubPlan: Index Scan using order_items_pk on order_items i" in text
    assert "| the middle histogram bounds on the trial database | same: the same 3 rows in the same order | 3 | 3 |" \
        in text
    assert "### Not tested" in text
    assert not any(value in text for value in SAMPLE_VALUES)
    plans = text[text.index("### Plans"):]
    assert "customer_id =" not in plans and "order_id = o.id" not in plans


def test_zero_configured_runs_are_reported_as_the_one_run_made(staging):
    config, said = cfg(), []
    config.trial.runs = 0
    c = C.compare(config, prod_source(), QUERYID, AFTER, progress=said.append)
    assert comparison_to_dict(c)["staging"]["runs"] == c.staging.before.runs == 1
    assert "Staging: median of 1 run after one warm-up" in render_comparison(c)
    assert any(", 1 run each after one warm-up" in line for line in said)


def test_different_rows_are_not_equivalent_and_never_run_on_production(staging):
    _, options = staging
    options["responses"] = {"compare_answer": answers(same=False, rows=(3, 2))}
    source = prod_source()
    c = C.compare(cfg(), source, QUERYID, AFTER)
    assert c.verdict == COMPARE_NOT_EQUIVALENT
    assert c.equivalence.reason == ("with the most common values on the trial database: 3 rows from the original, "
                                    "2 rows from the rewritten statement")
    assert c.production_run.status == RUN_SKIPPED
    assert c.production_run.reason == "the statements do not give the same answer on staging"
    assert measured_queries(source) == []


def test_same_count_but_other_rows_is_not_equivalent(staging):
    _, options = staging
    options["responses"] = {"compare_answer": answers(same=False, rows=(3, 3))}
    c = C.compare(cfg(), prod_source(), QUERYID, AFTER)
    assert c.verdict == COMPARE_NOT_EQUIVALENT and "both return 3 rows, but not the same rows" in c.equivalence.reason


def test_order_counts_only_when_the_original_has_order_by(staging):
    _, options = staging
    options["responses"] = {"compare_answer": answers(ordered_same=False)}
    c = C.compare(cfg(), prod_source(), QUERYID, AFTER)
    assert c.verdict == COMPARE_NOT_EQUIVALENT
    assert c.equivalence.sets[0].order_checked and c.equivalence.sets[0].order_matches is False
    assert "the same rows in a different order (the original has ORDER BY)" in c.equivalence.reason
    unordered_before = BEFORE.replace(" ORDER BY o.id", "")
    unordered_after = AFTER.replace(" ORDER BY o.id", "")
    c = C.compare(cfg(), prod_source(before=unordered_before), QUERYID, unordered_after)
    assert c.equivalence.equivalent is True and not c.equivalence.ordered
    assert c.equivalence.sets[0].order_matches is None


def test_empty_results_cannot_show_equivalence(staging):
    _, options = staging
    options["responses"] = {"compare_answer": answers(rows=(0, 0))}
    c = C.compare(cfg(), prod_source(), QUERYID, AFTER)
    assert c.verdict == COMPARE_UNTESTED and c.equivalence.equivalent is None
    assert "returned no rows from either statement" in c.equivalence.reason


def test_a_timeout_or_error_on_staging_leaves_equivalence_unknown(staging):
    _, options = staging
    options["fail"] = {"compare_answer": T.TrialTimeout("canceling statement due to statement timeout")}
    c = C.compare(cfg(), prod_source(), QUERYID, AFTER)
    assert c.equivalence.equivalent is None and c.verdict == COMPARE_UNTESTED
    assert c.equivalence.sets[0].reason == "timed out on the trial database (statement timeout 30,000 ms)"
    options["fail"] = {"compare_answer": T.TrialError('invalid input syntax for type bigint: "4711x"',
                                                      "InvalidTextRepresentation")}
    c = C.compare(cfg(), prod_source(), QUERYID, AFTER)
    assert c.equivalence.sets[0].reason == ("failed on the trial database with the sample values "
                                            "(InvalidTextRepresentation)")
    assert "4711" not in json.dumps(comparison_to_dict(c))


def test_without_a_trial_the_verdict_is_untested(staging):
    made, _ = staging
    config = Config(source_type="postgres", postgres_dsn=DSN)
    c = C.compare(config, prod_source(), QUERYID, AFTER)
    assert made == [] and c.verdict == COMPARE_UNTESTED
    assert c.sentence == ("Untested: Mirqab could not show that both give the same answer (the staging trial is not "
                          "configured).")
    assert "Same answer: the staging trial is not configured." in c.not_tested
    assert c.production_run.status == RUN_MEASURED


def test_the_reviewed_database_is_refused_as_staging(staging):
    _, options = staging
    options["responses"]["instance"] = [{"db": "shop", "started": "2026-08-24 06:00:00.123456", "addr": "10.0.0.5",
                                         "port": 5432, "in_recovery": False}]
    c = C.compare(cfg(), prod_source(), QUERYID, AFTER)
    assert c.staging.reason == T.SAME_DATABASE and not c.staging.measured


def test_before_from_a_file_and_unknown_queryid(staging):
    with pytest.raises(C.CompareError, match="queryid 1 is not in pg_stat_statements on shop; pass the original"):
        C.compare(cfg(), prod_source(statement=False), "1", AFTER)
    c = C.compare(cfg(), prod_source(statement=False), "1", AFTER, before_sql=f"-- original\n{BEFORE};")
    assert c.before.origin == "file" and c.before.sql == BEFORE
    assert c.production_mean_ms is None and c.production_run.status == RUN_SKIPPED
    assert c.production_run.reason.startswith("the original's production mean time is not known")


# --- parameters -------------------------------------------------------------------------------------------------


def test_parameters_ignore_literals_comments_and_identifiers():
    assert C.parameters("SELECT '$5', \"$6\" FROM t WHERE a = $2 AND b = $10 -- $7") == [2, 10]


def test_the_rewrite_may_use_fewer_parameters_but_not_new_ones(staging):
    with pytest.raises(C.CompareError, match=r"uses \$3, which the original does not have"):
        C.compare(cfg(), prod_source(), QUERYID, AFTER.replace("LIMIT $2", "LIMIT $3"))
    c = C.compare(cfg(), prod_source(), QUERYID, AFTER.replace("LIMIT $2", "LIMIT 10"))
    assert c.after.parameters == [1]


@pytest.mark.parametrize("queryid", ["abc", "1; DROP TABLE x", ""])
def test_a_queryid_must_be_an_integer(queryid):
    with pytest.raises(C.CompareError, match="not a pg_stat_statements queryid"):
        C.compare(cfg(), prod_source(), queryid, AFTER)


def test_kinds_must_match_and_be_comparable():
    with pytest.raises(C.CompareError, match="the original is SELECT and the rewritten statement UPDATE"):
        C.compare(cfg(), prod_source(), QUERYID, 'UPDATE orders SET status = $2 WHERE customer_id = $1')
    with pytest.raises(C.CompareError, match="only SELECT, UPDATE and DELETE"):
        C.compare(cfg(), prod_source(before="INSERT INTO orders (id) VALUES ($1)"), QUERYID,
                  "INSERT INTO orders (id) VALUES ($1)")


# --- UPDATE and DELETE ------------------------------------------------------------------------------------------


def test_an_update_compares_the_rows_it_changes():
    assert C.answer_form(PRESENCE, "UPDATE") == (
        'SELECT DISTINCT u.tableoid, u.ctid FROM "CheckoutSessions" AS u '
        'WHERE u."ConnectionId" = $3 AND u."DisconnectedAt" IS NULL')
    assert C.measured_form(PRESENCE, "UPDATE") == ('SELECT 1 FROM "CheckoutSessions" AS u WHERE '
                                                   'u."ConnectionId" = $3 AND u."DisconnectedAt" IS NULL')
    assert C.answer_form("DELETE FROM orders WHERE id = $1", "DELETE") == \
        "SELECT DISTINCT orders.tableoid, orders.ctid FROM orders WHERE id = $1"
    assert C.write_parts_differ(PRESENCE, PRESENCE.replace("WHERE", " WHERE"), "UPDATE") == ""
    assert "SET lists differ" in C.write_parts_differ(PRESENCE, PRESENCE.replace("$1", "'x'"), "UPDATE")


def test_an_update_is_measured_on_staging_only(staging):
    made, _ = staging
    after = PRESENCE.replace('u."ConnectionId" = $3 AND u."DisconnectedAt" IS NULL',
                             'u."DisconnectedAt" IS NULL AND u."ConnectionId" = $3')
    c = C.compare(cfg(), prod_source(before=PRESENCE), QUERYID, after)
    assert c.equivalence.compares == "target_rows" and c.equivalence.equivalent is True
    assert "u.ctid" in made[0].answers[0]
    assert c.production_run.status == RUN_SKIPPED
    assert c.production_run.reason == "only a plain SELECT runs on production, and this is an UPDATE"
    assert any(item.startswith("What the UPDATE writes") for item in c.not_tested)


# --- the production run and its guard ---------------------------------------------------------------------------


@pytest.mark.parametrize("sql", [
    "SELECT * FROM orders WHERE customer_id = CAST('1' AS bigint) ORDER BY id LIMIT 10",
    "WITH recent AS (SELECT * FROM orders WHERE status = 'open') SELECT count(*), max(id) FROM recent",
    "SELECT o.id, coalesce(sum(i.price), 0) FROM orders o LEFT JOIN order_items i ON i.order_id = o.id GROUP BY o.id",
    "SELECT lower(name), date_trunc('day', created_at), pg_catalog.upper(name) FROM t AS x(a, name, created_at)",
    "SELECT id FROM orders WHERE id = ANY (ARRAY[CAST('1' AS bigint)]) AND EXISTS (SELECT 1 FROM order_items)",
    "SELECT CAST('a' AS character varying(20)), x::numeric(12,2) FROM t",
])
def test_the_guard_accepts_a_plain_select(sql):
    P.check_production_select(sql)
    P.check_measured(P.MEASURED_PREFIX + sql)


@pytest.mark.parametrize("sql, message", [
    ("SELECT * FROM orders FOR UPDATE", "UPDATE"),
    ("SELECT * FROM orders FOR NO KEY UPDATE SKIP LOCKED", "UPDATE"),
    ("SELECT * FROM orders FOR SHARE", "locks rows"),
    ("SELECT * FROM orders FOR KEY SHARE", "locks rows"),
    ("WITH d AS (DELETE FROM orders RETURNING *) SELECT * FROM d", "DELETE"),
    ("WITH u AS (UPDATE orders SET status = 'x' RETURNING *) SELECT * FROM u", "UPDATE"),
    ("SELECT 1; SELECT 2", "more than one statement"),
    ("SELECT 1; DELETE FROM orders", "more than one statement"),
    ("SELECT * INTO copy FROM orders", "INTO"),
    ("UPDATE orders SET status = 'x'", "UPDATE"),
    ("DELETE FROM orders", "DELETE"),
    ("INSERT INTO orders (id) VALUES (1)", "INSERT"),
    ("SELECT nextval('orders_id_seq')", "nextval"),
    ("SELECT pg_advisory_lock(1)", "pg_advisory_lock"),
    ("SELECT my_audit(id) FROM orders", r"my_audit\(\) on production: it is not a known read-only"),
    ("SELECT public.lower(name) FROM orders", r"public\.lower\(\) on production: only built-in functions"),
    ('SELECT "Lower"(name) FROM orders', r"Lower\(\)"),
    ("SELECT random() FROM orders", r"random\(\)"),
    ("SELECT shop.public.lower(name) FROM orders", r"shop\.public\.lower\(\)"),
    ("SELECT query_to_xml('DELETE FROM orders RETURNING 1', true, false, '')", "runs the SQL text"),
    ("SELECT a FROM t UNION SELECT b FROM u", "UNION"),
    ("EXPLAIN SELECT 1", "not a SELECT"),
    ("SELECT U&\"nextv\\0061l\"('orders_id_seq')", "Unicode escape"),
    ("SELECT id FROM orders WHERE status = U&'d!0061t' UESCAPE '!'", "Unicode escape"),
])
def test_the_guard_refuses_anything_that_could_write_or_lock(sql, message):
    with pytest.raises(UnsafeQueryError, match=message):
        P.check_production_select(sql)
    with pytest.raises(UnsafeQueryError):
        P.check_measured(P.MEASURED_PREFIX + sql)


class _Cursor:
    def __init__(self, executed: list[str]):
        self.executed = executed

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql: str) -> None:
        self.executed.append(sql)

    def fetchall(self) -> list[dict]:
        return [{"QUERY PLAN": [joined(30, 0.4)]}]


class _Prepared:
    def __init__(self, refusal: str):
        self.status = pq.ExecStatus.FATAL_ERROR if refusal else pq.ExecStatus.COMMAND_OK
        self.fields = {pq.DiagnosticField.SQLSTATE: b"42601", pq.DiagnosticField.MESSAGE_PRIMARY: refusal.encode()}

    def error_field(self, field) -> bytes | None:
        return self.fields.get(field)


class _Connection:
    def __init__(self, refusal: str = ""):
        self.executed: list[str] = []
        self.rolled_back: list[bool] = []
        self.prepared: list[bytes] = []
        self.refusal = refusal
        self.info = SimpleNamespace(encoding="utf-8")
        self.pgconn = SimpleNamespace(prepare=self._prepare)

    def _prepare(self, name: bytes, command: bytes) -> _Prepared:
        self.prepared.append(command)
        return _Prepared(self.refusal)

    def transaction(self, force_rollback: bool = False):
        self.rolled_back.append(force_rollback)
        return _Cursor([])

    def cursor(self) -> _Cursor:
        return _Cursor(self.executed)


def test_a_direct_connection_bounds_the_production_run_with_statement_timeout():
    source = object.__new__(PostgresSource)
    source._conn = conn = _Connection()
    text = P.MEASURED_PREFIX + "SELECT count(*) FROM orders WHERE id = 5"
    assert source.query_measured(text, timeout_ms=2_500) == [{"QUERY PLAN": [joined(30, 0.4)]}]
    assert conn.executed == ["SET TRANSACTION READ ONLY", "SET LOCAL statement_timeout = 2500", text]
    assert conn.rolled_back == [True]


@pytest.mark.parametrize("timeout_ms", [0, 0.5, -1, float("nan"), float("inf"), None, "10000"])
def test_a_timeout_that_would_not_bound_the_production_run_is_refused_before_anything_is_sent(timeout_ms):
    source = object.__new__(PostgresSource)
    source._conn = conn = _Connection()
    with pytest.raises(UnsafeQueryError, match="time limit"):
        source.query_measured(P.MEASURED_PREFIX + "SELECT 1", timeout_ms=timeout_ms)
    assert conn.prepared == [] and conn.executed == [] and conn.rolled_back == []


def test_a_text_the_server_does_not_parse_as_one_statement_is_not_run_as_a_measured_query():
    source = object.__new__(PostgresSource)
    source._conn = conn = _Connection("cannot insert multiple commands into a prepared statement")
    text = P.MEASURED_PREFIX + "SELECT count(*) FROM orders WHERE id = 5"
    with pytest.raises(SourceError, match="multiple commands"):
        source.query_measured(text)
    assert conn.prepared == [text.encode()]
    assert conn.executed == [] and conn.rolled_back == []


def test_a_source_that_cannot_bound_the_run_refuses_it_before_sending_anything():
    class Plain(Source):
        def __init__(self):
            self.sent: list[str] = []

        def _execute(self, sql: str) -> list[dict]:
            self.sent.append(sql)
            return []

    source = Plain()
    with pytest.raises(UnsafeQueryError, match="cannot limit the statement's run time on the database server"):
        source.query_measured(P.MEASURED_PREFIX + "SELECT 1")
    assert source.sent == []


def test_the_measured_entry_point_needs_the_exact_prefix_and_never_sends_a_refused_statement():
    source = prod_source()
    for text in ("EXPLAIN ANALYZE SELECT 1", "EXPLAIN (ANALYZE, BUFFERS) SELECT 1",
                 P.MEASURED_PREFIX + "SELECT 1 FROM orders FOR UPDATE", P.MEASURED_PREFIX + "DELETE FROM orders"):
        with pytest.raises(UnsafeQueryError):
            source.query_measured(text)
    assert source.queries == []
    with pytest.raises(UnsafeQueryError, match="EXPLAIN ANALYZE"):
        source.query(P.MEASURED_PREFIX + "SELECT 1")


def test_functions_outside_the_allowlist_are_approved_only_from_pg_catalog():
    rows = [{"name": "jsonb_path_exists_tz", "schema": "pg_catalog", "volatility": "s"},
            {"name": "query_to_xml", "schema": "pg_catalog", "volatility": "s"},
            {"name": "txid_current", "schema": "pg_catalog", "volatility": "v"},
            {"name": "shadowed", "schema": "pg_catalog", "volatility": "i"},
            {"name": "shadowed", "schema": "public", "volatility": "i"},
            {"name": "pg_advisory_lock", "schema": "pg_catalog", "volatility": "s"}]
    source = prod_source(functions=rows)
    names = ["jsonb_path_exists_tz", "txid_current", "shadowed", "pg_advisory_lock", "query_to_xml", "missing"]
    assert P.approved_functions(source, names) == {"jsonb_path_exists_tz"}
    assert "'jsonb_path_exists_tz'" in source.queries[-1] and "mirqab:compare_functions" in source.queries[-1]
    sql = "SELECT jsonb_path_exists_tz(doc, '$.a') FROM t"
    with pytest.raises(UnsafeQueryError):
        P.check_production_select(sql)
    P.check_production_select(sql, frozenset({"jsonb_path_exists_tz"}))
    assert P.unknown_functions(sql + " WHERE lower(x) = upper(y)") == ["jsonb_path_exists_tz"]


def test_a_statement_with_an_unknown_function_is_not_run_on_production(staging):
    before = BEFORE.replace("max(i.price)", "my_max(i.price)")
    after = AFTER.replace("max(i.price)", "my_max(i.price)")
    source = prod_source(before=before)
    c = C.compare(cfg(), source, QUERYID, after)
    assert c.production_run.status == RUN_SKIPPED
    assert "my_max() on production: it is not a known read-only built-in function" in c.production_run.reason
    assert measured_queries(source) == []


def test_the_mean_time_ceiling_skips_the_production_run(staging):
    source = prod_source(mean_ms=2_500.0)
    c = C.compare(cfg(), source, QUERYID, AFTER)
    assert c.production_run.status == RUN_SKIPPED and measured_queries(source) == []
    assert c.production_run.reason == ("the original takes 2.5 s per call on production, more than the 2.0 s "
                                       "ceiling (max_production_mean_ms)")
    assert c.verdict == COMPARE_IMPROVED
    c = C.compare(cfg(max_production_mean_ms=3_000), prod_source(mean_ms=2_500.0), QUERYID, AFTER)
    assert c.production_run.status == RUN_MEASURED


def test_a_much_costlier_rewrite_is_not_run_on_production(staging):
    source = prod_source(before_cost=100.0, after_cost=1_001.0)
    c = C.compare(cfg(), source, QUERYID, AFTER)
    assert c.production_run.status == RUN_SKIPPED and measured_queries(source) == []
    assert "more than 10× the original's 100 (max_cost_ratio)" in c.production_run.reason
    assert c.verdict == COMPARE_NOT_IMPROVED


def test_production_analyze_can_be_turned_off(staging):
    source = prod_source()
    c = C.compare(cfg(production_analyze=False), source, QUERYID, AFTER)
    assert c.production_run.status == RUN_OFF and measured_queries(source) == []
    c = C.compare(cfg(production_analyze=False), source, QUERYID, AFTER, production_analyze=True)
    assert c.production_run.status == RUN_MEASURED


def test_through_metabase_plans_use_production_sample_values(staging):
    source = prod_source(generic=False)
    c = C.compare(cfg(), source, QUERYID, AFTER)
    assert c.production_plan.method == "sample_values" and c.verdict == COMPARE_IMPROVED
    plain = [q for q in source.queries if q.startswith("EXPLAIN (FORMAT JSON)")]
    assert len(plain) == 2 and all("4711" in q and "$" not in q for q in plain)
    assert not any(q.startswith("EXPLAIN (GENERIC_PLAN") for q in source.queries)


def test_through_metabase_the_production_run_is_refused_and_the_plans_still_run(staging):
    source = prod_source(generic=False)
    source.measured_run_refusal = MEASURED_RUN_REFUSAL
    c = C.compare(cfg(), source, QUERYID, AFTER)
    assert c.production_run.status == RUN_SKIPPED and c.production_run.reason == MEASURED_RUN_REFUSAL
    assert measured_queries(source) == [] and source.measured_timeouts == []
    assert (c.production_plan.before.cost, c.production_plan.after.cost) == (7629.0, 8.4)
    assert c.verdict == COMPARE_IMPROVED
    assert f"Production run: {MEASURED_RUN_REFUSAL}." in c.not_tested
    doc = comparison_to_dict(c)
    VALIDATOR.validate(doc)
    assert doc["production_run"] == {"status": "skipped", "reason": MEASURED_RUN_REFUSAL, "before": None,
                                     "after": None}
    assert MEASURED_RUN_REFUSAL in render_comparison(c)


def test_the_production_timeout_reaches_the_source(staging):
    source = prod_source()
    c = C.compare(cfg(production_timeout_ms=2_500), source, QUERYID, AFTER)
    assert c.production_run.status == RUN_MEASURED
    assert source.measured_timeouts == [2_500, 2_500]


# --- the verdict ------------------------------------------------------------------------------------------------


def comparison(*, equivalent=True, before=(5_000.0, 50.0), after=(400.0, 4.0), costs=(1_000.0, 10.0),
               reason="the same results with the most common values on the trial database") -> Comparison:
    c = Comparison(QUERYID, "shop", "fake://demo", "17.2", datetime(2026, 11, 29, tzinfo=UTC),
                   CompareStatement(BEFORE, "SELECT", "file", [1, 2]),
                   CompareStatement(AFTER, "SELECT", "file", [1, 2]))
    c.equivalence.equivalent, c.equivalence.reason = equivalent, reason
    c.staging.measured = before is not None
    if before is not None:
        c.staging.before = SideMeasurement(*before, runs=3)
        c.staging.after = SideMeasurement(*after, runs=3)
    if costs is not None:
        c.production_plan.before = PlanOutline("Seq Scan", costs[0])
        c.production_plan.after = PlanOutline("Index Scan", costs[1])
    return c


@pytest.mark.parametrize("kw, verdict, phrase", [
    ({}, COMPARE_IMPROVED, "staging blocks per call 5,000 → 400 (−92%); production estimated cost 1,000 → 10."),
    ({"after": (2_600.0, 30.0)}, COMPARE_NOT_IMPROVED, "blocks per call must fall by at least 50%"),
    ({"after": (2_500.0, 30.0)}, COMPARE_IMPROVED, "5,000 → 2,500 (−50%)"),
    ({"costs": (1_000.0, 1_200.0)}, COMPARE_NOT_IMPROVED, "the production estimated cost rises"),
    ({"before": (8.0, 0.1), "after": (2.0, 0.1)}, COMPARE_NOT_IMPROVED, "both are under 10 blocks"),
    ({"equivalent": False, "reason": "x"}, COMPARE_NOT_EQUIVALENT, "does not give the same answer (x)"),
    ({"equivalent": None, "reason": "y"}, COMPARE_UNTESTED, "could not show that both give the same answer (y)"),
    ({"before": None}, COMPARE_UNTESTED, "not measured on the staging trial database"),
    ({"costs": None}, COMPARE_UNTESTED, "no production plan to compare"),
])
def test_verdict(kw, verdict, phrase):
    status, sentence = C.judge(comparison(**kw), CompareSettings())
    assert status == verdict and phrase in sentence, sentence


def test_verdict_threshold_is_configurable_and_a_staging_timeout_counts_as_a_fall():
    c = comparison(after=(2_600.0, 30.0))
    assert C.judge(c, CompareSettings(min_block_reduction_pct=40))[0] == COMPARE_IMPROVED
    c = comparison()
    c.staging.before = SideMeasurement(timed_out=True, runs=3)
    status, sentence = C.judge(c, CompareSettings())
    assert status == COMPARE_IMPROVED and "the original timed out on staging" in sentence
    c.staging.after = SideMeasurement(timed_out=True, runs=3)
    assert C.judge(c, CompareSettings())[0] == COMPARE_NOT_IMPROVED


@pytest.mark.parametrize("staging, run, costs, verdict, named, not_named", [
    pytest.param(((1_000, 5), (100, 900)), None, (100, 90), COMPARE_NOT_IMPROVED, ["staging time"], ["production run"],
                 id="staging only, slower in time"),
    pytest.param(((1_000, 5), (100, 1)), ((1_000, 5), (9_000, 5)), (100, 90), COMPARE_NOT_IMPROVED,
                 ["production run blocks", "1,000 → 9,000"], ["run time", "staging time"],
                 id="production run worse in blocks"),
    pytest.param(((1_000, 5), (100, 1)), ((1_000, 5), (100, 4_000)), (100, 90), COMPARE_NOT_IMPROVED,
                 ["production run time", "5 ms → 4.0 s"], ["run blocks", "staging time"],
                 id="production run worse in time"),
    pytest.param(((1_000, 5), (100, 900)), ((1_000, 5), (9_000, 4_000)), (100, 90), COMPARE_NOT_IMPROVED,
                 ["production run blocks", "production run time", "staging time"], [],
                 id="everything measured is worse"),
    pytest.param(((1_000, 5), (100, 900)), ((1_000, 5), (100, 1)), (100, 90), COMPARE_NOT_IMPROVED,
                 ["staging time"], ["production run"], id="staging slower although the production run is better"),
    pytest.param(((1_000, 50), (100, 5)), ((1_000, 50), (100, 5)), (100, 90), COMPARE_IMPROVED, [],
                 ["production run", "staging time"], id="everything better"),
    pytest.param(((1_000, 0.2), (100, 3)), ((2, 0.2), (9, 3)), (100, 90), COMPARE_IMPROVED, [],
                 ["production run", "staging time"], id="small absolute differences"),
    pytest.param(((1_000, 500), (100, 900)), ((1_000, 500), (1_900, 900)), (100, 90), COMPARE_IMPROVED, [],
                 ["production run", "staging time"], id="worse by less than a factor of two"),
    pytest.param(((1_000, 5), (900, 5)), ((1_000, 5), (9_000, 5)), (100, 190), COMPARE_NOT_IMPROVED,
                 ["at least 50%", "estimated cost rises", "production run blocks"], ["staging time"],
                 id="named next to the other conditions that failed"),
])
def test_a_rewrite_measured_as_clearly_slower_is_not_improved(staging, run, costs, verdict, named, not_named):
    c = comparison(before=staging[0], after=staging[1], costs=costs)
    if run is not None:
        c.production_run.status = RUN_MEASURED
        c.production_run.before, c.production_run.after = (SideMeasurement(*side, runs=1) for side in run)
    status, sentence = C.judge(c, CompareSettings())
    assert status == verdict, sentence
    assert all(figure in sentence for figure in named), sentence
    assert not any(figure in sentence for figure in not_named), sentence


@pytest.mark.parametrize("original_ms, verdict", [(180.0, COMPARE_NOT_IMPROVED), (1_900.0, COMPARE_IMPROVED)])
def test_a_rewrite_that_times_out_on_production_is_slower_when_the_limit_is_far_above_the_original(
        staging, monkeypatch, original_ms, verdict):
    source = prod_source()
    run = source.query_measured

    def query_measured(sql, *args, **kw):
        if "SELECT o.id, max(" in sql:
            raise SourceError("canceling statement due to statement timeout")
        return [{"QUERY PLAN": [subplans(4_900, original_ms)]}] if run(sql, *args, **kw) else []

    monkeypatch.setattr(source, "query_measured", query_measured)
    c = C.compare(cfg(production_timeout_ms=2_000), source, QUERYID, AFTER)
    assert c.production_run.status == RUN_FAILED
    assert c.verdict == verdict, c.sentence
    assert ("timed out on production" in c.sentence) is (verdict == COMPARE_NOT_IMPROVED)
    VALIDATOR.validate(comparison_to_dict(c))


def test_markdown_without_measurements_lists_what_was_not_tested():
    c = comparison(before=None, costs=None, equivalent=None, reason="the staging trial is not configured")
    c.sentence = "Untested: Mirqab could not show that both give the same answer (the staging trial is not configured)."
    c.not_tested = ["Same answer: the staging trial is not configured."]
    c.equivalence.sets = [AnswerSet("most_common", "the most common values on the trial database",
                                    reason="timed out on the trial database")]
    text = render_comparison(c)
    assert "**Untested.** Mirqab could not show" in text
    assert "| Staging blocks per call | — | — |" in text
    assert "Staging: not measured, no measurement." in text
    assert "| the most common values on the trial database | not compared: timed out on the trial database |" in text
    assert "No plan was read." in text
    assert "- Same answer: the staging trial is not configured." in text


# --- configuration, library and command line ----------------------------------------------------------------------


def test_compare_settings_round_trip_and_unknown_keys(tmp_path):
    path = tmp_path / "c.toml"
    assert "[compare]" not in to_toml(Config(source_type="postgres"))
    save_config(Config(source_type="postgres", compare=CompareSettings(production_analyze=False,
                                                                       max_production_mean_ms=500.0)), path)
    loaded = load_config(path, env={})
    assert loaded.compare.production_analyze is False and loaded.compare.max_production_mean_ms == 500.0
    path.write_text("[compare]\nproduction_analyse = false\n")
    with pytest.raises(ConfigError, match=r"unknown \[compare\] settings"):
        load_config(path, env={})


def test_library_api_checks_read_only_access(staging, monkeypatch):
    source = prod_source()
    monkeypatch.setattr(api, "make_source", lambda config: source)
    c = mirqab.run_compare(cfg(), QUERYID, AFTER)
    assert c.verdict == COMPARE_IMPROVED and any("mirqab:readonly" in q for q in source.queries)
    assert mirqab.comparison_to_dict(c)["kind"] == "compare"
    assert mirqab.render_comparison(c).startswith("## Mirqab rewrite check")
    writer = prod_source(readonly=[readonly_row(writable_count=1, writable=json.dumps(["orders"]))])
    with pytest.raises(mirqab.ReadOnlyError):
        mirqab.run_compare(cfg(), QUERYID, AFTER, source=writer)
    assert measured_queries(writer) == []


@pytest.fixture
def cli_env(tmp_path, monkeypatch, staging):
    config = tmp_path / "config.toml"
    trial = TrialSettings(confirmed_not_production=True, confirmed_target=dsn_target(TRIAL_DSN))
    save_config(Config(source_type="postgres", trial=trial), config)
    monkeypatch.setenv("MIRQAB_POSTGRES_DSN", DSN)
    monkeypatch.setenv("MIRQAB_TRIAL_DSN", TRIAL_DSN)
    holder = {"source": prod_source()}
    monkeypatch.setattr(cli, "make_source", lambda c: holder["source"])
    (tmp_path / "after.sql").write_text(AFTER + "\n")
    return tmp_path, config, holder


def test_cli_exit_codes_json_and_report(cli_env):
    tmp, config, holder = cli_env
    args = ["compare", "--config", str(config), "--queryid", QUERYID, "--after", str(tmp / "after.sql")]
    result = CliRunner().invoke(cli.app, [*args, "--json", "--output", str(tmp / "r.md")])
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    VALIDATOR.validate(doc)
    assert doc["verdict"] == "improved" and doc["report_path"] == str(tmp / "r.md")
    assert (tmp / "r.md").read_text().startswith("## Mirqab rewrite check")
    assert "hunter2" not in result.output and "stagingSECRET99" not in result.output

    result = CliRunner().invoke(cli.app, [*args, "--no-production-analyze"])
    assert result.exit_code == 0 and result.stdout.startswith("## Mirqab rewrite check")
    assert "Production run: turned off." in result.stdout

    holder["source"] = prod_source(before_cost=10.0, after_cost=20.0)
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 2 and "**Not improved.**" in result.stdout


def test_cli_reads_stdin_and_reports_errors_as_json(cli_env):
    tmp, config, _ = cli_env
    base = ["compare", "--config", str(config), "--queryid", QUERYID]
    result = CliRunner().invoke(cli.app, [*base, "--after", "-", "--output", str(tmp / "r.md")], input=AFTER)
    assert result.exit_code == 0, result.output
    assert result.stdout.startswith("Improved:") and f"Report written to {tmp / 'r.md'}" in result.stdout
    result = CliRunner().invoke(cli.app, [*base, "--after", "-", "--json"], input=AFTER.replace("$2", "$3"))
    assert result.exit_code == 1
    doc = json.loads(result.stdout)
    VALIDATOR.validate(doc)
    assert "uses $3, which the original does not have" in doc["error"]
    result = CliRunner().invoke(cli.app, [*base, "--after", str(tmp / "missing.sql")])
    assert result.exit_code == 1 and "could not read the rewritten SQL" in result.output


def test_schema_is_valid_draft_2020_12():
    jsonschema.Draft202012Validator.check_schema(SCHEMA)


def test_staging_recovers_missing_equality_from_real_rows_without_exporting_them(staging):
    made, options = staging
    options["responses"].update(trial_stats=[], trial_joint_sample=[{"v0": "7284516"}])
    source = prod_source()
    c = C.compare(cfg(), source, QUERYID, AFTER)
    assert c.verdict == COMPARE_IMPROVED, c.sentence
    assert all("7284516" in text for text in made[0].answers + made[0].analyzed)
    assert c.equivalence.sets[0].kind == "observed"
    assert "7284516" not in json.dumps(comparison_to_dict(c)) + render_comparison(c)
    assert all("trial_joint_sample" not in q and "7284516" not in q for q in source.queries)
    assert all("4711" in q for q in measured_queries(source))


def test_missing_staging_statistics_and_no_rows_cannot_authorize_a_rewrite(staging):
    _, options = staging
    options["responses"].update(trial_stats=[])
    source = prod_source()
    c = C.compare(cfg(), source, QUERYID, AFTER)
    assert c.verdict == COMPARE_UNTESTED and "no sample value" in c.equivalence.reason
    assert not measured_queries(source)


def test_only_a_nonempty_equivalent_input_can_supply_the_timings(staging):
    made, options = staging
    options["responses"]["compare_answer"] = lambda q: answers(rows=(0, 0) if "4711" in q else (3, 3))(q)
    c = C.compare(cfg(), prod_source(), QUERYID, AFTER)
    assert c.verdict == COMPARE_IMPROVED
    assert [a.rows_before for a in c.equivalence.sets] == [0, 3]
    assert made[0].analyzed and all("2000" in q for q in made[0].analyzed)
    assert "histogram" in c.staging.sample_values


@pytest.mark.parametrize("mismatch", [True, False])
def test_empty_statistics_samples_get_observed_alternatives_without_hiding_a_mismatch(staging, mismatch):
    made, options = staging

    def compare_rows(q):
        if "812346" in q:
            return answers(same=not mismatch)(q)
        return answers(rows=(3, 3) if "812345" in q else (0, 0))(q)

    options["responses"].update(compare_answer=compare_rows,
                                trial_joint_sample=[{"v0": "812345"}, {"v0": "812346"}])
    source = prod_source()
    c = C.compare(cfg(), source, QUERYID, AFTER)
    assert [a.rows_before for a in c.equivalence.sets] == [0, 0, 3, 3]
    if mismatch:
        assert c.verdict == COMPARE_NOT_EQUIVALENT
        assert not measured_queries(source)
    else:
        assert c.verdict == COMPARE_IMPROVED
        assert all("812345" in q for q in made[0].analyzed)
