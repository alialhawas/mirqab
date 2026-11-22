<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/mirqab-logo-dark.svg">
    <img src="assets/mirqab-logo-light.svg" alt="Mirqab, a lookout for your database" width="360">
  </picture>
</p>

# Mirqab

Mirqab (مرقاب, a lookout post) keeps watch on your PostgreSQL database and reports what to fix, every two weeks, in Slack.

Mirqab reads `pg_stat_statements`, the table and index statistics and query plans, works out
which statements cost your application the most database time, says *why* in plain sentences, and suggests a candidate index when one is likely. It also reports index hygiene: unused,
duplicate and invalid indexes, foreign keys without an index, and vacuum state.

The analysis is deterministic. An LLM is optional: when you choose one, it rewrites the findings in
plain language from the measurements Mirqab already took (see [What is sent to the LLM](#what-is-sent-to-the-llm)).
With `none`, nothing leaves your network except the Slack message.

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

The guard is a second line of defence. The first is a reader role that cannot write, and Mirqab
checks it every time (below).

### Read-only check

`mirqab init`, `check`, `run` and `snapshot` first run one query that inspects the current role.
Mirqab stops, and `init` writes no config, when the role:

- is a superuser, or has `CREATEDB`, `CREATEROLE`, `REPLICATION` or `BYPASSRLS`;
- is a member of `pg_write_all_data`, `pg_write_server_files` or `pg_execute_server_program`;
- has `CREATE` on the database, or on any non-system schema;
- can `INSERT`, `UPDATE`, `DELETE` or `TRUNCATE` on any table, or owns any table.

`TEMP`, `pg_read_all_stats`, `pg_read_all_data` and `pg_monitor` are read-only and allowed. Through
Metabase, Mirqab also checks the API key: a key in the Administrators group is refused
(`GET /api/user/current` returns `is_superuser`). There is no override.

When the check fails, Mirqab prints each problem in one sentence and the SQL for a dedicated role,
with your database and schemas filled in:

```sql
CREATE ROLE mirqab_reader LOGIN PASSWORD '<choose a password>';
GRANT CONNECT ON DATABASE "app" TO mirqab_reader;
GRANT pg_read_all_stats TO mirqab_reader;
GRANT USAGE ON SCHEMA "public" TO mirqab_reader;            -- per non-system schema
GRANT SELECT ON ALL TABLES IN SCHEMA "public" TO mirqab_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA "public" GRANT SELECT ON TABLES TO mirqab_reader;
ALTER ROLE mirqab_reader SET default_transaction_read_only = on;
```

On PostgreSQL 14 and older every role has `CREATE` on schema `public` by default, so the check fails
until an administrator runs `REVOKE CREATE ON SCHEMA public FROM PUBLIC;` (this affects every role;
check that your application does not create objects in `public` first).

## Requirements

- PostgreSQL 13 or newer with `pg_stat_statements` in `shared_preload_libraries` and
  `CREATE EXTENSION pg_stat_statements;` run in the reviewed database. Generic plans
  need 16+ (older servers get plans with placeholder values); `stats_since` and `last_idx_scan`
  are used on 16+/17 when present.
- `track_io_timing = on` is recommended; without it the report says "disk time not tracked".
- Python 3.11+.

### Reader role

Use the role from [Read-only check](#read-only-check). `pg_read_all_data` (PostgreSQL 14+) can replace
the per-schema `SELECT` grants, and `pg_monitor` can replace `pg_read_all_stats`. Without either of the
last two, statements of other roles show up as `<insufficient privilege>` and the report tells you so.

PostgreSQL checks write privileges even for a plain `EXPLAIN` of `UPDATE`/`DELETE`. When planning
fails with "permission denied", mirqab plans the equivalent `SELECT 1 FROM <table> WHERE <same
condition>` instead and says so in the finding. The scan part of the plan is the same.

### Metabase

Mirqab can read through Metabase instead of connecting directly. It calls
`POST /api/dataset` with a native query, so the API key needs a Metabase group with **native query
(SQL) access** to the database. The database connection configured in Metabase is what runs the
queries, so give *that* connection the read-only role above. Create the API key in its own group
(Admin → Settings → Authentication → API keys), not in Administrators. Metabase returns at most
2,000 rows per query; mirqab pages with `ORDER BY … LIMIT 2000 OFFSET n`.

## Quick start

```bash
uv tool install mirqab      # or: pipx install mirqab
mirqab init                 # database, Slack, LLM; writes ~/.config/mirqab/config.toml (0600)
mirqab run --dry-run        # prints the Slack messages and writes mirqab-YYYY-MM-DD.md; sends nothing
mirqab run                  # collect, analyse, post
mirqab schedule             # prints a crontab and a GitHub Actions workflow
```

Other commands: `mirqab check` (connection, read-only access, privileges, Slack and LLM settings),
`mirqab snapshot` (store counters; run daily). Every command runs without prompts when the config
file or the environment provides what it needs; `mirqab init --yes` accepts defaults.

## Set-up

`mirqab init` walks through three steps, then asks for the review period.

1. **Database.** Choose `metabase` or `postgres`.
   - Metabase: Mirqab explains where to create the API key and asks for the URL, the key (hidden)
     and the database id (it lists the PostgreSQL databases it can see).
   - Postgres: Mirqab prints the reader-role SQL, then asks for a DSN (hidden). Leave it empty to
     enter host, port (5432), database, user and password one by one; Mirqab builds and URL-encodes
     the DSN.

   Then it tests the connection and runs the [read-only check](#read-only-check). If the access can
   change data, `init` prints the problems and the role SQL and exits without writing the config.
   Last, it shows the roles it found and asks which ones are the application.
2. **Slack.** Choose `bot` (default), `webhook` or `none`.
   - `bot`: Mirqab prints a link (and opens it unless `--no-browser`) that creates a Slack app named
     Mirqab from a manifest with one bot scope, `chat:write`. Sign in, pick the workspace, Create,
     Install to Workspace, then copy the "Bot User OAuth Token" (`xoxb-…`). Mirqab checks the token
     with `auth.test`, shows the workspace and bot name, and warns when the token is a user token or
     has more scopes than `chat:write`. Then give a channel id (`C…`; run `/invite @Mirqab` there
     first) or a member id (`U…`; profile → ⋮ → Copy member ID) for direct messages.
   - `webhook`: Slack app → Incoming Webhooks → Add New Webhook, then paste the URL.
3. **LLM.** Choose `anthropic` (default), `openai` (any OpenAI-compatible Chat Completions
   endpoint) or `none`.
   - `anthropic`: model `claude-opus-5-5` by default. The API key may be left empty; the Anthropic
     SDK then finds credentials itself (`ANTHROPIC_API_KEY` and the other methods it supports).
   - `openai`: base URL `https://api.openai.com/v1` by default; type the model name your endpoint
     expects. The key may be empty for a local server.
   - Mirqab offers to send one short test request.

The last question is whether to store the secrets in the config file. Answer no to supply them by
environment variable instead.

`mirqab init --yes` asks nothing. Without `--llm-provider`, it keeps the configured LLM, or `none`
when there is none, so a non-interactive set-up never starts sending data to an LLM by itself. It
sends no Slack test message and does not call `auth.test`.

| Flag | Meaning |
|---|---|
| `--source`, `--metabase-url`, `--database-id` | database step |
| `--app-roles` | application roles, comma-separated |
| `--slack-method`, `--slack-channel`, `--no-browser` | Slack step |
| `--llm-provider`, `--llm-model`, `--llm-base-url` | LLM step |
| `--period-days` | review period |

Secrets have no flags; use the environment variables below.

### What is sent to the LLM

One request per run, covering at most 8 findings. For each finding: the statement text as PostgreSQL
stores it (values are already replaced by `$1`, `$2`…), calls, share of time, mean time, rows and
blocks per call, the diagnosis and Mirqab's own explanation, the plan shape, the candidate index, and
the tables involved with row counts, sizes and existing index names and columns, plus the other
reviewed statements that read or write the candidate's table. For the database: its name, version,
the period, the number of findings and the index hygiene counts. Table rows are never sent.

The answer is used only when it is valid JSON. Text for a finding is dropped, and Mirqab's built-in
explanation is kept, when it names an unknown finding or contains `CREATE INDEX` or `DROP INDEX`.
Any failure (key, rate limit, network, refusal, invalid answer, timeout) prints one line, "LLM
explanations skipped: …", and the run continues with the built-in report.

In the report, the LLM text comes first under "In plain words"; Mirqab's measurements and candidate
SQL follow unchanged. The overview goes at the top of the Markdown report and into the Slack summary,
with the footer "Explanations written by <model> from the measurements shown. Verify before acting."

Turn it off for one run with `mirqab run --no-llm`, or for good with `provider = "none"`.
`--dry-run` still asks the LLM, because it previews what would be posted.

### Secrets

The wizard can store secrets in the config file (mode 0600). Environment variables take
precedence and are never written to the file by `init`:

| Variable | Meaning |
|---|---|
| `MIRQAB_POSTGRES_DSN` | direct connection string |
| `MIRQAB_METABASE_API_KEY` | Metabase API key |
| `MIRQAB_SLACK_TOKEN` | Slack bot token (`chat:write` scope) |
| `MIRQAB_SLACK_WEBHOOK_URL` | Slack incoming webhook |
| `MIRQAB_LLM_API_KEY` | LLM API key (Anthropic or OpenAI-compatible) |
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

### LLM (`[llm]` in the config)

| Setting | Default | Meaning |
|---|---|---|
| `provider` | none | `anthropic`, `openai` or `none` |
| `model` | `claude-opus-5-5` for anthropic | model id |
| `base_url` | `https://api.openai.com/v1` | OpenAI-compatible endpoint (openai only) |
| `api_key` | empty | stored only if you chose to store secrets; `MIRQAB_LLM_API_KEY` wins |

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

- PostgreSQL only; supports 13+ and works best on 16+/17.
- Plans are made without real parameter values (generic plans on 16+, placeholder values
  otherwise), so they can differ from the plans real values get. Some statements cannot be
  planned (a parameter type that cannot be inferred, truncated text, missing privileges); the
  finding then says "plan not available".
- Suggestions are candidates to test before applying, including the LLM's text.
- Index usage on read replicas is not visible: an index that is unused on the primary may serve
  replica traffic.
- Only the database you connect to is reviewed.
- Through Metabase, statement text containing a `?` operator (jsonb) may not plan, because the
  JDBC driver treats `?` as a parameter marker.

## Development

```bash
uv sync
uv run pytest -q                  # unit tests
uv run pytest -q -m integration   # starts postgres:17-alpine in Docker (pipeline and read-only check)
uv run ruff check
```

## License

MIT
