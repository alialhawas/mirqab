from collections import defaultdict
from datetime import datetime, timedelta

from mirqab.config import ReviewSettings
from mirqab.models import (
    USAGE_LOWER_BOUND,
    USAGE_SINCE_RESET,
    USAGE_UNKNOWN,
    DuplicateIndex,
    ForeignKeyInfo,
    Hygiene,
    IndexInfo,
    MissingFkIndex,
    TableInfo,
    UnusedIndex,
    UsageWindow,
    VacuumStatus,
)

UNUSED_CAUTION = ("A low scan count means rarely read, not never read: search the application code for "
                  "queries on this column before dropping. Usage on a read replica is not counted here.")


def usage_window(indexes: list[IndexInfo], db_stats_reset: datetime | None, now: datetime,
                 has_last_idx_scan: bool) -> UsageWindow:
    """How long pg_stat_user_indexes has counted: since the database's statistics reset, or (16+, never reset) at
    least since the oldest recorded last_idx_scan. pg_stat_statements has its own reset and does not bound this."""
    if db_stats_reset is not None:
        return UsageWindow(USAGE_SINCE_RESET, db_stats_reset, max(0.0, (now - db_stats_reset).total_seconds() / 86400))
    scans = [ix.last_idx_scan for ix in indexes if ix.last_idx_scan is not None] if has_last_idx_scan else []
    if scans:
        oldest = min(scans)
        return UsageWindow(USAGE_LOWER_BOUND, oldest, max(0.0, (now - oldest).total_seconds() / 86400))
    return UsageWindow(USAGE_UNKNOWN)


def covers(index: IndexInfo, columns: list[str]) -> bool:
    n = len(columns)
    if not n or index.predicate or not index.is_valid or len(index.columns) < n:
        return False
    return set(index.columns[:n]) == set(columns) and "(expression)" not in index.columns[:n]


def mark_fk_covering(indexes: list[IndexInfo], fks: list[ForeignKeyInfo]) -> None:
    by_table: dict[int, list[ForeignKeyInfo]] = defaultdict(list)
    for fk in fks:
        by_table[fk.table_id].append(fk)
    for index in indexes:
        index.covers_fk = any(covers(index, fk.columns) for fk in by_table.get(index.table_id, []))


def unused_indexes(indexes: list[IndexInfo], tables: dict[int, TableInfo], settings: ReviewSettings,
                   now: datetime, has_last_idx_scan: bool) -> list[UnusedIndex]:
    min_bytes = settings.unused_index_min_mb * 1024 * 1024
    cutoff = now - timedelta(days=settings.unused_index_days)
    out = []
    for ix in indexes:
        if ix.is_unique or ix.is_primary or ix.backs_constraint or ix.covers_fk or not ix.is_valid:
            continue
        if ix.bytes < min_bytes:
            continue
        stale = ix.idx_scan == 0 or (has_last_idx_scan and ix.last_idx_scan is not None
                                     and ix.last_idx_scan < cutoff)
        if not stale:
            continue
        table = tables.get(ix.table_id)
        out.append(UnusedIndex(ix, table.writes if table else 0))
    out.sort(key=lambda u: u.index.bytes, reverse=True)
    return out


def duplicate_indexes(indexes: list[IndexInfo]) -> list[DuplicateIndex]:
    by_table: dict[int, list[IndexInfo]] = defaultdict(list)
    for ix in indexes:
        if ix.is_valid and not ix.has_expressions:
            by_table[ix.table_id].append(ix)
    out: list[DuplicateIndex] = []
    seen: set[int] = set()
    for group in by_table.values():
        group.sort(key=lambda i: (len(i.columns), i.name))
        for a in group:
            if a.is_unique or a.is_primary or a.backs_constraint or a.index_id in seen \
                    or " INCLUDE (" in a.definition:
                continue
            for b in group:
                if b is a or b.index_id in seen:
                    continue
                if a.method != b.method or (a.predicate or "") != (b.predicate or ""):
                    continue
                n = len(a.columns)
                if n == 0 or len(b.columns) < n or b.columns[:n] != a.columns:
                    continue
                if any(x[:n] != y[:n] for x, y in ((a.opclasses, b.opclasses), (a.sort_options, b.sort_options),
                                                   (a.collations, b.collations))):
                    continue
                if len(b.columns) == n and (b.index_id > a.index_id) and not (b.is_unique or b.backs_constraint):
                    continue
                out.append(DuplicateIndex(redundant=a, covered_by=b))
                seen.add(a.index_id)
                break
    out.sort(key=lambda d: d.redundant.bytes, reverse=True)
    return out


def invalid_indexes(indexes: list[IndexInfo]) -> list[IndexInfo]:
    return [ix for ix in indexes if not ix.is_valid]


def fks_without_index(fks: list[ForeignKeyInfo], indexes: list[IndexInfo], tables: dict[int, TableInfo],
                      settings: ReviewSettings) -> list[MissingFkIndex]:
    by_table: dict[int, list[IndexInfo]] = defaultdict(list)
    for ix in indexes:
        by_table[ix.table_id].append(ix)
    out = []
    for fk in fks:
        table = tables.get(fk.table_id)
        if table is None or table.reltuples < settings.big_table_rows:
            continue
        if not any(covers(ix, fk.columns) for ix in by_table.get(fk.table_id, [])):
            out.append(MissingFkIndex(fk, table.reltuples))
    out.sort(key=lambda m: m.reltuples, reverse=True)
    return out


DEAD_ROWS_MIN = 100_000
DEAD_ROWS_SHARE = 0.2


def dead_rows_threshold(t: TableInfo) -> float:
    """The dead rows at which a table is flagged: at least DEAD_ROWS_MIN and DEAD_ROWS_SHARE of its live rows."""
    return max(DEAD_ROWS_MIN, DEAD_ROWS_SHARE * max(t.n_live_tup, 1))


def vacuum_status(tables: list[TableInfo], settings: ReviewSettings) -> list[VacuumStatus]:
    out = []
    for t in tables:
        reasons = []
        threshold = dead_rows_threshold(t)
        if t.n_dead_tup >= threshold:
            reasons.append(f"{t.n_dead_tup:,} dead rows ({t.dead_ratio:.0%} of live rows)")
        visible = t.all_visible_ratio
        if visible is not None and visible < 0.5 and t.reltuples >= settings.big_table_rows:
            reasons.append(f"only {visible:.0%} of pages are all-visible (index-only scans must visit the table)")
        out.append(VacuumStatus(t, bool(reasons), "; ".join(reasons), threshold))
    return out


def build_hygiene(indexes: list[IndexInfo], tables: list[TableInfo], fks: list[ForeignKeyInfo],
                  settings: ReviewSettings, now: datetime, has_last_idx_scan: bool,
                  referenced_tables: list[TableInfo], db_stats_reset: datetime | None = None) -> Hygiene:
    mark_fk_covering(indexes, fks)
    by_id = {t.relid: t for t in tables}
    window = usage_window(indexes, db_stats_reset, now, has_last_idx_scan)
    window.required_days = settings.unused_index_days
    return Hygiene(
        usage_window=window,
        unused=unused_indexes(indexes, by_id, settings, now, has_last_idx_scan),
        duplicates=duplicate_indexes(indexes),
        invalid=invalid_indexes(indexes),
        fk_missing=fks_without_index(fks, indexes, by_id, settings),
        vacuum=vacuum_status(referenced_tables, settings),
    )
