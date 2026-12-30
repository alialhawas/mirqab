import pytest
from fakes import FakeSource

from mirqab.sources.base import UnsafeQueryError, check_read_only
from mirqab.sqllex import mask_sql, split_comments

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


SAME_LEXER_REFUSED = {
    "stacked statements between two identifiers ending in $$": (
        "EXPLAIN (GENERIC_PLAN, FORMAT JSON) SELECT 1 AS é$$; COMMIT; BEGIN READ WRITE; DELETE FROM t; COMMIT; "
        "SELECT 1 AS é$$", "more than one statement"),
    "call between two identifiers ending in $$": (
        "SELECT id AS é$$, pg_terminate_backend(id) AS é$$ FROM t", "pg_terminate_backend"),
    "identifier starting with a symbol that is no letter": (
        "SELECT id AS €$$, pg_terminate_backend(id) AS €$$ FROM t", "pg_terminate_backend"),
    "identifier ending in a tagged quote": (
        "SELECT id AS é$a$, pg_terminate_backend(id) AS é$a$ FROM t", "pg_terminate_backend"),
    "carriage return ends a comment": (
        "SELECT count(*) --x\r, pg_terminate_backend(1)\nFROM t", "pg_terminate_backend"),
    "dollar quote with a non-ASCII tag holding a quote": (
        "SELECT $é$'$é$, pg_terminate_backend(1) --'", "pg_terminate_backend"),
    "escape string continued on the next line": (
        "SELECT E'a'\n'\\'', pg_terminate_backend(1) --'", "pg_terminate_backend"),
    "escape string continued after a comment and a carriage return": (
        "SELECT E'a' -- c\r -- d\n '\\'', pg_terminate_backend(1) --'", "pg_terminate_backend"),
    "escape string continued twice": (
        "SELECT e'a'\n'b'\r\n'\\'', pg_terminate_backend(1) --'", "pg_terminate_backend"),
    "escape string right after a number": (
        "SELECT 1e'\\'', pg_terminate_backend(1) --'", "pg_terminate_backend"),
    "keyword right after a number": ("SELECT 1INTO new_table FROM t", "INTO"),
    "row lock right after a number": ("SELECT id FROM t LIMIT 1FOR SHARE", "locks rows"),
}

SAME_LEXER_ALLOWED = {
    "identifier with a dollar sign": "SELECT a$b, a$$ FROM t",
    "write keyword inside a longer identifier": "SELECT step1update, éDELETE, delete$1 FROM t",
    "dollar-quoted string without a tag": "SELECT $$; DELETE FROM t; nextval('s')$$ AS x",
    "dollar-quoted string with a tag": "SELECT $a$; DELETE $$ FROM t; nextval('s')$a$ AS x",
    "dollar-quoted string with a non-ASCII tag": "SELECT $é$; DELETE FROM t$é$ AS x",
    "comment marker inside a literal": "SELECT '-- ; DELETE' AS x, 'nextval(' AS y FROM t",
    "non-ASCII text inside a literal": "SELECT 'é$$; DELETE FROM t; $$ مرحبا' AS é FROM t",
    "CRLF line endings": "SELECT id -- the ; id\r\nFROM t\r\nWHERE a = 'x'\r\n",
    "backslash in an ordinary string": "SELECT 'a\\' AS x, 'nextval(1); b' AS y",
    "ordinary string continued on the next line": "SELECT 'a'\n'b\\' AS x, '; DELETE' AS y",
    "new string after an escape string on the same line": "SELECT E'a', '\\' AS x, '; DELETE' AS y",
    "literal continued on the next line": "SELECT E'\\'; DELETE'\n'\\'; DELETE' AS x",
}


@pytest.mark.parametrize(("sql", "reason"), SAME_LEXER_REFUSED.values(), ids=SAME_LEXER_REFUSED)
def test_text_postgresql_runs_is_not_hidden_from_the_guard(sql, reason):
    with pytest.raises(UnsafeQueryError, match=reason):
        check_read_only(sql)


@pytest.mark.parametrize("sql", SAME_LEXER_ALLOWED.values(), ids=SAME_LEXER_ALLOWED)
def test_text_postgresql_does_not_run_is_masked(sql):
    check_read_only(sql)


def test_masking_keeps_every_position():
    sql = "SELECT é$$, $é$q$é$, E'a'\r\n'\\'' --c\r, x\nFROM t"
    assert mask_sql(sql) == "SELECT é$$, $é$ $é$, E' '\r\n'  '    \r, x\nFROM t"


def test_a_carriage_return_ends_a_leading_and_a_trailing_comment():
    assert split_comments("-- a\rSELECT 1 --b\r, 2 -- c") == (["a"], "SELECT 1 --b\r, 2", ["c"])
