# How it works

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

When the reader role may not plan an `UPDATE` or `DELETE`, see [Reader role](read-only.md#reader-role).

## Other database users

Roles that are not reviewed (BI tools, people running SQL) still slow the application down. The
report lists every such role with at least 1% of all database time in the period: its share, its
hours and its three heaviest statements (calls, mean seconds, blocks per call). Managed-service
monitoring roles and Mirqab's own reader role are left out.

## What a finding says

Each finding has one diagnosis:

| Diagnosis | Meaning |
|---|---|
| `lock_wait` | a write with mean ≥ 100 ms but < 200 blocks per call: it waits on locks; an index will not help |
| `repeated_subquery` | the plan runs the same lookup several times (SubPlans/InitPlans/lateral); rewrite the query |
| `seq_scan_big_table` | a sequential scan with a filter on a big table; candidate index on the filter columns |
| `index_then_filter` | an index scan reads many blocks per row returned and a filter is checked on each row; candidate partial or composite index, which helps only if the filter is what removes the rows |
| `join_then_filter` | a join looks up one row per outer row and filters after the lookup; no single-table index resolves it |
| `sort_before_limit` | sorts all matching rows to return a few |
| `high_frequency` | cheap per call but ≥ 50,000 calls/day; reduce the calls |
| `heavy_read` | ≥ 1,000 blocks per call and no pattern matched; run `EXPLAIN (ANALYZE, BUFFERS)` yourself |
| `review_manually` | listed for its share of time only |

Every candidate index comes with its consequences: the table's size and existing indexes, the
other reviewed statements that write to the table (each call maintains one more index entry) and
read it (their plans may change). The benefit is bounded by the statement's share of time.
**Candidates are not verified. Test them on a copy of the database before applying.** The
[staging trial](staging-trial.md) does the first part of that test for you.

## Getting endpoint names in the report

If a statement's text carries a leading or trailing SQL comment, the report shows it as the caller
instead of the table names. `pg_stat_statements` keeps the comment of the first execution it saw.

- **EF Core**: `query.TagWith("GetOpenSessions")` or `TagWithCallSite()` adds `-- …` lines.
- **sqlcommenter** (`/* route='…',controller='…' */`): available for Django, Rails (`marginalia` /
  Rails 7 `query_log_tags`), Node (Knex, Sequelize, TypeORM), Go, Java (Hibernate) and
  OpenTelemetry instrumentations. Mirqab shows `route`, `controller` and `action` when present.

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
