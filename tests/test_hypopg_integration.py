import json
import subprocess
import time
import uuid
from pathlib import Path

import jsonschema
import pytest
from test_integration import Server, docker_available, free_port

from mirqab import export
from mirqab.config import Config, ReviewSettings
from mirqab.pipeline import build_review
from mirqab.readonly import assess, reader_role_sql
from mirqab.report_markdown import render_markdown
from mirqab.sources.postgres import PostgresSource
from mirqab.state import StateStore

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parent.parent
IMAGE = "mirqab-it-hypopg:17"
QUERY = "SELECT id, created_at FROM orders WHERE customer_id = %s AND status = 'open'"

SETUP = [
    "CREATE EXTENSION pg_stat_statements",
    "CREATE EXTENSION hypopg",
    "CREATE ROLE app LOGIN PASSWORD 'app'",
    """CREATE TABLE orders (
           id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
           customer_id bigint NOT NULL,
           status text NOT NULL,
           created_at timestamptz NOT NULL)""",
    """INSERT INTO orders (customer_id, status, created_at)
       SELECT i % 50000, CASE WHEN i % 10 = 0 THEN 'open' ELSE 'closed' END, now() - make_interval(secs => i)
         FROM generate_series(0, 499999) AS i""",
    "GRANT SELECT ON orders TO app",
    "VACUUM ANALYZE orders",
]


class RecordingSource(PostgresSource):
    def __init__(self, dsn: str):
        super().__init__(dsn)
        self.sent: list[str] = []

    def _execute(self, sql: str) -> list[dict]:
        self.sent.append(sql)
        return super()._execute(sql)


@pytest.fixture(scope="module")
def hypopg_postgres():
    if not docker_available():
        pytest.skip("Docker is not available")
    import psycopg

    subprocess.run(["docker", "build", "-q", "-t", IMAGE, str(ROOT / "tests" / "docker" / "hypopg")],
                   check=True, capture_output=True, timeout=600)
    name = f"mirqab-it-hypopg-{uuid.uuid4().hex[:8]}"
    port = free_port()
    try:
        subprocess.run(
            ["docker", "run", "-d", "--rm", "--name", name, "-e", "POSTGRES_PASSWORD=pw",
             "-p", f"127.0.0.1:{port}:5432", IMAGE, "-c", "shared_preload_libraries=pg_stat_statements"],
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
            conn.execute("SELECT pg_stat_statements_reset()")
        with psycopg.connect(f"postgresql://app:app@127.0.0.1:{port}/postgres", autocommit=True) as app:
            for k in range(1200):
                app.execute(QUERY, (k % 50000,))
        yield Server(port)
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=60)


def test_hypopg_would_use_the_candidate_through_the_read_only_reader(hypopg_postgres, tmp_path):
    dsn = hypopg_postgres.dsn("mirqab_reader", "guide-pw")
    cfg = Config(source_type="postgres", postgres_dsn=dsn, review=ReviewSettings(app_roles=["app"]))
    with RecordingSource(dsn) as source:
        assert assess(source).ok
        review = build_review(source, cfg, StateStore(tmp_path / "state.db"))
        assert source.query("SELECT count(*) AS n FROM hypopg_list_indexes")[0]["n"] == 0
        assert source.query("SHOW default_transaction_read_only")[0]["default_transaction_read_only"] == "on"
        assert source.query("SELECT rolconfig FROM pg_roles WHERE rolname = current_user")[0]["rolconfig"] == [
            "default_transaction_read_only=on"]
        sent = source.sent

    finding = next(f for f in review.findings if f.tables == ["orders"])
    h = finding.hypothetical
    print(f"\n{finding.candidate_index}\n{h}\n{review.hypopg}")
    print("\n".join(q for q in sent if "hypopg_" in q))
    assert review.hypopg.installed_version and review.hypopg.installed_version.startswith("1.4")
    assert review.hypopg.used and review.hypopg.note == ""
    assert h.status == "would_use", h
    assert h.cost_after < h.cost_before == finding.plan_cost
    assert h.index_bytes and h.index_bytes > 0
    assert h.plan_node in ("Index Scan", "Bitmap Index Scan", "Index Only Scan")
    assert not any("CREATE EXTENSION" in q.upper() or "hypopg_reset" in q for q in sent)
    assert sum("hypopg_create_index(" in q for q in sent) == sum("hypopg_drop_index(" in q for q in sent)
    markdown = render_markdown(review)
    assert "Production planner (hypothetical index): would use it, estimated cost " in markdown
    schema = json.loads((ROOT / "docs" / "review.schema.json").read_text())
    jsonschema.Draft202012Validator(schema).validate(export.review_to_dict(review))
