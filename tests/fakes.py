import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from mirqab.sources.base import Source, SourceError

PLANS = Path(__file__).parent / "fixtures" / "plans"
NOW = datetime(2026, 11, 22, 6, 0, tzinfo=UTC)


def plan_fixture(name: str):
    return json.loads((PLANS / name).read_text())


class FakeSource(Source):
    """Answers mirqab's tagged collection queries from canned rows and records every query."""

    def __init__(self, responses: dict, explains: list[tuple[str, object]] | None = None, *,
                 name: str = "fake://demo", max_rows: int | None = None, supports_generic_plan: bool = True):
        self.responses = responses
        self.explains = explains or []
        self.name = name
        self.max_rows = max_rows
        self.supports_generic_plan = supports_generic_plan
        self.queries: list[str] = []

    def _execute(self, sql: str) -> list[dict]:
        self.queries.append(sql)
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
              valid=True, constraint=False, predicate=None, opclasses=None, last_scan=None, expressions=False):
    cols = ", ".join(f'"{c}"' for c in columns)
    return {
        "index_id": index_id, "table_id": table_id, "schema": "public", "table_name": table, "name": name,
        "definition": f'CREATE {"UNIQUE " if unique else ""}INDEX "{name}" ON public."{table}" USING btree ({cols})',
        "bytes": int(mb * 2**20), "idx_scan": scans, "last_idx_scan": last_scan, "is_unique": unique,
        "is_primary": primary, "is_valid": valid, "backs_constraint": constraint, "method": "btree",
        "predicate": predicate, "columns": json.dumps(columns),
        "opclasses": json.dumps(opclasses or ["text_ops"] * len(columns)), "has_expressions": expressions,
    }


PRESENCE_UPDATE = ('UPDATE "UserPresenceSessions" AS u SET "EndReason" = $1, "DisconnectedAt" = $2 '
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
PRESENCE_INSERT = ('INSERT INTO "UserPresenceSessions" ("Id", "UserId", "ConnectionId", "ConnectedAt") '
                   'VALUES ($1, $2, $3, $4)')
PRESENCE_READ = 'SELECT * FROM "UserPresenceSessions" WHERE "UserId" = $1 AND "DisconnectedAt" IS NULL'
REPORT_HEAVY = "SELECT tenant_id, sum(amount) FROM ledger_entries WHERE created_at > $1 GROUP BY tenant_id"
EVENTS_JOIN = ('SELECT c."Id", c."ConversationId", c."SourceId", c."Direction", c."CreationTime" '
               'FROM "ConversationEvents" AS c INNER JOIN "Conversations" AS c0 ON c."ConversationId" = c0."Id" '
               'AND c."WorkspaceId" = c0."WorkspaceId" WHERE c."WorkspaceId" = $1 AND c."SourceType" = $2 '
               'AND c."ChannelId" = $3 AND c0."Status" = $4 ORDER BY c."CreationTime" DESC, c."Id" DESC '
               'LIMIT $5 OFFSET $6')

DAYS = 14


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
        table_row(1, "UserPresenceSessions", 3_100_000, total_mb=1_200, n_tup_upd=5_000_000,
                  n_tup_hot_upd=1_000_000, n_dead_tup=900_000, relallvisible=10_000),
        table_row(2, "Stages", 40_000, total_mb=20),
        table_row(3, "orders", 2_400_000, total_mb=900),
        table_row(4, "order_items", 9_000_000, total_mb=2_000),
        table_row(5, "events", 12_000_000, total_mb=4_000),
        table_row(6, "Users", 50_000, total_mb=40),
        table_row(7, "ledger_entries", 30_000_000, total_mb=9_000),
    ]
    indexes = [
        index_row(11, 1, "UserPresenceSessions", "PK_UserPresenceSessions", ["Id"], mb=90, unique=True,
                  primary=True, constraint=True),
        index_row(12, 1, "UserPresenceSessions", "IX_UserPresenceSessions_ConnectionId", ["ConnectionId"], mb=120),
        index_row(13, 1, "UserPresenceSessions", "IX_UserPresenceSessions_UserId", ["UserId"], mb=80),
        index_row(14, 1, "UserPresenceSessions", "IX_UserPresenceSessions_UserId_ConnectedAt",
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
    }


DEMO_COLUMNS = {
    "UserPresenceSessions": [("Id", "uuid"), ("UserId", "uuid"), ("ConnectionId", "text"),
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
        ('"UserPresenceSessions" AS u SET', plan_fixture("presence_update.json")),
        ('UPDATE "Stages"', plan_fixture("stages_update.json")),
        ("status = 'open'", plan_fixture("orders_seq_scan.json")),
        ("FROM order_items i", plan_fixture("orders_repeated_subplans.json")),
        ("ORDER BY created_at DESC", plan_fixture("events_sort_limit.json")),
        ('"Users" AS u', plan_fixture("users_pk.json")),
        ("ledger_entries", SourceError("permission denied for table ledger_entries")),
    ]


def demo_source(now: datetime = NOW, scale: float = 1.0, *, supports_generic_plan: bool = True,
                **kw) -> FakeSource:
    return FakeSource(demo_responses(now, scale, **kw), demo_explains(),
                      supports_generic_plan=supports_generic_plan)
