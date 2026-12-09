import shutil
import socket
import subprocess
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
from typer.testing import CliRunner

from mirqab import cli
from mirqab.config import Config, ReviewSettings, save_config
from mirqab.pipeline import build_review
from mirqab.readonly import assess, reader_role_sql
from mirqab.report_markdown import render_markdown
from mirqab.report_slack import render_slack
from mirqab.sources.postgres import PostgresSource
from mirqab.state import StateStore

pytestmark = pytest.mark.integration

IMAGE = "postgres:17-alpine"
UPDATE = ('UPDATE "UserPresenceSessions" AS u SET "EndReason" = %s, "DisconnectedAt" = %s '
          'WHERE u."ConnectionId" = %s AND u."DisconnectedAt" IS NULL')

SETUP = [
    "CREATE EXTENSION pg_stat_statements",
    "CREATE ROLE app LOGIN PASSWORD 'app'",
    "CREATE ROLE it_reader LOGIN PASSWORD 'reader'",
    "GRANT pg_read_all_stats TO it_reader",
    "GRANT pg_read_all_data TO it_reader",
    "GRANT CONNECT ON DATABASE postgres TO it_reader",
    """CREATE TABLE "UserPresenceSessions" (
           "Id" bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
           "UserId" uuid NOT NULL,
           "ConnectionId" text NOT NULL,
           "DeviceInfo" text NOT NULL,
           "ConnectedAt" timestamptz NOT NULL,
           "DisconnectedAt" timestamptz,
           "EndReason" text)""",
    """INSERT INTO "UserPresenceSessions"
           ("UserId", "ConnectionId", "DeviceInfo", "ConnectedAt", "DisconnectedAt", "EndReason")
       SELECT gen_random_uuid(), 'conn-' || (i % 1000), md5(i::text) || md5((i * 7)::text),
              now() - make_interval(secs => i),
              CASE WHEN i >= 299000 THEN NULL ELSE now() END,
              CASE WHEN i >= 299000 THEN NULL ELSE 'closed' END
         FROM generate_series(0, 299999) AS i""",
    'CREATE INDEX "IX_UserPresenceSessions_ConnectionId" ON "UserPresenceSessions" ("ConnectionId")',
    'CREATE INDEX "IX_UserPresenceSessions_DeviceInfo" ON "UserPresenceSessions" ("DeviceInfo")',
    'GRANT SELECT, UPDATE ON "UserPresenceSessions" TO app',
    'CREATE TABLE "Orders" (id bigint PRIMARY KEY, note text)',
    "CREATE ROLE one_writer LOGIN PASSWORD 'writer'",
    'GRANT SELECT ON ALL TABLES IN SCHEMA public TO one_writer',
    'GRANT INSERT ON "Orders" TO one_writer',
    'VACUUM ANALYZE "UserPresenceSessions"',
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

    def dsn(self, user: str, password: str) -> str:
        return f"postgresql://{user}:{password}@127.0.0.1:{self.port}/postgres"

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
    finding = next(f for f in review.findings if "UserPresenceSessions" in f.tables)
    assert finding.statement.calls == 1200
    assert finding.diagnosis == "index_then_filter", finding.explanation
    assert 'ON "UserPresenceSessions" ("ConnectionId") WHERE "DisconnectedAt" IS NULL' in finding.candidate_index
    assert finding.consequences is not None
    disconnected = finding.facts.column("UserPresenceSessions", "DisconnectedAt")
    assert disconnected is not None and 0 < disconnected.null_frac < 0.05 and disconnected.avg_width == 8
    p = finding.index_projection
    assert p is not None and p.basis == "production statistics only; rows: production statistics"
    assert 0 < p.share_saved_pct <= finding.share_pct
    assert p.rows_estimate_after < 10 and p.blocks_per_call_after < finding.statement.blocks_per_call
    assert not p.counted and p.not_counted_reason == "untested"
    assert "Expected on production: not counted. If production used it: ~" in markdown
    unused = [u.index.name for u in review.hygiene.unused]
    assert "IX_UserPresenceSessions_DeviceInfo" in unused
    assert "IX_UserPresenceSessions_ConnectionId" not in unused
    assert "UserPresenceSessions_pkey" not in unused
    assert "index_then_filter" in markdown
    assert "IX_UserPresenceSessions_DeviceInfo" in slack.summary + "\n".join(slack.details)


class PlaceholderOnlySource(PostgresSource):
    supports_generic_plan = False


def test_placeholder_plans_give_the_same_finding(postgres, tmp_path):
    cfg = Config(source_type="postgres", postgres_dsn=postgres.reader, review=ReviewSettings(app_roles=["app"]))
    with PostgresSource(postgres.reader) as source:
        generic = build_review(source, cfg, StateStore(tmp_path / "generic.db"))
    with PlaceholderOnlySource(postgres.reader) as source:
        substituted = build_review(source, cfg, StateStore(tmp_path / "substituted.db"))

    def presence(review):
        return next(f for f in review.findings if "UserPresenceSessions" in f.tables)

    a, b = presence(generic), presence(substituted)
    print(f"\ngeneric plan:     {a.plan_note}\n  nodes: {a.plan_shape}")
    print(f"placeholder plan: {b.plan_note}\n  nodes: {b.plan_shape}\n  why: {b.explanation}")
    assert a.plan_note.startswith("generic plan")
    assert b.plan_note.startswith("plan with placeholder values")
    assert b.diagnosis == a.diagnosis == "index_then_filter"
    assert b.candidate_index == a.candidate_index
    assert 'ON "UserPresenceSessions" ("ConnectionId") WHERE "DisconnectedAt" IS NULL' in b.candidate_index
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
    assert "nothing was sent" in result.output and "LLM explanations" not in result.output


def test_select_plus_insert_on_one_table_is_refused(postgres):
    with PostgresSource(postgres.dsn("one_writer", "writer")) as source:
        report = assess(source)
    assert not report.ok
    assert report.problems == ['Role one_writer can INSERT, UPDATE, DELETE or TRUNCATE on 1 table '
                               '(for example "Orders").']
