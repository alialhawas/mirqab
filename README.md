<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/mirqab-logo-dark.svg">
    <img src="assets/mirqab-logo-light.svg" alt="Mirqab, a lookout for your database" width="360">
  </picture>
</p>

# Mirqab

Mirqab (مرقاب, a lookout post) keeps watch on your PostgreSQL database and reports what to fix, every two weeks, in Slack.

Mirqab reads `pg_stat_statements`, the table and index statistics and query plans, works out
which statements cost your application the most database time, says *why* in plain sentences, and suggests a fix when one is likely. It also reports index hygiene: unused,
duplicate and invalid indexes, foreign keys without an index, and vacuum state.

The analysis is deterministic. No LLM is involved and nothing leaves your network except the Slack
message.

```
*Database review: shop — 14 days (2026-11-08 to 2026-11-22)*
7 findings cover 98% of database time.

1. `UPDATE on UserPresenceSessions` — 83,000 calls/day — 46% of database time — index finds many rows, filter discards most
2. `SELECT on orders` — 9,000 calls/day — 20% of database time — reads a whole big table; likely missing index
...
```

## Read-only guarantee

Mirqab never writes to your database.

- Every query passes a guard before it is sent: the first keyword must be `SELECT`, `WITH`,
  `EXPLAIN` or `SHOW`; more than one statement is refused; `EXPLAIN ANALYZE` is refused (it
  executes the statement); `SELECT … INTO`, `FOR UPDATE/SHARE`, data-modifying CTEs and functions
  that change server state (`pg_stat_statements_reset`, `pg_terminate_backend`, `set_config`,
  `nextval`, …) are refused.
- A direct connection also sets `default_transaction_read_only = on`, `statement_timeout = '60s'`
  and `application_name = 'mirqab'`.
- Plans use `EXPLAIN (GENERIC_PLAN, FORMAT JSON)` or plain `EXPLAIN (FORMAT JSON)`; neither runs the
  statement.

The guard is a second line of defence. The first is a reader role that cannot write (below).

## Requirements

- PostgreSQL 13 or newer with `pg_stat_statements` in `shared_preload_libraries` and
  `CREATE EXTENSION pg_stat_statements;` run in the reviewed database. Generic plans
  need 16+ (older servers get plans with placeholder values); `stats_since` and `last_idx_scan`
  are used on 16+/17 when present.
- `track_io_timing = on` is recommended; without it the report says "disk time not tracked".
- Python 3.11+.

### Reader role (direct connection)

```sql
CREATE ROLE mirqab LOGIN PASSWORD '…';
GRANT pg_read_all_stats TO mirqab;            -- other roles' statement text and statistics
GRANT CONNECT ON DATABASE app TO mirqab;
-- So EXPLAIN can plan statements on your tables (PostgreSQL 14+):
GRANT pg_read_all_data TO mirqab;
-- or, before 14:  GRANT USAGE ON SCHEMA public TO mirqab;
--                 GRANT SELECT ON ALL TABLES IN SCHEMA public TO mirqab;
ALTER ROLE mirqab SET default_transaction_read_only = on;
```

`pg_monitor` also works instead of `pg_read_all_stats`. Without either, statements of other roles
show up as `<insufficient privilege>` and the report tells you so.

PostgreSQL checks write privileges even for a plain `EXPLAIN` of `UPDATE`/`DELETE`. When planning
fails with "permission denied", mirqab plans the equivalent `SELECT 1 FROM <table> WHERE <same
condition>` instead and says so in the finding. The scan part of the plan is the same.

### Metabase

Mirqab can read through Metabase instead of connecting directly. It calls
`POST /api/dataset` with a native query, so the API key needs a Metabase group with **native query
(SQL) access** to the database. The database connection configured in Metabase is what runs the
queries, so give *that* connection the privileges above. Metabase returns at most 2,000 rows per
query; mirqab pages with `ORDER BY … LIMIT 2000 OFFSET n`.

## Quick start

```bash
uv tool install mirqab      # or: pipx install mirqab
mirqab init                 # database, application roles, Slack; writes ~/.config/mirqab/config.toml (0600)
mirqab run --dry-run        # prints the Slack messages and writes mirqab-YYYY-MM-DD.md; sends nothing
mirqab run                  # collect, analyse, post
mirqab schedule             # prints a crontab and a GitHub Actions workflow
```

Other commands: `mirqab check` (connection, privileges, Slack settings), `mirqab snapshot`
(store counters; run daily). Every command runs without prompts when the config file or the
environment provides what it needs; `mirqab init --yes` accepts defaults.

### Secrets

The wizard can store secrets in the config file (mode 0600). Environment variables take
precedence and are never written to the file by `init`:

| Variable | Meaning |
|---|---|
| `MIRQAB_POSTGRES_DSN` | direct connection string |
| `MIRQAB_METABASE_API_KEY` | Metabase API key |
| `MIRQAB_SLACK_TOKEN` | Slack bot token (`chat:write` scope) |
| `MIRQAB_SLACK_WEBHOOK_URL` | Slack incoming webhook |
| `MIRQAB_CONFIG`, `MIRQAB_STATE` | config and state paths |

Secrets are masked in all output.

### Settings (`[review]` in the config)

| Setting | Default | Meaning |
|---|---|---|
| `period_days` | 14 | review window |
| `app_roles` | `[]` | roles whose statements are reviewed; empty = picked automatically |
| `min_calls` | 1000 | minimum calls in the period |
| `min_time_share_pct` | 1.0 | minimum share of the reviewed roles' time |
| `max_findings` | 8 | findings per report |
| `unused_index_min_mb` | 10 | smallest index reported as unused |
| `unused_index_days` | 30 | on 16+, an index not scanned for this long counts as unused |
| `big_table_rows` | 100000 | "big table" threshold for plan rules |

### Slack

- **Bot token** (`chat:write`): the summary goes to a channel id (`C…`, invite the bot) or a user id
  (`U…`, a direct message); each finding's detail is a thread reply.
- **Incoming webhook**: one message; details are appended up to Slack's size limit, followed by the
  path of the full Markdown report.

## How the two-week window works

`pg_stat_statements` counters only ever grow until someone resets them, so a review needs two
points in time. Each `mirqab run` and `mirqab snapshot` stores a snapshot of the counters in
SQLite (`~/.local/state/mirqab/state.db`). A review compares the newest snapshot with the stored
one closest to `period_days` ago (anything from half to twice the period is accepted).

- **First run** (no usable snapshot): the figures are totals since the statistics were last reset,
  and the report says so: "first run: figures cover N days since the statistics were last reset".
- A statement whose counters went backwards (reset, or evicted and re-added) uses zero as its
  baseline. On 17+, a statement whose `stats_since` is newer than the baseline does too, and its
  per-day rate uses its own age.
- Snapshots taken before the latest statistics reset are ignored.

Run `mirqab snapshot` daily (see `mirqab schedule`) so a baseline of the right age exists.
On GitHub Actions, the workflow keeps `state.db` in the Actions cache between runs.

## Who is "the application"?

Only statements of `app_roles` are reviewed, and percentages are shares of *their* time. `init`
shows every role with its calls, time and heaviest statement, and pre-selects all roles except:

- managed-service monitoring (heaviest statement is `pg_sleep` or mentions "rds internal"), and
- roles that spend more than half of their time in statements called fewer than `min_calls` times
  (people and BI tools running ad-hoc SQL).

You confirm or edit the list. The report footer lists ignored roles and why.

## How plans are made

Statement text from `pg_stat_statements` contains `$1`, `$2`… in place of values.

- **Direct connection to PostgreSQL 16+**: `EXPLAIN (GENERIC_PLAN, FORMAT JSON) <text>` plans the
  text as it is. The finding says "generic plan".
- **Metabase, or PostgreSQL below 16**: Metabase's JDBC driver uses the extended protocol, so the
  server treats `$1` as a bind parameter that is never supplied (`bind message supplies 0
  parameters`). Mirqab never sends `$n` through Metabase. Instead it reads the column types of the
  tables involved, infers each `$n`'s type from where it is used (`col = $1`, `$2 = col`, `IN`,
  `ANY`, `BETWEEN`, `LIKE`, `SET col = $1`, `INSERT … VALUES`, `$1::type`), and replaces it with
  `(SELECT NULL::<type>)`. The planner treats that like a parameter (an InitPlan), so index
  conditions stay usable; a bare `NULL` would be folded away. `LIMIT $n` becomes the statement's
  rows per call (1 to 1,000; 50 when unknown), `OFFSET $n` becomes 0, a bare `SELECT $n` becomes
  `1`, and a parameter used as a condition on its own becomes `true`. Literals, comments and
  dollar-quoted strings are never changed. Then plain `EXPLAIN (FORMAT JSON)` runs. The finding
  says "plan with placeholder values". If a type cannot be inferred and the plan fails, the
  finding says "plan not available: could not infer the type of $n".

## Other database users

Roles that are not reviewed (BI tools, people running SQL) still slow the application down. The
report lists every such role with at least 1% of all database time in the period: its share, its
hours and its three heaviest statements (calls, mean seconds, blocks per call). Managed-service
monitoring roles and mirqab's own reader role are left out.

## What a finding says

Each finding has one diagnosis:

| Diagnosis | Meaning |
|---|---|
| `lock_wait` | a write with mean ≥ 100 ms but < 200 blocks per call: it waits on locks; an index will not help |
| `repeated_subquery` | the plan runs the same lookup several times (SubPlans/InitPlans/lateral); rewrite the query |
| `seq_scan_big_table` | a sequential scan with a filter on a big table; candidate index on the filter columns |
| `index_then_filter` | an index finds many rows and a filter throws most away; candidate partial or composite index |
| `join_then_filter` | a join looks up one row per outer row and filters after the lookup; no single-table index fixes it |
| `sort_before_limit` | sorts all matching rows to return a few |
| `high_frequency` | cheap per call but ≥ 50,000 calls/day; reduce the calls |
| `heavy_read` | ≥ 1,000 blocks per call and no pattern matched; run `EXPLAIN (ANALYZE, BUFFERS)` yourself |
| `review_manually` | listed for its share of time only |

Every candidate index comes with its consequences: the table's size and existing indexes, the
other reviewed statements that write to the table (each call maintains one more index entry) and
read it (their plans may change). The benefit is bounded by the statement's share of time.
**Candidates are not verified fixes. Test them on a copy of the database before applying.**

## Getting endpoint names in the report

If a statement's text carries a leading or trailing SQL comment, the report shows it as the caller
instead of the table names. `pg_stat_statements` keeps the comment of the first execution it saw.

- **EF Core**: `query.TagWith("GetOpenSessions")` or `TagWithCallSite()` adds `-- …` lines.
- **sqlcommenter** (`/* route='…',controller='…' */`): available for Django, Rails (`marginalia` /
  Rails 7 `query_log_tags`), Node (Knex, Sequelize, TypeORM), Go, Java (Hibernate) and
  OpenTelemetry instrumentations. mirqab shows `route`, `controller` and `action` when present.

## Limitations

- PostgreSQL only; v0.1 supports 13+ and works best on 16+/17.
- Plans are made without real parameter values (generic plans on 16+, placeholder values
  otherwise), so they can differ from the plans real values get. Some statements cannot be
  planned (a parameter type that cannot be inferred, truncated text, missing privileges); the
  finding then says "plan not available".
- Suggestions are candidates, not verified fixes.
- Index usage on read replicas is not visible: an index that is unused on the primary may serve
  replica traffic.
- Only the database you connect to is reviewed.
- Through Metabase, statement text containing a `?` operator (jsonb) may not plan, because the
  JDBC driver treats `?` as a parameter marker.

## Development

```bash
uv sync
uv run pytest -q                  # unit tests
uv run pytest -q -m integration   # starts postgres:17-alpine in Docker
uv run ruff check
```

## License

MIT
