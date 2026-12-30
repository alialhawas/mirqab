# Read-only guarantee

Mirqab never writes to the database it reviews. It only reads it.

- Every query passes a guard before it is sent: the first keyword must be `SELECT`, `WITH`,
  `EXPLAIN` or `SHOW`; more than one statement is refused; `EXPLAIN ANALYZE` is refused (it
  executes the statement), also when the option is written as a quoted identifier (`EXPLAIN ("analyze")`);
  `SELECT … INTO`, `FOR UPDATE/SHARE`, data-modifying CTEs and functions
  that change server state (`pg_stat_statements_reset`, `pg_terminate_backend`, `set_config`,
  `nextval`, every `hypopg…` function, …) are refused, also when the function name is quoted.
- Unicode escapes are refused: a `U&'…'` string or `U&"…"` identifier (in any letter case, also with
  whitespace before the quote) and the `UESCAPE` keyword. They spell text with escapes, so
  `U&"nextv\0061l"('s')` calls `nextval` without the name appearing in the text. Only the statement's own
  tokens count: `U&` inside an ordinary string literal, a comment or a quoted identifier is left alone. The
  production guard, the trial write allowlist and the candidate-index check refuse them too.
- The guard reads the text the way PostgreSQL's lexer does: any non-ASCII character can be part of an identifier
  (`é$$` is one name, not the start of a dollar-quoted string), a `--` comment ends at a line feed or a carriage
  return, and a string continued on the next line keeps its escape mode.
- A direct connection also sets `default_transaction_read_only = on`, `standard_conforming_strings = on`,
  `statement_timeout = '60s'` and `application_name = 'mirqab'`. Before each statement that passed the guard, it has
  the server parse the text as one prepared statement, which PostgreSQL refuses when the text holds several.
- Plans use `EXPLAIN (GENERIC_PLAN, FORMAT JSON)` or plain `EXPLAIN (FORMAT JSON)`; neither runs the
  statement.

The guard is a second line of defence. The first is a reader role that cannot write, and Mirqab
checks it every time ([Read-only check](#read-only-check)). Nothing on this page changes when the staging trial is
turned on.

`mirqab check` and `snapshot` never execute a reviewed statement, and neither does `mirqab run` with the default
`[review] measure_findings = "off"`. `mirqab compare`, and `mirqab run` with `measure_findings` turned on, do: once
per statement, under the separate guard described in
[The one place Mirqab runs a statement on the reviewed database](#the-one-place-mirqab-runs-a-statement-on-the-reviewed-database).

## The one exception on the reviewed database: hypothetical and hidden indexes

When the reviewed database has hypopg installed, Mirqab sends five statements the guard above refuses, through a
separate entry point (`Source.query_hypothetical`) that accepts nothing else
([Hypothetical indexes](how-it-works.md#hypothetical-indexes),
[Drop candidates with the index hidden](how-it-works.md#drop-candidates-with-the-index-hidden)). A hypothetical
index lives only in the memory of the session that created it. It writes nothing to disk or to the catalog, takes no lock, is invisible to other
sessions and to query execution, and works with `default_transaction_read_only = on` and in a `READ ONLY`
transaction (and, per hypopg's documentation, on a standby). The read-only role check is unchanged, and the reader role needs no extra privilege.

A hidden index is the same kind of session-only state: hypopg keeps a list of hidden index oids in that session's
memory and applies it only while it plans a plain `EXPLAIN` there. Real queries, `EXPLAIN ANALYZE` and other
sessions keep using the index; nothing is dropped, written or locked. The hide check is read-only, session-only and
`EXPLAIN`-only (hypopg 1.4.0 or later).

The five shapes, matched in full (`<schema>` is the extension's schema, quoted; `<pid>` and `<oid>` are positive
integers):

```sql
SELECT pg_backend_pid() AS pid, indexrelid, indexname
  FROM <schema>.hypopg_create_index($mirqab$<candidate>$mirqab$)
SELECT pg_backend_pid() AS pid, CASE WHEN pg_backend_pid() = <pid> THEN <schema>.hypopg_relation_size(<oid>) END AS bytes
SELECT pg_backend_pid() AS pid, CASE WHEN pg_backend_pid() = <pid> THEN <schema>.hypopg_drop_index(<oid>) END AS dropped
SELECT pg_backend_pid() AS pid, <schema>.hypopg_hide_index(<oid>) AS hidden
SELECT pg_backend_pid() AS pid, CASE WHEN pg_backend_pid() = <pid> THEN <schema>.hypopg_unhide_index(<oid>) END AS unhidden
```

(each on one line when sent).

- `<candidate>` must pass the same parser and validator as the [staging trial's](#the-one-place-mirqab-writes-the-optional-trial-database)
  `CREATE INDEX`: exactly what the candidate generator writes, one statement, no expressions, a whitelisted partial
  index condition. It is dollar-quoted with the tag `$mirqab$`; a candidate containing that tag or a line break is
  refused. The statements are built by one function each in `mirqab.hypothetical`.
- `hypopg` hands out the same small fake oids in every session, so the size and drop statements only act in the
  session whose `<pid>` created the index. Run anywhere else they return `NULL` and change nothing. The unhide
  statement is guarded the same way, so it only unhides in the session that hid the index. An index that hypopg
  reports as already hidden in that session is left alone.
- Mirqab never runs `CREATE EXTENSION` or `ALTER EXTENSION` and never calls `hypopg_reset()`, `hypopg_reset_index()`,
  `hypopg_unhide_all_indexes()`, or `hypopg_create_index` with any other text. Those stay refused.
- The drop and the unhide run in a `finally` block, also when planning fails. A direct connection uses one session for the whole
  review, and closing it removes anything hypopg holds.
- Through Metabase the statements can land in different pooled sessions. A hypothetical index that cannot be dropped
  there stays in that session until Metabase closes the connection, and affects only a plain `EXPLAIN` in that one
  session (queries and `EXPLAIN ANALYZE` never use it). Mirqab then stops asking for the rest of the review. An index
  that cannot be unhidden likewise stays hidden from plain `EXPLAIN` in that one session; the report notes it, and
  Mirqab stops hiding indexes for the rest of the review.

Turn it off with `[review] hypothetical_indexes = "off"` or `mirqab run --no-hypothetical`.

## The one place Mirqab runs a statement on the reviewed database

There is one kind of statement Mirqab executes on the reviewed database: `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`
of one plain `SELECT`, once, with parameter values taken from production's `pg_stats` (most common values and
histogram bounds, never table rows). Two commands send it:

- [`mirqab compare`](compare.md) checks a rewritten query. With `[compare] production_analyze = true` (the default)
  and unless `--no-production-analyze` is given, it runs the original and the rewritten statement **once each**.
- `mirqab run` (and `mirqab run --dry-run`), only when `[review] measure_findings` is `"unexplained"` or `"all"`
  (default `"off"`), runs the statement of each selected finding **once**, in rank order. See
  [Measured runs in a review](#measured-runs-in-a-review).

`EXPLAIN ANALYZE` executes the statement, so this is the one place Mirqab runs a statement there. Both go through
the same separate entry point, `Source.query_measured`, and the guard above still refuses `EXPLAIN ANALYZE`
everywhere else.

What `query_measured` accepts (`check_measured` and `check_production_select` in `mirqab.production_run`):

- the text starts with exactly `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) `, and what follows passes the guard above;
- what follows starts with `SELECT` or `WITH`, and sqlglot (PostgreSQL dialect) parses it as exactly one statement,
  which is a `SELECT` (a `UNION` or other set operation is refused);
- the parse tree holds no `INSERT`, `UPDATE`, `DELETE` or `MERGE` (so no data-modifying CTE), no `INTO`, no row lock
  (`FOR UPDATE`, `FOR NO KEY UPDATE`, `FOR SHARE`, `FOR KEY SHARE`), and no DDL, `COPY`, `GRANT` or transaction
  control;
- every function call, found by a scan of the text outside literals and comments, is unqualified or qualified with
  `pg_catalog`, and is either on an allowlist of read-only built-ins (aggregates, window functions, `coalesce`,
  string, math, date, array, JSON and text-search functions, type names) or found in `pg_proc` only in `pg_catalog`
  and only as immutable or stable (Mirqab reads `pg_proc` through the source to check this). Functions that run the
  SQL text they are given (`query_to_xml`, `cursor_to_xml`, `ts_stat`, `ts_rewrite`, …) and every function the
  guard above refuses are refused either way.

When `mirqab compare` runs it (see [Production run](compare.md#production-run-the-one-statement-mirqab-executes-on-production)):

- only when both statements were originally plain `SELECT`s. An `UPDATE` or `DELETE` never runs on production,
  not even as its `SELECT` form;
- not when they gave different answers on staging, when the original's production mean time is unknown or above
  `max_production_mean_ms` (2,000 ms), or when the rewrite's estimated cost is more than `max_cost_ratio` (10) times
  the original's. Each skip is reported with its reason.

It runs only on a direct connection. Each statement runs in its own transaction that starts with
`SET TRANSACTION READ ONLY` and `SET LOCAL statement_timeout` (`production_timeout_ms`, 10,000 ms), and that is
rolled back at the end. The session's `default_transaction_read_only = on` and the reader role apply as well. A
data-modifying statement that got past the guard would fail there, and the server cancels a statement that runs
longer than the timeout.

Through Metabase the production run is refused. `mirqab compare` reports it as `skipped` with the reason
"Metabase cannot limit the statement's run time on the database server: POST /api/dataset takes no per-query
timeout", in the text report and in the JSON `production_run.reason`, and `Source.query_measured` refuses the
statement before anything is sent. The plain `EXPLAIN` of both statements still runs, so the comparison keeps
production's estimated costs. Metabase offers no way to bound the run from the request:

- `POST /api/dataset` takes only the query. Metabase runs each request on a pooled connection with autocommit on,
  so a `SET LOCAL statement_timeout` sent in an earlier request would not apply, and a two-statement text fails
  because Metabase requires the first result to be a result set (Mirqab's guard refuses two statements anyway).
- The timeout Metabase does set (`Statement.setQueryTimeout`) is the server-wide `MB_DB_QUERY_TIMEOUT_MINUTES`,
  20 minutes by default. A caller cannot lower it for one request.
- Metabase cancels the statement when it notices the HTTP client disconnected, but only when the TCP connection
  closes on Metabase's own socket. A proxy or load balancer in front of Metabase can keep that connection open, so
  a client-side timeout does not reliably stop the statement on the database server.

The guard also cannot see inside views or operators: a view or a user-defined operator that calls a volatile
function with side effects would run it. On a direct connection the `READ ONLY` transaction stops such a function
from writing.

The single run reads the same data the original statement reads every day in production, once. It takes the same
locks a plain `SELECT` takes (`ACCESS SHARE`) and writes nothing.

### Measured runs in a review

With `[review] measure_findings = "unexplained"`, `mirqab run` measures the findings whose rule proposes nothing
because no pattern matched (`heavy_read` and `review_manually`); with `"all"`, every finding. Each selected finding
gets at most one run per review, in rank order, through the same `Source.query_measured`, the same guard, the same
`READ ONLY` transaction with `SET LOCAL statement_timeout` (`[review] measure_timeout_ms`, 10,000 ms) and the same
rollback as `mirqab compare`. A finding is skipped, with its reason in the report and in the JSON
`findings[].measured.reason`, when:

- the statement is not a plain `SELECT` (an `UPDATE`, `DELETE` or `INSERT` never runs, not even as its `SELECT`
  form), or the guard refuses it;
- its mean time on production is above `[review] measure_max_mean_ms` (2,000 ms);
- production's `pg_stats` has no value for one of its parameters;
- the source is Metabase (the reason above).

A timeout or an error marks that one finding `failed` with a short reason; the review and the other findings go on.
`mirqab run --dry-run` measures the same findings as a real run. It saves a local counter snapshot,
skips follow-up history and Slack delivery, and skips the staging trial unless you add `--trial`.
The sampled values, and the conditions and filters of the measured plan that would show them, are not kept:
not in the review JSON, the reports, Slack or what is sent to the LLM.

## The one place Mirqab writes: the optional trial database

If you set up a [staging trial](staging-trial.md), Mirqab opens a second, separately configured connection to a
database that is not production. That database is the only place Mirqab ever writes. It writes one temporary object
at a time there, a candidate index or a candidate statistics object, and creates and drops it again itself:

- The trial connection runs with `default_transaction_read_only = on`. It is turned off only around one of these
  statements, and turned on again right after. A regular expression allowlist in `mirqab.trial` refuses any other
  text before it is sent (`check_trial_write`):

  ```sql
  CREATE INDEX CONCURRENTLY "mirqab_trial_<8 hex>" ON "<schema>"."<table>" (<columns>) [INCLUDE (<columns>)] [WHERE <condition>]
  DROP INDEX CONCURRENTLY IF EXISTS "<schema>"."mirqab_trial_<8 hex>"
  CREATE STATISTICS "<schema>"."mirqab_trial_<8 hex>" (dependencies) ON "<column>", "<column>"[, …] FROM "<schema>"."<table>"
  DROP STATISTICS IF EXISTS "<schema>"."mirqab_trial_<8 hex>"
  ANALYZE "<schema>"."<table>"
  ```

- The `CREATE INDEX` accepts only the exact text Mirqab's candidate generator produces. Mirqab parses it, checks it is
  byte for byte what the generator would write for those parts, renames the index to `mirqab_trial_<8 hex
  characters>`, and rebuilds the statement with psycopg's SQL composition (identifiers and literals are quoted by
  psycopg, nothing is pasted). Other DDL, several statements, a system schema, an expression index, an `INCLUDE`
  list with anything but distinct plain columns that are not key columns, or a partial-index condition with
  anything but columns, constants, `=`, `<>`, `IS [NOT] NULL/TRUE/FALSE`, `NOT` and `AND` is refused.
- The `CREATE STATISTICS` likewise accepts only the exact text the statistics generator produces: one statement,
  `(dependencies)` only, 2 to 8 distinct plain columns, a schema-qualified table outside the system schemas. It is
  rebuilt with psycopg's SQL composition under a `mirqab_trial_<8 hex>` name in the table's schema.
- `ANALYZE` names one table, the one the trial statistics object is on. It runs right after the object is created
  and again right after it is dropped, so the planner statistics end as they were without it. `ANALYZE` changes
  only planner statistics (`pg_statistic`), never table data.
- `DROP` accepts only names that match `mirqab_trial_[0-9a-f]{8}`.
- Every other statement on the trial connection passes the same guard as above. The statement under test is only
  ever run as a `SELECT` (an `UPDATE` or `DELETE` becomes `SELECT 1 FROM … WHERE …`), inside a `READ ONLY`
  transaction with `SET LOCAL statement_timeout`. Mirqab never executes application writes there.
- [Joint sampling](staging-trial.md#sampling-related-columns) can read values from up to 5,000 qualifying
  staging rows. The optional [index evidence check](staging-trial.md#what-the-extra-measurements-cover)
  samples up to 50,000 qualifying staging rows. Both use read-only transactions and the staging
  statement timeout. Enabling `[trial] index_evidence` leaves production measurements unchanged.
- The index or statistics object is dropped in a `finally` block, also when anything fails or times out (a failed
  concurrent build leaves an invalid index; that is dropped too). A session starts by dropping any `mirqab_trial_…`
  index or statistics object a crashed run left behind, and holds an advisory lock so two Mirqab runs never test on
  the same database at once. Closing the trial connection drops anything still tracked.
- While a trial index builds, a second connection to the trial database, read-only from the start, polls
  `SELECT phase FROM pg_stat_progress_create_index WHERE pid = <the build's backend>` about twice a second, to
  report how long the build waited for other transactions. It passes the same guard and closes when the build ends.
- Before every session Mirqab checks that the trial database is not a standby and is not the reviewed database
  ([same-instance guard](staging-trial.md#same-instance-guard)).

The reviewed database's guard refuses every one of these statements: `CREATE`, `DROP` and `ANALYZE` are not
`SELECT`, `WITH`, `EXPLAIN` or `SHOW`.

Building an index makes PostgreSQL refresh the table's size estimate in `pg_class`. Apart from the `ANALYZE` around a
statistics trial, Mirqab changes nothing else.

### Synthetic writes for an index PR

[`mirqab.check_index(finding, benchmark=True)`](json-and-library.md#check-an-index-candidate) can run
inserts and updates in a disposable PostgreSQL 17 container with networking disabled. The benchmark
generates synthetic rows and SQL locally from the index shape. It uses neither database connection.
The default preview and `mirqab run` never start this container.

## Read-only check

`mirqab init`, `check`, `run`, `snapshot` and `compare` first run one query that inspects the current role.
Mirqab stops, and `init` writes no config, when the role:

- is a superuser, or has `CREATEDB`, `CREATEROLE`, `REPLICATION` or `BYPASSRLS`;
- is a member of `pg_write_all_data`, `pg_write_server_files` or `pg_execute_server_program`;
- is a member, directly or through another role, of a role that is a superuser or has one of the attributes above;
- has `CREATE` on the database, or on any non-system schema;
- can `INSERT`, `UPDATE`, `DELETE` or `TRUNCATE` on any table, view or foreign table (writing to a simple view changes
  the table behind it), or `INSERT` or `UPDATE` any single column of one;
- has `USAGE` or `UPDATE` on any sequence (`nextval` and `setval` change it; `SELECT` is fine);
- owns any table, view, materialized view, foreign table or sequence.

Privileges and ownership count for every role the login is a member of, also without `INHERIT`, because `SET ROLE`
reaches them. System schemas are not checked. The check cannot see what a `SECURITY DEFINER` function does: one that
the role may execute can write with its owner's rights.

Mirqab also stops when `standard_conforming_strings` is `off` in the session it reads through, because a backslash in
an ordinary string could then hide part of a statement from the guard. A direct connection turns it on itself. Through
Metabase, run `ALTER ROLE <role> SET standard_conforming_strings = on;` for the role Metabase connects with, and
reconnect.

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

### PostgreSQL 14 and older: schema `public`

On PostgreSQL 14 and older every role has `CREATE` on schema `public` by default, so the check fails
until an administrator runs `REVOKE CREATE ON SCHEMA public FROM PUBLIC;` (this affects every role;
check that your application does not create objects in `public` first).

## Reader role

Use the role from [Read-only check](#read-only-check). `pg_read_all_data` (PostgreSQL 14+) can replace
the per-schema `SELECT` grants, and `pg_monitor` can replace `pg_read_all_stats`. Without either of the
last two, statements of other roles show up as `<insufficient privilege>` and the report tells you so.

PostgreSQL checks write privileges even for a plain `EXPLAIN` of `UPDATE`/`DELETE`. When planning
fails with "permission denied", Mirqab plans the equivalent `SELECT 1 FROM <table> WHERE <same
condition>` instead and says so in the finding. The scan part of the plan is the same.

## Metabase

Mirqab can read through Metabase instead of connecting directly. It calls
`POST /api/dataset` with a native query, so the API key needs a Metabase group with **native query
(SQL) access** to the database. The database connection configured in Metabase is what runs the
queries, so give *that* connection the read-only role above. Create the API key in its own group
(Admin → Settings → Authentication → API keys), not in Administrators. Metabase returns at most
2,000 rows per query; Mirqab pages with `ORDER BY … LIMIT 2000 OFFSET n`.
