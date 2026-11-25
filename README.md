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
*Mirqab review: shop*
2026-11-08 to 2026-11-22 · 14 days

*7 findings · 98% of database time*

*1. UPDATE on UserPresenceSessions* · *46%* of database time
> Reads many rows through an index to return few · 83,000 calls/day · 36 ms per call

*2. SELECT on orders* · *20%* of database time
> Reads a whole big table; likely missing index · 9,000 calls/day · 140 ms per call
...
```

## Read-only guarantee

Mirqab never writes to the database it reviews. It only reads it.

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
checks it every time (below). Nothing in this section changes when the staging trial is turned on.

### The one place Mirqab writes: the optional trial database

If you set up a [staging trial](#staging-trial), Mirqab opens a second, separately configured connection to a
database that is not production. That database is the only place Mirqab ever writes, and the only thing it writes
there is one temporary index at a time, which Mirqab creates and drops again itself:

- The trial connection runs with `default_transaction_read_only = on`. It is turned off only around one
  `CREATE INDEX CONCURRENTLY` or `DROP INDEX CONCURRENTLY IF EXISTS` statement, and turned on again right after.
- The `CREATE INDEX` accepts only the exact text Mirqab's candidate generator produces. Mirqab parses it, checks it is
  byte for byte what the generator would write for those parts, renames the index to `mirqab_trial_<8 hex
  characters>`, and rebuilds the statement with psycopg's SQL composition (identifiers and literals are quoted by
  psycopg, nothing is pasted). Other DDL, several statements, a system schema, an expression index or a partial-index
  condition with anything but columns, constants, `=`, `<>`, `IS [NOT] NULL/TRUE/FALSE`, `NOT` and `AND` is refused.
- `DROP` accepts only names that match `mirqab_trial_[0-9a-f]{8}`.
- Every other statement on the trial connection passes the same guard as above. The statement under test is only
  ever run as a `SELECT` (an `UPDATE` or `DELETE` becomes `SELECT 1 FROM … WHERE …`), inside a `READ ONLY`
  transaction with `SET LOCAL statement_timeout`. Mirqab never executes a write statement there.
- The index is dropped in a `finally` block, also when anything fails or times out (a failed concurrent build
  leaves an invalid index; that is dropped too). A session starts by dropping any `mirqab_trial_…` index a crashed
  run left behind, and holds an advisory lock so two Mirqab runs never test on the same database at once.
- Before every session Mirqab checks that the trial database is not a standby and is not the reviewed database
  ([same-instance guard](#same-instance-guard)).

Building an index makes PostgreSQL refresh the table's size estimate in `pg_class`; Mirqab does not run `ANALYZE`
or change anything else.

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

Other commands: `mirqab check` (connection, read-only access, privileges, Slack, LLM and staging trial settings),
`mirqab snapshot` (store counters; run daily). Every command runs without prompts when the config
file or the environment provides what it needs; `mirqab init --yes` accepts defaults.

## Set-up

`mirqab init` walks through three steps and an optional fourth, then asks for the review period.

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
4. **Staging trial (optional).** See [Staging trial](#staging-trial). Default: no.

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
| `--trial`, `--no-trial` | staging trial step (with `--yes`, `--trial` needs `MIRQAB_TRIAL_DSN`) |
| `--period-days` | review period |

Secrets have no flags; use the environment variables below.

### What is sent to the LLM

One request per run, covering at most 8 findings. For each finding: the statement text as PostgreSQL
stores it (values are already replaced by `$1`, `$2`…), calls, share of time, mean time, rows and
blocks per call, the diagnosis and Mirqab's own explanation, the plan shape, the candidate index, and
the tables involved with row counts, sizes and existing index names and columns, plus the other
reviewed statements that read or write the candidate's table, and, when a staging trial ran, its status and
the before and after numbers (blocks and time per call, estimated cost), and the name of an equivalent index the
trial database already has. For the database: its name, version,
the period, the number of findings and the index hygiene counts. Table rows are never sent.

The answer is used only when it is valid JSON. Text for a finding is dropped, and Mirqab's built-in
explanation is kept, when it names an unknown finding or contains `CREATE INDEX` or `DROP INDEX`.
Any failure (key, rate limit, network, refusal, invalid answer, timeout) prints one line, "LLM
explanations skipped: …", and the run continues with the built-in report.

In the report, the LLM text comes first under "In plain words"; Mirqab's measurements and candidate
SQL follow unchanged. The overview goes at the top of the Markdown report and into the Slack
"Report details" reply, with the footer "Explanations written by <model> from the measurements shown. Verify before acting."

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
| `MIRQAB_TRIAL_DSN` | staging trial database connection string |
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

### Staging trial (`[trial]` in the config)

| Setting | Default | Meaning |
|---|---|---|
| `dsn` | empty | stored only if you chose to store secrets; `MIRQAB_TRIAL_DSN` wins |
| `confirmed_not_production` | false | set by `init` after you confirm; without it no trial runs |
| `runs` | 3 | measured runs per statement, after one warm-up; the median is reported |
| `statement_timeout_ms` | 30000 | limit for each read on the trial database |
| `build_timeout_s` | 600 | limit for building (and dropping) one trial index |

### Slack

- **Bot token** (`chat:write`): the summary goes to a channel id (`C…`, invite the bot) or a user id
  (`U…`, a direct message). The thread holds the detail: "Report details" (period, notes, roles,
  thresholds, staging trial, statements no longer running), one reply per finding, other database users and
  index clean-up.
- **Incoming webhook**: one message; the detail is appended below the summary up to Slack's size
  limit, followed by the path of the full Markdown report.

The summary has one bold line per finding (label and share of database time) and one sentence that
names the rule and the measured numbers that triggered it, for example "Filters after a row-by-row
join: 11,916 blocks per call for 1 row." The Markdown report's Summary uses the same sentence. When a staging
trial tested the finding, a short clause follows:

- "Trial: confirmed, 5,200 → 24 blocks." (or "cost 7,629 → 8.4" when nothing was measured)
- "Trial: index used, small gain, 5,200 → 3,000 blocks."
- "Trial: index used, no gain, 900 → 1,200 blocks." (unchanged or rising)
- "Trial: index used, already cheap on staging, 1 → 2 blocks." (both under 10 blocks, or under 10 cost units)
- "Trial: staging already has this index."
- "Trial: index not used." or "Trial: could not test."

## JSON output

`mirqab run --json` prints exactly one JSON document to stdout and nothing else; progress, the dry-run preview,
tables and warnings go to stderr. It combines with `--dry-run` (no Slack post), `--trial`/`--no-trial`, `--no-llm`,
`--no-slack` and `--output` (the Markdown report is still written).

```bash
mirqab run --json --dry-run --no-llm --output /tmp/mirqab.md > review.json
```

Exit codes do not change. When the run fails before a review exists (configuration, connection, read-only check),
stdout carries `{"schema": 1, "error": "<message>"}` and the exit code is not 0. When the review exists but the Slack
post fails, stdout carries the full review with `slack.error` set, and the exit code is 1.

The document never holds secrets or the sample values used on the trial database. Numbers are JSON numbers
(percentages as 0–100, `disk_share` as 0–1, times in milliseconds), timestamps are ISO 8601 UTC
(`2026-11-22T06:00:00Z`), and absent values are `null`. The schema is
[`docs/review.schema.json`](docs/review.schema.json) (JSON Schema draft 2020-12); example documents are
[`clients/fixtures/review.json`](clients/fixtures/review.json) and
[`clients/fixtures/review-stopped.json`](clients/fixtures/review-stopped.json).

| Field | Contents |
|---|---|
| `schema` | `1` |
| `mirqab_version`, `database`, `source`, `server_version` | strings; `source` carries no credentials |
| `generated_at` | when the review was made |
| `stopped` | why the review stopped early (for example `pg_stat_statements` is missing), or `null` |
| `period` | `start`, `end`, `days`, `first_run`; `null` when stopped |
| `covered_share_pct` | the findings' share of the reviewed roles' time |
| `notes` | strings |
| `roles` | `reviewed` (names), `auto_selected`, `ignored` (`role`, `reason`) |
| `thresholds` | `min_calls`, `min_share_pct` |
| `findings[]` | `rank`, `label`, `kind`, `tables`, `role`, `queryid`, `rule` (the diagnosis code), `headline`, `reason`, `explanation`, `share_pct`, `calls`, `calls_per_day`, `mean_ms`, `blocks_per_call`, `rows_per_call`, `disk_share`, `flags`, `candidate_index`, `plan_note`, `statement`, `explained`, `trial` |
| `findings[].explained` | the LLM's `what_it_does`, `why_slow`, `what_to_try`, `watch_out`, or `null` |
| `findings[].trial` | `null`, or `status`, `sentence`, `reason`, `trial_rows`, `production_rows`, `build_ms`, `index_bytes`, `blocks_before`, `blocks_after`, `ms_before`, `ms_after`, `cost_before`, `cost_after`, `timed_out_before`, `timed_out_after`, `existing_index`, `existing_index_used`, `missing_samples`, `unanalyzed_tables`. With `already_present` only the `*_after` numbers are set: they describe the trial database as it is, with its existing index |
| `inactive[]` | statements that stopped running: `label`, `share_pct`, `calls_per_day`, `expected_calls` |
| `previous_reading` | the reading the inactive check compared with, or `null` |
| `hygiene` | `unused[]` (`index`, `table`, `schema`, `bytes`, `scans`, `last_scan`, `table_writes`), `duplicates[]` (`index`, `table`, `schema`, `bytes`, `scans`, `covered_by`), `invalid[]` (`index`, `table`, `schema`, `bytes`), `fk_missing[]` (`constraint`, `table`, `schema`, `columns`, `referenced_table`, `table_rows`) |
| `other_users[]` | `role`, `share_pct`, `hours`, `slow_statements`, `heaviest[]` (`statement`, `calls`, `mean_ms`, `blocks_per_call`) |
| `llm` | `model`, `overview`, or `null` |
| `trial` | `database`, `host`, `role`, `tested`, `candidates`, `reason`, `warnings`, or `null` |
| `slack` | `posted`, `messages` (count), `error` |
| `report_path` | the Markdown report this run wrote, or `null` |

## Use as a library

```python
import mirqab

config = mirqab.load_config()                       # or load_config("path/to/config.toml")
review = mirqab.run_review(config, state_path="state.db", llm=False, trial=None,
                           progress=print)          # collects and analyses; never posts
for finding in review.findings:
    print(finding.rank, finding.label, f"{finding.share_pct:.0f}%", finding.candidate_index or "")
markdown = mirqab.render_markdown(review)           # the full report
document = mirqab.review_to_dict(review)            # the `--json` document
mirqab.post_to_slack(review, config)                # returns the number of messages sent
```

`run_review` applies the same read-only check as the command line and raises `mirqab.ReadOnlyError` (with the
problems in `.report`) for a source that can change data. It raises `mirqab.ConfigError` for an incomplete
configuration and `mirqab.SourceError` when the database cannot be read. `trial=None` runs the staging trial when
it is configured, `True` asks for it, `False` turns it off. `render_slack(review)` returns the Slack messages
without sending them. The package ships type hints (`py.typed`). `mirqab run` calls the same functions.

## How the two-week window works

`pg_stat_statements` counters only ever grow until someone resets them, so a review needs two
points in time. Each `mirqab run` and `mirqab snapshot` stores a snapshot of the counters in
SQLite (`~/.local/state/mirqab/state.db`). A review compares the newest snapshot with the stored
one closest to `period_days` ago (anything from half to twice the period is accepted).

- **First run** (no usable snapshot): the figures are totals since the statistics were last reset,
  and the report says so: "first run: figures cover N days since the statistics were last reset".
  Totals that old can include statements whose code was since changed or removed. When a snapshot
  at least 30 minutes old exists (taken after the reset), a statement whose call count has not
  moved since then, although its average rate predicts at least 50 calls in that gap, is not
  ranked; the report lists it under "No longer running". Its time stays in the totals. Without
  such a snapshot, the report says that stopped statements can still appear.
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
| `index_then_filter` | an index scan reads many blocks per row returned and a filter is checked on each row; candidate partial or composite index, which helps only if the filter is what removes the rows |
| `join_then_filter` | a join looks up one row per outer row and filters after the lookup; no single-table index fixes it |
| `sort_before_limit` | sorts all matching rows to return a few |
| `high_frequency` | cheap per call but ≥ 50,000 calls/day; reduce the calls |
| `heavy_read` | ≥ 1,000 blocks per call and no pattern matched; run `EXPLAIN (ANALYZE, BUFFERS)` yourself |
| `review_manually` | listed for its share of time only |

Every candidate index comes with its consequences: the table's size and existing indexes, the
other reviewed statements that write to the table (each call maintains one more index entry) and
read it (their plans may change). The benefit is bounded by the statement's share of time.
**Candidates are not verified fixes. Test them on a copy of the database before applying.** The
[staging trial](#staging-trial) does the first part of that test for you.

## Staging trial

When Mirqab suggests a candidate index, it can test it on a staging database you connect during set-up, and report
whether the index works there and how much it changes the statement.

**What it shows.** Whether the planner on that database chooses the candidate index for the statement, the plan
before and after (scan node, index, estimated cost), and, when sample values are available, the measured shared
blocks and execution time per call before and after (median of `runs` runs after one warm-up), plus how long the
index took to build and its size. Each finding gets a block "Tested on <database>" after "What to try", with a
result:

| Status | Meaning |
|---|---|
| `confirmed` | the planner uses the index, and blocks per call (or the estimated cost, when nothing was measured) fall by at least half |
| `used_small_gain` | the planner uses the index, but the numbers fall by less than half, stay the same or rise; the sentence says which. When before and after are both under 10 blocks (or 10 cost units), it says the statement is already cheap on the trial database, so the test cannot show a difference |
| `not_used` | the planner does not choose the index |
| `already_present` | the trial database already has an equivalent index (below); Mirqab builds nothing and reports its name, the current plan, the measurement when sample values exist, and whether the planner uses that index |
| `untested` | "could not test: <reason>" |

**An equivalent index already exists.** Before building, Mirqab compares the candidate with the valid indexes of
that table on the trial database: same access method (btree), default operator classes, no expressions, the same
key columns in the same order, and the same partial-index condition after normalising whitespace, quoting,
redundant parentheses, the type casts PostgreSQL adds when it stores the condition, and the order of `AND` terms
(the condition comes from `pg_get_expr`). Uniqueness and `INCLUDE` columns are not compared. If one matches, nothing
is built.

**What it cannot show.** How much time production saves. A staging database is usually smaller, has different data
and cache, other hardware and no production load, so its timings do not carry over. Blocks per call and the plan
choice carry over better, and only when the data is similar. When the trial table has fewer than 10% of
production's rows, the finding says: "The trial table has N rows; production has ~M. This shows the index is used,
not how much time production saves." The trial also does not measure what the index costs writes, or how it
changes other statements' plans; the finding's "What the change touches" still applies.

**How a finding is tested.** One finding at a time, never two trial indexes at once:

1. The candidate's table and columns must exist on the trial database, and the role must be able to index it.
2. The statement, without comments, becomes a `SELECT`. `UPDATE` and `DELETE` use their `SELECT 1 FROM … WHERE …`
   form; other statements cannot be tested.
3. Each `$n` gets a sample value from that database's own `pg_stats` (no table rows are read): `col = $n`, `IN` and
   `LIKE` take the column's most common value (or the middle histogram bound when there are no common values),
   `= ANY($n)` a one-element array of it, `>`/`>=` the histogram bound three quarters of the way up, `<`/`<=` the
   last bound, `LIMIT` the statement's rows per call, `OFFSET` 0, a bare condition `true`. Values are quoted by psycopg
   and cast to the column type. The report names the kind of value ("the most common values on the trial database")
   but never the values themselves. If any `$n` has no sample, nothing is measured and only the plans are compared;
   the report says which parameters had none. When a sample is missing because a table has never been analysed on
   the trial database (no `pg_stats` rows, and not known to be empty), the report says so: "Table X has no
   statistics on the trial database. Run ANALYZE "X" there and try again." Mirqab never runs `ANALYZE` itself.
4. Before: the plan (`EXPLAIN (GENERIC_PLAN)` on PostgreSQL 16+, placeholder values below 16), then
   `EXPLAIN (ANALYZE, BUFFERS)` of the `SELECT` in a `READ ONLY` transaction.
5. The trial index is built with `CREATE INDEX CONCURRENTLY` under `build_timeout_s`.
6. After: the same plan and measurement.
7. The index is dropped, whatever happened.

A trial failure never fails the review; the finding then says "could not test" and why.

**Set-up.** `mirqab init` step 4 explains the above and asks "Test suggested indexes on a staging database? [y/N]".
Give a DSN (hidden) or leave it empty to enter the staging endpoint (host), port, database, user and password or
token one by one. Mirqab then checks and prints: that it connects, that it is not a standby, that it is not the
reviewed database, and on how many user tables the role can create an index (it refuses when none). Last, it asks
"Mirqab will create and drop temporary indexes on database <db> at <host>. Confirm this is not a production
database [y/N]". Without that confirmation the trial is not saved; the rest of the set-up still is.
`mirqab check` shows a "Staging trial" row: not configured, ready (database, role, tables it can index), or the
problem.

The trial needs a direct PostgreSQL connection (Metabase cannot create indexes); the reviewed database can still be
read through Metabase.

**The role it needs.** Only a table's owner (or a member of the owner role) can create an index on it, and creating
one also needs `CREATE` on the table's schema. On the staging server, as an administrator:

```sql
CREATE ROLE mirqab_trial LOGIN PASSWORD '<choose a password>';
GRANT app_owner TO mirqab_trial;                 -- the role that owns the application tables
GRANT CREATE ON SCHEMA public TO mirqab_trial;   -- only if app_owner does not have it already
```

This role can change the staging data. Mirqab does not use that ability beyond the trial index, but use a database
you could restore, never production.

**Flags.**

| Command | Flag | Meaning |
|---|---|---|
| `run` | (none) | trials run when the trial is configured and confirmed |
| `run` | `--dry-run` | trials do not run (a dry run does not write anywhere by surprise); Mirqab says so |
| `run` | `--trial` | run trials, also in a dry run |
| `run` | `--no-trial` | do not run trials |
| `init` | `--trial` | skip the first question; with `--yes`, enables the trial from `MIRQAB_TRIAL_DSN` and counts as the confirmation |
| `init` | `--no-trial` | remove a configured trial |

`init --yes` without either flag keeps whatever is configured. If `init --yes --trial` finds a problem, it saves the
rest of the set-up, prints the problem and exits with status 1.

### Same-instance guard

`init`, `check` and every trial session run this query on the reviewed source (through Metabase too) and on the trial
connection:

```sql
SELECT current_database() AS db,
       to_char(pg_postmaster_start_time() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS.US') AS started,
       inet_server_addr()::text AS addr, inet_server_port() AS port, pg_is_in_recovery() AS in_recovery
```

When `db` and `started` are equal, the two connections reach the same database on the same running server, and
the trial is refused: "the trial database is the database being reviewed". The address and port are not needed for
that decision, because one server can be reached through several addresses. Mirqab does not use the system
identifier: a staging database restored from a production backup shares it.

Two cases the guard cannot refuse, so it warns instead: a different database on the same server as the reviewed one
(the index build then uses that server's disk and CPU), and a reviewed database that is a standby (Mirqab cannot
tell whether the trial database is its primary).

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
- The staging trial shows plan choice and blocks on staging data; it cannot predict production timings.
- Through Metabase, statement text containing a `?` operator (jsonb) may not plan, because the
  JDBC driver treats `?` as a parameter marker.

## Development

```bash
uv sync
uv run pytest -q                  # unit tests
uv run pytest -q -m integration   # starts postgres:17-alpine in Docker (pipeline, read-only check, staging trial)
uv run ruff check
uv run python tests/client_fixtures.py   # rewrite clients/fixtures/*.json after a deliberate change to the document
```

A unit test fails when `clients/fixtures/*.json` no longer matches what the code produces, and another validates the
documents against `docs/review.schema.json`.

## License

MIT
