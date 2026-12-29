from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from mirqab.index_summary import finding_summary
from mirqab.models import (
    Attempt,
    Decision,
    Period,
    PeriodStatement,
    Review,
    Snapshot,
    StatementStat,
    StoredFinding,
    StoredIndex,
    StoredReview,
    StoredWrite,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_key TEXT NOT NULL,
    taken_at TEXT NOT NULL,
    stats_reset TEXT,
    server_version INTEGER
);
CREATE INDEX IF NOT EXISTS snapshots_source_taken ON snapshots (source_key, taken_at);
CREATE TABLE IF NOT EXISTS snapshot_statements (
    snapshot_id INTEGER NOT NULL REFERENCES snapshots (id) ON DELETE CASCADE,
    rolname TEXT NOT NULL,
    queryid TEXT NOT NULL,
    calls INTEGER NOT NULL,
    total_exec_time REAL NOT NULL,
    rows INTEGER NOT NULL,
    shared_blks_hit INTEGER NOT NULL,
    shared_blks_read INTEGER NOT NULL,
    read_time REAL NOT NULL,
    stats_since TEXT,
    query TEXT,
    PRIMARY KEY (snapshot_id, rolname, queryid)
);
CREATE TABLE IF NOT EXISTS snapshot_indexes (
    snapshot_id INTEGER PRIMARY KEY REFERENCES snapshots (id) ON DELETE CASCADE,
    indexes TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_key TEXT NOT NULL,
    generated_at TEXT NOT NULL,
    period_start TEXT NOT NULL,
    period_end TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS reviews_source_generated ON reviews (source_key, generated_at);
CREATE TABLE IF NOT EXISTS review_findings (
    review_id INTEGER NOT NULL REFERENCES reviews (id) ON DELETE CASCADE,
    rank INTEGER NOT NULL,
    rolname TEXT NOT NULL,
    queryid TEXT NOT NULL,
    label TEXT NOT NULL,
    rule TEXT NOT NULL,
    tables TEXT NOT NULL,
    candidate_index TEXT,
    share_pct REAL NOT NULL,
    calls_per_day REAL NOT NULL,
    mean_ms REAL NOT NULL,
    blocks_per_call REAL NOT NULL,
    rows_per_call REAL NOT NULL,
    PRIMARY KEY (review_id, rank)
);
CREATE TABLE IF NOT EXISTS review_writes (
    review_id INTEGER NOT NULL REFERENCES reviews (id) ON DELETE CASCADE,
    rolname TEXT NOT NULL,
    queryid TEXT NOT NULL,
    target TEXT NOT NULL,
    calls INTEGER NOT NULL,
    total_exec_time REAL NOT NULL,
    days REAL NOT NULL,
    PRIMARY KEY (review_id, rolname, queryid)
);
CREATE TABLE IF NOT EXISTS review_indexes (
    review_id INTEGER PRIMARY KEY REFERENCES reviews (id) ON DELETE CASCADE,
    indexes TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS review_awaiting (
    review_id INTEGER NOT NULL REFERENCES reviews (id) ON DELETE CASCADE,
    rolname TEXT NOT NULL,
    queryid TEXT NOT NULL,
    origin_id INTEGER NOT NULL REFERENCES reviews (id) ON DELETE CASCADE,
    idle_reviews INTEGER NOT NULL,
    PRIMARY KEY (review_id, rolname, queryid)
);
CREATE TABLE IF NOT EXISTS decisions (
    source_key TEXT NOT NULL,
    queryid TEXT NOT NULL,
    kind TEXT NOT NULL,
    reason TEXT NOT NULL,
    pr_url TEXT NOT NULL,
    decided_at TEXT NOT NULL,
    PRIMARY KEY (source_key, queryid)
);
CREATE TABLE IF NOT EXISTS attempts (
    source_key TEXT NOT NULL,
    queryid TEXT NOT NULL,
    actor TEXT NOT NULL,
    reason TEXT NOT NULL,
    attempted_at TEXT NOT NULL,
    PRIMARY KEY (source_key, queryid, actor)
);
CREATE TABLE IF NOT EXISTS review_threads (
    review_id INTEGER PRIMARY KEY REFERENCES reviews (id) ON DELETE CASCADE,
    channel_id TEXT NOT NULL,
    thread_ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS review_index_summaries (
    review_id INTEGER NOT NULL REFERENCES reviews (id) ON DELETE CASCADE,
    rolname TEXT NOT NULL,
    queryid TEXT NOT NULL,
    summary TEXT NOT NULL,
    PRIMARY KEY (review_id, rolname, queryid)
);
CREATE TABLE IF NOT EXISTS announcements (
    review_id INTEGER NOT NULL REFERENCES reviews (id) ON DELETE CASCADE,
    queryid TEXT NOT NULL,
    pr_url TEXT NOT NULL,
    announced_at TEXT NOT NULL,
    PRIMARY KEY (review_id, queryid, pr_url)
);
"""


@dataclass
class SnapshotMeta:
    id: int
    taken_at: datetime
    stats_reset: datetime | None


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat() if value else None


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _dump_indexes(indexes: list[StoredIndex]) -> str:
    return json.dumps([vars(ix) for ix in indexes])


def _load_indexes(row: tuple | None) -> list[StoredIndex] | None:
    return None if row is None else [StoredIndex(**ix) for ix in json.loads(row[0])]


class StateStore:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    def save(self, snapshot: Snapshot, indexes: list[StoredIndex] | None = None) -> int:
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO snapshots (source_key, taken_at, stats_reset, server_version) VALUES (?, ?, ?, ?)",
                (snapshot.source_key, _iso(snapshot.taken_at), _iso(snapshot.stats_reset),
                 snapshot.server_version),
            )
            snapshot.id = cur.lastrowid
            self.conn.executemany(
                "INSERT OR REPLACE INTO snapshot_statements VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(snapshot.id, s.rolname, s.queryid, s.calls, s.total_exec_time, s.rows, s.shared_blks_hit,
                  s.shared_blks_read, s.read_time, _iso(s.stats_since), s.query) for s in snapshot.statements],
            )
            if indexes is not None:
                self.conn.execute("INSERT INTO snapshot_indexes VALUES (?, ?)",
                                  (snapshot.id, _dump_indexes(indexes)))
        return snapshot.id

    def list(self, source_key: str) -> list[SnapshotMeta]:
        rows = self.conn.execute(
            "SELECT id, taken_at, stats_reset FROM snapshots WHERE source_key = ? ORDER BY taken_at",
            (source_key,),
        ).fetchall()
        return [SnapshotMeta(r[0], _dt(r[1]), _dt(r[2])) for r in rows]

    def snapshot_indexes(self, snapshot_id: int) -> list[StoredIndex] | None:
        """The valid indexes when the snapshot was taken; None for a snapshot stored without its index list."""
        return _load_indexes(self.conn.execute("SELECT indexes FROM snapshot_indexes WHERE snapshot_id = ?",
                                               (snapshot_id,)).fetchone())

    def source_keys(self) -> list[str]:
        rows = self.conn.execute(
            "SELECT source_key FROM snapshots UNION SELECT source_key FROM reviews ORDER BY 1").fetchall()
        return [r[0] for r in rows]

    def load(self, snapshot_id: int) -> Snapshot:
        head = self.conn.execute(
            "SELECT source_key, taken_at, stats_reset, server_version FROM snapshots WHERE id = ?",
            (snapshot_id,),
        ).fetchone()
        rows = self.conn.execute(
            "SELECT rolname, queryid, calls, total_exec_time, rows, shared_blks_hit, shared_blks_read, "
            "read_time, query, stats_since FROM snapshot_statements WHERE snapshot_id = ?",
            (snapshot_id,),
        ).fetchall()
        statements = [StatementStat(*r[:9], stats_since=_dt(r[9])) for r in rows]
        return Snapshot(taken_at=_dt(head[1]), stats_reset=_dt(head[2]), statements=statements,
                        source_key=head[0], server_version=head[3] or 0, id=snapshot_id)

    def save_review(self, source_key: str, review: Review, writes: list[StoredWrite],
                    indexes: list[StoredIndex]) -> int:
        findings = [StoredFinding(f.rank, f.statement.rolname, f.statement.queryid, f.label, f.diagnosis,
                                  list(f.tables), f.candidate_index, f.share_pct, f.statement.calls_per_day,
                                  f.statement.mean_ms, f.statement.blocks_per_call, f.statement.rows_per_call)
                    for f in review.findings]
        return self.add_review(StoredReview(0, source_key, review.generated_at, review.period.start,
                                            review.period.end, findings, writes, indexes))

    def add_review(self, review: StoredReview) -> int:
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO reviews (source_key, generated_at, period_start, period_end) VALUES (?, ?, ?, ?)",
                (review.source_key, _iso(review.generated_at), _iso(review.period_start), _iso(review.period_end)),
            )
            review.id = cur.lastrowid
            self.conn.executemany(
                "INSERT INTO review_findings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(review.id, f.rank, f.rolname, f.queryid, f.label, f.rule, json.dumps(f.tables), f.candidate_index,
                  f.share_pct, f.calls_per_day, f.mean_ms, f.blocks_per_call, f.rows_per_call)
                 for f in review.findings],
            )
            self.conn.executemany(
                "INSERT OR REPLACE INTO review_writes VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(review.id, w.rolname, w.queryid, w.target, w.calls, w.total_exec_time, w.days)
                 for w in review.writes],
            )
            if review.indexes is not None:
                self.conn.execute("INSERT INTO review_indexes VALUES (?, ?)",
                                  (review.id, _dump_indexes(review.indexes)))
        return review.id

    def reviews(self, source_key: str | None = None) -> list[StoredReview]:
        """Stored reviews without their findings, oldest first."""
        where, args = ("WHERE source_key = ?", (source_key,)) if source_key is not None else ("", ())
        rows = self.conn.execute(
            f"SELECT id, source_key, generated_at, period_start, period_end FROM reviews {where} ORDER BY id", args,
        ).fetchall()
        out = [StoredReview(r[0], r[1], _dt(r[2]), _dt(r[3]), _dt(r[4])) for r in rows]
        out.sort(key=lambda r: (r.generated_at, r.id))
        return out

    def load_review(self, review_id: int) -> StoredReview:
        head = self.conn.execute(
            "SELECT id, source_key, generated_at, period_start, period_end FROM reviews WHERE id = ?", (review_id,),
        ).fetchone()
        review = StoredReview(head[0], head[1], _dt(head[2]), _dt(head[3]), _dt(head[4]))
        rows = self.conn.execute(
            "SELECT rank, rolname, queryid, label, rule, tables, candidate_index, share_pct, calls_per_day, mean_ms, "
            "blocks_per_call, rows_per_call FROM review_findings WHERE review_id = ? ORDER BY rank", (review_id,),
        ).fetchall()
        review.findings = [StoredFinding(*r[:5], json.loads(r[5]), *r[6:]) for r in rows]
        rows = self.conn.execute(
            "SELECT rolname, queryid, target, calls, total_exec_time, days FROM review_writes WHERE review_id = ?",
            (review_id,),
        ).fetchall()
        review.writes = [StoredWrite(*r) for r in rows]
        row = self.conn.execute("SELECT indexes FROM review_indexes WHERE review_id = ?", (review_id,)).fetchone()
        review.indexes = _load_indexes(row)
        return review

    def latest_review(self, source_key: str | None = None) -> StoredReview | None:
        stored = self.reviews(source_key)
        return self.load_review(stored[-1].id) if stored else None

    def save_awaiting(self, review_id: int, awaiting: dict[tuple[str, str], tuple[int, int]]) -> None:
        """The (rolname, queryid) whose applied index this review could not judge yet, each with the review that
        suggested the index and the number of latest consecutive reviews in which the statement did not run."""
        with self.conn:
            self.conn.executemany("INSERT OR REPLACE INTO review_awaiting VALUES (?, ?, ?, ?, ?)",
                                  [(review_id, *key, *value) for key, value in awaiting.items()])

    def awaiting(self, review_id: int) -> dict[tuple[str, str], tuple[int, int]]:
        rows = self.conn.execute("SELECT rolname, queryid, origin_id, idle_reviews FROM review_awaiting "
                                 "WHERE review_id = ? ORDER BY origin_id, rolname, queryid", (review_id,)).fetchall()
        return {(r[0], r[1]): (r[2], r[3]) for r in rows}

    def find_finding(self, source_name: str, finding: str) -> tuple[StoredReview, StoredFinding] | None:
        """A finding of the reviews of one source (`source_key` is `<source name>#<database>`): a rank in its latest
        review, or else the most recent finding with that queryid."""
        stored = [r for r in self.reviews() if r.source_key.startswith(source_name + "#")]
        if not stored:
            return None
        if finding.isdigit():
            latest = self.load_review(stored[-1].id)
            for f in latest.findings:
                if f.rank == int(finding):
                    return latest, f
        for meta in reversed(stored):
            review = self.load_review(meta.id)
            for f in review.findings:
                if f.queryid == finding:
                    return review, f
        return None

    def decisions(self, source_key: str) -> dict[str, Decision]:
        rows = self.conn.execute(
            "SELECT queryid, kind, reason, pr_url, decided_at FROM decisions WHERE source_key = ?", (source_key,),
        ).fetchall()
        return {r[0]: Decision(r[1], r[2], r[3], _dt(r[4])) for r in rows}

    def set_decision(self, source_key: str, queryid: str, decision: Decision) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO decisions VALUES (?, ?, ?, ?, ?, ?)",
                (source_key, queryid, decision.kind, decision.reason, decision.pr_url,
                 _iso(decision.decided_at or datetime.now(UTC))),
            )

    def clear_decision(self, source_key: str, queryid: str) -> bool:
        with self.conn:
            cur = self.conn.execute("DELETE FROM decisions WHERE source_key = ? AND queryid = ?",
                                    (source_key, queryid))
        return cur.rowcount > 0

    def attempts(self, source_key: str) -> dict[str, list[Attempt]]:
        """The automatic attempts recorded for each queryid, oldest first."""
        rows = self.conn.execute(
            "SELECT queryid, actor, reason, attempted_at FROM attempts WHERE source_key = ? "
            "ORDER BY attempted_at, actor", (source_key,),
        ).fetchall()
        out: dict[str, list[Attempt]] = {}
        for r in rows:
            out.setdefault(r[0], []).append(Attempt(r[1], r[2], _dt(r[3])))
        return out

    def set_attempt(self, source_key: str, queryid: str, attempt: Attempt) -> None:
        """Records the attempt, replacing the one the same actor recorded for the finding before."""
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO attempts VALUES (?, ?, ?, ?, ?)",
                (source_key, queryid, attempt.by, attempt.reason, _iso(attempt.attempted_at or datetime.now(UTC))),
            )

    def clear_attempts(self, source_key: str, queryid: str, by: str | None = None) -> int:
        """Removes the finding's attempts, or only those of `by`; returns how many were removed."""
        sql, args = "DELETE FROM attempts WHERE source_key = ? AND queryid = ?", [source_key, queryid]
        if by is not None:
            sql, args = sql + " AND actor = ?", [*args, by]
        with self.conn:
            cur = self.conn.execute(sql, args)
        return cur.rowcount

    def save_index_summaries(self, review: Review) -> None:
        with self.conn:
            self.conn.executemany(
                "INSERT OR REPLACE INTO review_index_summaries VALUES (?, ?, ?, ?)",
                [(review.stored_id, f.statement.rolname, f.statement.queryid, text)
                 for f in review.findings if (text := finding_summary(f))],
            )

    def index_summary(self, review_id: int, finding: StoredFinding) -> str:
        row = self.conn.execute(
            "SELECT summary FROM review_index_summaries WHERE review_id = ? AND rolname = ? AND queryid = ?",
            (review_id, finding.rolname, finding.queryid),
        ).fetchone()
        return row[0] if row else ""

    def save_thread(self, review_id: int, channel_id: str, thread_ts: str) -> None:
        """Where the review's Slack summary was posted, so later replies can go into its thread."""
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO review_threads VALUES (?, ?, ?)",
                              (review_id, channel_id, thread_ts))

    def thread(self, review_id: int) -> tuple[str, str] | None:
        row = self.conn.execute("SELECT channel_id, thread_ts FROM review_threads WHERE review_id = ?",
                                (review_id,)).fetchone()
        return None if row is None else (row[0], row[1])

    def announced(self, review_id: int, queryid: str, pr_url: str) -> bool:
        row = self.conn.execute("SELECT 1 FROM announcements WHERE review_id = ? AND queryid = ? AND pr_url = ?",
                                (review_id, queryid, pr_url)).fetchone()
        return row is not None

    def save_announcement(self, review_id: int, queryid: str, pr_url: str) -> None:
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO announcements VALUES (?, ?, ?, ?)",
                              (review_id, queryid, pr_url, _iso(datetime.now(UTC))))


def pick_previous_review(candidates: list[StoredReview], period_start: datetime, now: datetime,
                         tolerance: timedelta) -> StoredReview | None:
    """The latest stored review made no later than the start of the current period (plus `tolerance`), so its
    numbers and the current period's do not overlap."""
    usable = [r for r in candidates if r.generated_at <= period_start + tolerance and r.generated_at < now]
    return max(usable, key=lambda r: (r.generated_at, r.id), default=None)


def pick_baseline(candidates: list[SnapshotMeta], now: datetime, period_days: float,
                  stats_reset: datetime | None = None) -> SnapshotMeta | None:
    """Pick the stored snapshot closest to `period_days` before `now` (0.5x to 2x the period)."""
    target = timedelta(days=period_days)
    best, best_gap = None, None
    for meta in candidates:
        age = now - meta.taken_at
        if not (target * 0.5 <= age <= target * 2):
            continue
        if stats_reset and meta.taken_at < stats_reset:
            continue
        gap = abs(age - target)
        if best_gap is None or gap < best_gap:
            best, best_gap = meta, gap
    return best


def pick_previous(candidates: list[SnapshotMeta], now: datetime, min_age: timedelta,
                  stats_reset: datetime | None = None) -> SnapshotMeta | None:
    """The most recent snapshot at least `min_age` old and not older than the statistics reset."""
    usable = [m for m in candidates if now - m.taken_at >= min_age
              and not (stats_reset and m.taken_at < stats_reset)]
    return max(usable, key=lambda m: m.taken_at, default=None)


def compute_period(current: Snapshot, baseline: Snapshot | None, *, fallback_start: datetime | None = None,
                   reason: str = "") -> Period:
    now = current.taken_at
    if baseline is None:
        start = current.stats_reset or fallback_start or now
        statements = [_period(s, None, _window(now, start, s.stats_since)) for s in current.statements]
        return Period(statements, start, now, first_run=True, reason=reason)
    base = {s.key: s for s in baseline.statements}
    statements = []
    for s in current.statements:
        prev = base.get(s.key)
        recreated = bool(prev and s.stats_since and s.stats_since > baseline.taken_at)
        if prev is None or recreated or s.calls < prev.calls or s.total_exec_time < prev.total_exec_time:
            prev = None
            days = _window(now, baseline.taken_at, s.stats_since)
        else:
            days = _window(now, baseline.taken_at, None)
        statements.append(_period(s, prev, days))
    return Period(statements, baseline.taken_at, now, first_run=False)


def _window(now: datetime, start: datetime, stats_since: datetime | None) -> float:
    if stats_since and stats_since > start:
        start = stats_since
    return max((now - start).total_seconds() / 86400, 1e-6)


def _period(cur: StatementStat, prev: StatementStat | None, days: float) -> PeriodStatement:
    def d(attr: str):
        return getattr(cur, attr) - (getattr(prev, attr) if prev else 0)

    return PeriodStatement(
        rolname=cur.rolname, queryid=cur.queryid, calls=d("calls"), total_exec_time=d("total_exec_time"),
        rows=max(0, d("rows")), shared_blks_hit=max(0, d("shared_blks_hit")),
        shared_blks_read=max(0, d("shared_blks_read")), read_time=max(0.0, d("read_time")),
        query=cur.query, days=days,
    )
