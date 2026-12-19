# Staging trial

When Mirqab suggests a candidate index or a statistics candidate, it can test it on a staging database you connect
during set-up, and report whether it works there and how much it changes the statement. This is the one place Mirqab writes; the
limits on what it writes are in [The one place Mirqab writes](read-only.md#the-one-place-mirqab-writes-the-optional-trial-database).

## Evidence before an index pull request

Enable `index_evidence = true` under `[trial]` for a configured staging database. The default is off.
The publication check also needs HypoPG and a successful [measured run](how-it-works.md) on the reviewed
database. Enabling evidence alone never turns on production measurements.

Index PRs and Slack show the same before-and-after comparisons. For example, a HypoPG planner cost
of 2.66 → 2.28 is 14.3% lower. A measured staging result of 35 → 2 shared blocks per call is 94.3%
lower. Neither percentage measures production runtime. Slack flags undersized staging tables.
The PR also shows the change in blocks for each key group. The Slack announcement uses the summary
saved after the trial, so posting a PR link requires no new database measurements.

Mirqab samples joint equality keys from up to 50,000 qualifying staging rows. It tests the smallest,
median, p95 and largest groups using one warm-up and five executions per side of the same trial index
build. Only measurements and catalog metadata enter the review document. The probe stops starting
measurements after 45 seconds per side or 180 seconds across the review. Each statement retains the
configured timeout. A failed probe cannot bypass cleanup.

| Check | Required evidence |
|---|---|
| Workload | The measured plan supports the candidate. One executed target scan matches rows and total shared blocks fall within 0.5–2× the workload average. A count over zero matches fails. |
| Planner | HypoPG chooses the index at lower cost and provides a size estimate. A counted index projection has normal confidence. |
| Staging | A confirmed trial on at least 10,000 rows and at least 10% of production reduces both time and blocks. Missing samples, timeouts and relevant schema differences block publication. |
| Key groups | The candidate is used after creation. Positive scan counts agree before and after across at least two sizes. Median time and blocks fall in the median and larger groups. The smallest group may regress by at most 5% on either metric. |
| Trade-offs | The report lists first-key overlap, page visibility, write counters and a synthetic write comparison. Review the overhead before merging. |

Call the Python API on a finding from `mirqab run --json` before creating or recovering a PR.
Keep application permissions, EF mapping and GitHub changes in the caller.

```python
import mirqab

check = mirqab.check_index(finding, benchmark=True)
if check.ready:
    print(check.markdown)
else:
    print(check.reason)
```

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
| `untested` | "could not test: <reason>" |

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

"Staging's plan uses IX_Calls_WorkspaceId_ChannelId, which production does not have, so staging plans this
statement differently. Indexes on Calls: 1 only on staging, 0 only on production."

The JSON gives it as `schema_difference`. Mirqab's own trial index is not counted.

## An equivalent index already exists

Before building, Mirqab compares the candidate with the valid indexes of
that table on the trial database: same access method (btree), default operator classes, no expressions, the same
key columns in the same order, and the same partial-index condition after normalising whitespace, quoting,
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
3. Each `$n` gets a sample value from that database's own `pg_stats` (no table rows are read): `col = $n`, `IN` and
   `LIKE` take the column's most common value (or the middle histogram bound when there are no common values),
   `= ANY($n)` a one-element array of it, `>`/`>=` the histogram bound three quarters of the way up, `<`/`<=` the
   last bound, `LIMIT` the statement's rows per call, `OFFSET` 0, a bare condition `true`. Values are quoted by psycopg
   and cast to the column type. The report names the kind of value ("the most common values on the trial database")
   but never the values themselves. If any `$n` has no sample, nothing is measured and only the plans are compared;
   the report says which parameters had none and the column each one is compared with, for example "no sample value
   for $3 and $4 (Orders.CreatedAt) in the trial database's statistics; Orders has no statistics on the trial
   database". When a sample is missing because a table has never been analysed on
   the trial database (no `pg_stats` rows, and not known to be empty), the report says so: "Table X has no
   statistics on the trial database. Run ANALYZE "X" there and try again." Mirqab never runs `ANALYZE` itself.
4. Before: the plan (`EXPLAIN (GENERIC_PLAN)` on PostgreSQL 16+, placeholder values below 16), then
   `EXPLAIN (ANALYZE, BUFFERS)` of the `SELECT` in a `READ ONLY` transaction.
5. The trial index is built with `CREATE INDEX CONCURRENTLY` under `build_timeout_s`.
6. After: the same plan and measurement. The rows the index's node read (`Actual Rows` × `Actual Loops` of the last
   run) calibrate the [production projection](how-it-works.md#production-projection).
7. The index is dropped, whatever happened.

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
| `run` | `--dry-run` | trials do not run (a dry run does not write anywhere by surprise); Mirqab says so |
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

When a statement compares two or more columns of one table with `=`, their sample values come together from one row:
the most common combination among the first 5,000 rows where all of them are set, read in a `READ ONLY` transaction
with the trial's statement timeout. A parameter used on two tables keeps one value; the second table's combination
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
that decision, because one server can be reached through several addresses. Mirqab does not use the system
identifier: a staging database restored from a production backup shares it.

Two cases the guard cannot refuse, so it warns instead: a different database on the same server as the reviewed one
(the index build then uses that server's disk and CPU), and a reviewed database that is a standby (Mirqab cannot
tell whether the trial database is its primary).
