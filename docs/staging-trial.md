# Staging trial

Mirqab can test an index or extended statistics on a separate database you connect during
[set-up](#set-up). A trial [creates and drops objects on staging](read-only.md#the-one-place-mirqab-writes-the-optional-trial-database).
Start with [the trial results](#what-it-shows) to see whether the planner chose the index and how much work changed.

## Evidence before an index pull request

A trial can confirm an index for one set of parameters. To check whether it also helps customers with
few orders and those with many, enable the optional comparison across four groups of keys. The regular
[Slack comparison](setup.md#index-comparisons-in-slack) works without this extra step.

### Collect the evidence

1. Configure a [separate staging database](#set-up) with `mirqab init --trial`. For the full PR check,
   connect directly to the reviewed PostgreSQL database with [HypoPG](how-it-works.md#hypothetical-indexes).
   Metabase cannot run the required production measurement.
2. In the existing `[trial]` section of `~/.config/mirqab/config.toml`, set `index_evidence = true`
   (default `false`). This adds staging reads only.
3. For the production sample, set `measure_findings = "all"` under `[review]`. **This executes each
   eligible plain `SELECT` once on the reviewed database**, even in a dry run. Review the
   [limits and skip conditions](read-only.md#measured-runs-in-a-review) first. The default is `"off"`.
   The `"unexplained"` mode skips the rules that propose indexes.
4. Check the connections and export a review. This example runs the configured staging trial and
   saves the findings locally. Omit `--no-slack` to post the review and enable a later
   [PR announcement](setup.md#announcing-a-pull-request) with a bot token.

```bash
mirqab check
mirqab run --trial --no-slack --no-llm --json > review.json
```

### What the extra measurements cover

Mirqab groups up to 50,000 qualifying staging rows by the values used in equality filters, then
selects keys at the smallest, median, 95th percentile and largest group sizes. For each key it runs
one warm-up and five measured executions before and after the same index build. That adds up to
48 staging executions per eligible candidate, independent of `[trial] runs`. The probe stops starting
measurements after 45 seconds per side or 180 seconds across the review. Each statement retains its
configured timeout. Cleanup still runs if the probe fails.

If [`index_evidence`](json-and-library.md#index-evidence-in-json) is absent, check the configuration,
HypoPG result and table size first. Mirqab also skips the extra work for a recorded decision, an
equivalent staging index, missing samples or missing table statistics. A trial marked `confirmed`
can still fail the checks below.

### What the PR check requires

| Check | Required evidence |
|---|---|
| Workload | The measured plan supports the candidate. Exactly one scan of the target table runs and returns rows. For `COUNT(*)`, Mirqab checks the scan below the aggregate. Total shared blocks must fall within 0.5–2× the workload average. |
| Planner | HypoPG chooses the index at lower cost and provides a size estimate. A counted index projection has normal confidence. |
| Staging | A confirmed trial on at least 10,000 rows and at least 10% of production reduces both time and blocks. Missing samples, timeouts and relevant schema differences block publication. |
| Key groups | The candidate is used after creation. Positive scan counts agree before and after across at least two sizes. Median time and blocks fall in the median and larger groups. The smallest group may regress by at most 5% on either metric. |
| Trade-offs | The report lists first-key overlap, page visibility, write counters and a synthetic write comparison. Review the overhead before merging. |

Use [`mirqab.check_index` on the saved JSON](json-and-library.md#check-an-index-candidate) to see
the first unmet requirement or generate Markdown for a PR. The caller creates the PR.

The default preview never launches Docker and cannot authorize publication. With `benchmark=True`,
a qualifying finding starts a disposable PostgreSQL 17 container on the runner with networking disabled.
Six alternating pairs compare 1,000 inserts and indexed-key updates with and without an additional
index. The test uses synthetic UUIDs and reproduces key and INCLUDE counts. All rows qualify.
It uses no database credentials or SQL from the review. Saved timings cannot bypass this step.
Neither the synthetic write timings nor the unweighted read groups establish net production savings.

## What it shows

Whether the planner on that database chooses the candidate index for the statement, the plan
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
| `untested` | "could not test: <reason>"; also when the statement ran past the time limit with the index, whether or not it did without it: the estimated cost is not used in place of the missing measurement |

The sentence each status adds to the Slack summary is listed under [Slack](setup.md#slack).

The summary of the trial counts the candidates, for example "2 candidate indexes · 2 tested · 6 statistics
candidates (4 distinct) · 5 tested". Statistics candidates are distinct when their `CREATE STATISTICS` differs;
several findings on one table often share one.

**Build time.** A `CREATE INDEX CONCURRENTLY` waits for transactions on the trial database that are older than its
own phases. While the index builds, a second read-only connection polls `pg_stat_progress_create_index` about twice
a second, and the time spent in its "waiting for …" phases is reported when it is at least a second: "built in 4.2 s
(3.1 s of it waiting for other transactions on the trial database to finish)". The JSON gives it as `build_wait_s`,
`null` when polling could not run.

## Staging and production indexes

A staging database built from migrations often has indexes production does not, or lacks some it has, which changes
how staging plans a statement. For each tested finding Mirqab compares the valid indexes of the statement's tables on
the trial database with production's index list, by definition, not by name: for a btree without expressions its
key columns, included columns and partial-index condition (normalised as below); for any other index its definition
without the name. When they differ, the trial block says so, and names an index only staging has that a staging plan
of the statement used:

"Staging's plan uses IX_Sales_StoreId_RegionId, which production does not have, so staging plans this
statement differently. Indexes on Sales: 1 only on staging, 0 only on production."

The JSON gives it as `schema_difference`. Mirqab's own trial index is not counted.

## An equivalent index already exists

Before building, Mirqab compares the candidate with the valid indexes of
that table on the trial database: same access method (btree), default operator classes, no expressions, the same
key columns in the same order, each ascending or descending with its default `NULLS` placement (`(a, b DESC)` counts as
`(a, b)`: a candidate has `=` columns and at most one range column after them, and PostgreSQL reads that in both
directions; `NULLS FIRST` on an ascending column or `NULLS LAST` on a descending one counts as different), and the same partial-index condition after normalising whitespace, quoting,
redundant parentheses, the type casts PostgreSQL adds when it stores the condition, and the order of `AND` terms
(the condition comes from `pg_get_expr`). Uniqueness and `INCLUDE` columns are not compared. If one matches, nothing
is built. The same comparison, on production's index list, tells
[Since the last review](how-it-works.md#since-the-last-review) that a candidate was applied.

## What it cannot show

How much time production saves. A staging database is usually smaller, has different data
and cache, other hardware and no production load, so its timings do not carry over. Blocks per call and the plan
choice carry over better, and only when the data is similar. When the trial table has fewer than 10% of
production's rows, the finding says: "The trial table has N rows; production has ~M. This shows the index is used,
not how much time production saves." The trial also does not measure what the index costs writes, or how it
changes other statements' plans; the finding's "What the change touches" still applies.

## How a finding is tested

One finding at a time, never two trial indexes at once:

1. The candidate's table and columns must exist on the trial database, and the role must be able to index it.
2. The statement, without comments, becomes a `SELECT`. `UPDATE` and `DELETE` use their `SELECT 1 FROM … WHERE …`
   form; other statements cannot be tested.
3. Mirqab can sample up to 5,000 qualifying staging rows to find a common combination of values for
   [multiple equality filters](#sampling-related-columns). For individual parameters it uses staging
   `pg_stats`. `col = $n`, `IN` and
   `LIKE` take the column's most common value (or the middle histogram bound when there are no common values),
   `= ANY($n)` a one-element array of it, `>`/`>=` the histogram bound three quarters of the way up, `<`/`<=` the
   last bound, `LIMIT` the statement's rows per call, `OFFSET` 0, a bare condition `true`. Values are quoted by psycopg
   and cast to the column type. The report names the kind of value ("the most common values on the trial database")
   but never the values themselves. If any `$n` has no sample, nothing is measured and only the plans are compared;
   the report says which parameters had none and the column each one is compared with, for example "no sample value
   for $3 and $4 (Orders.CreatedAt) in the trial database's statistics; Orders has no statistics on the trial
   database". When a sample is missing because a table has never been analysed on
   the trial database (no `pg_stats` rows, and not known to be empty), the report says so: "Table X has no
   statistics on the trial database. Run ANALYZE "X" there and try again." Only a [statistics trial](#statistics-candidates)
   runs `ANALYZE` on staging.
4. Before: the plan (`EXPLAIN (GENERIC_PLAN)` on PostgreSQL 16+, placeholder values below 16), then
   `EXPLAIN (ANALYZE, BUFFERS)` of the `SELECT` in a `READ ONLY` transaction.
5. The trial index is built with `CREATE INDEX CONCURRENTLY` under `build_timeout_s`.
6. After: the same plan and measurement. The rows the index's node read (`Actual Rows` plus the rows its filter or
   recheck removed, × `Actual Loops`, of the last run) calibrate the
   [production projection](how-it-works.md#production-projection). The projection has low confidence when the trial
   table has fewer than 10,000 rows or fewer than 10% of production's.
7. The index is dropped, whatever happened, also when `mirqab run` receives SIGTERM or Ctrl-C.

When an index or statistics object cannot be dropped (an old transaction outlasts `build_timeout_s`, or the connection is
lost), Mirqab tests no further candidate in that session, tries once more before it disconnects, and otherwise adds a
note to the report with the object's name and the statement that removes it. The next session drops it too.

A trial failure never fails the review; the finding then says "could not test" and why.

## Set-up

`mirqab init` step 4 explains the above and asks "Test suggested indexes on a staging database? [y/N]".
Give a DSN (hidden) or leave it empty to enter the staging endpoint (host), port, database, user and password or
token one by one. Mirqab then checks and prints: that it connects, that it is not a standby, that it is not the
reviewed database, and on how many user tables the role can create an index (it refuses when none). Last, it asks
"Mirqab will create and drop temporary indexes on database <db> at <host>. Confirm this is not a production
database [y/N]". Without that confirmation the trial is not saved; the rest of the set-up still is.
`mirqab check` shows a "Staging trial" row: not configured, ready (database, role, tables it can index), or the
problem.

The confirmation covers one database: `init` stores its `host:port/dbname` as `[trial] confirmed_target`. For a
connection string with `service=` (or with `PGSERVICE` set) it stores the service name and what the string itself says,
because Mirqab does not read the service file; `PGHOST` and the other variables do not count then. When the
connection string in use (`MIRQAB_TRIAL_DSN` wins over the config file) points anywhere else, no trial runs, and `run`,
`check`, `status` and the report say so. Correct it, or run `mirqab init --trial` with it (`init --yes --trial` without
prompts) to check and confirm that database. A config from an earlier version has no `confirmed_target`: a `dsn` stored
in the file keeps working, one that comes only from the environment has to be confirmed once more.

The trial needs a direct PostgreSQL connection (Metabase cannot create indexes); the reviewed database can still be
read through Metabase.

The `[trial]` settings (`runs`, `statement_timeout_ms`, `build_timeout_s`, …) are listed under
[Staging trial settings](setup.md#staging-trial-trial-in-the-config).

## The role it needs

Only a table's owner (or a member of the owner role) can create an index on it, and creating
one also needs `CREATE` on the table's schema. On the staging server, as an administrator:

```sql
CREATE ROLE mirqab_trial LOGIN PASSWORD '<choose a password>';
GRANT app_owner TO mirqab_trial;                 -- the role that owns the application tables
GRANT CREATE ON SCHEMA public TO mirqab_trial;   -- only if app_owner does not have it already
```

This role can change the staging data. Mirqab does not use that ability beyond the trial index, the trial statistics
object and `ANALYZE` of its table, but use a database you could restore, never production.

## Flags

| Command | Flag | Meaning |
|---|---|---|
| `run` | (none) | trials run when the trial is configured and confirmed |
| `run` | `--dry-run` | skips staging by default and still saves a local counter snapshot |
| `run` | `--trial` | run trials, also in a dry run |
| `run` | `--no-trial` | do not run trials |
| `init` | `--trial` | skip the first question; with `--yes`, enables the trial from `MIRQAB_TRIAL_DSN` and counts as the confirmation |
| `init` | `--no-trial` | remove a configured trial |

`init --yes` without either flag keeps whatever is configured. If `init --yes --trial` finds a problem, it saves the
rest of the set-up, prints the problem and exits with status 1.

## Statistics candidates

A [statistics candidate](how-it-works.md#statistics-candidates) is tested on the same connection, after the
finding's candidate index (if any), one at a time:

1. The statement runs as `EXPLAIN (ANALYZE, BUFFERS)` with sample values (one warm-up, then the median of `runs`
   runs). Mirqab records the driving scan's estimated rows (`Plan Rows`) and actual rows per loop.
2. `CREATE STATISTICS "<schema>"."mirqab_trial_<8 hex>" (dependencies) ON … FROM "<schema>"."<table>"`, then
   `ANALYZE "<schema>"."<table>"`.
3. A `SELECT` reads the dependency degrees `ANALYZE` measured, and each column's distinct values on the trial
   database, for the [production projection](how-it-works.md#production-projection):

   ```sql
   SELECT e.dependencies::text, <attnum → column name>, <n_distinct per column>
     FROM pg_statistic_ext s
     JOIN pg_namespace n ON n.oid = s.stxnamespace
     JOIN pg_stats_ext e ON e.statistics_schemaname = n.nspname AND e.statistics_name = s.stxname
    WHERE n.nspname = '<schema>' AND s.stxname = 'mirqab_trial_<8 hex>'
   ```

   Both the format of PostgreSQL 12 to 18 (`{"1 => 2": 1.000000}`) and the JSON list of later releases are read. If
   the read fails, the trial goes on without it.
4. The statement is measured again the same way.
5. Always, in a `finally` block: `DROP STATISTICS IF EXISTS` and `ANALYZE` of the table again, so its planner
   statistics end as they were without the object.

A session starts by dropping any `mirqab_trial_…` statistics object a crashed run left behind. The role needs to own
the table, the same check as for an index. The result:

| Status | Meaning |
|---|---|
| `confirmed` | the plan changes and blocks per call fall by at least half (or the statement no longer times out) |
| `small_gain` | the plan changes, but blocks per call fall by less than half, stay the same or rise |
| `plan_unchanged` | the trial database misestimates the driving scan (at least 2× off the actual rows per loop) and the planner still keeps the same plan |
| `not_reproduced` | the plan is unchanged and, before the statistics, the trial database did not underestimate the driving scan by more than 2× (or estimate and actual were both 10 rows or fewer). Dependency statistics correct underestimates; an overestimate, often a `LIMIT` stopping the scan early, is not what they fix. Staging does not show the misestimate, so the trial cannot show whether the statistics help; the sentence gives production's estimate. This is common when the staging table is much smaller than production |
| `untested` | the reason says why: no sample values, the table or a column is missing, the role does not own the table, the trial database already has extended statistics on those columns |

The report shows the estimate before and after against the actual rows, whether the plan changed, and blocks and
time per call.

## Sampling related columns

Index and statistics trials sample related columns together. When a statement compares two or more
columns of one table with `=`, Mirqab chooses the most common combination among the first 5,000 rows
where all of them are set. It reads them in a `READ ONLY` transaction with the trial's statement timeout.
A parameter used on two tables keeps one value. The second table's combination
is chosen with it fixed. When no such row exists, the values are chosen one column at a time and the sample
description says so.

## Same-instance guard

`init`, `check` and every trial session run this query on the reviewed source (through Metabase too) and on the trial
connection:

```sql
SELECT current_database() AS db,
       to_char(pg_postmaster_start_time() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS.US') AS started,
       inet_server_addr()::text AS addr, inet_server_port() AS port, pg_is_in_recovery() AS in_recovery
```

When `db` and `started` are equal, the two connections reach the same database on the same running server, and
the trial is refused: "the trial database is the database being reviewed". The address and port are not needed for
that decision, because one server can be reached through several addresses. The system identifier alone does not
decide either: a staging database restored from a production backup shares it.

A different database on the same server as the reviewed one is allowed with a warning: the index build then uses that
server's disk and CPU.

### When the reviewed database is a standby

A standby and its primary have different start times, so the check above cannot tell them apart. Mirqab then also reads
the system identifier, the timeline and the WAL position, first on the standby and then on the trial database, and runs
the trial only when one of these shows that the trial database is not the standby's primary:

| Trial database | Decision |
|---|---|
| another system identifier | another cluster: the trial runs |
| same identifier, older timeline than the standby's | a primary is never on an older timeline than its standby: the trial runs, with a note |
| same identifier, same or newer timeline, WAL position behind the standby's replay position | a primary is never behind its standby: the trial runs, with a note |
| anything else, or a value that cannot be read | refused: "the trial database may be its primary" |

A newer timeline alone proves nothing: a restored and promoted copy has one, and so has the real primary after a failover
that the standby has not followed yet. A promoted copy is accepted once the standby has replayed past its position.

When it is refused, review the primary directly, or use a trial database that is not that cluster's primary.
