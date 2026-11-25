# Staging trial

When Mirqab suggests a candidate index, it can test it on a staging database you connect during set-up, and report
whether the index works there and how much it changes the statement. This is the one place Mirqab writes; the
limits on what it writes are in [The one place Mirqab writes](read-only.md#the-one-place-mirqab-writes-the-optional-trial-database).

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
   the report says which parameters had none. When a sample is missing because a table has never been analysed on
   the trial database (no `pg_stats` rows, and not known to be empty), the report says so: "Table X has no
   statistics on the trial database. Run ANALYZE "X" there and try again." Mirqab never runs `ANALYZE` itself.
4. Before: the plan (`EXPLAIN (GENERIC_PLAN)` on PostgreSQL 16+, placeholder values below 16), then
   `EXPLAIN (ANALYZE, BUFFERS)` of the `SELECT` in a `READ ONLY` transaction.
5. The trial index is built with `CREATE INDEX CONCURRENTLY` under `build_timeout_s`.
6. After: the same plan and measurement.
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

This role can change the staging data. Mirqab does not use that ability beyond the trial index, but use a database
you could restore, never production.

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
