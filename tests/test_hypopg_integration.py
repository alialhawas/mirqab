import json
import subprocess
import time
import uuid
from pathlib import Path

import jsonschema
import pytest
from test_integration import Server, docker_available, free_port

from mirqab import export
from mirqab import hypothetical as H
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
    """CREATE TABLE contacts (
           id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
           workspace_id integer NOT NULL,
           name text NOT NULL)""",
    "INSERT INTO contacts (workspace_id, name) SELECT i % 300, 'contact ' || i FROM generate_series(0, 299999) AS i",
    "CREATE INDEX contacts_workspace_id_idx ON contacts (workspace_id)",
    "CREATE INDEX contacts_workspace_id_name_idx ON contacts (workspace_id, name)",
    """CREATE TABLE ledger (
           id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
           code integer NOT NULL,
           memo text NOT NULL)""",
    "INSERT INTO ledger (code, memo) SELECT i, repeat('m', 40) FROM generate_series(0, 299999) AS i",
    "CREATE INDEX ledger_code_idx ON ledger (code)",
    "GRANT SELECT ON contacts, ledger TO app",
    "VACUUM ANALYZE contacts",
    "VACUUM ANALYZE ledger",
    "CREATE TABLE probe (id integer NOT NULL, code integer NOT NULL, memo text NOT NULL)",
    "INSERT INTO probe SELECT i, i, repeat('p', 40) FROM generate_series(0, 199999) AS i",
    "CREATE INDEX probe_code_idx ON probe (code)",
    "VACUUM ANALYZE probe",
]
CONTACTS = "SELECT id, name FROM contacts WHERE workspace_id = %s"
LEDGER = "SELECT memo FROM ledger WHERE code = %s"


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
                app.execute(CONTACTS, (k % 300,))
                app.execute(LEDGER, (k,))
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute("SELECT pg_stat_reset()")
        yield Server(port)
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True, timeout=60)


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


def idx_scans(conn, name: str) -> int:
    conn.execute("SELECT pg_stat_force_next_flush()")
    return conn.execute("SELECT idx_scan FROM pg_stat_user_indexes WHERE indexrelname = %s", (name,)).fetchone()[0]


def plan_text(conn, sql: str) -> str:
    return "\n".join(r[0] for r in conn.execute(sql).fetchall())


def test_a_hidden_index_is_hidden_from_plain_explain_only(hypopg_postgres):
    """hypopg 1.4.5 applies the hidden list in its planner hook only while a plain EXPLAIN runs in that session."""
    import psycopg

    with psycopg.connect(hypopg_postgres.dsn("mirqab_reader", "guide-pw"), autocommit=True) as conn, \
            psycopg.connect(hypopg_postgres.dsn("postgres", "pw"), autocommit=True) as other:
        oid = conn.execute("SELECT 'probe_code_idx'::regclass::oid").fetchone()[0]
        pid, hidden = conn.execute(H.hide_sql("public", oid)).fetchone()
        assert hidden is True
        try:
            assert "probe_code_idx" not in plan_text(conn, "EXPLAIN SELECT memo FROM probe WHERE code = 7")
            assert "probe_code_idx" not in plan_text(conn, "EXPLAIN (GENERIC_PLAN) SELECT memo FROM probe "
                                                            "WHERE code = $1")
            assert "probe_code_idx" in plan_text(other, "EXPLAIN SELECT memo FROM probe WHERE code = 7")
            before = idx_scans(conn, "probe_code_idx")
            assert "Index Scan using probe_code_idx" in plan_text(
                conn, "EXPLAIN (ANALYZE, COSTS OFF, TIMING OFF, SUMMARY OFF) SELECT memo FROM probe WHERE code = 7")
            assert conn.execute("SELECT memo FROM probe WHERE code = 8").fetchall()
            after = idx_scans(conn, "probe_code_idx")
            print(f"\nidx_scan of the hidden index in the hiding session: {before} -> {after}")
            assert after == before + 2
            assert conn.execute("SELECT count(*) FROM hypopg_hidden_indexes").fetchone()[0] == 1
            assert other.execute("SELECT count(*) FROM hypopg_hidden_indexes").fetchone()[0] == 0
        finally:
            assert conn.execute(H.unhide_sql("public", pid, oid)).fetchone() == (pid, True)
        assert "probe_code_idx" in plan_text(conn, "EXPLAIN SELECT memo FROM probe WHERE code = 7")


def test_the_hide_check_confirms_a_duplicate_and_keeps_an_index_a_statement_needs(hypopg_postgres, tmp_path):
    dsn = hypopg_postgres.dsn("mirqab_reader", "guide-pw")
    cfg = Config(source_type="postgres", postgres_dsn=dsn,
                 review=ReviewSettings(app_roles=["app"], unused_index_min_mb=0))
    with RecordingSource(dsn) as source:
        review = build_review(source, cfg, StateStore(tmp_path / "state.db"))
        assert source.query("SELECT count(*) AS n FROM hypopg_hidden_indexes")[0]["n"] == 0
        sent = source.sent

    duplicate = next(d for d in review.hygiene.duplicates if d.redundant.name == "contacts_workspace_id_idx")
    unused = next(u for u in review.hygiene.unused if u.index.name == "ledger_code_idx")
    print(f"\n{duplicate.hide_check}\n{unused.hide_check}")
    print("\n".join(q for q in sent if "hide_index(" in q))
    assert duplicate.covered_by.name == "contacts_workspace_id_name_idx"
    assert duplicate.hide_check.status == "safe_to_drop"
    [contacts] = duplicate.hide_check.statements
    assert contacts.outcome == "switches" and contacts.uses_after == "contacts_workspace_id_name_idx"
    assert unused.hide_check.status == "keep"
    [ledger] = unused.hide_check.statements
    assert ledger.outcome == "seq_scan" and ledger.cost_after > 2 * ledger.cost_before
    hides = [q for q in sent if "hypopg_hide_index(" in q]
    assert len(hides) == sum("hypopg_unhide_index(" in q for q in sent) >= 2
    assert not any("unhide_all" in q or "hypopg_reset" in q or "ANALYZE" in q.upper().split("(", 1)[0]
                   for q in sent)
    assert not any(n.startswith("Mirqab could not unhide") for n in review.notes)
    markdown = render_markdown(review)
    assert "Planner without it: safe to drop: SELECT on contacts switches to contacts_workspace_id_name_idx" in markdown
    assert "keep: SELECT on ledger falls back to a Seq Scan" in markdown
    schema = json.loads((ROOT / "docs" / "review.schema.json").read_text())
    jsonschema.Draft202012Validator(schema).validate(export.review_to_dict(review))
