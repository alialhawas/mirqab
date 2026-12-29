# How it works

## How the two-week window works

`pg_stat_statements` counters only ever grow until someone resets them, so a review needs two
points in time. Each `mirqab run` (including a dry run) and `mirqab snapshot` saves the counters and
statement text from `pg_stat_statements`, and the list of valid indexes, in SQLite (`~/.local/state/mirqab/state.db`).
A review compares the newest snapshot with the stored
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
`mirqab status` shows how many days are collected and when the first full review is due.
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

## Hypothetical indexes

When the reviewed database has the [hypopg](https://github.com/HypoPG/hypopg) extension installed, Mirqab asks the
production planner itself whether it would use each candidate index, before anyone builds it. A hypothetical index
exists only in the memory of the database session that created it: no file is written, nothing is locked, other
sessions never see it, and only a plain `EXPLAIN` (without `ANALYZE`) in that session plans with it.

For each finding with a candidate index, one at a time, Mirqab:

1. creates the candidate as a hypothetical index (`hypopg_create_index`), noting the session's process id;
2. plans the statement exactly as the review did (generic plan, or placeholder values);
3. reads hypopg's size estimate for the index (`hypopg_relation_size`);
4. drops the hypothetical index again (`hypopg_drop_index`), also when planning failed.

The finding then says one of:

- "Production planner (hypothetical index): would use it, estimated cost 61,231 → 8.4, estimated size 120.0 MB." The
  plan with the hypothetical index references it; the costs are the planner's total cost estimates without and
  with it. The Slack summary adds "Planner: would use it."
- "… would not use it." The planner kept its plan. Summary: "Planner: would not use it."
- "… could not ask: <reason>", for example when the statement could not be planned or hypopg refused the index.

HypoPG shows whether the production planner would pick the index and how its estimated cost changes.
It does not execute the statement. A [staging trial](staging-trial.md) can measure execution time and
shared blocks with or without HypoPG. The optional [four-group comparison](staging-trial.md#collect-the-evidence)
requires the planner to choose the hypothetical index. The separate [write benchmark](json-and-library.md#check-an-index-candidate)
uses synthetic data in a local Docker container. Check actual write latency after deployment.

Mirqab never installs or updates hypopg. Each review checks `pg_extension` and `pg_available_extensions`. When
hypopg is missing, or older than 1.4.0 (which cannot [hide an index](#drop-candidates-with-the-index-hidden)), the
report has a short section right after the Summary, "Suggested: install hypopg" (or "Suggested: update hypopg"). It
says what hypopg would check in this review, with its counts, and the exact action:

- available on the server: "An administrator runs once on <database>: `CREATE EXTENSION hypopg;` (hypopg 1.4.5 is
  available on the server). It adds functions only; it changes no table."
- not available: "hypopg is not available on this server: install the hypopg package for PostgreSQL 17 (on a managed
  service, check its list of supported extensions), then run `CREATE EXTENSION hypopg;`."
- installed but older than 1.4.0: "`ALTER EXTENSION hypopg UPDATE;`", for the drop-candidate check.

It always ends "Mirqab never installs or updates it." The Slack summary ends with one line ("Suggested: install
hypopg so the next review can check candidate and drop-candidate indexes with the production planner. Details in
the thread."), the thread carries the full text, `mirqab check` and `mirqab init` print it, and the JSON has it as
`hypopg.suggestion`. Turn hypothetical indexes off with `hypothetical_indexes = "off"`
([settings](setup.md#settings-review-in-the-config)) or `mirqab run --no-hypothetical`; then there is no suggestion
either.

### Through Metabase

Metabase runs every request on a connection from its pool, so the create, the `EXPLAIN`, the size and the drop can
land in different database sessions. Each hypopg statement returns `pg_backend_pid()`, and the result counts only
when the create and the drop ran in the same session. A plan that references the hypothetical index proves it was
made in that session too. A plan that does not cannot prove it, so the finding says "would not use it (through
Metabase the plan's session cannot be proven)" and the JSON `reason` says so. When the create and the drop ran in
different sessions the finding says "could not ask: Metabase used different database sessions".
The size and drop statements act only when they run in the session that created the index (`CASE WHEN
pg_backend_pid() = <pid> THEN … END`), so they never touch another session's hypothetical index, and the drop is
retried up to three times to reach the right session.

If a drop never reaches it, the hypothetical index stays in that pooled session until the connection closes. It
affects only a plain `EXPLAIN` run in that one session (a query, or `EXPLAIN ANALYZE`, ignores it), and Mirqab
stops asking for the rest of that review, because its later plans could pick it up.

## How long the index usage counts cover

Index scan counts (`pg_stat_user_indexes`) have their own window, separate from the statement period. Index hygiene
starts by saying how long they cover, and the JSON has it as `hygiene.usage_window`:

- `reset`: since `pg_stat_database.stats_reset` for the reviewed database, when it is set: "Index usage counts
  cover 12 days, since the statistics reset on 2026-11-15 08:00 UTC." When that is less than `unused_index_days`
  (30 by default), the sentence adds that the unused list is provisional.
- `lower_bound`: never reset (`stats_reset` is NULL), on PostgreSQL 16 or later: at least since the oldest recorded
  `last_idx_scan`, for example "Index usage counts cover at least 67 days (since 2026-09-21, the oldest recorded
  index scan; the statistics were never reset)."
- `unknown`: neither is known.

`pg_stat_statements_info.stats_reset` resets only the statement counters and does not bound this window. The
report names the two apart: "the index usage statistics (pg_stat_database)" and "the statement statistics
(pg_stat_statements)".

## Vacuum state

The vacuum table lists the tables the findings touch. A table is flagged at 100,000 dead rows or 20% of its live rows,
whichever is larger, or when under half of its pages are all-visible on a table of at least `big_table_rows` rows;
the report states this rule above the table, and the status of a table that is not flagged gives its own threshold
("ok: under 6.8M dead rows"). Dead rows show their share of live rows, except on tables under 1,000 rows or when the
share is over 100% (live rows not yet counted after a bulk load, for example).

## Drop candidates with the index hidden

Duplicate and unused indexes are drop candidates, but a scan count cannot say which statements would slow down
without them. With hypopg 1.4.0 or later, Mirqab asks the production planner by hiding each one
(`hypopg_hide_index`). hypopg removes a hidden index from the planner's list only while it plans a plain `EXPLAIN`
(without `ANALYZE`) in the session that hid it: real queries, `EXPLAIN ANALYZE` and every other session keep using
the index. This is how hypopg's planner hook is written (it applies the hidden list only while a simple `EXPLAIN`
runs), and `tests/test_hypopg_integration.py` checks it: with the index hidden, a plain `EXPLAIN` in that session
plans a Seq Scan while a real `SELECT` and `EXPLAIN ANALYZE` in the same session still scan the index
(`pg_stat_user_indexes.idx_scan` rises by 2).

An index is a duplicate when another index of the table starts with the same key columns and has the same access method,
condition, operator classes, sort direction, `NULLS` order and collation on them. An index in the fully reversed order
is not reported, although PostgreSQL can read an index backwards.

All duplicates (the covered index) and unused indexes are checked, largest first, at most 20 per review. For each:

1. the reviewed statements that read its table (`SELECT`, `UPDATE`, `DELETE`, and an `INSERT … SELECT` that reads it),
   busiest by total time first, at most 10, are planned as the findings are (generic plan, or placeholder values);
   each statement is planned once per review, however many candidates share its table;
2. only the statements whose plan uses the index are kept. With none, the result is "not used by the busiest
   statements on <table>";
3. the index is hidden, noting the session's process id, those statements are planned again, and the index is
   unhidden (`hypopg_unhide_index`, only in that session), also when planning failed.

The duplicate list and the unused table gain "Planner without it":

- "safe to drop: SELECT on contacts switches to contacts_workspace_id_name_idx, cost 1,799 → 1,815": every
  statement that used the index switches to another plan and no estimated cost rises by more than a quarter;
- "keep: SELECT on ledger falls back to a Seq Scan, cost 8.4 → 5,656": a statement falls back to a Seq Scan on the
  table, or its estimated cost rises by more than a quarter;
- "not used by the busiest statements on <table>";
- "could not check: <reason>".

The Slack summary's index line adds "Production planner: 1 of 3 drop candidates safe to drop." In the JSON, each
`hygiene.unused[]` and `hygiene.duplicates[]` entry has a `hide_check`.

Each index is checked on its own: "safe to drop" for two indexes of one table does not mean both can go. Costs are
estimates; only statements in the review are checked, so search the code for rarer ones before dropping.

Through Metabase the hide, the `EXPLAIN` and the unhide can land in different pooled sessions. A plan that no longer
uses the index proves it was made in the session that hid it. A plan that still uses it was made elsewhere, so that
statement is "unproven" and never counts as safe. The unhide is guarded by the process id like the drop and is
retried up to five times. If it never reaches the session, the report notes that the index stays hidden for plain
`EXPLAIN` in that one session until the session ends (queries still use it), and Mirqab stops hiding indexes for the
rest of the review. Mirqab never calls `hypopg_unhide_all_indexes()` or `hypopg_reset()`: they would change other
sessions' state.

## Other database users

Roles that are not reviewed (BI tools, people running SQL) still slow the application down. The
report lists every such role with at least 1% of all database time in the period: its share, its
hours and its three heaviest statements (calls, mean seconds, blocks per call). Managed-service
monitoring roles and Mirqab's own reader role are left out.

## What a finding says

Each finding has one diagnosis:

| Diagnosis | Meaning |
|---|---|
| `lock_wait` | a write with mean ≥ 100 ms but < 200 blocks per call, unless at least half of its time is reading from disk (known when `track_io_timing` is on): it waits on locks; an index will not help |
| `repeated_subquery` | the plan runs the same lookup several times (SubPlans/InitPlans/lateral); rewrite the query |
| `seq_scan_big_table` | a sequential scan with a filter on a big table; candidate index on the filter columns |
| `index_then_filter` | an index scan reads many blocks per row returned and a filter is checked on each row; candidate partial or composite index, which helps only if the filter is what removes the rows |
| `join_then_filter` | a join looks up one row per outer row and filters after the lookup; no single-table index resolves it |
| `sort_before_limit` | sorts all matching rows to return a few |
| `high_frequency` | cheap per call but ≥ 50,000 calls/day; reduce the calls |
| `heavy_read` | ≥ 1,000 blocks per call and no pattern matched; run `EXPLAIN (ANALYZE, BUFFERS)` yourself, or let a [measured run](#measured-runs) do it |
| `review_manually` | listed for its share of time only |

A `repeated_subquery` finding, and a `join_then_filter` finding whose option is to start the query from the filtered
table, carry a rewrite candidate (`findings[].rewrite` in the [JSON](json-and-library.md#json-output)): no index
fixes them, a rewrite does. Check the rewrite with [`mirqab compare`](compare.md): it compares the answers on the
staging trial database, measures both statements there and asks the production planner.

### Candidate indexes

A candidate index is built from the plan's own conditions on the scanned table:

- **Key columns**: the columns compared with `=` to a parameter, an expression or another table's column, in the
  order the conditions appear, then at most one range column (`<`, `<=`, `>`, `>=`, `BETWEEN`). Nothing else: a
  column after a range column cannot narrow an index scan.
- **Partial-index condition**: every whitelisted constant condition from the Index Cond and the Filter (for example
  `status = 'open'` or `NOT "IsLocal"`), plus the condition of the partial index the plan used, which the query
  implies. The conditions are sorted and joined with `AND`, so the same set always gives the same text.
- **`INCLUDE`**: for a `SELECT`, the table's other columns the statement uses, when there are at most 4, all of
  known type, and none wide or variable-length (`text`, `bytea`, `json`, arrays, `varchar` over 128). The statement
  can then be answered by an index-only scan.

A cast on a column (`created_at::date = $1`) hides it from a plain index as a function does (`lower(name) = $1`), so
that condition gives no key column, and the finding says it needs an expression index or a rewritten predicate. Only
casts that keep the index usable are looked through: to the column's own type, and between `varchar` and `text`. For a
column whose type is a domain, the domain's base type counts. When the column's type is not known, only casts to `text`
and `varchar` are.

Plans name tables without their schema. When a table name exists in several schemas, the schema written in the
statement decides which one the finding is about. When the statement does not write one, it is the table in `public`,
PostgreSQL's default search path. When several schemas have the name and `public` does not, the finding names the
schemas and has no candidate index. Temporary tables are left out. A candidate for a table outside `public` is schema-qualified.

When the plan used an index whose column order stops a range condition from narrowing the scan, the explanation says
so, for example "The range on CreatedAt cannot narrow the scan because BuyerId comes before it in
IX_ShipmentEvents_InboundLookup, and the statement has no condition on BuyerId."

### Statistics candidates

The planner multiplies the selectivity of each `=` condition as if the columns were independent. When one column
determines another (a store belongs to one region), its row estimate is far too low and it picks a plan meant
for a few rows. For an `index_then_filter` finding, or the outer scan of a `join_then_filter` finding, whose scan
compares two or more columns of one table with `=`, Mirqab reads `pg_statistic_ext` and, when no extended statistics
with `dependencies` or `ndistinct` cover those columns, suggests:

```sql
CREATE STATISTICS "Sales_StoreId_RegionId_UserId_stats" (dependencies) ON "StoreId", "RegionId", "UserId" FROM "public"."Sales";
```

The explanation gives the planner's estimated rows. Mirqab cannot see the real count on production; the
[staging trial](staging-trial.md#statistics-candidates) measures it. Consequences: no write cost, `ANALYZE` of the
table takes a little longer, and the plans of other statements on that table may change.

### Join filters that do not narrow

For `join_then_filter`, Mirqab reads `pg_stats` (`n_distinct` and the most common value's frequency) for the
columns the scans compare with `=`. When a filter column's most common value covers at least 30% of the table (or
it has 3 or fewer distinct values), the explanation says so: "Status does not narrow the rows: its most common value
covers 59% of SaleItems." When the outer scan has a selective `=` column (more than 100 distinct
values), the option names it: "copy Sales.UserId onto SaleItems and index (StoreId, UserId, Status,
CreatedAt DESC, Id DESC)". Without those statistics the explanation keeps the general advice.

### Measured runs

With `[review] measure_findings = "unexplained"` (the `heavy_read` and `review_manually` findings) or `"all"` (every
finding), `mirqab run` runs `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` of each selected finding's statement once on
the reviewed database, after the plain-EXPLAIN work (planning, hypothetical indexes, drop checks) and before the
staging trial and the LLM. It is off by default. What it runs, and when it is skipped, is in
[Measured runs in a review](read-only.md#measured-runs-in-a-review). Parameter values are sampled from production's
`pg_stats`, as for `mirqab compare`; a statement without a sample for every parameter is skipped.

From the one run Mirqab derives, without reading the plan's conditions:

- totals: execution time, shared blocks hit and read, blocks read from disk, the time spent reading when
  `track_io_timing` is on, rows returned, temporary blocks;
- where the blocks go: each node's exclusive blocks, that is its own buffers minus its children's, over all its
  loops. EXPLAIN reports buffers inclusive of everything that ran while a node ran. An InitPlan or a CTE runs where
  its output is first used, which can be below the node it hangs from, so its blocks are taken back from that node
  and its ancestors. The exclusive blocks of all nodes add up to the run's total. The report lists the three nodes
  that read the most and any other with at least 10% of the blocks, with loops, rows per loop, rows removed by a
  filter and heap fetches;
- named patterns, each with its numbers: a repeated probe (a node run at least 100 times that reads at least 25% of
  the blocks), a filter after the read (a filter that removes at least 1,000 rows and ten times what it returns), a
  sort, hash or aggregate spilling to disk, an index-only scan that still visits the table for at least 30% of its
  rows, and a run bound by disk (reading takes at least half the time, or without `track_io_timing` at least half
  the blocks came from disk);
- where the measured plan reads a table through another node type or index than the generic plan the finding was
  diagnosed from: "With sampled values the planner uses an Index Scan on orders using orders_status_idx, not a Seq
  Scan on orders as in the generic plan."

`seq_scan_big_table`, `index_then_filter`, `join_then_filter` and `sort_before_limit` read their pattern in the
generic plan's access path to one table. When the measured plan reads that table another way (or, for
`sort_before_limit`, no longer sorts below the limit), the finding keeps its diagnosis and its candidate index, and
the measured result says the plan does not support them: `measured.rule_supported` and
`measured.candidate_supported` are `false` in the JSON, and the reports print "Not supported by the measured plan"
under the candidate. The hypothetical-index and staging-trial results are not changed.

The run is one execution with one set of sampled values, not the statement's average: the report puts its blocks
next to `pg_stat_statements`' average blocks per call, and says when the two are more than a factor of two apart.
For a measured `heavy_read` finding the advice to run `EXPLAIN (ANALYZE, BUFFERS)` yourself is replaced by what the
run found.

### Consequences

Every candidate index comes with its consequences: the table's size and existing indexes, the
other reviewed statements that write to the table (each call maintains one more index entry) and
read it (their plans may change). The benefit is bounded by the statement's share of time.
**Candidates are not verified. Test them on a copy of the database before applying.** The
[staging trial](staging-trial.md) does the first part of that test for you.

## Production projection

Each suggestion gets a line "Expected on production: saves ~X% of database time (~Y/day) · blocks per call A → ~B ·
basis: …", next to its staging result. It is built from production's own statistics, the production planner (when
hypopg ran) and what the staging trial measured. Nothing new is read from production: the `pg_stats` query the review
already runs also reads `avg_width`, and, for the columns of constant conditions (the ones a partial-index condition
can hold), `most_common_vals` and `most_common_freqs`. Those values stay in memory; they are never written to the
report, the JSON or the state database.

The summary near the top adds "Expected if every suggestion is applied: ~Z% of database time (~W/day)", and each
finding in the summary list ends with "Expected ~X% saved." (or "Expected up to X% saved." for a ceiling).

### Candidate index

1. **Rows the new index reads per call.** With hypopg, the `Plan Rows` of the node that uses the hypothetical index,
   times the loops the planner expects (the outer rows of each nested loop it is the inner side of). Without it, the
   table's `reltuples` times the selectivity of the key conditions, as the planner would compute it:
   - `col = $n`: (1 − `null_frac`) / `n_distinct`, at most the most common value's frequency. A negative
     `n_distinct` is a fraction of the rows. Without statistics for the column: the planner's default, 0.5%.
   - a range on the last key column: the planner's default for an unknown value, one third of the rows for one side
     (`>`, `<`), 0.5% for both (`BETWEEN`, or `>=` and `<`). The reason says so.
   - the partial-index condition, term by term: `IS NULL` is `null_frac`; `= <constant>` (also a bare boolean) is the
     value's frequency when it is a most common value, otherwise the rows left over spread over the other distinct
     values; `<>`, `NOT` and `IS NOT` take the complement. A term production statistics do not cover counts as 1, and
     the reason says so.

   A `LIMIT` directly above the scan (only pass-through nodes that filter nothing between) caps the rows only when the scan filters
   nothing: every condition on the table is served by the index's key columns or its partial-index condition. A scan
   that still filters can read many rows for each one it returns.

   For the same reason `Plan Rows` is not the rows read when hypopg's scan keeps a filter: it counts the rows left
   after it. Mirqab then uses the estimate from production statistics above, or `Plan Rows` when that is larger. When
   production has no statistics for one of the `=` key columns, the rows read are not known: confidence is low and
   the estimate is not counted (`underestimated_rows`).

   When the finding also has a [statistics candidate](#statistics-candidate) on the same table whose trial measured
   dependency degrees, the same rows are computed again with those degrees (the dependency selectivity of the `=`
   conditions, times the range and partial-index factors above) and the larger of the two counts is used: the
   planner's estimate assumes the columns are independent, which is what made it too low. When the statistics
   projection says the planner's estimate is too low (it would rise at least twofold) and no corrected count can be
   made, the rows read through the index are not known: the line gives blocks per call as a range, from the
   estimate to today's, says "cannot be estimated yet", and the estimate is not counted
   (`underestimated_rows`).
2. **Blocks per row.** When the planner on staging used the index (`confirmed`, `used_small_gain`, or
   `already_present` with the index used), from the trial: (blocks per call with the index − the descent of the
   staging index × its loops) / the rows its node read per call ((`Actual Rows` + `Rows Removed by Filter` + `Rows
   Removed by Index Recheck`) × `Actual Loops` in the `EXPLAIN (ANALYZE, BUFFERS)` output). Otherwise a default: for an index scan one heap block per row plus its share
   of a leaf page; for an index-only scan (the planner's node, or a candidate with `INCLUDE`) one leaf page per
   leaf page of rows plus the share of the heap not marked all-visible (1 − `relallvisible` / `relpages`).
3. **Descent.** The tree height from its estimated size: a leaf tuple takes 8 bytes of header plus the columns'
   `avg_width`, aligned to 8, plus a 4-byte line pointer, on 8,152 usable bytes per page at 90% fill; the leaf pages
   come from hypopg's size estimate, or `reltuples` × the partial-index condition's selectivity / tuples per page;
   inner pages hold the key columns at 70% fill.
4. **After** = rows × blocks per row + descent × loops. **Today** = the finding's blocks per call.
5. **Saved** = share × max(0, 1 − after / today), kept between 0 and the statement's share. When hypopg gave the
   statement's cost without and with the index, the saved fraction is at most the fraction by which that cost falls:
   the index speeds up one scan, and the cost covers the whole statement. The reason says when this cap applied, and
   **after** is then today less that fraction. When a `confirmed` trial measured the statement with and without the
   index on a staging table of at least 10,000 rows and a tenth of production's, the cap is the fraction of the
   statement's blocks that trial saved instead, and the planner's cost is not used. Hours per day are the statement's hours per day in the review window,
   scaled the same way.

The basis names the evidence: `production planner + staging calibration`, `production planner only`,
`production statistics + staging calibration` or `production statistics only`, followed by where the rows came
from: `; rows: production planner`, `; rows: production statistics` or `; rows: production statistics corrected by
staging dependencies`. When hypopg says the planner would not use the index, the projection is 0 with basis
`production planner`. When hypopg did not run or could not prove its answer (through Metabase), Mirqab still
projects and says what the projection rests on.

Confidence is low, and the reason says why, when:

- the projection rests on production statistics only;
- staging read fewer than 10 rows per call through the index;
- blocks per row come from a staging table with fewer than 10,000 rows or less than a tenth of production's;
- the block estimate and the planner's cost disagree: one saves more than twice the fraction the other does (not
  checked when the staging measurement above is the cap);
- the planner's scan keeps a filter and the rows it reads cannot be estimated (above).

**What counts.** An index estimate counts toward the total only when the production planner says it would use the
index, or, when the production planner gave no answer, when staging's planner used it. It is not counted, with
`not_counted_reason` in the JSON, when (checked in this order):

| Reason | When | Summary clause |
|---|---|---|
| `staging_not_used` | staging's planner did not use the index and the production planner gave no answer | "Not counted: staging did not use the index." |
| `staging_no_gain` | staging used it, measured at least 10 blocks per call before the index, and blocks per call did not fall; or the statement ran past the time limit with the index | "Not counted: staging measured no gain." |
| `underestimated_rows` | the rows read through the index are known to be too low (above) | "Not counted: the row estimate is known to be too low." |
| `untested` | neither the production planner nor staging tested the index | "Not counted: neither the production planner nor staging tested the index." |

The line then becomes a condition, for example "not counted. If production used it: ~X% … Staging's planner did not
use it; installing hypopg lets the production planner decide.", and the estimate is left out of the total (and not
added to the ceilings either). A production planner that would use the index outweighs a staging gain that was not
measured, but not a known underestimate, a measured lack of gain or a staging run that timed out with the index.

### Statistics candidate

The [staging trial](staging-trial.md#statistics-candidates) reads the functional-dependency degrees `ANALYZE`
measured for the trial statistics object. Mirqab applies them to production's per-column selectivities (`=` as
above) and `reltuples` with PostgreSQL's own formula: it repeatedly takes the widest, then the strongest dependency
whose columns all have a condition and whose implied column is not implied yet; then, from the last taken to the
first, it replaces the implied column's selectivity with P(b | a) = f × min(P(a), P(b)) / P(a) + (1 − f) × P(b),
where f is the degree and P(a) the product of the implying columns' selectivities; the result is the product. For two
columns with P(a) ≤ P(b) that is P(a) × (f + (1 − f) × P(b)). The new estimate is reltuples × that result × the
share of rows the scan's other conditions keep (the planner's estimate M divided by reltuples × the independent
product, at most 1):

"With these statistics the production planner would estimate ~N rows instead of M."

The saving is a ceiling: up to the statement's share, confirmed by the first review after the statistics are
deployed. When N is less than twice M, the plan is not expected to change and the projection is 0. Confidence is low
when the staging table has fewer than 1,000 rows, or when a column of a dependency used has one distinct value on
staging; the reason says which. Structural dependencies (a store belongs to one region) hold at any table size;
behavioural ones (most users call from one channel) can differ between staging and production. Without measured
degrees the projection is the statement's share, with basis `statement share`.

### Code or schema changes

Options Mirqab cannot apply or test (rewrite the query, reduce the calls, copy a column, an index for a sort) get a
ceiling only: "Up to X% of database time (~Y/day): the statement's whole share. Mirqab cannot apply or test a code
change."

A rewrite you write yourself can be tested with [`mirqab compare`](compare.md).

### The total

Suggestions for one finding overlap: they act on the same statement. The total takes, per finding, the largest
counted estimate (not ceiling) and adds those up. The ceilings of the suggestions Mirqab cannot estimate are listed
separately, as what they could add above that estimate at most. When nothing counts, the total says why, by reason
and number of findings: "No saving can be counted yet: staging did not use the index (2 findings); see each
finding. Suggestions Mirqab cannot estimate (code or schema changes, new statistics) could save up to X% (~Y/day)." The JSON gives the counts as
`projection.not_counted`.

### What it cannot show

It is an estimate. It assumes the statement's time falls in step with its blocks per call. It does not model caching
(a block from shared buffers costs less than one from disk), lock waits, CPU per row, plan switches of this or other
statements, or the write cost of a new index. Staging calibration counts every block of the statement against the
rows the index read. A ceiling is not a forecast. The first review after a change is deployed measures what it
really saved ([Since the last review](#since-the-last-review)).

## Since the last review

Each review also reports what happened in production to the findings of the previous review.

**What is stored.** Every `mirqab run` that is not a `--dry-run` stores the review in `state.db`. It stores:

- the database it reviewed, when the review was made, and the period it covered;
- each finding: rank, `queryid`, role, label, diagnosis, tables, the exact candidate index text, share of time,
  calls per day, and mean time, blocks and rows per call;
- the reviewed statements that write to a table: role, `queryid`, target table, calls, total time and days;
- the reviewed database's valid indexes: schema, table, name, access method, key columns, operator classes, whether
  it has expressions, whether it is unique or backs a constraint, and its partial-index condition in normalised form;
- the previous findings whose new index this review could not judge yet, so that the next review can.

After the trial step, Mirqab also saves available [index comparisons](setup.md#index-comparisons-in-slack)
for later PR announcements.

The write statements are kept because the index applied later is not known yet. They let the next review measure
what that index costs the writes. The index list tells the next review which indexes are new. Statement text and table
rows are excluded from the follow-up record. A dry run saves a [counter snapshot](#how-the-two-week-window-works)
but skips the follow-up record, so it never becomes the "previous review". A review that stops early
(for example, when `pg_stat_statements` is missing) also stays out of the follow-up history.

**The previous review** is the latest stored review of the same database made no later than one day after the
current period starts. A review made inside the current period is skipped, so its numbers do not overlap this one's.
With no previous review, the section is left out.

**The window it is judged on.** When the previous review's period ends after this period starts (the two overlap by
up to a day), the numbers after are taken from the snapshot stored at the end of the previous review's period (within
a minute, and counting from the same `pg_stat_statements` reset) to the newest one, so they cover only the time since
that review. The report says so: "that review's period (A to B), then since that review (C to D)". Without such a
snapshot, the numbers after are this whole period, and the report says it includes the previous review's end: "then
this period (C to D), which includes it". The JSON gives the start as `after_since`.

**The window for a new index.** For an `applied` index, the numbers after must come only from calls made with the index.
Every snapshot stores the index list, so Mirqab starts the window at the first snapshot that has the index (or at the
statistics reset, when a snapshot from before the reset already has it) and adds a note with that time. The write cost
uses the same window. Daily snapshots therefore let an index be judged a few days after it is created. When no earlier
snapshot has the index, the numbers since the previous review are still shown, with a note that they include calls from
before the index existed, and the result is `too_early`.

An index that could not be judged on its own window (no such snapshot, too few days or too few calls) is carried over:
the next review compares it again with the numbers from before the index, and so on until it is judged, the index is
gone or the statement has not run in 6 reviews in a row. A carried follow-up has a note naming the review it comes from.

**Decisions.** `mirqab decide` records what was decided about a finding of the configured database, and the record
applies to every later review until it is cleared. A rank refers to the latest stored review of the database in the
current config (found from the config, without connecting):

```bash
mirqab decide 3 --declined "cached in the application instead"   # rank in the latest stored review
mirqab decide 4011225593 --pr https://github.com/acme/shop/pull/812  # or the queryid
mirqab decide 4011225593 --clear
```

Every later review shows the decision on the finding itself, whether or not there is a previous review to follow up:
the pull request, or "declined" with its reason. The JSON carries it as `findings[].decision`.

**Automatic attempts.** A service that tries a finding and opens no pull request records why with `mirqab attempt`.
The finding resolves as with `mirqab decide`. `--by` is the service's short name (lower-case letters, digits and
hyphens, up to 32 characters); each service has one attempt per finding, and recording again replaces it. The reason
is put on one line and cut to 300 characters. The attempt is dated now; a service that records it later than it
happened gives `--at` with an ISO 8601 date-time (`2026-12-09T14:30:00Z`, an offset such as `+03:00`, or no zone for
UTC). A time that does not parse, or one more than five minutes in the future, is refused.

```bash
mirqab attempt 4 --by index --reason "needs an index with included columns"
mirqab attempt 4011225593 --by rewrite --reason "the trial did not confirm the rewrite" --at 2026-12-09T14:30:00Z
mirqab attempt --by index --reason=-starts-with-a-dash -- -8143923257800020908   # a negative queryid after --
mirqab attempt 4011225593 --clear --by rewrite   # without --by, every attempt on the finding
```

Later reviews show each attempt on the finding ("Tried 2026-12-09 by index, no pull request: …") until it is
cleared, and the JSON carries them as `findings[].attempts`. An attempt is not a decision: a recorded decision is shown
instead of the attempts, and attempts do not change the status of a previous finding.

**Status** of each previous finding, checked in this order:

| Status | When |
|---|---|
| `applied` | an index equivalent to the candidate exists now and did not at the previous review (the index is named) |
| `declined` | a decision says it will not be changed (the reason is shown) |
| `in_progress` | a decision names a pull request and the index is not there yet |
| `stopped` | the statement no longer runs, or is listed under "No longer running". If it was rewritten, the new statement has a new `queryid` and cannot be matched automatically |
| `open` | none of the above |

When an equivalent index already existed at the previous review, the finding is not `applied`: it gets one of the
other statuses and the note "an equivalent index (<name>) already existed at the previous review". A previous review
stored before Mirqab kept index lists cannot show this, so the finding is `applied` with a note that Mirqab cannot tell
whether the index is new.

"Equivalent" uses the same test as the [staging trial](staging-trial.md#an-equivalent-index-already-exists): btree,
same key columns in the same order, each ascending or descending with its default `NULLS` placement, no expressions, the same partial-index condition, and at
least the candidate's `INCLUDE` columns (an index that includes more counts too). It is checked against the
index list every review already collects, so no extra query runs. That list does not say which operator classes are
the default, so Mirqab only rules out the `*_pattern_ops` classes.

**Result** compares the statement's per-call numbers in the previous review's period with this one. These are
production numbers from `pg_stat_statements`:

A metric is *worse* when blocks per call rises by at least 25% and by at least 100 blocks, or when mean time rises by
at least 25% and by at least 1 ms.

| Result | When |
|---|---|
| `too_early` | the window after has less than 3 days of data for the statement (since the previous review, since a new index appeared, or since the statistics were reset a day ago), or fewer than 30 calls of it, or includes calls from before the new index existed. The numbers are shown, but not judged |
| `mixed` | one metric is worse and the other falls by at least 25% |
| `worse` | at least one metric is worse and the other does not fall by 25% |
| `improved` | blocks per call or mean time falls by at least 50%, and neither rises by 25% or more |
| `no_clear_change` | anything else |

Each result sentence names the metric that decided it first, with the change in percent:

- `improved: time per call 84 → 26 ms (−69%); blocks per call 4,732 → 5,443 (+15%)`
- `mixed: time per call fell 44 → 19 ms (−57%) but blocks per call rose 6,254 → 8,201 (+31%)`
- `too early to judge: 22 hours of data since the statistics were reset on 2026-11-24 22:43 UTC; …`
- `too early to judge: 2.7 days of data since the previous review, less than the 3 days needed; …`
- `too early to judge: 7 days of data since the previous review, fewer than the 30 calls needed; …`
- `too early to judge: the numbers after include calls from before the index existed; …`
- `no clear change: blocks per call 5,000 → 2,900 (−42%); time per call 80 → 60 ms (−25%); improved needs a fall of at least 50%`

**Title.** Each follow-up's title is its status. An `open` one that still runs but is not among this review's
findings is titled "no longer among the top findings"; the JSON's `current_rank` is then `null`. Findings of this
review that were not among the previous review's are marked "(new)" in the summary list (" · new" in Slack) and have
`new: true` in the JSON.
A stopped statement has no result. The status does not depend on the result: an index that exists is `applied`
whether or not it is too early to judge it.

**A statistics reset between the reviews.** When the statement statistics (`pg_stat_statements`) were reset after
the previous review's period ended, the section starts with a note giving the reset time in UTC and how much data
this period has. This is a different reset from the index usage statistics (`pg_stat_database`) of
[How long the index usage counts cover](#how-long-the-index-usage-counts-cover), and the report names which one it
means. It says the server
restarted when the server start time is within 5 minutes of the reset. With less than 3 days of data, the note says
that results are judged once at least 3 days have accumulated. All times in the report are UTC.

**Write cost** (only for `applied`): Mirqab takes the other reviewed `INSERT`, `UPDATE` and `DELETE` statements on
the indexed table that ran in both periods. It adds up their time per day at the earlier period's call rates, so more
traffic alone does not count. The writes are flagged slower when that total rises by at least 25% and by at least one
minute a day.

**Net effect** (only for `applied`, while the statement still runs): the read time saved per day is the fall in
mean time per call multiplied by the statement's calls per day in this period. The write time added per day is the
rise in the writes' time per day above. The report shows both and the difference ("net: X saved per day").

**Revert.** Mirqab suggests a revert for an `applied` index when the result is `worse`, or when the writes are slower
and the write time added per day is greater than the read time saved per day. A `mixed` result alone never suggests a
revert, and a `too_early` one never does. Neither does an index that may have existed at the previous review (stored
without an index list). An index that is unique or
backs a constraint is never suggested for a drop, because that would remove an integrity check; a note says so. Writes
that are slower but cost less than the reads saved are reported with the net figure and no revert. When a revert is suggested, the report prints:

```sql
DROP INDEX CONCURRENTLY IF EXISTS "public"."orders_customer_id_idx";
```

It also adds "If this index came from a pull request, revert that pull request instead.", followed by the recorded
pull request when there is one. **Mirqab never runs this statement**: it still never writes to the reviewed
database.

The Slack summary has a short "Since the last review" block. Reverts come first, then applied indexes, then
statements that got worse, with up to three lines and "+N more in the thread". The thread reply, the Markdown report
and `followups` in the [JSON output](json-and-library.md) have the full detail.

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
- A hypothetical index shows the production planner's choice and estimated cost only: no timing, no write cost.
  The same holds for a hidden drop candidate.
- Through Metabase, statement text containing a `?` operator (jsonb) may not plan, because the
  JDBC driver treats `?` as a parameter marker.
