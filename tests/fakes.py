import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs

import httpx

from mirqab.analyze.plans import candidate_index_sql
from mirqab.analyze.sqltext import analyze_sql
from mirqab.analyze.statements import statement_label
from mirqab.config import TrialSettings
from mirqab.models import (
    DECISION_DECLINED,
    DECISION_PR,
    Decision,
    Snapshot,
    StoredFinding,
    StoredIndex,
    StoredReview,
    StoredWrite,
)
from mirqab.sources.base import Source, SourceError
from mirqab.trial import TrialDatabase

PLANS = Path(__file__).parent / "fixtures" / "plans"
NOW = datetime(2026, 11, 22, 6, 0, tzinfo=UTC)


def plan_fixture(name: str):
    return json.loads((PLANS / name).read_text())


class FakeHypopg:
    """hypopg in the fake reviewed database. Each hypopg statement runs in the session `pids` names next (the last
    one repeats); a plain EXPLAIN sees the hypothetical index when the candidate's table is in `uses`."""

    def __init__(self, *, uses=("orders",), cost: float = 8.4, size: int | None = 120 * 2**20,
                 pids: list[int] | None = None, fail: dict | None = None, first_oid: int = 13630,
                 without: dict | None = None, hidden_visible: bool = True, unhide_pids: list[int] | None = None,
                 rows: float | None = 40.0):
        self.uses = set(uses)
        self.cost, self.size, self.rows = cost, size, rows
        self.pids = list(pids or [4242])
        self.fail = fail or {}
        self.next_oid = first_oid
        self.live: dict[int, tuple[int, str, str]] = {}
        self.statements: list[str] = []
        self.dropped: list[int] = []
        self.without = PRESENCE_READ_WITHOUT if without is None else without
        self.hidden_visible = hidden_visible
        self.unhide_pids = unhide_pids
        self.hidden: dict[int, int] = {}

    def _pid(self) -> int:
        return self.pids.pop(0) if len(self.pids) > 1 else self.pids[0]

    def handles(self, sql: str) -> bool:
        return ".hypopg_" in sql

    def execute(self, sql: str) -> list[dict]:
        self.statements.append(sql)
        pid = self.unhide_pids.pop(0) if self.unhide_pids and "hypopg_unhide_index(" in sql else self._pid()
        if "hypopg_hide_index(" in sql:
            if "hide" in self.fail:
                raise self.fail["hide"]
            oid = int(re.search(r"hypopg_hide_index\((\d+)\)", sql).group(1))
            fresh = oid not in self.hidden
            self.hidden.setdefault(oid, pid)
            return [{"pid": pid, "hidden": fresh}]
        if "hypopg_unhide_index(" in sql:
            guard, oid = (int(n) for n in re.findall(r"(?:= |\()(\d+)", sql)[:2])
            if pid != guard:
                return [{"pid": pid, "unhidden": None}]
            return [{"pid": pid, "unhidden": self.hidden.pop(oid, None) is not None}]
        for key, function in (("create", "hypopg_create_index("), ("size", "hypopg_relation_size("),
                              ("drop", "hypopg_drop_index(")):
            if key in self.fail and function in sql:
                raise self.fail[key]
        if "hypopg_create_index(" in sql:
            text = sql.split("$mirqab$")[1]
            table = re.search(r' ON "?([^" (]+)"? \(', text).group(1)
            columns = [c.strip('"') for c in re.search(r"\(([^)]*)\)", text).group(1).split(", ")]
            oid, self.next_oid = self.next_oid, self.next_oid + 1
            name = f"<{oid}>btree_{table}_{'_'.join(columns)}"
            self.live[oid] = (pid, name, table)
            return [{"pid": pid, "indexrelid": oid, "indexname": name}]
        guard, oid = (int(n) for n in re.findall(r"(?:= |\()(\d+)", sql)[:2])
        if pid != guard:
            return [{"pid": pid, "bytes" if "relation_size" in sql else "dropped": None}]
        if "hypopg_relation_size(" in sql:
            return [{"pid": pid, "bytes": self.size}]
        found = oid in self.live and self.live[oid][0] == pid
        if found:
            del self.live[oid]
            self.dropped.append(oid)
        return [{"pid": pid, "dropped": found}]

    def explain(self, sql: str) -> dict | None:
        if self.hidden_visible:
            for oid in self.hidden:
                for needle, plan in self.without.get(oid, []):
                    if needle in sql:
                        if isinstance(plan, Exception):
                            raise plan
                        return plan
        for _, name, table in self.live.values():
            if table in self.uses and re.search(rf'\b{re.escape(table)}\b|"{re.escape(table)}"', sql):
                if "explain" in self.fail:
                    raise self.fail["explain"]
                index = {"Node Type": "Bitmap Index Scan", "Index Name": name, "Parent Relationship": "Outer",
                         "Total Cost": 4.07}
                if self.rows is not None:
                    index["Plan Rows"] = self.rows
                return {"Plan": {"Node Type": "Bitmap Heap Scan", "Relation Name": table, "Total Cost": self.cost,
                                 "Plans": [index]}}
        if self.live and "explain" in self.fail:
            raise self.fail["explain"]
        return None


class FakeSource(Source):
    """Answers mirqab's tagged collection queries from canned rows and records every query."""

    measured_run_refusal = ""

    def __init__(self, responses: dict, explains: list[tuple[str, object]] | None = None, *,
                 name: str = "fake://demo", max_rows: int | None = None, supports_generic_plan: bool = True,
                 hypopg: FakeHypopg | None = None):
        self.responses = responses
        self.explains = explains or []
        self.name = name
        self.max_rows = max_rows
        self.supports_generic_plan = supports_generic_plan
        self.hypopg = hypopg
        self.queries: list[str] = []
        self.measured_timeouts: list[int] = []

    def _execute_measured(self, sql: str, timeout_ms: int) -> list[dict]:
        self.measured_timeouts.append(timeout_ms)
        return self._execute(sql)

    def _execute(self, sql: str) -> list[dict]:
        self.queries.append(sql)
        if self.hypopg is not None and self.hypopg.handles(sql):
            return self.hypopg.execute(sql)
        if sql.startswith("EXPLAIN") and self.hypopg is not None and (plan := self.hypopg.explain(sql)):
            return [{"QUERY PLAN": [plan]}]
        if sql.startswith("EXPLAIN"):
            for needle, result in self.explains:
                if needle in sql:
                    if isinstance(result, Exception):
                        raise result
                    return [{"QUERY PLAN": result}]
            raise SourceError("could not determine data type of parameter $1")
        tag = re.search(r"/\* mirqab:(\w+) \*/", sql)
        if not tag or tag.group(1) not in self.responses:
            raise SourceError(f"unexpected query: {sql[:80]}")
        rows = self.responses[tag.group(1)]
        rows = rows() if callable(rows) else rows
        if isinstance(rows, Exception):
            raise rows
        page = re.search(r"LIMIT (\d+) OFFSET (\d+)\s*$", sql)
        if page:
            limit, offset = int(page.group(1)), int(page.group(2))
            return [dict(r) for r in rows[offset:offset + limit]]
        return [dict(r) for r in rows]


def stmt_row(role, queryid, query, calls, mean_ms, blocks_per_call=10.0, rows_per_call=1.0, read_share=0.02,
             read_ms_share=0.05, stats_since=None):
    total = calls * mean_ms
    blocks = int(calls * blocks_per_call)
    read = int(blocks * read_share)
    return {
        "rolname": role, "queryid": str(queryid), "calls": calls, "total_exec_time": total,
        "mean_exec_time": mean_ms, "rows": int(calls * rows_per_call), "shared_blks_hit": blocks - read,
        "shared_blks_read": read, "read_time": total * read_ms_share, "stats_since": stats_since,
        "query": query,
    }


def table_row(relid, name, reltuples, total_mb=100, schema="public", **kw):
    row = {
        "relid": relid, "schema": schema, "name": name, "reltuples": float(reltuples),
        "relpages": max(1, int(reltuples / 60)), "relallvisible": max(1, int(reltuples / 60)),
        "table_bytes": int(total_mb * 0.7 * 2**20), "total_bytes": int(total_mb * 2**20),
        "index_bytes": int(total_mb * 0.3 * 2**20), "n_live_tup": int(reltuples), "n_dead_tup": 0,
        "n_tup_ins": int(reltuples), "n_tup_upd": 0, "n_tup_hot_upd": 0, "n_tup_del": 0, "seq_scan": 1,
        "seq_tup_read": 0, "idx_scan": 100, "last_autovacuum": NOW - timedelta(days=1),
    }
    row.update(kw)
    return row


def index_row(index_id, table_id, table, name, columns, *, mb=1.0, scans=100, unique=False, primary=False,
              valid=True, constraint=False, predicate=None, opclasses=None, last_scan=None, expressions=False,
              schema="public", **kw):
    cols = ", ".join(f'"{c}"' for c in columns)
    return {
        "index_id": index_id, "table_id": table_id, "schema": schema, "table_name": table, "name": name,
        "definition": f'CREATE {"UNIQUE " if unique else ""}INDEX "{name}" ON {schema}."{table}" USING btree ({cols})',
        "bytes": int(mb * 2**20), "idx_scan": scans, "last_idx_scan": last_scan, "is_unique": unique,
        "is_primary": primary, "is_valid": valid, "backs_constraint": constraint, "method": "btree",
        "predicate": predicate, "columns": json.dumps(columns),
        "opclasses": json.dumps(opclasses or ["text_ops"] * len(columns)), "has_expressions": expressions, **kw,
    }


PRESENCE_UPDATE = ('UPDATE "CheckoutSessions" AS u SET "EndReason" = $1, "DisconnectedAt" = $2 '
                   'WHERE u."ConnectionId" = $3 AND u."DisconnectedAt" IS NULL')
STAGES_UPDATE = 'UPDATE "Stages" SET "LastModificationTime" = $1 WHERE "Id" = $2'
ORDERS_SEQ = "SELECT * FROM orders WHERE customer_id = $1 AND status = 'open'"
ORDERS_SUBPLANS = ("/* route='%2Fapi%2Forders',controller='orders',action='index' */ SELECT o.id, "
                   "(SELECT count(*) FROM order_items i WHERE i.order_id = o.id), "
                   "(SELECT sum(i.price) FROM order_items i WHERE i.order_id = o.id), "
                   "(SELECT max(i.price) FROM order_items i WHERE i.order_id = o.id) "
                   "FROM orders o WHERE o.customer_id = $1")
EVENTS_SORT = "SELECT * FROM events WHERE tenant_id = $1 ORDER BY created_at DESC LIMIT $2"
USERS_PK = '-- GetCurrentUser\nSELECT * FROM "Users" AS u WHERE u."Id" = $1 LIMIT 1'
PRESENCE_INSERT = ('INSERT INTO "CheckoutSessions" ("Id", "UserId", "ConnectionId", "ConnectedAt") '
                   'VALUES ($1, $2, $3, $4)')
PRESENCE_READ = 'SELECT * FROM "CheckoutSessions" WHERE "UserId" = $1 AND "DisconnectedAt" IS NULL'
REPORT_HEAVY = "SELECT tenant_id, sum(amount) FROM ledger_entries WHERE created_at > $1 GROUP BY tenant_id"
EVENTS_JOIN = ('SELECT c."Id", c."TicketId", c."SourceId", c."Direction", c."CreatedAt" '
               'FROM "TicketEvents" AS c INNER JOIN "Tickets" AS c0 ON c."TicketId" = c0."Id" '
               'AND c."StoreId" = c0."StoreId" WHERE c."StoreId" = $1 AND c."SourceType" = $2 '
               'AND c."RegionId" = $3 AND c0."Status" = $4 ORDER BY c."CreatedAt" DESC, c."Id" DESC '
               'LIMIT $5 OFFSET $6')

DAYS = 14
PRESENCE_READ_WITHOUT = {13: [('"UserId" = $1 AND "DisconnectedAt"', {"Plan": {
    "Node Type": "Index Scan", "Index Name": "IX_CheckoutSessions_UserId_ConnectedAt",
    "Relation Name": "CheckoutSessions", "Startup Cost": 0.43, "Total Cost": 12.88,
    "Index Cond": '("UserId" = $1)', "Filter": '("DisconnectedAt" IS NULL)'}})]}


def demo_statements(scale: float = 1.0) -> list[dict]:
    """Counters as pg_stat_statements would show them; `scale` multiplies the call counts."""
    def c(per_day):
        return int(per_day * DAYS * scale)

    return [
        stmt_row("app", 101, PRESENCE_UPDATE, c(83_000), 36.0, blocks_per_call=507),
        stmt_row("app", 102, STAGES_UPDATE, c(150), 1454.0, blocks_per_call=30),
        stmt_row("app", 103, ORDERS_SEQ, c(9_000), 140.0, blocks_per_call=25_000, read_share=0.4,
                 read_ms_share=0.62),
        stmt_row("app", 104, ORDERS_SUBPLANS, c(12_000), 40.0, blocks_per_call=400, rows_per_call=40),
        stmt_row("app", 105, EVENTS_SORT, c(10_000), 45.0, blocks_per_call=3_000, rows_per_call=20),
        stmt_row("app", 106, USERS_PK, c(900_000), 0.6, blocks_per_call=4),
        stmt_row("app", 107, PRESENCE_INSERT, c(83_000), 0.5, blocks_per_call=12),
        stmt_row("app", 108, PRESENCE_READ, c(20_000), 2.0, blocks_per_call=20),
        stmt_row("app", 109, REPORT_HEAVY, c(400), 900.0, blocks_per_call=90_000),
        stmt_row("app", 110, "COMMIT", c(1_200_000), 0.05, blocks_per_call=0),
        stmt_row("app", 111, "SELECT * FROM settings WHERE key = $1", c(50), 2.0),
        stmt_row("metabase", 201, "SELECT * FROM orders WHERE created_at > '2026-01-01'", 40, 60_000.0,
                 blocks_per_call=500_000),
        stmt_row("metabase", 202, "SELECT count(*) FROM events", 25, 30_000.0, blocks_per_call=200_000),
        stmt_row("rdsadmin", 301, "SELECT pg_sleep($1)", c(3_000), 1_000.0, blocks_per_call=0),
        {"rolname": "intern", "queryid": None, "calls": 10, "total_exec_time": 1.0, "mean_exec_time": 0.1,
         "rows": 1, "shared_blks_hit": 1, "shared_blks_read": 0, "read_time": 0.0, "stats_since": None,
         "query": "<insufficient privilege>"},
    ]


SOURCE_KEY = "fake://demo#shop"
PREVIOUS_AT = NOW - timedelta(days=DAYS + 1)
PRESENCE_PR = "https://github.com/example/shop/pull/41"
ORDERS_PR = "https://github.com/example/shop/pull/42"


def stored_finding(rank, queryid, query, rule, mean_ms, blocks_per_call, candidate=None, calls_per_day=10_000.0,
                   share_pct=10.0, rows_per_call=1.0, role="app") -> StoredFinding:
    return StoredFinding(rank, role, str(queryid), statement_label(query), rule, analyze_sql(query).tables, candidate,
                         share_pct, calls_per_day, mean_ms, blocks_per_call, rows_per_call)


APPLIED_SINCE = ("IX_CheckoutSessions_ConnectionId", "orders_customer_id_idx")


def demo_indexes() -> list[StoredIndex]:
    from mirqab import collect
    from mirqab.followups import stored_indexes

    source = demo_source()
    return stored_indexes(collect.indexes(source, collect.server_info(source)))


def previous_indexes() -> list[StoredIndex]:
    """The demo database's indexes without the two created since the previous review."""
    return [ix for ix in demo_indexes() if ix.name not in APPLIED_SINCE]


def previous_review(at: datetime = PREVIOUS_AT, findings: list[StoredFinding] | None = None,
                    writes: list[StoredWrite] | None = None, indexes=...) -> StoredReview:
    """A review stored two weeks before the demo's statistics reset. Against demo_source() its findings come out as:
    1 applied and worse (revert), 2 applied and improved, 3 declined, 4 open (stopped when 105 is inactive),
    5 in progress, 6 open and mixed (time per call rose, blocks per call halved). `indexes=None` is a review
    stored before index lists were kept."""
    if findings is None:
        findings = [
            stored_finding(1, 101, PRESENCE_UPDATE, "index_then_filter", 12.0, 480,
                           candidate_index_sql("CheckoutSessions", ["ConnectionId"]), 83_000, 40.0),
            stored_finding(2, 104, ORDERS_SUBPLANS, "seq_scan_big_table", 600.0, 18_000,
                           candidate_index_sql("orders", ["customer_id"]), 12_000, 25.0, 40.0),
            stored_finding(3, 106, USERS_PK, "high_frequency", 0.6, 4, None, 900_000, 9.0),
            stored_finding(4, 105, EVENTS_SORT, "sort_before_limit", 45.0, 3_000, None, 10_000, 7.0, 20.0),
            stored_finding(5, 103, ORDERS_SEQ, "seq_scan_big_table", 140.0, 25_000,
                           candidate_index_sql("orders", ["customer_id", "status"]), 9_000, 6.0),
            stored_finding(6, 102, STAGES_UPDATE, "lock_wait", 1_000.0, 60, None, 150, 3.0),
        ]
    if writes is None:
        calls = 83_000 * DAYS
        writes = [StoredWrite("app", "101", "CheckoutSessions", calls, calls * 12.0, DAYS),
                  StoredWrite("app", "107", "CheckoutSessions", calls, calls * 0.45, DAYS)]
    if indexes is ...:
        indexes = previous_indexes()
    return StoredReview(0, SOURCE_KEY, at, at - timedelta(days=DAYS), at, findings, writes, indexes)


def previous_decisions() -> dict[str, Decision]:
    at = PREVIOUS_AT + timedelta(days=2)
    return {"101": Decision(DECISION_PR, pr_url=PRESENCE_PR, decided_at=at),
            "106": Decision(DECISION_DECLINED, reason="cached in app instead", decided_at=at),
            "103": Decision(DECISION_PR, pr_url=ORDERS_PR, decided_at=at)}


def remember_previous(store, review: StoredReview | None = None, decisions: dict | None = None) -> StoredReview:
    review = review or previous_review()
    store.add_review(review)
    for queryid, decision in (previous_decisions() if decisions is None else decisions).items():
        store.set_decision(review.source_key, queryid, decision)
    store.save(Snapshot(PREVIOUS_AT + timedelta(hours=12), None, [], SOURCE_KEY), demo_indexes())
    return review


def readonly_row(**kw) -> dict:
    row = {"role": "mirqab", "rolsuper": False, "rolcreatedb": False, "rolcreaterole": False,
           "rolreplication": False, "rolbypassrls": False, "database": "shop", "version_num": 170002,
           "write_roles": None,
           "database_create": False, "create_schema_count": 0, "create_schemas": None, "writable_count": 0,
           "writable": None, "owned_count": 0, "owned": None, "schemas": json.dumps(["public"])}
    row.update(kw)
    return row


def demo_responses(now: datetime = NOW, scale: float = 1.0, stats_reset: datetime | None = None) -> dict:
    tables = [
        table_row(1, "CheckoutSessions", 3_100_000, total_mb=1_200, n_tup_upd=5_000_000,
                  n_tup_hot_upd=1_000_000, n_dead_tup=900_000, relallvisible=10_000),
        table_row(2, "Stages", 40_000, total_mb=20),
        table_row(3, "orders", 2_400_000, total_mb=900),
        table_row(4, "order_items", 9_000_000, total_mb=2_000),
        table_row(5, "events", 12_000_000, total_mb=4_000),
        table_row(6, "Users", 50_000, total_mb=40),
        table_row(7, "ledger_entries", 30_000_000, total_mb=9_000),
    ]
    indexes = [
        index_row(11, 1, "CheckoutSessions", "PK_CheckoutSessions", ["Id"], mb=90, unique=True,
                  primary=True, constraint=True),
        index_row(12, 1, "CheckoutSessions", "IX_CheckoutSessions_ConnectionId", ["ConnectionId"], mb=120),
        index_row(13, 1, "CheckoutSessions", "IX_CheckoutSessions_UserId", ["UserId"], mb=80),
        index_row(14, 1, "CheckoutSessions", "IX_CheckoutSessions_UserId_ConnectedAt",
                  ["UserId", "ConnectedAt"], mb=110),
        index_row(31, 3, "orders", "orders_legacy_ref_idx", ["legacy_ref"], mb=310, scans=0),
        index_row(32, 3, "orders", "orders_customer_id_idx", ["customer_id"], mb=60),
        index_row(33, 3, "orders", "orders_created_at_idx", ["created_at"], mb=50, valid=False, scans=0),
        index_row(41, 4, "order_items", "order_items_order_id_idx", ["order_id"], mb=200, scans=0),
        index_row(51, 5, "events", "events_tenant_id_idx", ["tenant_id"], mb=260),
        index_row(52, 5, "events", "events_payload_idx", ["payload_hash"], mb=40, scans=3,
                  last_scan=now - timedelta(days=90)),
    ]
    fks = [
        {"constraint_id": 901, "name": "FK_order_items_orders", "table_id": 4, "schema": "public",
         "table_name": "order_items", "referenced_table": "orders", "columns": json.dumps(["order_id"])},
        {"constraint_id": 902, "name": "FK_events_users", "table_id": 5, "schema": "public",
         "table_name": "events", "referenced_table": '"Users"', "columns": json.dumps(["user_id"])},
    ]
    return {
        "version": [{"version_num": 170002, "version": "17.2", "database": "shop", "reader": "mirqab"}],
        "settings": [{"track_io_timing": "on", "can_read_all_stats": False, "now": now,
                      "db_stats_reset": None, "postmaster_start": now - timedelta(days=90)}],
        "extension": [{"schema": "public", "version": "1.11", "has_info": True,
                       "columns": json.dumps(["userid", "dbid", "toplevel", "queryid", "query", "calls",
                                              "total_exec_time", "rows", "shared_blks_hit", "shared_blks_read",
                                              "shared_blk_read_time", "stats_since"])}],
        "statements_info": [{"stats_reset": stats_reset or (now - timedelta(days=DAYS)), "dealloc": 0}],
        "statements": lambda: demo_statements(scale),
        "tables": tables,
        "indexes": indexes,
        "foreign_keys": fks,
        "columns": demo_columns(),
        "readonly": [readonly_row()],
        "instance": [instance_row()],
        "hypopg": [hypopg_row()],
        "column_stats": [],
        "extended_stats": [],
    }


def hypopg_row(installed: str | None = None, available: str | None = None, schema: str = "public") -> dict:
    return {"installed_version": installed, "schema": schema if installed else None,
            "available_version": available or installed}


def instance_row(**kw) -> dict:
    row = {"db": "shop", "started": "2026-08-24 06:00:00.123456", "addr": "10.0.0.5", "port": 5432,
           "in_recovery": False}
    row.update(kw)
    return row


DEMO_COLUMNS = {
    "CheckoutSessions": [("Id", "uuid"), ("UserId", "uuid"), ("ConnectionId", "text"),
                             ("ConnectedAt", "timestamp without time zone"),
                             ("DisconnectedAt", "timestamp without time zone"), ("EndReason", "text")],
    "Stages": [("Id", "uuid"), ("LastModificationTime", "timestamp without time zone")],
    "orders": [("id", "bigint"), ("customer_id", "bigint"), ("status", "character varying(20)"),
               ("created_at", "timestamp with time zone")],
    "order_items": [("id", "bigint"), ("order_id", "bigint"), ("price", "numeric(12,2)")],
    "events": [("id", "bigint"), ("tenant_id", "integer"), ("created_at", "timestamp with time zone")],
    "Users": [("Id", "uuid")],
    "ledger_entries": [("tenant_id", "integer"), ("amount", "numeric"), ("created_at", "timestamp with time zone")],
}


def demo_columns() -> list[dict]:
    return [{"schema": "public", "table_name": table, "position": i + 1, "column_name": col, "data_type": type_}
            for table, cols in DEMO_COLUMNS.items() for i, (col, type_) in enumerate(cols)]


def demo_explains() -> list[tuple[str, object]]:
    return [
        ('"CheckoutSessions" AS u SET', plan_fixture("presence_update.json")),
        ('UPDATE "Stages"', plan_fixture("stages_update.json")),
        ("status = 'open'", plan_fixture("orders_seq_scan.json")),
        ("FROM order_items i", plan_fixture("orders_repeated_subplans.json")),
        ("ORDER BY created_at DESC", plan_fixture("events_sort_limit.json")),
        ('"Users" AS u', plan_fixture("users_pk.json")),
        ('"UserId" = $1 AND "DisconnectedAt"', plan_fixture("presence_read.json")),
        ("ledger_entries", SourceError("permission denied for table ledger_entries")),
    ]


def demo_source(now: datetime = NOW, scale: float = 1.0, *, supports_generic_plan: bool = True,
                **kw) -> FakeSource:
    return FakeSource(demo_responses(now, scale, **kw), demo_explains(),
                      supports_generic_plan=supports_generic_plan)


TRIAL_TABLES = {
    "orders": {"schema": "public", "name": "orders", "relkind": "r", "reltuples": 2_000_000.0,
               "total_bytes": 700 * 2**20, "owns": True, "schema_create": True,
               "columns": json.dumps(["id", "customer_id", "status", "created_at"])},
    "CheckoutSessions": {"schema": "public", "name": "CheckoutSessions", "relkind": "r",
                             "reltuples": 3_000_000.0, "total_bytes": 1_000 * 2**20, "owns": True,
                             "schema_create": True,
                             "columns": json.dumps(["Id", "UserId", "ConnectionId", "ConnectedAt", "DisconnectedAt",
                                                    "EndReason"])},
}

TRIAL_STATS = [
    {"schema": "public", "table_name": "orders", "column_name": "customer_id", "common_value": "4711",
     "middle_bound": "2000", "upper_quarter_bound": "3000", "last_bound": "3999"},
    {"schema": "public", "table_name": "orders", "column_name": "status", "common_value": "open",
     "middle_bound": None, "upper_quarter_bound": None, "last_bound": None},
    {"schema": "public", "table_name": "CheckoutSessions", "column_name": "ConnectionId", "common_value": None,
     "middle_bound": "conn-500", "upper_quarter_bound": "conn-750", "last_bound": "conn-999"},
]


def statistics_plan(node: str, estimate: float, actual: float, blocks: float, ms: float,
                    index: str = "orders_customer_id_idx", relation: str = "orders",
                    index_cond: str = "(customer_id = $1)", filter_: str = "((status)::text = $2)") -> dict:
    """An EXPLAIN (ANALYZE) of a statement under a Limit, with the scan's estimated and actual rows."""
    scan = {"Node Type": node, "Relation Name": relation, "Alias": relation, "Total Cost": 100.0,
            "Plan Rows": estimate, "Actual Rows": actual, "Actual Loops": 1,
            "Filter": f"({index_cond[1:-1]} AND {filter_[1:-1]})" if filter_ else index_cond}
    if node != "Seq Scan":
        scan["Index Name"] = index
        scan["Index Cond"] = index_cond
        if filter_:
            scan["Filter"] = filter_
        else:
            scan.pop("Filter")
    plan = {"Node Type": "Limit", "Total Cost": 120.0, "Plan Rows": estimate, "Actual Rows": actual,
            "Shared Hit Blocks": int(blocks), "Shared Read Blocks": 0, "Plans": [scan]}
    return {"Plan": plan, "Execution Time": ms}


def existing_index_row(name: str, columns: list[str], predicate: str | None = None, *, method: str = "btree",
                       expressions: bool = False, default_opclasses: bool = True, equivalent: bool = True,
                       include: list[str] | None = None) -> dict:
    """A row of the trial_existing query; `equivalent` only tells the fake planner whether to use it."""
    return {"name": name, "method": method, "predicate": predicate, "has_expressions": expressions,
            "columns": json.dumps(columns), "include_columns": json.dumps(include or []),
            "default_opclasses": default_opclasses, "equivalent": equivalent}


def plan_output(node: str, relation: str, cost: float, index: str | None = None, blocks: float | None = None,
                ms: float | None = None, rows: float | None = None) -> dict:
    plan = {"Node Type": node, "Relation Name": relation, "Total Cost": cost}
    if index:
        plan["Index Name"] = index
    if rows is not None:
        plan["Actual Rows"], plan["Actual Loops"] = rows, 1
    if blocks is not None:
        plan["Shared Hit Blocks"] = int(blocks * 0.9)
        plan["Shared Read Blocks"] = blocks - int(blocks * 0.9)
    out = {"Plan": plan}
    if ms is not None:
        out["Execution Time"] = ms
    return out


class FakeTrialDatabase(TrialDatabase):
    """Answers the trial module's queries from canned rows; plans change while a trial index exists."""

    def __init__(self, *, settings: TrialSettings | None = None, responses: dict | None = None,
                 before=(5200, 210.0), after=(24, 0.3), cost=(7629.0, 8.4), use_index: bool = True,
                 fail: dict | None = None, leftovers: list[str] | None = None,
                 existing_indexes: dict[str, list[dict]] | None = None,
                 stale_statistics: list[tuple[str, str]] | None = None,
                 statistics_plans: tuple[dict, dict] | dict[str, tuple[dict, dict]] | None = None,
                 index_rows: float | None = 20.0, build_wait: float | None = None):
        super().__init__(None, settings or TrialSettings(confirmed_not_production=True), "staging.internal:5432")
        self.responses = {
            "trial_server": [{"version_num": 170002, "version": "17.2", "database": "staging",
                              "role": "mirqab_trial", "in_recovery": False}],
            "instance": [instance_row(db="staging", started="2026-11-01 00:00:00.000001", addr="10.9.0.7")],
            "trial_tables": [{"total": 40, "indexable": 38}],
            "trial_stats": TRIAL_STATS,
            "trial_index_size": [{"bytes": 2_200_000}],
            "columns": demo_columns(),
            "trial_statistics_leftovers": lambda: [{"schema": schema, "name": name}
                                                   for schema, name in sorted(self.statistics)],
            "extended_stats": [],
            "trial_dependencies": self._dependencies,
            **(responses or {}),
        }
        self.before, self.after, self.cost, self.use_index = before, after, cost, use_index
        self.index_rows = index_rows
        self.build_wait = build_wait
        self.fail = fail or {}
        self.existing_indexes = existing_indexes or {}
        self.existing: set[str] = set(leftovers or [])
        self.current: str | None = None
        self.statements: list[str] = []
        self.created: list[str] = []
        self.dropped: list[str] = []
        self.analyzed: list[str] = []
        self.statistics: set[tuple[str, str]] = set(stale_statistics or [])
        self.statistics_created: list[str] = []
        self.statistics_dropped: list[str] = []
        self.tables_analyzed: list[str] = []
        self.statistics_plans = statistics_plans
        self.joint_samples: list[str] = []
        self.answers: list[str] = []
        self.closed = False

    def create_trial_index(self, candidate_sql: str) -> str:
        name = super().create_trial_index(candidate_sql)
        self.last_build_wait = self.build_wait
        return name

    def _maybe_fail(self, key: str) -> None:
        if key in self.fail:
            raise self.fail[key]

    def _plan(self, analyze: bool) -> list[dict]:
        plans = self.statistics_plans
        if isinstance(plans, dict):
            plans = next((pair for needle, pair in plans.items() if needle in self.statements[-1]), None)
        if plans is not None:
            return [{"QUERY PLAN": [json.loads(json.dumps(plans[bool(self.statistics)]))]}]
        relation = "orders"
        for name in ("CheckoutSessions", "orders"):
            if name in self.statements[-1]:
                relation = name
                break
        existing = [r["name"] for r in self.existing_indexes.get(relation, []) if r.get("equivalent", True)]
        index = self.current or (existing[0] if existing else None)
        if index and self.use_index:
            blocks, ms = self.after
            out = plan_output("Index Scan", relation, self.cost[1], index,
                              blocks if analyze else None, ms if analyze else None,
                              self.index_rows if analyze else None)
        else:
            blocks, ms = self.before
            out = plan_output("Seq Scan", relation, self.cost[0], None, blocks if analyze else None,
                              ms if analyze else None)
        return [{"QUERY PLAN": [out]}]

    def _dependencies(self) -> list[dict]:
        """pg_dependencies of the last trial statistics object: every later column fixes the first one."""
        columns = re.findall(r'"([^"]+)"', self.statistics_created[-1].split(" ON ", 1)[1].split(" FROM ", 1)[0])
        text = ", ".join(f'"{i} => 1": 1.000000' for i in range(2, len(columns) + 1))
        return [{"dependencies": "{" + text + "}",
                 "columns": json.dumps({str(i): c for i, c in enumerate(columns, 1)}),
                 "n_distinct": json.dumps({c: -0.05 for c in columns})}]

    def _execute(self, text: str) -> list[dict]:
        self.statements.append(text)
        if text.startswith("SET "):
            return []
        if text.startswith("SELECT pg_try_advisory_lock"):
            return [{"locked": not self.fail.get("locked")}]
        if text.startswith("CREATE INDEX CONCURRENTLY"):
            name = re.search(r'"(mirqab_trial_[0-9a-f]{8})"', text).group(1)
            self.created.append(text)
            self.existing.add(name)
            self._maybe_fail("create")
            self.current = name
            return []
        if text.startswith("DROP INDEX CONCURRENTLY"):
            name = re.search(r'"(mirqab_trial_[0-9a-f]{8})"$', text).group(1)
            self.dropped.append(name)
            self.existing.discard(name)
            if self.current == name:
                self.current = None
            return []
        if text.startswith("CREATE STATISTICS"):
            schema, name = re.search(r'^CREATE STATISTICS "([^"]+)"\."(mirqab_trial_[0-9a-f]{8})"', text).groups()
            self.statistics_created.append(text)
            self.statistics.add((schema, name))
            self._maybe_fail("create_statistics")
            return []
        if text.startswith("DROP STATISTICS"):
            schema, name = re.search(r'"([^"]+)"\."(mirqab_trial_[0-9a-f]{8})"$', text).groups()
            self.statistics_dropped.append(name)
            self.statistics.discard((schema, name))
            return []
        if text.startswith("ANALYZE "):
            self.tables_analyzed.append(text)
            self._maybe_fail("analyze_table")
            return []
        if text.startswith("EXPLAIN"):
            self._maybe_fail("explain_after" if self.current else "explain_before")
            return self._plan(analyze=False)
        tag = re.search(r"/\* mirqab:(\w+) \*/", text)
        key = tag.group(1) if tag else ""
        self._maybe_fail(key)
        if key == "trial_table":
            name = re.search(r"to_regclass\('(?:\"public\"\.)?\"((?:[^\"]|\"\")+)\"'\)", text).group(1)
            return [dict(TRIAL_TABLES[name])] if name in TRIAL_TABLES else []
        if key == "trial_existing":
            name = re.search(r"to_regclass\('\"((?:[^\"]|\"\")+)\"'\)", text).group(1)
            return [{k: v for k, v in r.items() if k != "equivalent"} for r in self.existing_indexes.get(name, [])]
        if key == "trial_reltuples":
            names = re.findall(r"'((?:[^']|'')+)'", text.split("IN (", 1)[1])
            return [{"name": n, "reltuples": TRIAL_TABLES[n]["reltuples"]} for n in names if n in TRIAL_TABLES]
        if key == "trial_locate":
            name = re.search(r"relname = '([^']+)'", text).group(1)
            return [{"schema": "public", "name": name}] if name in self.existing else []
        if key == "trial_leftovers":
            return [{"name": n} for n in sorted(self.existing)]
        if key not in self.responses:
            raise SourceError(f"unexpected trial query: {text[:80]}")
        rows = self.responses[key]
        return [dict(r) for r in (rows() if callable(rows) else rows)]

    def _execute_read_only(self, text: str, timeout_ms: int) -> list[dict]:
        self.statements.append(text)
        if "/* mirqab:compare_answer */" in text:
            self.answers.append(text)
            self._maybe_fail("compare_answer")
            rows = self.responses.get("compare_answer", [])
            return [dict(r) for r in (rows(text) if callable(rows) else rows)]
        if "/* mirqab:trial_joint_sample */" in text:
            self.joint_samples.append(text)
            self._maybe_fail("trial_joint_sample")
            rows = self.responses.get("trial_joint_sample", [])
            return [dict(r) for r in (rows() if callable(rows) else rows)]
        self.analyzed.append(text)
        self._maybe_fail("analyze_after" if self.current else "analyze_before")
        return self._plan(analyze=True)

    def close(self) -> None:
        super().close()
        self.closed = True


UPLOAD_URL = "https://files.slack.com/upload/v1/ABC123"


class FakeSlack:
    """The Slack Web API calls Mirqab makes, on an httpx.MockTransport. `scopes` are the bot token's scopes; a
    method that needs a missing one answers missing_scope as Slack does."""

    def __init__(self, scopes=("chat:write", "files:write"), channel_id="C0123ABCD", complete_error=None,
                 upload_status=None):
        self.scopes, self.channel_id, self.complete_error = set(scopes), channel_id, complete_error
        self.upload_status = upload_status or {}
        self.calls: list[str] = []
        self.messages: list[dict] = []
        self.uploaded: list[bytes] = []
        self.upload_requests: list[dict] = []
        self.completed: list[dict] = []
        self._ts = 0

    @property
    def transport(self):
        return httpx.MockTransport(self.handle)

    def handle(self, request):
        if str(request.url) == UPLOAD_URL:
            assert "Authorization" not in request.headers
            self.calls.append("upload")
            self.uploaded.append(request.content)
            status = self.upload_status.get(len(self.uploaded), 200)
            return httpx.Response(status, text=f"OK - {len(request.content)}")
        method = request.url.path.removeprefix("/api/")
        self.calls.append(method)
        assert request.headers["Authorization"].startswith("Bearer xoxb-")
        if method == "chat.postMessage":
            body = json.loads(request.content)
            self.messages.append(body)
            self._ts += 1
            return httpx.Response(200, json={"ok": True, "channel": self.channel_id,
                                             "ts": f"1700000000.{self._ts:06d}"})
        if method == "files.getUploadURLExternal":
            assert request.headers["Content-Type"] == "application/x-www-form-urlencoded"
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.upload_requests.append(form)
            if "files:write" not in self.scopes:
                return httpx.Response(200, json={"ok": False, "error": "missing_scope", "needed": "files:write",
                                                 "provided": ",".join(sorted(self.scopes))})
            return httpx.Response(200, json={"ok": True, "upload_url": UPLOAD_URL,
                                             "file_id": f"F{len(self.upload_requests):04d}ABCD"})
        if method == "files.completeUploadExternal":
            body = json.loads(request.content)
            self.completed.append(body)
            if self.complete_error:
                return httpx.Response(200, json={"ok": False, "error": self.complete_error})
            return httpx.Response(200, json={"ok": True, "files": [{"id": body["files"][0]["id"]}]})
        raise AssertionError(f"unexpected Slack call {method}")
