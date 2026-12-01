import pytest
from fakes import FakeSource

from mirqab.sources.base import UnsafeQueryError, check_read_only

ALLOWED = [
    "SELECT 1",
    "  select * from pg_stat_statements;",
    "/* mirqab:x */ SELECT 1",
    "-- leading comment\nSELECT 1",
    "WITH a AS (SELECT 1) SELECT * FROM a",
    "SHOW server_version",
    "EXPLAIN (GENERIC_PLAN, FORMAT JSON) UPDATE t SET a = $1 WHERE id = $2",
    "EXPLAIN SELECT * FROM t",
    "SELECT 'a;b' AS semicolon_in_string",
    "SELECT $$; DELETE FROM t$$ AS dollar_quoted",
    'SELECT "weird;name" FROM t',
    "SELECT 1 -- trailing; comment",
    "(SELECT 1)",
    "SELECT 'explain analyze' AS text_only",
    "SELECT 'U&' AS label",
    "SELECT 'U&''x'' UESCAPE ''!''' AS escaped_text",
    'SELECT "u&x", "uescape" FROM t',
    "SELECT 1 -- U&'x' UESCAPE '!'",
    "SELECT $$U&'x'$$ AS dollar_quoted",
    "SELECT menu&'1'::int FROM t",
    'EXPLAIN SELECT "AnalyzedAt" FROM t',
]

REJECTED = [
    ("DELETE FROM t", "DELETE"),
    ("UPDATE t SET a = 1", "UPDATE"),
    ("INSERT INTO t VALUES (1)", "INSERT"),
    ("DROP TABLE t", "DROP"),
    ("VACUUM t", "VACUUM"),
    ("SELECT 1; DELETE FROM t", "more than one statement"),
    ("SELECT 1; SELECT 2", "more than one statement"),
    ("EXPLAIN ANALYZE DELETE FROM t", "EXPLAIN ANALYZE"),
    ("EXPLAIN (ANALYZE, BUFFERS) SELECT 1", "EXPLAIN ANALYZE"),
    ("EXPLAIN (FORMAT JSON, ANALYSE true) SELECT 1", "EXPLAIN ANALYZE"),
    ("WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d", "DELETE"),
    ("SELECT * INTO new_table FROM t", "INTO"),
    ("SELECT * FROM t FOR UPDATE", "UPDATE"),
    ("SELECT * FROM t FOR SHARE", "locks rows"),
    ("SELECT pg_stat_statements_reset()", "pg_stat_statements_reset"),
    ("SELECT pg_terminate_backend(123)", "pg_terminate_backend"),
    ("SELECT set_config('default_transaction_read_only', 'off', false)", "set_config"),
    ('SELECT "pg_terminate_backend"(123)', "pg_terminate_backend"),
    ("SELECT hypopg_reset()", "hypopg_reset"),
    ('SELECT public."hypopg_reset" ()', "hypopg_reset"),
    ("SELECT * FROM hypopg_create_index('CREATE INDEX ON t (a)')", "hypopg_create_index"),
    ("SELECT hypopg_drop_index(13630)", "hypopg_drop_index"),
    ("SELECT * FROM hypopg()", "hypopg"),
    ("WITH h AS (SELECT * FROM hypopg_create_index('CREATE INDEX ON t (a)')) SELECT * FROM h",
     "hypopg_create_index"),
    ("", "empty"),
    ("   -- only a comment", "empty"),
    ('EXPLAIN ("analyze") DELETE FROM t', "EXPLAIN ANALYZE"),
    ('EXPLAIN (FORMAT JSON, "analyse" true) SELECT 1', "EXPLAIN ANALYZE"),
    ("SELECT U&'\\0441'", r"Unicode escape \(U&'…'\)"),
    ('select u& "x"', r'Unicode escape \(U&"…"\)'),
    ("SELECT U&'d!0061t' UESCAPE '!'", "Unicode escape"),
    ("SELECT 'x' uescape '!'", r"Unicode escape \(UESCAPE\)"),
    ('SELECT U&"nextv\\0061l"(\'s\')', "Unicode escape"),
    ("EXPLAIN SELECT U&'\\0441'", "Unicode escape"),
    ("SELECT /* c */ u&\n'x'", "Unicode escape"),
]


@pytest.mark.parametrize("sql", ALLOWED)
def test_allowed(sql):
    check_read_only(sql)


@pytest.mark.parametrize(("sql", "reason"), REJECTED)
def test_rejected(sql, reason):
    with pytest.raises(UnsafeQueryError, match=reason):
        check_read_only(sql)


def test_source_applies_guard_before_executing():
    source = FakeSource({})
    with pytest.raises(UnsafeQueryError):
        source.query("DELETE FROM t")
    assert source.queries == []
