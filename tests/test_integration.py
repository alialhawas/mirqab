import shutil
import socket
import subprocess
import time
import uuid
from datetime import UTC, datetime

import pytest

from dbreview.config import Config, ReviewSettings
from dbreview.pipeline import build_review
from dbreview.report_markdown import render_markdown
from dbreview.report_slack import render_slack
from dbreview.sources.postgres import PostgresSource
from dbreview.state import StateStore

pytestmark = pytest.mark.integration

IMAGE = "postgres:17-alpine"
UPDATE = ('UPDATE "UserPresenceSessions" AS u SET "EndReason" = %s, "DisconnectedAt" = %s '
          'WHERE u."ConnectionId" = %s AND u."DisconnectedAt" IS NULL')

SETUP = [
    "CREATE EXTENSION pg_stat_statements",
    "CREATE ROLE app LOGIN PASSWORD 'app'",
    "CREATE ROLE dbreview_reader LOGIN PASSWORD 'reader'",
    "GRANT pg_read_all_stats TO dbreview_reader",
    "GRANT pg_read_all_data TO dbreview_reader",
    "GRANT CONNECT ON DATABASE postgres TO dbreview_reader",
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


@pytest.fixture(scope="module")
def postgres():
    if not docker_available():
        pytest.skip("Docker is not available")
    import psycopg

    name = f"dbreview-it-{uuid.uuid4().hex[:8]}"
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
        with psycopg.connect(f"postgresql://app:app@127.0.0.1:{port}/postgres") as app:
            for k in range(1200):
                app.execute(UPDATE, ("Disconnected", datetime.now(UTC), f"conn-{k % 1000}"))
                app.rollback()
        yield f"postgresql://dbreview_reader:reader@127.0.0.1:{port}/postgres"
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=60)


def test_pipeline_against_real_postgres(postgres, tmp_path):
    cfg = Config(source_type="postgres", postgres_dsn=postgres, review=ReviewSettings(app_roles=["app"]))
    with PostgresSource(postgres) as source:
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
    unused = [u.index.name for u in review.hygiene.unused]
    assert "IX_UserPresenceSessions_DeviceInfo" in unused
    assert "IX_UserPresenceSessions_ConnectionId" not in unused
    assert "UserPresenceSessions_pkey" not in unused
    assert "index_then_filter" in markdown
    assert "IX_UserPresenceSessions_DeviceInfo" in slack.summary + "\n".join(slack.details)
