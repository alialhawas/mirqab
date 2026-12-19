"""Collect aggregate evidence inside Mirqab's existing, locked staging index trial."""
import statistics
import time
from dataclasses import dataclass

from psycopg import sql

BUCKETS = ("small", "median", "p95", "large")
RUNS = 5


def sample_queries(db, candidate, select, types, defaults, schema):
    from mirqab import trial

    params = [(n, use) for n, use in trial.equality_uses(select, types)
              if use.table == candidate.table and use.column_type and trial._TYPE.fullmatch(use.column_type)]
    if not params or len({n for n, _ in params}) != len(params):
        return []
    cols = [sql.Identifier(use.column) for _, use in params]
    where = [sql.SQL("{} IS NOT NULL").format(c) for c in cols]
    if candidate.predicate is not None:
        where.append(candidate.predicate)
    # A bounded sample of joint keys avoids combining unrelated popular values.
    rows = db.sample(sql.SQL("""
        WITH sample AS (
            SELECT {columns} FROM {table} WHERE {where} LIMIT 50000
        ), groups AS (
            SELECT {columns}, count(*) AS freq FROM sample GROUP BY {columns}
        ), ranked AS (
            SELECT *, row_number() OVER (ORDER BY freq, {columns}) AS pos, count(*) OVER () AS total
            FROM groups
        )
        SELECT {values} FROM ranked WHERE total >= 4
          AND pos IN (1, ceil(total * 0.50), ceil(total * 0.95), total) ORDER BY pos
    """).format(columns=sql.SQL(", ").join(cols), table=sql.Identifier(schema, candidate.table),
                where=sql.SQL(" AND ").join(where),
                values=sql.SQL(", ").join(sql.SQL("{}::text AS {}").format(c, sql.Identifier(f"v{i}"))
                                          for i, c in enumerate(cols))))
    queries = []
    for row in rows:
        values = dict(defaults)
        for i, (n, use) in enumerate(params):
            values[n] = db.render(sql.SQL("CAST({} AS {})").format(
                sql.Literal(str(row[f"v{i}"])), sql.SQL(use.column_type)))
        queries.append(trial.apply_values(select, values))
    return queries


def nodes(root):
    yield root
    for child in root.get("Plans", []):
        yield from nodes(child)


def profile(db, query, table, index, deadline):
    times, blocks, reads, fetches, removed, rows = [], [], [], [], [], []
    for i in range(RUNS + 1):
        if time.monotonic() >= deadline:
            raise TimeoutError
        output = db.explain(query, analyze=True)
        if i == 0:
            continue
        root = output["Plan"]
        scans = [n for n in nodes(root) if n.get("Relation Name") == table and n.get("Actual Loops")]
        if len(scans) != 1:
            raise ValueError("ambiguous scan")
        scan = scans[0]
        if index and not any(n.get("Index Name") == index and n.get("Actual Loops") for n in nodes(scan)):
            raise ValueError("candidate not used")
        times.append(output["Execution Time"])
        reads.append(root["Shared Read Blocks"])
        blocks.append(root["Shared Hit Blocks"] + reads[-1])
        fetches.append(scan.get("Heap Fetches", 0))
        removed.append(scan.get("Rows Removed by Filter", 0) * scan["Actual Loops"])
        rows.append(scan["Actual Rows"] * scan["Actual Loops"])
    if len(set(rows)) != 1:
        raise ValueError("unstable match count")
    return dict(rows=rows[0], ms=statistics.median(times), max_ms=max(times), blocks=statistics.median(blocks),
                reads=statistics.median(reads), heap=statistics.median(fetches), removed=statistics.median(removed))


@dataclass
class Budget:
    remaining: float = 180.0


def representative(staging, production):
    return staging is not None and production is not None and production > 0 and staging >= max(10000, production / 10)


class Probe:
    """Additional reads on the already inspected and locked staging connection."""

    def __init__(self, db, candidate, budget):
        self.db = db
        self.candidate = candidate
        self.budget = budget
        self.cases = []
        self.evidence = {}

    def start(self, finding, result, schema, select, types, defaults):
        self._bounded(self._collect, finding, result, schema, select, types, defaults)
        return self.evidence or None

    def _collect(self, f, result, schema, select, types, defaults):
        candidate = self.candidate
        if not f.facts or not f.hypothetical or f.hypothetical.status != "would_use":
            return
        if not representative(result.trial_rows, result.production_rows):
            return
        table = f.facts.table(candidate.table)
        indexes = f.facts.table_indexes(candidate.table)
        if not table or table.schema != schema or indexes is None:
            return
        overlap = [ix.name for ix in indexes if ix.schema == schema and ix.is_valid and
                   ix.columns and ix.columns[0] == candidate.columns[0]]
        self.evidence.update(candidate=f.candidate_index, table=candidate.table, overlaps=sorted(overlap),
                             all_visible=table.all_visible_ratio, writes=table.writes, runs=RUNS,
                             role=f.statement.rolname, queryid=f.statement.queryid)
        queries = sample_queries(self.db, candidate, select, types, defaults, schema)
        if len(queries) != len(BUCKETS):
            self.evidence["reason"] = "insufficient distinct staging key groups"
            return
        before = [profile(self.db, q, candidate.table, None, self.deadline) for q in queries]
        self.cases = list(zip(BUCKETS, queries, before, strict=True))

    def finish(self, name):
        if self.cases:
            self._bounded(self._compare, name)

    def _compare(self, name):
        pairs = []
        for label, query, before in self.cases:
            after = profile(self.db, query, self.candidate.table, name, self.deadline)
            pairs.append(dict(group=label, before=before, after=after))
        self.evidence["pairs"] = pairs

    def _bounded(self, action, *args):
        start = time.monotonic()
        if self.budget.remaining <= 0:
            self.evidence["reason"] = "staging measurement budget exhausted"
            return
        self.deadline = start + min(45, self.budget.remaining)
        try:
            action(*args)
        except Exception as exc:
            # Never include bound SQL, parameter values or server errors in the document.
            self.evidence["reason"] = f"staging comparison unavailable ({type(exc).__name__})"
        finally:
            self.budget.remaining -= time.monotonic() - start
