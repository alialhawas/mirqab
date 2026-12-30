import shutil
import socket
import subprocess
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from typer.testing import CliRunner

from mirqab import cli
from mirqab.config import Config, ReviewSettings, save_config
from mirqab.pipeline import build_review
from mirqab.readonly import assess, reader_role_sql
from mirqab.report_markdown import render_markdown
from mirqab.report_slack import render_slack
from mirqab.sources.base import SourceError, UnsafeQueryError
from mirqab.sources.postgres import PostgresSource
from mirqab.state import StateStore

pytestmark = pytest.mark.integration

IMAGE = "postgres:17-alpine"
UPDATE = ('UPDATE "CheckoutSessions" AS u SET "EndReason" = %s, "DisconnectedAt" = %s '
          'WHERE u."ConnectionId" = %s AND u."DisconnectedAt" IS NULL')

SETUP = [
    "CREATE EXTENSION pg_stat_statements",
    "CREATE ROLE app LOGIN PASSWORD 'app'",
    "CREATE ROLE it_reader LOGIN PASSWORD 'reader'",
    "GRANT pg_read_all_stats TO it_reader",
    "GRANT pg_read_all_data TO it_reader",
    "GRANT CONNECT ON DATABASE postgres TO it_reader",
    """CREATE TABLE "CheckoutSessions" (
           "Id" bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
           "UserId" uuid NOT NULL,
           "ConnectionId" text NOT NULL,
           "DeviceInfo" text NOT NULL,
           "ConnectedAt" timestamptz NOT NULL,
           "DisconnectedAt" timestamptz,
           "EndReason" text)""",
    """INSERT INTO "CheckoutSessions"
           ("UserId", "ConnectionId", "DeviceInfo", "ConnectedAt", "DisconnectedAt", "EndReason")
       SELECT gen_random_uuid(), 'conn-' || (i % 1000), md5(i::text) || md5((i * 7)::text),
              now() - make_interval(secs => i),
              CASE WHEN i >= 299000 THEN NULL ELSE now() END,
              CASE WHEN i >= 299000 THEN NULL ELSE 'closed' END
         FROM generate_series(0, 299999) AS i""",
    'CREATE INDEX "IX_CheckoutSessions_ConnectionId" ON "CheckoutSessions" ("ConnectionId")',
    'CREATE INDEX "IX_CheckoutSessions_DeviceInfo" ON "CheckoutSessions" ("DeviceInfo")',
    'GRANT SELECT, UPDATE ON "CheckoutSessions" TO app',
    'CREATE TABLE "Orders" (id bigint PRIMARY KEY, note text)',
    "CREATE ROLE one_writer LOGIN PASSWORD 'writer'",
    'GRANT SELECT ON ALL TABLES IN SCHEMA public TO one_writer',
    'GRANT INSERT ON "Orders" TO one_writer',
    'VACUUM ANALYZE "CheckoutSessions"',
    "SELECT pg_stat_statements_reset()",
]


def docker_available() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@dataclass
class Server:
    port: int

    def dsn(self, user: str, password: str, database: str = "postgres") -> str:
        return f"postgresql://{user}:{password}@127.0.0.1:{self.port}/{database}"

    @property
    def reader(self) -> str:
        return self.dsn("it_reader", "reader")


@pytest.fixture(scope="module")
def postgres():
    if not docker_available():
        pytest.skip("Docker is not available")
    import psycopg

    name = f"mirqab-it-{uuid.uuid4().hex[:8]}"
    port = free_port()
    try:
        subprocess.run(
            ["docker", "run", "-d", "--rm", "--name", name, "-e", "POSTGRES_PASSWORD=pw",
             "-p", f"127.0.0.1:{port}:5432", IMAGE,
             "-c", "shared_preload_libraries=pg_stat_statements", "-c", "track_io_timing=on"],
            check=True, capture_output=True, timeout=300,
        )
        admin = f"postgresql://postgres:pw@127.0.0.1:{port}/postgres"
        deadline = time.time() + 90
        while True:
            try:
                conn = psycopg.connect(admin, autocommit=True, connect_timeout=3)
                break
            except psycopg.OperationalError:
                if time.time() > deadline:
                    raise
                time.sleep(1)
        with conn:
            for statement in SETUP:
                conn.execute(statement)
            guide = reader_role_sql("postgres", ["public"]).replace("<choose a password>", "guide-pw")
            for statement in guide.split(";\n"):
                conn.execute(statement.rstrip(";"))
        with psycopg.connect(f"postgresql://app:app@127.0.0.1:{port}/postgres") as app:
            for k in range(1200):
                app.execute(UPDATE, ("Disconnected", datetime.now(UTC), f"conn-{k % 1000}"))
                app.rollback()
        yield Server(port)
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True, timeout=60)


def test_pipeline_against_real_postgres(postgres, tmp_path):
    cfg = Config(source_type="postgres", postgres_dsn=postgres.reader, review=ReviewSettings(app_roles=["app"]))
    with PostgresSource(postgres.reader) as source:
        review = build_review(source, cfg, StateStore(tmp_path / "state.db"))

    slack = render_slack(review)
    markdown = render_markdown(review)
    print("\n" + "\n\n".join(slack.thread_messages()))

    assert review.period.first_run
    finding = next(f for f in review.findings if "CheckoutSessions" in f.tables)
    assert finding.statement.calls == 1200
    assert finding.diagnosis == "index_then_filter", finding.explanation
    assert 'ON "CheckoutSessions" ("ConnectionId") WHERE "DisconnectedAt" IS NULL' in finding.candidate_index
    assert finding.consequences is not None
    disconnected = finding.facts.column("CheckoutSessions", "DisconnectedAt")
    assert disconnected is not None and 0 < disconnected.null_frac < 0.05 and disconnected.avg_width == 8
    p = finding.index_projection
    assert p is not None and p.basis == "production statistics only; rows: production statistics"
    assert 0 < p.share_saved_pct <= finding.share_pct
    assert p.rows_estimate_after < 10 and p.blocks_per_call_after < finding.statement.blocks_per_call
    assert not p.counted and p.not_counted_reason == "untested"
    assert "Expected on production: not counted. If production used it: ~" in markdown
    unused = [u.index.name for u in review.hygiene.unused]
    assert "IX_CheckoutSessions_DeviceInfo" in unused
    assert "IX_CheckoutSessions_ConnectionId" not in unused
    assert "CheckoutSessions_pkey" not in unused
    assert "index_then_filter" in markdown
    assert "IX_CheckoutSessions_DeviceInfo" in slack.summary + "\n".join(slack.details)


class PlaceholderOnlySource(PostgresSource):
    supports_generic_plan = False


def test_placeholder_plans_give_the_same_finding(postgres, tmp_path):
    cfg = Config(source_type="postgres", postgres_dsn=postgres.reader, review=ReviewSettings(app_roles=["app"]))
    with PostgresSource(postgres.reader) as source:
        generic = build_review(source, cfg, StateStore(tmp_path / "generic.db"))
    with PlaceholderOnlySource(postgres.reader) as source:
        substituted = build_review(source, cfg, StateStore(tmp_path / "substituted.db"))

    def presence(review):
        return next(f for f in review.findings if "CheckoutSessions" in f.tables)

    a, b = presence(generic), presence(substituted)
    print(f"\ngeneric plan:     {a.plan_note}\n  nodes: {a.plan_shape}")
    print(f"placeholder plan: {b.plan_note}\n  nodes: {b.plan_shape}\n  why: {b.explanation}")
    assert a.plan_note.startswith("generic plan")
    assert b.plan_note.startswith("plan with placeholder values")
    assert b.diagnosis == a.diagnosis == "index_then_filter"
    assert b.candidate_index == a.candidate_index
    assert 'ON "CheckoutSessions" ("ConnectionId") WHERE "DisconnectedAt" IS NULL' in b.candidate_index
    assert "InitPlan" not in b.explanation


def test_superuser_and_table_owner_are_not_read_only(postgres):
    with PostgresSource(postgres.dsn("postgres", "pw")) as source:
        report = assess(source)
    print("\n" + "\n".join(report.problems))
    assert not report.ok
    assert report.problems[0] == "Role postgres is a superuser."
    assert any(p.startswith('Role postgres can create schemas in database "postgres"') for p in report.problems)
    assert any("can INSERT, UPDATE, DELETE or TRUNCATE on 2 tables" in p and '"Orders"' in p
               for p in report.problems)
    assert any(p.startswith("Role postgres owns 2 tables") for p in report.problems)
    assert report.schemas == ["public"]


def test_role_from_the_guidance_sql_passes_and_runs(postgres, tmp_path, monkeypatch):
    dsn = postgres.dsn("mirqab_reader", "guide-pw")
    with PostgresSource(dsn) as source:
        report = assess(source)
    assert report.ok, report.problems
    assert report.role == "mirqab_reader"

    config = tmp_path / "config.toml"
    save_config(Config(source_type="postgres", llm_provider="anthropic", review=ReviewSettings(app_roles=["app"])),
                config)
    monkeypatch.setenv("MIRQAB_POSTGRES_DSN", dsn)
    runner = CliRunner()
    state = str(tmp_path / "state.db")
    result = runner.invoke(cli.app, ["check", "--config", str(config), "--state", state])
    print("\n" + result.output)
    assert result.exit_code == 0, result.output
    assert "role mirqab_reader cannot change data" in result.output
    result = runner.invoke(cli.app, ["run", "--dry-run", "--no-llm", "--config", str(config), "--state", state,
                                     "--output", str(tmp_path / "r.md")])
    assert result.exit_code == 0, result.output
    assert "end of dry run" in result.output and "LLM explanations" not in result.output


def test_select_plus_insert_on_one_table_is_refused(postgres):
    with PostgresSource(postgres.dsn("one_writer", "writer")) as source:
        report = assess(source)
    assert not report.ok
    assert report.problems == ['Role one_writer can INSERT, UPDATE, DELETE or TRUNCATE on 1 table '
                               '(for example "Orders").']


ROLES_SETUP = [
    "CREATE TABLE orders (id bigint PRIMARY KEY, note text)",
    "INSERT INTO orders SELECT i, 'n' FROM generate_series(1, 3) i",
    "CREATE VIEW open_orders AS SELECT id, note FROM orders",
    "CREATE MATERIALIZED VIEW totals AS SELECT count(*) AS n FROM orders",
    "CREATE SEQUENCE ticket_seq",
    "CREATE FOREIGN DATA WRAPPER nothing",
    "CREATE SERVER elsewhere FOREIGN DATA WRAPPER nothing",
    "CREATE FOREIGN TABLE remote_orders (id bigint) SERVER elsewhere",
    "CREATE ROLE table_owner",
    "CREATE TABLE owned_orders (id bigint)",
    "ALTER TABLE owned_orders OWNER TO table_owner",
    "ALTER MATERIALIZED VIEW totals OWNER TO table_owner",
    "CREATE ROLE writer_group",
    "GRANT DELETE ON orders TO writer_group",
    "CREATE ROLE boss SUPERUSER",
    "CREATE ROLE boss_member NOINHERIT",
    "GRANT boss TO boss_member",
    "CREATE ROLE role_maker CREATEROLE",
]

WRITING_ROLES = {
    "UPDATE on an auto-updatable view": (["GRANT UPDATE ON open_orders TO {role}"], "1 view", "open_orders"),
    "INSERT on a foreign table": (["GRANT INSERT ON remote_orders TO {role}"], "1 foreign table", "remote_orders"),
    "UPDATE on one column": (["GRANT UPDATE (note) ON orders TO {role}"], "columns of 1 table", "orders"),
    "INSERT on one column": (["GRANT INSERT (id) ON orders TO {role}"], "columns of 1 table", "orders"),
    "NOINHERIT member of the table owner": (["GRANT table_owner TO {role}"], "owns 1 table", "owned_orders"),
    "NOINHERIT member of a role with DELETE": (["GRANT writer_group TO {role}"], "on 1 table", "orders"),
    "NOINHERIT member of a superuser role": (["GRANT boss TO {role}"], "member of 1 role", "boss (SUPERUSER)"),
    "indirect member of a superuser role": (["GRANT boss_member TO {role}"], "member of 1 role", "boss (SUPERUSER)"),
    "member of a CREATEROLE role": (["GRANT role_maker TO {role}"], "member of 1 role", "role_maker (CREATEROLE)"),
    "USAGE on a sequence": (["GRANT USAGE ON SEQUENCE ticket_seq TO {role}"], "1 sequence", "ticket_seq"),
    "UPDATE on a sequence": (["GRANT UPDATE ON SEQUENCE ticket_seq TO {role}"], "1 sequence", "ticket_seq"),
}

READING_ROLES = {
    "SELECT on tables, a view and a sequence": ["GRANT SELECT ON orders, open_orders, totals, remote_orders TO {role}",
                                                "GRANT SELECT ON SEQUENCE ticket_seq TO {role}"],
    "SELECT on one column": ["GRANT SELECT (id) ON orders TO {role}"],
    "member of the reading roles": ["GRANT pg_read_all_data, pg_monitor TO {role}"],
}


@pytest.fixture(scope="module")
def roles(postgres):
    import psycopg

    with psycopg.connect(postgres.dsn("postgres", "pw"), autocommit=True) as conn:
        conn.execute("CREATE DATABASE roles")
    with psycopg.connect(postgres.dsn("postgres", "pw", "roles"), autocommit=True) as conn:
        for statement in ROLES_SETUP:
            conn.execute(statement)
        yield conn


@pytest.fixture
def login(postgres, roles):
    """A fresh NOINHERIT login role with the given grants; returns its DSN."""
    name = f"it_{uuid.uuid4().hex[:8]}"

    def create(grants: list[str]) -> str:
        roles.execute(f"CREATE ROLE {name} LOGIN NOINHERIT PASSWORD 'pw'")
        for grant in grants:
            roles.execute(grant.format(role=name))
        return postgres.dsn(name, "pw", "roles")

    yield create
    roles.execute(f"DROP OWNED BY {name}")
    roles.execute(f"DROP ROLE {name}")


@pytest.mark.parametrize("grants, what, example", WRITING_ROLES.values(), ids=WRITING_ROLES)
def test_a_role_that_can_write_another_way_is_refused(login, grants, what, example):
    with PostgresSource(login(grants)) as source:
        report = assess(source)
    assert not report.ok and not report.role_ok
    assert any(what in p and f'"{example}"' in p for p in report.problems), report.problems


@pytest.mark.parametrize("grants", READING_ROLES.values(), ids=READING_ROLES)
def test_a_role_that_only_reads_passes(login, grants):
    with PostgresSource(login(grants)) as source:
        report = assess(source)
    assert report.ok, report.problems


class UnguardedSource(PostgresSource):
    """Sends what the guard would refuse, to see what the server does with it."""

    def query(self, sql: str) -> list[dict]:
        return self._execute(sql)


STACKED = ("EXPLAIN (GENERIC_PLAN, FORMAT JSON) SELECT 1 AS é$$; COMMIT; BEGIN READ WRITE; DELETE FROM orders; "
           "COMMIT; SELECT 1 AS é$$")
HIDDEN_CALLS = {
    "between two identifiers ending in $$": "SELECT id AS é$$, nextval('ticket_seq') AS é$$ FROM orders",
    "after a carriage return": "SELECT 1 --x\r, nextval('ticket_seq')\nFROM orders",
    "after a continued escape string": "SELECT E'a'\n'\\'', nextval('ticket_seq') --'",
}


def _state(conn) -> tuple:
    return (conn.execute("SELECT count(*) FROM orders").fetchone(),
            conn.execute("SELECT last_value, is_called FROM ticket_seq").fetchone())


def test_statements_hidden_from_a_naive_lexer_are_refused_and_change_nothing(postgres, roles):
    before = _state(roles)
    with PostgresSource(postgres.dsn("postgres", "pw", "roles")) as source:
        for sql in (STACKED, *HIDDEN_CALLS.values()):
            with pytest.raises(UnsafeQueryError):
                source.query(sql)
    assert _state(roles) == before


@pytest.mark.parametrize("sql", HIDDEN_CALLS.values(), ids=HIDDEN_CALLS)
def test_postgresql_does_run_the_hidden_call(postgres, roles, sql):
    with UnguardedSource(postgres.dsn("postgres", "pw", "roles")) as source:
        with pytest.raises(SourceError, match=r"cannot execute nextval\(\)"):
            source.query(sql)


def test_postgresql_reads_these_texts_the_way_the_masker_does(postgres):
    with PostgresSource(postgres.reader) as source:
        assert source.query("SELECT 1 AS é$$, 2 AS €$$, 3 AS a$b") == [{"é$$": 1, "€$$": 2, "a$b": 3}]
        assert source.query("SELECT $é$; DELETE$é$ AS x, $$--$$ AS y") == [{"x": "; DELETE", "y": "--"}]
        assert source.query("SELECT 1 AS a --x\r, 2 AS b") == [{"a": 1, "b": 2}]
        assert source.query("SELECT E'a' -- c\r\n'\\'b' AS x, 'a'\n'b\\' AS y") == [{"x": "a'b", "y": "ab\\"}]


@pytest.mark.parametrize("sql", [STACKED, "SELECT 1; SELECT 2",
                                 "EXPLAIN (GENERIC_PLAN) SELECT id FROM orders WHERE id = $1; SELECT 2"])
def test_the_server_refuses_several_statements_the_guard_let_through(postgres, roles, sql):
    before = _state(roles)
    with UnguardedSource(postgres.dsn("postgres", "pw", "roles")) as source:
        with pytest.raises(SourceError, match="multiple commands"):
            source.query(sql)
        assert source.query("SELECT 1 AS one") == [{"one": 1}]
    assert _state(roles) == before


def test_one_statement_keeps_its_values_types_and_generic_plans(postgres, roles):
    with PostgresSource(postgres.dsn("postgres", "pw", "roles")) as source:
        rows = source.query("SELECT 1 AS i, 2.5::numeric AS n, '{\"a\": 1}'::jsonb AS j, '100% %s' AS p, NULL AS z")
        assert rows == [{"i": 1, "n": Decimal("2.5"), "j": {"a": 1}, "p": "100% %s", "z": None}]
        for condition in ("id = $1", "id = $2 AND note LIKE '%s'"):
            plan = source.query(f"EXPLAIN (GENERIC_PLAN, FORMAT JSON) SELECT id FROM orders WHERE {condition}")
            assert plan[0]["QUERY PLAN"][0]["Plan"]["Relation Name"] == "orders"


class OwnSessionSource(PostgresSource):
    """Reads with the role's own session settings, as a pooled Metabase connection does."""

    def query(self, sql: str) -> list[dict]:
        self._conn.execute("RESET standard_conforming_strings")
        return super().query(sql)


def test_backslash_escapes_in_ordinary_strings_are_turned_off_or_refused(login, roles):
    dsn = login([])
    roles.execute(f"ALTER ROLE {dsn.split('/')[2].split(':')[0]} SET standard_conforming_strings = off")
    with PostgresSource(dsn) as source:
        assert assess(source).ok
        assert source.query("SELECT 'a\\' AS x") == [{"x": "a\\"}]
    with OwnSessionSource(dsn) as source:
        report = assess(source)
    assert not report.ok and report.role_ok
    assert "standard_conforming_strings" in report.problems[0]
