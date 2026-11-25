# Reading and optimizing a slow query

A short method for working on any PostgreSQL statement, and for acting on a Mirqab finding. Work through it in
order: find the cost, sort the problem, read the plan, change the cheapest thing, then verify on production.

## 1. Find the cost

Rank statements by **total time** (`calls × mean time`), not by the slowest single call. A 3 ms statement called
80,000 times a day costs the database more than a 2-second report run twice a day. This is how Mirqab ranks its
findings, as a share of the application's database time.

The columns of `pg_stat_statements` that matter:

| Column | What it tells you |
|---|---|
| `calls` | how often the statement runs |
| `total_exec_time`, `mean_exec_time` | where the time goes, and the cost of one call |
| `rows` | rows returned or changed; divide by `calls` |
| `shared_blks_hit`, `shared_blks_read` | 8 kB pages touched, from memory and from disk; their sum divided by `calls` is the work per call |
| `shared_blk_read_time` (`blk_read_time` before 17) | time spent reading from disk; needs `track_io_timing = on` |

## 2. Sort the problem

Blocks per call against rows per call says what kind of problem it is before you open a plan:

| Pattern | What it means | Where to look |
|---|---|---|
| Many blocks per call, few rows | the statement reads data and throws most of it away | the plan: an index or the query shape |
| Few blocks per call, slow | it waits: on locks, on disk, or on CPU in functions | transaction length and lock holders, not indexes |
| Cheap per call, very many calls | the application asks too often | caching, batching, N+1 loops |
| `shared_blks_read` high against `shared_blks_hit` | pages come from disk, not memory | the working set, or the statement reads too much |

Mirqab's diagnoses map onto these patterns: `seq_scan_big_table`, `index_then_filter`, `join_then_filter`,
`sort_before_limit` and `heavy_read` are the first row, `lock_wait` the second, `high_frequency` the third.

## 3. Read the plan

`EXPLAIN (ANALYZE, BUFFERS)` shows what the statement actually did. Read it from the innermost node outwards. What
to look for:

| In the plan | What it means |
|---|---|
| `Seq Scan` with a large `Rows Removed by Filter` | no usable index for the filter |
| `Index Scan` followed by a `Filter` that removes most rows | the index matches only part of the condition; a composite or partial index may match all of it |
| estimated `rows=` far from actual `rows=` (10× or more) | the planner is guessing; its statistics are stale or the columns are correlated |
| `loops=N` on an inner node | that node's cost is paid N times (nested loop, `SubPlan`) |
| `Sort` under a `Limit` | it sorts every matching row to return a few; an index in the `ORDER BY` order removes the sort |
| `Sort Method: external merge  Disk:` | the sort spilled to disk |
| `Index Only Scan` with high `Heap Fetches` | the visibility map is behind; vacuum has not caught up |
| `Buffers: shared read=` large | pages came from disk |

`EXPLAIN ANALYZE` **executes** the statement. For an `INSERT`, `UPDATE` or `DELETE`, run it inside
`BEGIN; … ROLLBACK;`, and do not run it on production without thinking about locks and load. Plain `EXPLAIN` does not
execute anything; Mirqab uses only that on the database it reviews.

## 4. Change the cheapest thing first

Try these in order. Each step is cheaper and safer than the next.

1. **Rewrite the query.**
   - Filter as early as possible, and keep functions off indexed columns (`lower(email) = $1` cannot use an index on
     `email`).
   - Use `EXISTS` instead of `count(*) > 0`, and do not count rows nobody looks at.
   - Page with a key (`WHERE id > $last ORDER BY id LIMIT 50`) instead of a growing `OFFSET`.
   - Return only the columns you need.
2. **Fix the statistics.** Run `ANALYZE` on the table, or `CREATE STATISTICS` for columns whose values depend on each
   other, so the planner's estimates match reality.
3. **Add an index.**
   - Column order: columns compared with `=` first, then the range column, then the `ORDER BY` columns.
   - A partial index (`WHERE "Status" = 'Open'`) when the statement only ever reads a small, stable subset.
   - `INCLUDE (…)` columns when an index-only scan would avoid reading the table.
   - Every index makes every insert, and every update of its columns, more expensive. An index on a column that is
     updated often stops those updates from being HOT updates, which can cost more than the reads gain. Mirqab lists
     the statements that write to the candidate's table for this reason.
   - Build it with `CREATE INDEX CONCURRENTLY` on a live table.
4. **Change the application.** Cache results that rarely change, batch many small statements into one, remove N+1
   loops.

Test on a copy of the database first. The [staging trial](staging-trial.md) does the first part of that test: it shows
whether the planner uses the candidate index, and the blocks before and after.

## 5. Verify on production

A change is done when production says so. `pg_stat_statements` keeps the same `queryid` for the same statement text,
so compare that `queryid` before and after the deploy:

- blocks per call and mean time of the statement itself;
- the write statements on the same table, which pay for any new index;
- other statements on the table, whose plans may have changed.

If the numbers got worse, revert the change: drop the index (`DROP INDEX CONCURRENTLY`) or revert the query change.

The next review does this comparison for the previous review's findings: see
[Since the last review](how-it-works.md#since-the-last-review). Record what you decided with `mirqab decide`.

## Further reading

- PostgreSQL documentation: [Using EXPLAIN](https://www.postgresql.org/docs/current/using-explain.html),
  [Indexes](https://www.postgresql.org/docs/current/indexes.html),
  [Statistics used by the planner](https://www.postgresql.org/docs/current/planner-stats.html),
  [pg_stat_statements](https://www.postgresql.org/docs/current/pgstatstatements.html).
