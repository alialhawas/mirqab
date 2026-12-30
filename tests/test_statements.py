import pytest
from fakes import FakeSource, demo_responses, index_row, stmt_row, table_row

from mirqab.analyze.statements import is_normalized, preselect_roles, role_overview, select_scope
from mirqab.config import Config, ReviewSettings
from mirqab.models import PeriodStatement, StatementStat
from mirqab.pipeline import build_review
from mirqab.state import StateStore


def ps(role, qid, calls, total, query="SELECT * FROM t WHERE id = $1", days=14.0):
    return PeriodStatement(role, qid, calls, total, calls, calls * 5, 0, 0.0, query, days)


def st(role, qid, calls, total, query="SELECT 1"):
    return StatementStat(role, qid, calls, total, calls, 0, 0, 0.0, query)


def test_role_preselection():
    stats = [
        st("app", "1", 1_000_000, 9_000_000.0, "SELECT * FROM orders WHERE id = $1"),
        st("app", "2", 50, 100.0),
        st("rdsadmin", "3", 20_000, 5_000_000.0, "SELECT pg_sleep($1)"),
        st("monitor", "4", 20_000, 900_000.0, "/* RDS internal */ SELECT 1"),
        st("metabase", "5", 12, 3_000_000.0, "SELECT * FROM orders WHERE created_at > '2026-01-01'"),
        st("metabase", "6", 5_000, 1_000.0, "SELECT 1"),
    ]
    roles = {r.rolname: r for r in preselect_roles(role_overview(stats, min_calls=1000))}
    assert roles["app"].preselected
    assert not roles["rdsadmin"].preselected and roles["rdsadmin"].reason == "managed-service monitoring"
    assert not roles["monitor"].preselected
    assert not roles["metabase"].preselected and "ad-hoc" in roles["metabase"].reason
    assert roles["app"].entries == 2
    assert round(roles["metabase"].low_volume_hours * 3_600_000) == 3_000_000


def test_a_role_shows_only_statements_whose_literals_are_normalized():
    stats = [
        st("app", "1", 10, 9_000.0, "CREATE ROLE bob PASSWORD 'hunter2'"),
        st("app", "2", 10, 500.0, "SELECT * FROM orders WHERE id = $1"),
        st("app", "3", 10, 100.0, "SELECT 1"),
        st("loader", "4", 10, 100.0, "/* RDS internal */ COPY t FROM PROGRAM 'curl -u me:hunter2'"),
    ]
    roles = {r.rolname: r for r in preselect_roles(role_overview(stats, min_calls=1))}
    assert roles["app"].heaviest_query == "SELECT * FROM orders WHERE id = $1"
    assert roles["loader"].heaviest_query == ""
    assert roles["loader"].reason == "managed-service monitoring"


@pytest.mark.parametrize("sql, normalized", [
    ("SELECT id, 'hunter2' AS secret INTO new_table FROM users", False),
    ("select 1 into temp t", False),
    ("SELECT INTO empty_table FROM users", False),
    ("(SELECT 'hunter2' INTO new_table)", False),
    ("WITH x AS (SELECT 'hunter2' AS s) SELECT s INTO\nnew_table FROM x", False),
    ("WITH x AS (INSERT INTO t VALUES (1) RETURNING a) SELECT a, 'hunter2' INTO new_table FROM x", False),
    ("SELECT a /* INSERT */ INTO new_table FROM t", False),
    ('SELECT a "insert" INTO new_table FROM t', False),
    ("INSERT INTO t SELECT $1", True),
    ("WITH x AS (SELECT $1 AS a) INSERT INTO t SELECT a FROM x", True),
    ("WITH x AS (SELECT $1 AS a) MERGE /* into */ INTO t USING x ON t.a = x.a WHEN MATCHED THEN DELETE", True),
    ("WITH x AS (INSERT INTO t VALUES ($1) RETURNING a) SELECT a FROM x", True),
    ("SELECT ' into ' || $1 FROM t -- into", True),
    ('SELECT "into" FROM t', True),
    ("SELECT t.into, a AS into, into_date FROM t", True),
])
def test_a_select_that_creates_a_table_is_not_normalized(sql, normalized):
    assert is_normalized(sql) is normalized


def test_thresholds_and_ordering():
    settings = ReviewSettings(min_calls=1000, min_time_share_pct=1.0, max_findings=3)
    period = [
        ps("app", "big", 5000, 50_000.0),
        ps("app", "mid", 2000, 30_000.0),
        ps("app", "few_calls", 999, 15_000.0),
        ps("app", "dead", 0, 0.0),
        ps("app", "tiny_share", 100_000, 500.0),
        ps("app", "small", 1000, 4_000.0),
        ps("app", "commit", 50_000, 9_000.0, query="COMMIT"),
        ps("app", "fourth", 1500, 2_000.0),
        ps("bi", "other_role", 10_000, 900_000.0),
    ]
    scope = select_scope(period, settings, ["app"])
    ids = [s.queryid for s in scope.candidates]
    assert ids == ["big", "mid", "small"]
    assert "few_calls" not in {s.queryid for s in scope.statements}
    assert "dead" not in {s.queryid for s in scope.statements}
    assert scope.total_ms == 110_500.0


def test_share_is_relative_to_app_roles_only():
    settings = ReviewSettings(min_calls=1, min_time_share_pct=0, max_findings=10)
    scope = select_scope([ps("app", "a", 10, 75.0), ps("app", "b", 10, 25.0), ps("bi", "c", 10, 1e9)],
                         settings, ["app"])
    assert scope.total_ms == 100.0
    assert [s.queryid for s in scope.candidates] == ["a", "b"]


def test_other_database_users():
    from mirqab.analyze.statements import other_users

    def heavy(role, qid, calls, mean_ms, query, blocks=1000.0):
        s = ps(role, qid, calls, calls * mean_ms, query)
        s.shared_blks_hit = int(calls * blocks)
        return s

    period = [
        ps("app", "a1", 100_000, 8_000_000.0),
        heavy("metabase_user", "m1", 10, 120_000.0, "SELECT region, sum(total) FROM orders GROUP BY 1 " + "x" * 200,
              blocks=900_000),
        heavy("metabase_user", "m2", 8, 60_000.0, "SELECT count(*) FROM events"),
        heavy("metabase_user", "m3", 5, 45_000.0, "SELECT * FROM ledger_entries"),
        heavy("metabase_user", "m4", 400, 10.0, "SELECT 1"),
        heavy("rdsadmin", "r1", 50_000, 100.0, "SELECT pg_sleep($1)"),
        heavy("mirqab", "q1", 30, 10_000.0, "SELECT * FROM pg_stat_statements"),
        heavy("tiny_bi", "t1", 3, 1_000.0, "SELECT 2"),
    ]
    roles = preselect_roles(role_overview(period, min_calls=1000))
    users = other_users(period, roles, ["app"], reader="mirqab")
    assert [u.rolname for u in users] == ["metabase_user"]
    u = users[0]
    total = sum(s.total_exec_time for s in period)
    assert round(u.share_pct, 3) == round(100 * (1_200_000 + 480_000 + 225_000 + 4_000) / total, 3)
    assert [s.queryid for s in u.heaviest] == ["m1", "m2", "m3"]
    assert u.slow_statements == 3

    from mirqab.fmt import pct
    from mirqab.models import Review
    from mirqab.report_markdown import other_statement_line, other_user_summary

    review = Review(database="db", source_name="s", server_version="17", generated_at=None, period=None,
                    other_users=users)
    assert other_user_summary(review) == (f"Other database users: `metabase_user` used {pct(u.share_pct)} of "
                                          "database time; 3 statements average more than 30 s each.")
    line = other_statement_line(u.heaviest[0])
    assert line.startswith("SELECT region, sum(total) FROM orders GROUP BY 1 ")
    assert "… — 10 calls, mean 120.0 s, 900,000 blocks per call" in line
    assert len(line.split(" — ")[0]) == 121


def test_other_users_skip_session_statements_and_tiny_ones():
    from mirqab.analyze.statements import other_users

    period = [
        ps("app", "a1", 100_000, 1_000_000.0),
        ps("analyst", "h1", 4, 400_000.0, "SELECT * FROM orders o JOIN order_items i ON i.order_id = o.id"),
        ps("analyst", "b1", 2, 60_000.0, "BEGIN"),
        ps("analyst", "c1", 2, 50_000.0, "/* tool */ COMMIT"),
        ps("analyst", "s1", 2, 40_000.0, "START TRANSACTION READ ONLY"),
        ps("analyst", "s2", 9, 30_000.0, "SET search_path = public"),
        ps("analyst", "m1", 3, 20_000.0, "SELECT count(*) FROM events"),
        ps("analyst", "t1", 50, 3_000.0, "SELECT 1"),
    ]
    roles = preselect_roles(role_overview(period, min_calls=1000))
    users = other_users(period, roles, ["app"], reader="mirqab")
    assert [u.rolname for u in users] == ["analyst"]
    u = users[0]
    role_ms = 400_000 + 60_000 + 50_000 + 40_000 + 30_000 + 20_000 + 3_000
    assert round(u.hours * 3_600_000) == role_ms
    assert round(u.share_pct, 6) == round(100 * role_ms / (role_ms + 1_000_000), 6)
    assert [s.queryid for s in u.heaviest] == ["h1", "m1"]


UTILITY_WITH_VALUES = {
    "create role": ("CREATE ROLE app PASSWORD 'RolePw99'", "RolePw99"),
    "alter role": ("/* deploy */ ALTER ROLE app PASSWORD 'RolePw99'", "RolePw99"),
    "create subscription": ("CREATE SUBSCRIPTION s CONNECTION 'host=db password=S3cretPw' PUBLICATION p", "S3cretPw"),
    "copy": ("COPY (SELECT * FROM users WHERE email='jane@corp.com') TO STDOUT", "jane@corp.com"),
}


@pytest.mark.parametrize("query, value", UTILITY_WITH_VALUES.values(), ids=UTILITY_WITH_VALUES)
def test_utility_statements_and_their_values_are_never_listed(query, value):
    from mirqab.analyze.statements import other_users

    ordinary = "SELECT * FROM orders WHERE id = $1"
    period = [ps(role, f"{role}-{qid}", 5000, total, text) for role in ("app", "analyst")
              for qid, total, text in (("utility", 900_000.0, query), ("select", 100_000.0, ordinary))]
    roles = preselect_roles(role_overview(period, min_calls=1000))
    [user] = other_users(period, roles, ["app"], reader="mirqab")
    assert [s.query for s in user.heaviest] == [ordinary]
    assert value not in repr(user)
    assert round(user.hours * 3_600_000) == 1_000_000

    scope = select_scope(period, ReviewSettings(min_calls=1, min_time_share_pct=0), ["app"])
    assert [s.query for s in scope.candidates] == [ordinary]
    assert scope.total_ms == 1_000_000


@pytest.mark.parametrize("query", [
    "SELECT 1", "(SELECT 1) UNION (SELECT 2)", "WITH a AS (SELECT $1) SELECT * FROM a", "VALUES ($1)", "TABLE t",
    "INSERT INTO t VALUES ($1)", "UPDATE t SET a = $1", "DELETE FROM t", "MERGE INTO t USING s ON true",
    "/* tag */ select 1", "-- tag\nSELECT 1",
])
def test_ordinary_statements_stay_candidates(query):
    scope = select_scope([ps("app", "a", 10, 1.0, query)], ReviewSettings(min_calls=1, min_time_share_pct=0), ["app"])
    assert [s.query for s in scope.candidates] == [query]


def archive_review(table: str, other: str = "public"):
    query = f"SELECT * FROM {table} WHERE customer_ref = $1"
    responses = demo_responses()
    responses["statements"] = [stmt_row("app", 1, query, 100_000, 200.0, blocks_per_call=30_000)]
    responses["tables"] = [table_row(1, "orders", 500_000, schema="archive"),
                           table_row(2, "orders", 2_000_000, schema=other)]
    responses["indexes"] = [index_row(1, 1, "orders", "orders_ref_idx", ["note"], schema="archive"),
                            index_row(2, 2, "orders", "orders_ref_idx", ["status"], schema=other)]
    responses["foreign_keys"] = []
    responses["column_stats"] = [{"schema": other, "table_name": "orders", "column_name": "customer_ref",
                                  "inherited": False, "null_frac": 0.0, "n_distinct": 2, "top_freq": 0.5}]
    plan = [{"Plan": {"Node Type": "Seq Scan", "Relation Name": "orders", "Alias": "orders", "Plan Rows": 5,
                      "Total Cost": 100.0, "Filter": "(customer_ref = $1)"}}]
    source = FakeSource(responses, [("customer_ref", plan)])
    cfg = Config(source_type="postgres", postgres_dsn="x", review=ReviewSettings(app_roles=["app"]))
    return build_review(source, cfg, StateStore(":memory:")).findings[0]


def test_a_finding_carries_only_the_facts_of_the_schema_its_statement_names():
    f = archive_review("archive.orders")
    assert " ON archive.orders (customer_ref)" in f.candidate_index
    assert f.consequences.reltuples == 500_000
    assert [(t.name, t.reltuples) for t in f.table_facts] == [("archive.orders", 500_000)]
    assert f.facts.table("orders").schema == "archive"
    assert f.facts.column("orders", "customer_ref") is None
    assert [ix.schema for ix in f.facts.table_indexes("orders")] == ["archive"]


def test_a_finding_on_an_ambiguous_table_carries_no_guessed_facts():
    f = archive_review("orders", other="backup")
    assert f.candidate_index is None and f.consequences is None
    assert f.facts.table("orders") is None and f.facts.column("orders", "customer_ref") is None
    assert [t.name for t in f.table_facts] == ["archive.orders", "backup.orders"]


@pytest.mark.parametrize("tables, names", [
    ("public.orders", ["orders"]),
    ("archive.orders a JOIN orders o USING (id)", ["archive.orders", "orders"]),
    ("public.orders a JOIN orders o USING (id)", ["orders"]),
])
def test_each_table_the_statement_reads_is_listed_once(tables, names):
    assert [t.name for t in archive_review(tables).table_facts] == names


def test_a_table_name_without_a_schema_carries_the_facts_of_the_one_in_public():
    f = archive_review("orders")
    assert " ON orders (customer_ref)" in f.candidate_index
    assert f.consequences.reltuples == 2_000_000
    assert [(t.name, t.reltuples) for t in f.table_facts] == [("orders", 2_000_000)]
    assert f.facts.table("orders").schema == "public" and f.facts.column("orders", "customer_ref").n_distinct == 2
    assert [ix.schema for ix in f.facts.table_indexes("orders")] == ["public"]
