import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from mirqab.models import Period, PeriodStatement, Snapshot, StatementStat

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


class StateStore:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    def save(self, snapshot: Snapshot) -> int:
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
        return snapshot.id

    def list(self, source_key: str) -> list[SnapshotMeta]:
        rows = self.conn.execute(
            "SELECT id, taken_at, stats_reset FROM snapshots WHERE source_key = ? ORDER BY taken_at",
            (source_key,),
        ).fetchall()
        return [SnapshotMeta(r[0], _dt(r[1]), _dt(r[2])) for r in rows]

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
