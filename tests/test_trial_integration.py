import subprocess
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
from test_integration import docker_available, run_container
from typer.testing import CliRunner

from mirqab import cli
from mirqab.analyze.plans import candidate_index_sql
from mirqab.config import Config, ReviewSettings, TrialSettings, dsn_target, save_config
from mirqab.models import TRIAL_ALREADY_PRESENT, TRIAL_CONFIRMED, TRIAL_UNTESTED, Finding, PeriodStatement, Review
from mirqab.report_slack import render_finding, render_summary
from mirqab.sources.postgres import PostgresSource
from mirqab.trial import MAYBE_PRIMARY, SAME_DATABASE, TrialDatabase, run_trials

pytestmark = pytest.mark.integration

PRESENCE_TABLE = """CREATE TABLE "CheckoutSessions" (
    "Id" bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    "UserId" uuid NOT NULL,
    "ConnectionId" text NOT NULL,
    "DeviceInfo" text NOT NULL,
    "ConnectedAt" timestamptz NOT NULL,
    "DisconnectedAt" timestamptz,
    "EndReason" text)"""
PRESENCE_ROWS = """INSERT INTO "CheckoutSessions"
    ("UserId", "ConnectionId", "DeviceInfo", "ConnectedAt", "DisconnectedAt", "EndReason")
SELECT gen_random_uuid(), 'conn-' || (i % 1000), md5(i::text) || md5((i * 7)::text),
       now() - make_interval(secs => i),
       CASE WHEN i >= 299000 THEN NULL ELSE now() END,
       CASE WHEN i >= 299000 THEN NULL ELSE 'closed' END
  FROM generate_series(0, 299999) AS i"""
ORDERS_TABLE = ("CREATE TABLE orders (id bigint PRIMARY KEY, customer_id bigint NOT NULL, "
                "status varchar(20) NOT NULL, note text)")
ORDERS_ROWS = """INSERT INTO orders
SELECT i, i % 4000, CASE WHEN (i / 4000) % 10 = 0 THEN 'open' ELSE 'closed' END, md5(i::text)
  FROM generate_series(1, 400000) AS i"""
SCHEMA = [PRESENCE_TABLE, PRESENCE_ROWS,
          'CREATE INDEX "IX_CheckoutSessions_ConnectionId" ON "CheckoutSessions" ("ConnectionId")',
          ORDERS_TABLE, ORDERS_ROWS]

REVIEWED_SETUP = [
    "CREATE EXTENSION pg_stat_statements",
    "CREATE ROLE app LOGIN PASSWORD 'app'",
    "CREATE ROLE it_reader LOGIN PASSWORD 'reader'",
    "GRANT pg_read_all_stats TO it_reader",
    "GRANT pg_read_all_data TO it_reader",
    "REVOKE CREATE ON SCHEMA public FROM PUBLIC",
    *SCHEMA,
    'GRANT SELECT, UPDATE ON "CheckoutSessions" TO app',
    "GRANT SELECT ON orders TO app",
    'VACUUM ANALYZE "CheckoutSessions"',
    "VACUUM ANALYZE orders",
    "CREATE ROLE staging_owner LOGIN PASSWORD 'owner'",
    "CREATE DATABASE staging",
    "SELECT pg_stat_statements_reset()",
]
STAGING_SETUP = [
    "REVOKE CREATE ON SCHEMA public FROM PUBLIC",
    "GRANT CREATE ON SCHEMA public TO staging_owner",
    *SCHEMA,
    'ALTER TABLE "CheckoutSessions" OWNER TO staging_owner',
    "ALTER TABLE orders OWNER TO staging_owner",
    'VACUUM ANALYZE "CheckoutSessions"',
    "VACUUM ANALYZE orders",
]
UPDATE = ('UPDATE "CheckoutSessions" AS u SET "EndReason" = %s, "DisconnectedAt" = %s '
          'WHERE u."ConnectionId" = %s AND u."DisconnectedAt" IS NULL')
SELECT = "SELECT * FROM orders WHERE customer_id = %s AND status = 'open'"
CHECKSUM = {
    "CheckoutSessions": 'SELECT md5(string_agg(t::text, \',\' ORDER BY "Id")) AS sum FROM "CheckoutSessions" t',
    "orders": "SELECT md5(string_agg(t::text, ',' ORDER BY id)) AS sum FROM orders t",
}


@dataclass
class Server:
    port: int

    def dsn(self, user: str, password: str, database: str = "postgres") -> str:
        return f"postgresql://{user}:{password}@127.0.0.1:{self.port}/{database}"

    @property
    def reader(self) -> str:
        return self.dsn("it_reader", "reader")

    @property
    def staging(self) -> str:
        return self.dsn("staging_owner", "owner", "staging")

    def admin(self, database: str = "postgres"):
        import psycopg
        from psycopg.rows import dict_row

        return psycopg.connect(self.dsn("postgres", "pw", database), autocommit=True, row_factory=dict_row)


@pytest.fixture(scope="module")
def server():
    if not docker_available():
        pytest.skip("Docker is not available")
    import psycopg

    name = f"mirqab-trial-{uuid.uuid4().hex[:8]}"
    try:
        [port] = run_container(name, [5432], "-c", "shared_preload_libraries=pg_stat_statements")
        srv = Server(port)
        deadline = time.time() + 90
        while True:
            try:
                conn = srv.admin()
                break
            except psycopg.OperationalError:
                if time.time() > deadline:
                    raise
                time.sleep(1)
        with conn:
            for statement in REVIEWED_SETUP:
                conn.execute(statement)
        with srv.admin("staging") as conn:
            for statement in STAGING_SETUP:
                conn.execute(statement)
        with psycopg.connect(srv.dsn("app", "app")) as app:
            for k in range(1200):
                app.execute(UPDATE, ("Disconnected", datetime.now(UTC), f"conn-{k % 1000}"))
                app.rollback()
                app.execute(SELECT, (k % 4000,))
                app.rollback()
        yield srv
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True, timeout=60)


def statement(query: str, calls: int = 1200) -> PeriodStatement:
    return PeriodStatement("app", "1", calls, calls * 40.0, calls, calls * 300, 0, 0.0, query, 1.0)


def finding(rank: int, query: str, table: str, columns: list[str], predicate: str | None = None) -> Finding:
    return Finding(rank=rank, statement=statement(query), kind=query.split()[0].upper(), tables=[table], caller="",
                   share_pct=40.0, diagnosis="index_then_filter", headline="", explanation="", reason="Reads a lot.",
                   candidate_index=candidate_index_sql(table, columns, predicate))


def trial_indexes(srv: Server, database: str) -> list[str]:
    with srv.admin(database) as conn:
        return [r["indexname"] for r in conn.execute(
            "SELECT indexname FROM pg_indexes WHERE indexname LIKE 'mirqab_trial%' ORDER BY 1")]


def checksums(srv: Server) -> dict[str, str]:
    with srv.admin("staging") as conn:
        return {table: conn.execute(sql).fetchone()["sum"] for table, sql in CHECKSUM.items()}


def demo_review() -> Review:
    update = finding(1, 'UPDATE "CheckoutSessions" AS u SET "EndReason" = $1, "DisconnectedAt" = $2 '
                        'WHERE u."ConnectionId" = $3 AND u."DisconnectedAt" IS NULL',
                     "CheckoutSessions", ["ConnectionId"], '"DisconnectedAt" IS NULL')
    select = finding(2, "SELECT * FROM orders WHERE customer_id = $1 AND status = 'open'", "orders",
                     ["customer_id", "status"])
    return Review(database="postgres", source_name="it", server_version="17", generated_at=datetime.now(UTC),
                  period=None, findings=[update, select])


def test_trial_confirms_select_and_update_and_leaves_nothing_behind(server):
    with server.admin("staging") as conn:
        conn.execute("SET ROLE staging_owner")
        conn.execute("CREATE INDEX mirqab_trial_deadbeef ON orders (status)")
        conn.execute("CREATE INDEX mirqab_trial_keep ON orders (note)")
    before = checksums(server)
    cfg = Config(source_type="postgres", postgres_dsn=server.reader, trial_dsn=server.staging,
                 trial=TrialSettings(confirmed_not_production=True))
    review = demo_review()
    with PostgresSource(server.reader) as source:
        summary = run_trials(review, cfg, source)

    for f in review.findings:
        print(f"\n{render_finding(f)}")
    print("\n" + render_summary(review))
    assert summary.reason == "", summary.reason
    assert summary.tested == 2 and summary.database == "staging" and summary.role == "staging_owner"
    assert any("Dropped 1 trial index left by an earlier run" in w for w in summary.warnings)
    for f in review.findings:
        t = f.trial
        assert t.status == TRIAL_CONFIRMED, t
        assert t.measured_after.blocks * 2 <= t.measured_before.blocks
        assert t.plan_after.uses_trial_index and t.plan_after.index == "the trial index"
        assert t.measured_before.runs == 3
        assert t.missing_samples == [] and "statistics" not in t.sample_values
        assert t.index_bytes and t.build_seconds is not None
        assert t.index_rows and t.index_rows >= 1 and t.index_loops >= 1, t
    assert trial_indexes(server, "staging") == ["mirqab_trial_keep"]
    assert trial_indexes(server, "postgres") == []
    assert checksums(server) == before
    with server.admin("staging") as conn:
        conn.execute("DROP INDEX mirqab_trial_keep")


def test_guard_refuses_the_reviewed_database_itself(server):
    cfg = Config(source_type="postgres", postgres_dsn=server.reader,
                 trial_dsn=server.dsn("staging_owner", "owner", "postgres"),
                 trial=TrialSettings(confirmed_not_production=True))
    review = demo_review()
    with PostgresSource(server.reader) as source:
        summary = run_trials(review, cfg, source)
    assert summary.reason == SAME_DATABASE
    assert all(f.trial.status == TRIAL_UNTESTED and f.trial.reason == SAME_DATABASE for f in review.findings)
    assert "• *Tests:* Staging: could not test." in render_summary(review)
    assert trial_indexes(server, "postgres") == []


def test_trial_connection_refuses_arbitrary_sql(server):
    from mirqab.sources.base import UnsafeQueryError

    with TrialDatabase.connect(server.staging, TrialSettings()) as db:
        for bad in ("DROP TABLE orders", "SELECT 1; DROP TABLE orders", "UPDATE orders SET note = 'x'"):
            with pytest.raises(UnsafeQueryError):
                db.query(bad)
        with pytest.raises(UnsafeQueryError):
            db.create_trial_index("CREATE INDEX CONCURRENTLY x ON orders (note);")
        with pytest.raises(UnsafeQueryError):
            db.drop_trial_index("orders_pkey")
        with pytest.raises(UnsafeQueryError):
            db.explain("DELETE FROM orders", analyze=True)
        assert db.query("SHOW default_transaction_read_only") == [{"default_transaction_read_only": "on"}]
    with server.admin("staging") as conn:
        assert conn.execute("SELECT count(*) AS n FROM orders").fetchone()["n"] == 400000


def test_run_dry_run_with_trial_end_to_end(server, tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    save_config(Config(source_type="postgres", review=ReviewSettings(app_roles=["app"]),
                       trial=TrialSettings(confirmed_not_production=True,
                                           confirmed_target=dsn_target(server.staging))), config)
    monkeypatch.setenv("MIRQAB_POSTGRES_DSN", server.reader)
    monkeypatch.setenv("MIRQAB_TRIAL_DSN", server.staging)
    args = ["run", "--dry-run", "--no-llm", "--config", str(config), "--state", str(tmp_path / "s.db"),
            "--output", str(tmp_path / "r.md")]
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    assert "Staging trial skipped in a dry run; add --trial to include it." in result.output
    assert "Tested on" not in result.output and "Tested on" not in (tmp_path / "r.md").read_text()
    result = CliRunner().invoke(cli.app, args + ["--trial"])
    print("\n" + result.output)
    assert result.exit_code == 0, result.output
    report = (tmp_path / "r.md").read_text()
    assert "Tested 2 of 2 candidate indexes on staging." in result.output
    assert "Tested on staging:" in report and "Trial: confirmed," in report
    assert "owner" not in (result.output + report).replace("staging_owner", "")
    assert trial_indexes(server, "staging") == []


def test_an_equivalent_index_on_staging_is_reported_not_built(server):
    with server.admin("staging") as conn:
        conn.execute("SET ROLE staging_owner")
        conn.execute('CREATE INDEX "IX_CheckoutSessions_ConnectionId_Open" ON "CheckoutSessions" '
                     '("ConnectionId") WHERE ("DisconnectedAt" IS NULL)')
        conn.execute("CREATE INDEX orders_status_customer_id_idx ON orders (status, customer_id)")
    cfg = Config(source_type="postgres", postgres_dsn=server.reader, trial_dsn=server.staging,
                 trial=TrialSettings(confirmed_not_production=True))
    review = demo_review()
    try:
        with PostgresSource(server.reader) as source:
            summary = run_trials(review, cfg, source)
        for f in review.findings:
            print(f"\n{render_finding(f)}")
        assert summary.reason == "" and summary.tested == 2
        update, select = (f.trial for f in review.findings)
        assert update.status == TRIAL_ALREADY_PRESENT, update
        assert update.existing_index == "IX_CheckoutSessions_ConnectionId_Open" and update.existing_used
        assert update.plan_after.index == "IX_CheckoutSessions_ConnectionId_Open"
        assert update.measured_after.blocks is not None and update.build_seconds is None
        assert select.existing_index is None and select.build_seconds is not None
        assert "• *Tests:* Staging: already has this index." in render_summary(review)
        assert trial_indexes(server, "staging") == []
    finally:
        with server.admin("staging") as conn:
            conn.execute('DROP INDEX "IX_CheckoutSessions_ConnectionId_Open"')
            conn.execute("DROP INDEX orders_status_customer_id_idx")


@pytest.mark.parametrize("order, present", [("DESC", True), ("DESC NULLS LAST", False)])
def test_a_descending_last_column_is_the_same_index_unless_its_nulls_move(server, order, present):
    with server.admin("staging") as conn:
        conn.execute("CREATE TABLE visits (id bigint PRIMARY KEY, customer_id bigint, created_at timestamptz)")
        conn.execute("INSERT INTO visits SELECT i, i % 500, now() - make_interval(secs => i) "
                     "FROM generate_series(1, 50000) AS i")
        conn.execute(f"CREATE INDEX visits_newest ON visits (customer_id, created_at {order})")
        conn.execute("ALTER TABLE visits OWNER TO staging_owner")
        conn.execute("ANALYZE visits")
    cfg = Config(source_type="postgres", postgres_dsn=server.reader, trial_dsn=server.staging,
                 trial=TrialSettings(confirmed_not_production=True))
    query = "SELECT * FROM visits WHERE customer_id = $1 AND created_at > $2"
    review = Review(database="postgres", source_name="it", server_version="17", generated_at=datetime.now(UTC),
                    period=None, findings=[finding(1, query, "visits", ["customer_id", "created_at"])])
    try:
        with PostgresSource(server.reader) as source:
            run_trials(review, cfg, source)
        t = review.findings[0].trial
        assert (t.status == TRIAL_ALREADY_PRESENT) == present, t
        assert t.existing_index == ("visits_newest" if present else None)
        assert (t.build_seconds is None) == present
        assert trial_indexes(server, "staging") == []
    finally:
        with server.admin("staging") as conn:
            conn.execute("DROP TABLE visits")


def test_a_never_analysed_table_gets_the_analyze_advice(server):
    with server.admin("staging") as conn:
        conn.execute("CREATE TABLE fresh (id bigint PRIMARY KEY, k text NOT NULL) WITH (autovacuum_enabled = off)")
        conn.execute("INSERT INTO fresh SELECT i, 'k' || (i % 500) FROM generate_series(1, 20000) AS i")
        conn.execute("ALTER TABLE fresh OWNER TO staging_owner")
    cfg = Config(source_type="postgres", postgres_dsn=server.reader, trial_dsn=server.staging,
                 trial=TrialSettings(confirmed_not_production=True))
    review = Review(database="postgres", source_name="it", server_version="17", generated_at=datetime.now(UTC),
                    period=None, findings=[finding(1, "SELECT * FROM fresh WHERE k = $1", "fresh", ["k"])])
    try:
        with PostgresSource(server.reader) as source:
            run_trials(review, cfg, source)
        t = review.findings[0].trial
        print(f"\n{render_finding(review.findings[0])}")
        assert t.tested and t.missing_samples == [1] and t.unanalyzed_tables == ["fresh"], t
        assert ('Table fresh has no statistics on the trial database. Run ANALYZE "fresh" there and try again.'
                in render_finding(review.findings[0]))
        with server.admin("staging") as conn:
            row = conn.execute("SELECT last_analyze, last_autoanalyze FROM pg_stat_user_tables "
                               "WHERE relname = 'fresh'").fetchone()
            assert row == {"last_analyze": None, "last_autoanalyze": None}
        assert trial_indexes(server, "staging") == []
    finally:
        with server.admin("staging") as conn:
            conn.execute("DROP TABLE fresh")


def test_run_json_with_trial_end_to_end(server, tmp_path, monkeypatch):
    import json
    from pathlib import Path

    import jsonschema

    schema = json.loads((Path(__file__).resolve().parent.parent / "docs" / "review.schema.json").read_text())
    config = tmp_path / "config.toml"
    save_config(Config(source_type="postgres", review=ReviewSettings(app_roles=["app"]),
                       trial=TrialSettings(confirmed_not_production=True,
                                           confirmed_target=dsn_target(server.staging))), config)
    monkeypatch.setenv("MIRQAB_POSTGRES_DSN", server.reader)
    monkeypatch.setenv("MIRQAB_TRIAL_DSN", server.staging)
    result = CliRunner().invoke(cli.app, ["run", "--json", "--dry-run", "--trial", "--no-llm", "--config", str(config),
                                          "--state", str(tmp_path / "s.db"), "--output", str(tmp_path / "r.md")])
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    jsonschema.Draft202012Validator(schema).validate(doc)
    assert doc["trial"]["database"] == "staging" and doc["trial"]["tested"] >= 1
    assert any(f["trial"] and f["trial"]["status"] == "confirmed" for f in doc["findings"])
    assert "owner" not in result.stdout.replace("staging_owner", "")
    assert trial_indexes(server, "staging") == []


CALLS_TABLE = "CREATE TABLE calls (id bigint PRIMARY KEY, workspace_id int NOT NULL, channel_id int NOT NULL)"
CALLS_ROWS = "INSERT INTO calls SELECT i, (i % 2000) % 20, i % 2000 FROM generate_series(1, 400000) AS i"


def trial_statistics_objects(srv: Server) -> list[str]:
    with srv.admin("staging") as conn:
        return [r["stxname"] for r in conn.execute(
            "SELECT stxname FROM pg_statistic_ext WHERE stxname LIKE 'mirqab_trial%' ORDER BY 1")]


def test_statistics_trial_measures_the_estimate_and_leaves_nothing_behind(server):
    from mirqab.analyze.plans import candidate_statistics_sql
    from mirqab.models import STATS_UNTESTED, StatisticsCandidate

    with server.admin("staging") as conn:
        conn.execute(CALLS_TABLE)
        conn.execute(CALLS_ROWS)
        conn.execute("ALTER TABLE calls OWNER TO staging_owner")
        conn.execute("ANALYZE calls")
        conn.execute("SET ROLE staging_owner")
        conn.execute("CREATE STATISTICS mirqab_trial_0badc0de (dependencies) ON workspace_id, channel_id FROM calls")
    before_sum = None
    with server.admin("staging") as conn:
        before_sum = conn.execute("SELECT md5(string_agg(t::text, ',' ORDER BY id)) AS sum FROM calls t").fetchone()
    query = "SELECT id FROM calls WHERE workspace_id = $1 AND channel_id = $2"
    f = Finding(rank=1, statement=statement(query), kind="SELECT", tables=["calls"], caller="", share_pct=40.0,
                diagnosis="index_then_filter", headline="", explanation="", reason="Reads a lot.")
    f.statistics = StatisticsCandidate("public", "calls", ["workspace_id", "channel_id"],
                                       candidate_statistics_sql("public", "calls", ["workspace_id", "channel_id"]), 10)
    review = Review(database="postgres", source_name="it", server_version="17", generated_at=datetime.now(UTC),
                    period=None, findings=[f])
    cfg = Config(source_type="postgres", postgres_dsn=server.reader, trial_dsn=server.staging,
                 trial=TrialSettings(confirmed_not_production=True))
    try:
        with PostgresSource(server.reader) as source:
            summary = run_trials(review, cfg, source)
        print(f"\n{render_finding(f)}")
        t = f.statistics.trial
        assert summary.reason == "", summary.reason
        assert any("Dropped 1 trial statistics object left by an earlier run" in w for w in summary.warnings)
        assert t.status != STATS_UNTESTED, t.reason
        assert summary.statistics == 1 and summary.statistics_tested == 1
        assert t.estimate_before is not None and t.estimate_after is not None and t.actual_before is not None
        assert t.estimate_after > 5 * t.estimate_before, t
        assert t.actual_before and t.actual_before == t.actual_after, t
        assert t.sample_values == ("the most common combination of workspace_id and channel_id in sampled rows of "
                                   "calls on the trial database")
        assert t.measured_before.blocks is not None and t.measured_after.blocks is not None
        degrees = {(tuple(d.determinants), d.dependent): d.degree for d in t.dependencies}
        assert degrees.get((("channel_id",), "workspace_id")) == pytest.approx(1.0), t.dependencies
        assert set(t.staging_distinct) == {"workspace_id", "channel_id"} and t.staging_distinct["channel_id"] > 1
        assert trial_statistics_objects(server) == []
        with server.admin() as conn:
            assert conn.execute("SELECT count(*) AS n FROM pg_statistic_ext").fetchone()["n"] == 0
        with server.admin("staging") as conn:
            after_sum = conn.execute("SELECT md5(string_agg(t::text, ',' ORDER BY id)) AS sum FROM calls t").fetchone()
            assert after_sum == before_sum
            plan = conn.execute("EXPLAIN (FORMAT JSON) SELECT id FROM calls WHERE workspace_id = 3 AND channel_id = 3"
                                ).fetchone()["QUERY PLAN"][0]["Plan"]
            assert plan["Plan Rows"] < t.estimate_after
    finally:
        with server.admin("staging") as conn:
            conn.execute("DROP TABLE calls")


def test_reviewed_database_refuses_statistics_writes(server):
    from mirqab.analyze.plans import candidate_statistics_sql
    from mirqab.sources.base import UnsafeQueryError

    with PostgresSource(server.reader) as source:
        for bad in (candidate_statistics_sql("public", "orders", ["customer_id", "status"]),
                    'DROP STATISTICS IF EXISTS "public"."mirqab_trial_0123abcd"', 'ANALYZE "public"."orders"'):
            with pytest.raises(UnsafeQueryError):
                source.query(bad)


def test_build_wait_counts_the_time_spent_behind_an_open_writer(server):
    import threading

    holder = server.admin("staging")
    holder.autocommit = False
    holder.execute("LOCK TABLE orders IN ROW EXCLUSIVE MODE")
    release = threading.Timer(2.0, holder.commit)
    release.start()
    try:
        with TrialDatabase.connect(server.staging, TrialSettings(confirmed_not_production=True)) as db:
            name = db.create_trial_index(candidate_index_sql("orders", ["note"]))
            db.drop_trial_index(name)
        assert db.last_build_wait is not None and db.last_build_wait >= 1.0, db.last_build_wait
        assert trial_indexes(server, "staging") == []
    finally:
        release.join()
        holder.close()


COMPARE_BEFORE = "SELECT id, note FROM orders WHERE id::numeric = $1"
COMPARE_AFTER = "SELECT id, note FROM orders WHERE id = $1"


def compare_queryid(srv: Server) -> str:
    with srv.admin() as conn:
        for k in range(20):
            conn.execute(COMPARE_BEFORE.replace("$1", "%s"), (1000 + k,))
        row = conn.execute("SELECT queryid::text AS id FROM pg_stat_statements WHERE query = %s",
                           (COMPARE_BEFORE,)).fetchone()
    assert row is not None
    return row["id"]


def test_compare_end_to_end_runs_reads_only_and_judges(server, tmp_path, monkeypatch):
    import json
    from pathlib import Path

    import jsonschema

    schema = json.loads((Path(__file__).resolve().parent.parent / "docs" / "compare.schema.json").read_text())
    queryid = compare_queryid(server)
    before = checksums(server)
    config = tmp_path / "config.toml"
    save_config(Config(source_type="postgres", trial=TrialSettings(confirmed_not_production=True,
                                           confirmed_target=dsn_target(server.staging))), config)
    monkeypatch.setenv("MIRQAB_POSTGRES_DSN", server.reader)
    monkeypatch.setenv("MIRQAB_TRIAL_DSN", server.staging)
    (tmp_path / "after.sql").write_text(COMPARE_AFTER + ";\n")
    args = ["compare", "--config", str(config), "--queryid", queryid, "--after", str(tmp_path / "after.sql")]
    result = CliRunner().invoke(cli.app, [*args, "--json", "--output", str(tmp_path / "r.md")])
    print("\n" + (tmp_path / "r.md").read_text() if (tmp_path / "r.md").exists() else result.output)
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    jsonschema.Draft202012Validator(schema).validate(doc)
    assert doc["verdict"] == "improved", doc["sentence"]
    assert doc["before"]["origin"] == "pg_stat_statements" and doc["before"]["sql"] == COMPARE_BEFORE
    assert doc["equivalence"]["equivalent"] is True and doc["equivalence"]["sets"]
    assert doc["staging"]["database"] == "staging"
    assert doc["staging"]["before"]["blocks_per_call"] > 1000 > doc["staging"]["after"]["blocks_per_call"]
    assert doc["production_plan"]["method"] == "generic"
    assert doc["production_run"]["status"] == "measured"
    assert doc["production_run"]["after"]["plan"]["indexes"] == ["orders_pkey"]
    assert "owner" not in result.stdout.replace("staging_owner", "") and "reader" not in result.stdout

    (tmp_path / "wrong.sql").write_text("SELECT id, note FROM orders WHERE id = $1 + 1")
    result = CliRunner().invoke(cli.app, [*args[:-1], str(tmp_path / "wrong.sql"), "--json"])
    assert result.exit_code == 2, result.output
    doc = json.loads(result.stdout)
    assert doc["verdict"] == "not_equivalent" and doc["equivalence"]["equivalent"] is False
    assert doc["production_run"]["status"] == "skipped"
    assert checksums(server) == before
    assert trial_indexes(server, "staging") == [] and trial_indexes(server, "postgres") == []


def test_the_measured_entry_point_runs_in_a_read_only_transaction(server):
    from mirqab.production_run import MEASURED_PREFIX
    from mirqab.sources.base import SourceError, UnsafeQueryError

    with PostgresSource(server.reader) as source:
        with pytest.raises(UnsafeQueryError):
            source.query_measured(MEASURED_PREFIX + "SELECT * FROM orders FOR UPDATE")
        with pytest.raises(SourceError, match="read-only transaction"):
            source._execute_measured("CREATE TEMP TABLE mirqab_x AS SELECT 1", 5_000)
        with pytest.raises(SourceError, match="statement timeout"):
            source._execute_measured("SELECT pg_sleep(1)", 50)
        rows = source.query_measured(MEASURED_PREFIX + "SELECT count(*) FROM orders WHERE id = 5")
        assert rows and source.query("SHOW transaction_read_only") == [{"transaction_read_only": "on"}]


def test_native_index_evidence_uses_one_trial_build_and_exports_only_aggregates(server, monkeypatch):
    from mirqab import check_index, review_to_dict
    from mirqab.models import (
        HypotheticalResult,
        MeasuredNode,
        MeasuredRun,
        ProductionFacts,
        Projection,
        TableFact,
        TableInfo,
    )

    with server.admin("staging") as conn:
        conn.execute("SET ROLE staging_owner")
        conn.execute("""CREATE TABLE cases AS
            SELECT g%7 AS tenant, g AS agent, false AS deleted, repeat('a',100) AS note
            FROM generate_series(1,200) g CROSS JOIN LATERAL generate_series(1,g) z
            ORDER BY hashint4(z+g)""")
        conn.execute("VACUUM ANALYZE cases")
    cfg = Config(source_type="postgres", postgres_dsn=server.reader, trial_dsn=server.staging,
                 trial=TrialSettings(confirmed_not_production=True, index_evidence=True))
    f = finding(1, "SELECT count(*) FROM cases c WHERE NOT c.deleted AND c.tenant = $1 AND c.agent = $2",
                "cases", ["tenant", "agent"], "NOT deleted")
    f.hypothetical = HypotheticalResult("would_use", cost_before=150, cost_after=10, index_bytes=16384)
    f.table_facts = [TableFact("cases", 20100, 4096000)]
    table = TableInfo(1, "public", "cases", 20100, 300, 300, 4096000, 4096000, 0, 20100, 0, 100, 0, 0, 0, 1, 100, 0)
    f.facts = ProductionFacts(tables={"cases": table}, indexes={"cases": []})
    f.measured = MeasuredRun("measured", candidate_supported=True, blocks=300, ms=3.1,
                             nodes=[MeasuredNode("Seq Scan", relation="cases", rows=100)])
    review = demo_review()
    review.findings = [f]
    builds = []
    original = TrialDatabase.create_trial_index

    def build(db, sql):
        builds.append(sql)
        return original(db, sql)

    monkeypatch.setattr(TrialDatabase, "create_trial_index", build)
    with PostgresSource(server.reader) as source:
        summary = run_trials(review, cfg, source)
    assert summary.tested == 1, f.trial
    assert builds == [f.candidate_index]
    assert not trial_indexes(server, "staging")
    f.index_projection = Projection("index", 1, 1, "fixture")
    item = review_to_dict(review)["findings"][0]
    evidence = item["index_evidence"]
    assert "CAST(" not in str(evidence)
    for side in ("before", "after"):
        assert [p[side]["rows"] for p in evidence["pairs"]] == [1, 100, 190, 200]
    result = check_index(item, benchmark=True)
    assert result.ready, result.reason
    assert "Indexed-key update" in result.markdown


def test_sparse_staging_filters_catch_a_rewrite_that_exposes_blocked_contacts(server):
    from mirqab.compare import compare

    before = """SELECT o.id FROM orders o WHERE o.customer_id = $1
                 AND NOT EXISTS (SELECT 1 FROM blocked b WHERE b.workspace_id = $2 AND b.order_id = o.id)"""
    after = "SELECT o.id FROM orders o WHERE o.customer_id = $1"
    cfg = Config(source_type="postgres", postgres_dsn=server.reader, trial_dsn=server.staging,
                 trial=TrialSettings(confirmed_not_production=True))
    with server.admin("staging") as conn:
        conn.execute("CREATE TABLE blocked (workspace_id bigint, order_id bigint) WITH (autovacuum_enabled = off)")
        conn.execute("ALTER TABLE blocked OWNER TO staging_owner")
        try:
            with PostgresSource(server.reader) as source:
                empty = compare(cfg, source, "1", after, before)
                assert empty.equivalence.equivalent is None and not empty.staging.measured
                conn.execute("INSERT INTO blocked SELECT 791238, id FROM orders WHERE id <= 4000")
                bad = compare(cfg, source, "1", after, before)
                assert bad.equivalence.equivalent is False, bad.sentence
                assert bad.equivalence.sets[0].rows_after == bad.equivalence.sets[0].rows_before + 1
                good = compare(cfg, source, "1", before.replace("SELECT 1", "SELECT b.order_id"), before)
                assert good.equivalence.equivalent is True and good.staging.measured, good.sentence
                assert good.equivalence.sets[0].rows_before > 0
                assert "791238" not in good.staging.sample_values
        finally:
            conn.execute("DROP TABLE blocked")


def test_a_zero_count_row_cannot_establish_equivalence(server):
    from mirqab.compare import compare

    cfg = Config(source_type="postgres", postgres_dsn=server.reader, trial_dsn=server.staging,
                 trial=TrialSettings(confirmed_not_production=True))
    with PostgresSource(server.reader) as source:
        query = "SELECT count(*)::int AS total FROM orders WHERE customer_id = $1 AND id < 0"
        result = compare(cfg, source, "1", query.replace("count(*)", "count(id)"), query)
        assert result.equivalence.equivalent is None, result.sentence
        assert "every sampled count was zero" in result.equivalence.reason
        assert result.equivalence.sets[0].rows_before == 1
        assert result.production_run.status == "skipped"


@pytest.fixture(scope="module")
def replicated():
    """In one container, {role: DSN}: a primary, a streaming standby of it, a promoted copy the standby has replayed
    past, and a promoted copy that wrote more than the standby has replayed."""
    if not docker_available():
        pytest.skip("Docker is not available")
    import psycopg

    name = f"mirqab-standby-{uuid.uuid4().hex[:8]}"
    roles = ("primary", "standby", "old_copy", "ahead_copy")
    inner = {role: 5432 + i for i, role in enumerate(roles)}

    def in_container(*command: str) -> None:
        subprocess.run(["docker", "exec", "-u", "postgres", name, *command], check=True, capture_output=True,
                       timeout=120)

    try:
        outer = run_container(name, list(inner.values()))
        dsns = {role: f"postgresql://postgres:pw@127.0.0.1:{port}/postgres"
                for role, port in zip(roles, outer, strict=True)}
        deadline = time.time() + 90
        while True:
            try:
                conn = psycopg.connect(dsns["primary"], autocommit=True)
                break
            except psycopg.OperationalError:
                if time.time() > deadline:
                    raise
                time.sleep(1)
        with conn:
            conn.execute("CREATE TABLE orders AS SELECT i AS id, i % 4000 AS customer_id, "
                         "CASE WHEN i % 10 = 0 THEN 'open' ELSE 'closed' END AS status "
                         "FROM generate_series(1, 200000) AS i")
            conn.execute("VACUUM ANALYZE orders")
        for role in roles[1:]:
            data, port = f"/tmp/{role}", str(inner[role])
            in_container("pg_basebackup", "-D", data, "-R", "-X", "stream", "-c", "fast")
            in_container("pg_ctl", "-D", data, "-o", f"-p {port}", "-l", f"/tmp/{role}.log", "-w", "start")
        for role in roles[2:]:
            in_container("pg_ctl", "-D", f"/tmp/{role}", "-w", "promote")
        write = "CREATE TABLE activity AS SELECT i, repeat('x', 200) AS filler FROM generate_series(1, {}) AS i"
        with psycopg.connect(dsns["primary"], autocommit=True) as conn:
            conn.execute(write.format(200_000))
            written = conn.execute("SELECT pg_current_wal_lsn()::text").fetchone()[0]
        with psycopg.connect(dsns["ahead_copy"], autocommit=True) as conn:
            conn.execute(write.format(600_000))
        deadline = time.time() + 60
        with psycopg.connect(dsns["standby"], autocommit=True) as conn:
            while not conn.execute("SELECT pg_last_wal_replay_lsn() >= %s::pg_lsn", (written,)).fetchone()[0]:
                assert time.time() < deadline, "the standby did not catch up"
                time.sleep(0.2)
        yield dsns
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True, timeout=60)


@pytest.mark.parametrize("trial, allowed", [("primary", False), ("ahead_copy", False), ("old_copy", True)])
def test_a_reviewed_standby_refuses_its_primary_and_accepts_a_promoted_copy(replicated, trial, allowed):
    cfg = Config(source_type="postgres", postgres_dsn=replicated["standby"], trial_dsn=replicated[trial],
                 trial=TrialSettings(confirmed_not_production=True))
    review = Review(database="postgres", source_name="it", server_version="17", generated_at=datetime.now(UTC),
                    period=None, findings=[finding(1, "SELECT * FROM orders WHERE customer_id = $1 AND status = 'open'",
                                                   "orders", ["customer_id", "status"])])
    with PostgresSource(replicated["standby"]) as source:
        summary = run_trials(review, cfg, source)
    assert summary.reason == ("" if allowed else MAYBE_PRIMARY)
    assert summary.tested == (1 if allowed else 0)
