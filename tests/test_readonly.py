import httpx
import pytest
from fakes import FakeSource, readonly_row

from mirqab.readonly import READONLY_SQL, assess, guidance, next_step, reader_role_sql
from mirqab.sources.base import check_read_only
from mirqab.sources.metabase import ADMIN_KEY_PROBLEM, MetabaseSource


def source(**kw) -> FakeSource:
    return FakeSource({"readonly": [readonly_row(**kw)]})


def test_query_passes_the_guard_and_is_one_statement():
    check_read_only(READONLY_SQL)
    s = source()
    assess(s)
    assert len(s.queries) == 1


def test_reader_role_is_ok():
    report = assess(source())
    assert report.ok and report.role_ok and report.problems == []
    assert report.database == "shop" and report.schemas == ["public"]


def test_every_problem_is_one_plain_sentence():
    report = assess(source(role="app_owner", rolsuper=True, rolcreatedb=True, rolcreaterole=True, rolreplication=True,
                           rolbypassrls=True, write_roles='["pg_write_all_data"]', database_create=True,
                           create_schema_count=2, create_schemas='["app", "public"]', writable_count=212,
                           writable='["Orders", "Users"]', owned_count=1, owned='["Orders"]'))
    assert not report.ok and not report.role_ok
    assert report.problems[:5] == [
        "Role app_owner is a superuser.",
        "Role app_owner can create databases (CREATEDB).",
        "Role app_owner can create and change roles (CREATEROLE).",
        "Role app_owner can start replication (REPLICATION).",
        "Role app_owner bypasses row-level security (BYPASSRLS).",
    ]
    text = "\n".join(report.problems)
    assert "is a member of pg_write_all_data" in text
    assert 'can create schemas in database "shop".' in text
    assert 'can create objects in 2 schemas (for example "app", "public").' in text
    assert "REVOKE CREATE ON SCHEMA public FROM PUBLIC" not in text
    assert ('Role app_owner can INSERT, UPDATE, DELETE or TRUNCATE on 212 tables (for example "Orders", "Users").'
            in text)
    assert 'Role app_owner owns 1 table (for example "Orders").' in text


@pytest.mark.parametrize("columns, words", [
    (dict(admin_role_count=7, admin_roles='["boss (SUPERUSER)", "ops (CREATEDB, CREATEROLE)"]'),
     ["member of 7 roles", '"boss (SUPERUSER)"', '"ops (CREATEDB, CREATEROLE)"']),
    (dict(writable_view_count=1, writable_views='["open_orders"]'), ["1 view", '"open_orders"']),
    (dict(writable_foreign_count=2, writable_foreign='["f1", "f2"]'), ["2 foreign tables", '"f1", "f2"']),
    (dict(column_writable_count=1, column_writable='["Orders"]'), ["columns of 1 table", '"Orders"']),
    (dict(sequence_count=12, sequences='["a_seq", "b_seq"]'), ["12 sequences", '"a_seq", "b_seq"']),
    (dict(owned_other_count=1, owned_other='["totals"]'), ["owns 1 ", '"totals"']),
], ids=["administrator role", "view", "foreign table", "column grant", "sequence", "owned materialized view"])
def test_other_ways_to_write_are_refused_and_named(columns, words):
    report = assess(source(**columns))
    assert not report.ok and not report.role_ok
    (problem,) = report.problems
    assert all(w in problem for w in words), problem


@pytest.mark.parametrize("value, refused", [("off", True), ("on", False)])
def test_backslash_escapes_in_ordinary_strings_are_refused(value, refused):
    report = assess(source(standard_conforming_strings=value))
    assert report.ok is not refused
    if refused:
        text = guidance(report, "metabase")
        assert "SET standard_conforming_strings = on" in text
        assert "CREATE ROLE" not in text


def test_public_schema_hint_on_postgres_14():
    report = assess(source(version_num=140010, create_schema_count=1, create_schemas='["public"]'))
    assert report.problems == ['Role mirqab can create objects in 1 schema (for example "public"). PostgreSQL 14 and '
                               "older give every role CREATE on schema public; REVOKE CREATE ON SCHEMA public FROM "
                               "PUBLIC removes it."]


def test_role_sql_uses_detected_names_and_quotes_them():
    sql = reader_role_sql("shop", ["public", 'we"ird'])
    assert sql.splitlines() == [
        "CREATE ROLE mirqab_reader LOGIN PASSWORD '<choose a password>';",
        'GRANT CONNECT ON DATABASE "shop" TO mirqab_reader;',
        "GRANT pg_read_all_stats TO mirqab_reader;",
        'GRANT USAGE ON SCHEMA "public" TO mirqab_reader;',
        'GRANT SELECT ON ALL TABLES IN SCHEMA "public" TO mirqab_reader;',
        'ALTER DEFAULT PRIVILEGES IN SCHEMA "public" GRANT SELECT ON TABLES TO mirqab_reader;',
        'GRANT USAGE ON SCHEMA "we""ird" TO mirqab_reader;',
        'GRANT SELECT ON ALL TABLES IN SCHEMA "we""ird" TO mirqab_reader;',
        'ALTER DEFAULT PRIVILEGES IN SCHEMA "we""ird" GRANT SELECT ON TABLES TO mirqab_reader;',
        "ALTER ROLE mirqab_reader SET default_transaction_read_only = on;",
    ]
    generic = reader_role_sql()
    assert 'DATABASE "<db>"' in generic and 'SCHEMA "<schema>"' in generic


@pytest.mark.parametrize("source_type, expected", [("metabase", "Admin → Databases"), ("postgres", "in the DSN")])
def test_guidance_names_the_next_step(source_type, expected):
    report = assess(source(rolsuper=True))
    text = guidance(report, source_type)
    assert "Role mirqab is a superuser." in text
    assert "CREATE ROLE mirqab_reader" in text
    assert expected in text and expected in next_step(source_type)


class KeyedSource(FakeSource):
    def access_problems(self):
        return [ADMIN_KEY_PROBLEM]


def test_source_level_problems_block_without_role_sql():
    report = assess(KeyedSource({"readonly": [readonly_row()]}))
    assert not report.ok and report.role_ok
    text = guidance(report, "metabase")
    assert ADMIN_KEY_PROBLEM in text and "CREATE ROLE" not in text


def metabase(handler) -> MetabaseSource:
    return MetabaseSource("https://mb.example.com", "mb_KEY1234567890", 3, transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("superuser, expected", [(True, [ADMIN_KEY_PROBLEM]), (False, [])])
def test_metabase_admin_key_check(superuser, expected):
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path, request.headers.get("x-api-key")))
        return httpx.Response(200, json={"id": 13, "is_superuser": superuser})

    assert metabase(handler).access_problems() == expected
    assert seen == [("GET", "/api/user/current", "mb_KEY1234567890")]


def test_metabase_key_check_that_cannot_run_blocks():
    problems = metabase(lambda r: httpx.Response(404, json={"message": "nope"})).access_problems()
    assert problems and "HTTP 404" in problems[0]
