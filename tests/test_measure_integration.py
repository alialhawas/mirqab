import json
import re
import subprocess
import time
import uuid
from pathlib import Path

import jsonschema
import pytest
from test_integration import Server, docker_available, free_port

from mirqab import export
from mirqab.config import Config, ReviewSettings
from mirqab.models import RUN_FAILED, RUN_MEASURED, RUN_SKIPPED
from mirqab.pipeline import build_review
from mirqab.production_run import MEASURED_PREFIX
from mirqab.report_markdown import render_markdown
from mirqab.report_slack import render_slack
from mirqab.sources.postgres import PostgresSource
from mirqab.state import StateStore

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parent.parent
IMAGE = "postgres:17-alpine"
PROBE = ("SELECT count(*) FROM channels c JOIN accounts a ON a.id = c.account_id "
         "WHERE c.workspace_id = %s AND a.status = %s")
REPORT = "SELECT tenant_id, sum(amount) FROM ledger WHERE created_at > %s GROUP BY tenant_id"
WRITE = "UPDATE accounts SET status = %s WHERE id = %s"

SETUP = [
    "CREATE EXTENSION pg_stat_statements",
    "CREATE ROLE app LOGIN PASSWORD 'app'",
    "CREATE ROLE it_reader LOGIN PASSWORD 'reader'",
    "GRANT pg_read_all_stats TO it_reader",
    "GRANT pg_read_all_data TO it_reader",
    "CREATE TABLE accounts (id bigint PRIMARY KEY, status text NOT NULL, note text NOT NULL)",
    """INSERT INTO accounts SELECT i, CASE WHEN i % 4 = 0 THEN 'disabled' ELSE 'active' END, repeat('n', 200)
         FROM generate_series(0, 199999) AS i""",
    "CREATE TABLE channels (id bigint PRIMARY KEY, workspace_id integer NOT NULL, account_id bigint NOT NULL)",
    "INSERT INTO channels SELECT i, i % 5, (i * 7919) % 200000 FROM generate_series(0, 199999) AS i",
    "CREATE INDEX channels_workspace_id_idx ON channels (workspace_id)",
    """CREATE TABLE ledger (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, tenant_id integer NOT NULL,
                            amount numeric NOT NULL, created_at timestamptz NOT NULL)""",
    """INSERT INTO ledger (tenant_id, amount, created_at)
       SELECT i % 100, i % 1000, now() - make_interval(secs => i * 10) FROM generate_series(0, 299999) AS i""",
    "GRANT SELECT, UPDATE ON accounts TO app",
    "GRANT SELECT ON channels, ledger TO app",
    "VACUUM ANALYZE accounts",
    "VACUUM ANALYZE channels",
    "VACUUM ANALYZE ledger",
    "SELECT pg_stat_statements_reset()",
]


class RecordingSource(PostgresSource):
    def __init__(self, dsn: str):
        super().__init__(dsn)
        self.sent: list[str] = []
        self.measured: list[tuple[str, int]] = []

    def _execute(self, sql: str) -> list[dict]:
        self.sent.append(sql)
        return super()._execute(sql)

    def _execute_measured(self, sql: str, timeout_ms: int) -> list[dict]:
        self.measured.append((sql, timeout_ms))
        return super()._execute_measured(sql, timeout_ms)


@pytest.fixture(scope="module")
def server():
    if not docker_available():
        pytest.skip("Docker is not available")
    import psycopg

    name = f"mirqab-it-measure-{uuid.uuid4().hex[:8]}"
    port = free_port()
    try:
        subprocess.run(["docker", "run", "-d", "--rm", "--name", name, "-e", "POSTGRES_PASSWORD=pw",
                        "-p", f"127.0.0.1:{port}:5432", IMAGE,
                        "-c", "shared_preload_libraries=pg_stat_statements", "-c", "track_io_timing=on"],
                       check=True, capture_output=True, timeout=300)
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
        with psycopg.connect(f"postgresql://app:app@127.0.0.1:{port}/postgres", autocommit=True) as app:
            for k in range(60):
                app.execute(PROBE, (k % 5, "active"))
                app.execute(REPORT, (f"2026-01-{1 + k % 28:02d}",))
                with app.transaction(force_rollback=True):
                    # Keep the point updates above the time-share cutoff alongside two expensive scans.
                    for offset in range(32):
                        app.execute(WRITE, ("disabled", k * 32 + offset))
        yield Server(port)
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True, timeout=60)


def settings(**kw) -> ReviewSettings:
    return ReviewSettings(app_roles=["app"], min_calls=10, min_time_share_pct=0.1, **kw)


def run(server: Server, tmp_path, review_settings: ReviewSettings):
    cfg = Config(source_type="postgres", postgres_dsn=server.dsn("it_reader", "reader"), review=review_settings)
    with RecordingSource(cfg.postgres_dsn) as source:
        review = build_review(source, cfg, StateStore(tmp_path / "state.db"))
    return review, source


def test_measured_runs_on_real_postgres(server, tmp_path):
    review, source = run(server, tmp_path, settings(measure_findings="all"))
    by_kind = {f.kind: f for f in review.findings}
    assert {"SELECT", "UPDATE"} <= set(by_kind), [(f.kind, f.label) for f in review.findings]
    update = by_kind["UPDATE"]
    assert update.measured.status == RUN_SKIPPED
    assert update.measured.reason == "only a plain SELECT runs on production, and this is an UPDATE"

    selects = [f for f in review.findings if f.kind == "SELECT"]
    assert len(selects) == 2 and all(f.measured.status == RUN_MEASURED for f in selects), \
        [(f.label, f.measured) for f in selects]
    for f in selects:
        m = f.measured
        assert m.ms > 0 and m.blocks > 0 and m.rows >= 1 and m.io_ms is not None and m.nodes
        assert sum(n.blocks for n in m.nodes) <= m.blocks + 0.5
        assert all(n.blocks >= 0 and 0 <= n.share_pct <= 100 for n in m.nodes)
        assert m.nodes[0].blocks == max(n.blocks for n in m.nodes)
        assert "from production's pg_stats" in m.sample_values
        assert m.caveat.startswith("One run with one set of parameter values sampled from production's statistics")
    ledger = next(f for f in selects if "ledger" in f.tables)
    assert any(n.relation == "ledger" for n in ledger.measured.nodes)
    channels = next(f for f in selects if "channels" in f.tables)
    assert {n.relation for n in channels.measured.nodes} & {"channels", "accounts"}

    assert [sql for sql, _ in source.measured] and all(sql.startswith(MEASURED_PREFIX) for sql, _ in source.measured)
    assert len(source.measured) == 2 and {t for _, t in source.measured} == {10_000}
    assert not any("ANALYZE" in sql.upper() for sql in source.sent if sql.lstrip().upper().startswith("EXPLAIN"))
    assert not any(sql.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE")) for sql in source.sent)

    doc = json.loads(export.dumps(export.review_to_dict(review)))
    jsonschema.Draft202012Validator(json.loads((ROOT / "docs" / "review.schema.json").read_text())).validate(doc)
    measured_doc = next(f["measured"] for f in doc["findings"] if "ledger" in f["tables"])
    markdown = render_markdown(review)
    slack = render_slack(review)
    print("\nMEASURED JSON:\n" + json.dumps(measured_doc, indent=2))
    print("\nMARKDOWN:\n" + markdown[markdown.index("### "):])
    print("\nSLACK:\n" + slack.summary_message())
    sampled = {v for sql, _ in source.measured for v in re.findall(r"'([^']*)'", sql)
               if len(v) >= 4 and re.search(r"\d", v)}
    assert sampled
    for text in (export.dumps(doc), markdown, slack.summary_message(), *slack.thread_messages()):
        assert not [v for v in sampled if v in text]


def test_a_timeout_fails_one_finding_and_not_the_review(server, tmp_path):
    review, source = run(server, tmp_path, settings(measure_findings="all", measure_timeout_ms=1))
    selects = [f for f in review.findings if f.kind == "SELECT"]
    assert selects and all(f.measured.status == RUN_FAILED for f in selects), [f.measured for f in selects]
    assert {f.measured.reason for f in selects} == {"timed out on production after 1 ms"}
    assert len(source.measured) == len(selects)


def test_off_runs_nothing(server, tmp_path):
    review, source = run(server, tmp_path, settings())
    assert source.measured == [] and all(f.measured is None for f in review.findings)
