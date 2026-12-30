from datetime import UTC, datetime, timedelta

from mirqab import collect, fmt, hide_check, measure, projection
from mirqab import followups as F
from mirqab import hypothetical as H
from mirqab.analyze import indexes as hygiene_rules
from mirqab.analyze import statements as S
from mirqab.analyze.plans import SCAN_TYPES, build_tree, index_conditions, parse_condition, plan_shape
from mirqab.analyze.sqltext import analyze_sql, bare_name
from mirqab.config import Config, ReviewSettings
from mirqab.models import (
    Followup,
    InactiveStatement,
    IndexInfo,
    ProductionFacts,
    Review,
    ServerInfo,
    Snapshot,
    StatementStat,
    StoredIndex,
    StoredReview,
    TableFact,
)
from mirqab.sources.base import Source, SourceError
from mirqab.state import SnapshotMeta, StateStore, compute_period, pick_baseline, pick_previous, pick_previous_review

SNAPSHOT_MATCH_S = 60

PSS_HELP = ("pg_stat_statements is not installed in this database. Enable it: add pg_stat_statements to "
            "shared_preload_libraries (managed services: the parameter group / server flags), restart, "
            "then run CREATE EXTENSION pg_stat_statements; in this database.")


def take_snapshot(source: Source, info: ServerInfo, store: StateStore,
                  now: datetime | None = None, indexes: list[IndexInfo] | None = None) -> tuple[Snapshot, int]:
    """The index list is read before the counters, so everything counted after the snapshot ran with those indexes."""
    if indexes is None:
        try:
            indexes = collect.indexes(source, info)
        except SourceError:
            indexes = None
    stmts, hidden = collect.statements(source, info)
    snap = Snapshot(taken_at=now or info.now or datetime.now(UTC), stats_reset=info.stats_reset,
                    statements=stmts, source_key=source_key(source, info), server_version=info.version_num)
    store.save(snap, None if indexes is None else F.stored_indexes(indexes))
    return snap, hidden


def source_key(source: Source, info: ServerInfo) -> str:
    return f"{source.name}#{info.database}"


def build_review(source: Source, cfg: Config, store: StateStore, *, period_days: int | None = None,
                 now: datetime | None = None, remember: bool = True, hypothetical: bool | None = None) -> Review:
    """remember: store the review's findings so the next review can follow them up (off for a dry run).
    hypothetical: None follows `[review] hypothetical_indexes`, False turns hypopg off, True uses it when installed."""
    settings: ReviewSettings = cfg.review
    period_days = period_days or settings.period_days
    info = collect.server_info(source)
    review = Review(database=info.database, source_name=source.name, server_version=info.version,
                    generated_at=now or info.now or datetime.now(UTC), period=None,
                    min_calls=settings.min_calls, min_share_pct=settings.min_time_share_pct)
    if not info.has_pss:
        review.stopped = PSS_HELP
        return review
    index_list = collect.indexes(source, info)
    try:
        snap, hidden = take_snapshot(source, info, store, now=review.generated_at, indexes=index_list)
    except SourceError as exc:
        if "shared_preload_libraries" in str(exc):
            review.stopped = f"{exc}. {PSS_HELP}"
            return review
        raise
    if hidden:
        review.notes.append(f"{hidden} statement entries show <insufficient privilege>: the reader role needs "
                            "pg_read_all_stats (or pg_monitor) to see other roles' query text.")
    if not info.track_io_timing:
        review.notes.append("track_io_timing is off, so disk time is not tracked.")

    candidates = [m for m in store.list(snap.source_key) if m.id != snap.id]
    meta = pick_baseline(candidates, snap.taken_at, period_days, stats_reset=info.stats_reset)
    baseline = store.load(meta.id) if meta else None
    reason = ""
    if baseline is None:
        days = (snap.taken_at - info.stats_reset).total_seconds() / 86400 if info.stats_reset else 0
        older = [m for m in candidates if info.stats_reset and m.taken_at < info.stats_reset]
        prefix = "no snapshot since the statement statistics were last reset" if older else "first run"
        reason = (f"{prefix}: figures cover {fmt.duration(days)} since the statement statistics (pg_stat_statements) "
                  "were last reset")
    period = compute_period(snap, baseline, reason=reason)
    review.period = period
    if reason:
        review.notes.insert(0, f"{reason} ({fmt.day(info.stats_reset)}, from {info.stats_reset_source or 'unknown'})")

    review.roles = S.preselect_roles(S.role_overview(period.statements, settings.min_calls))
    if settings.app_roles:
        app_roles = list(settings.app_roles)
    else:
        app_roles = [r.rolname for r in review.roles if r.preselected]
        review.roles_auto_selected = True
    review.app_roles = app_roles
    review.ignored_roles = {
        r.rolname: ("this tool's reader role" if r.rolname == info.reader
                    else r.reason or "not listed in app_roles")
        for r in review.roles if r.rolname not in app_roles
    }

    review.other_users = S.other_users(period.statements, review.roles, app_roles, info.reader)
    expected: dict[tuple[str, str], float] = {}
    if baseline is None:
        prev_meta = pick_previous(candidates, snap.taken_at, timedelta(minutes=S.INACTIVE_MIN_GAP_MINUTES),
                                  stats_reset=info.stats_reset)
        if prev_meta is None:
            review.inactive_unchecked = True
            review.notes.append(S.FIRST_RUN_NOTE)
        else:
            gap_days = (snap.taken_at - prev_meta.taken_at).total_seconds() / 86400
            review.previous_reading = prev_meta.taken_at
            expected = S.inactive_statements(period.statements, store.load(prev_meta.id).statements, gap_days)
    scope = S.select_scope(period.statements, settings, app_roles, frozenset(expected))
    review.scope_statements = len(scope.statements)
    review.scope_total_ms = scope.total_ms

    table_list = collect.tables(source)
    fk_list = collect.foreign_keys(source)
    tindex = S.TableIndex(table_list)
    index_by_name = {(ix.schema, ix.name): ix for ix in index_list}
    index_counts: dict[int, int] = {}
    indexes_by_table: dict[int, list[IndexInfo]] = {}
    for ix in index_list:
        index_counts[ix.table_id] = index_counts.get(ix.table_id, 0) + 1
        indexes_by_table.setdefault(ix.table_id, []).append(ix)

    def share_of(stmt) -> float:
        return 100 * stmt.total_exec_time / scope.total_ms if scope.total_ms else 0.0

    review.inactive = [InactiveStatement(S.statement_label(s.query), share_of(s), s.calls, s.days,
                                         expected[(s.rolname, s.queryid)]) for s in scope.stopped]

    app_statements = [s for s in period.statements if s.rolname in set(app_roles)]
    referenced = []
    plan_failures = 0
    column_types = {}
    if scope.candidates:
        names = [t for s in scope.candidates for t in analyze_sql(s.query).tables]
        if collect.uses_generic_plan(source, info):
            try:
                column_types = collect.columns(source, names)
            except SourceError:
                column_types = {}
        else:
            column_types = collect.columns(source, names)
    planned = [(stmt, collect.plan_statement(source, info, stmt.query, column_types, stmt.rows_per_call))
               for stmt in scope.candidates]
    planner_stats = _planner_stats(source, [plan for _, plan in planned], review)
    by_table: dict[str, list[IndexInfo]] = {}
    for ix in index_list:
        by_table.setdefault(ix.table_name, []).append(ix)
    facts = ProductionFacts(dict(tindex.by_name_first()), planner_stats.columns, by_table)
    for rank, (stmt, plan) in enumerate(planned, start=1):
        if plan.plan is None:
            plan_failures += 1
        kind = analyze_sql(stmt.query).kind
        diag = S.diagnose(stmt, kind, plan, tindex, settings, index_by_name, column_types, planner_stats)
        flags = S.secondary_flags(stmt, diag.code, info.track_io_timing)
        finding = S.make_finding(rank, stmt, diag, share_of(stmt), flags, _plan_note(plan))
        finding.facts = _facts_of(stmt.query, plan.plan, facts, tindex)
        finding.generic_plan = plan.plan
        if plan.plan is not None:
            finding.plan_shape = plan_shape(build_tree(plan.plan))
            finding.plan_cost = float(plan.plan.get("Total Cost") or 0.0)
        if diag.candidate_index and diag.candidate_table:
            table = tindex.qualified(diag.candidate_table)
            if table is not None:
                finding.consequences = S.build_consequences(table, index_counts.get(table.relid, 0), stmt,
                                                            scope, app_statements, share_of)
        if finding.statistics is not None and (table := tindex.qualified(finding.statistics.qualified)) is not None:
            touched = S.build_consequences(table, index_counts.get(table.relid, 0), stmt, scope, app_statements,
                                           share_of)
            finding.statistics.readers = len(touched.readers) + len(touched.writers)
        meant = [t for name in finding.tables for t in tindex.scanned(name, stmt.query)]
        for t in (t for i, t in enumerate(meant) if t not in meant[:i]):
            finding.table_facts.append(TableFact(t.qualified, t.reltuples, t.total_bytes,
                                                 [describe_index(ix) for ix in indexes_by_table.get(t.relid, [])]))
            if t not in referenced:
                referenced.append(t)
        review.findings.append(finding)
    if scope.candidates and not collect.uses_generic_plan(source, info):
        why = (f"PostgreSQL {info.version} has no EXPLAIN GENERIC_PLAN" if not info.supports_generic_plan
               else "this source cannot send $n parameters")
        review.notes.append(f"Plans use placeholder values ({why}): each $n is replaced by a typed "
                            "value the planner treats like a parameter.")
    if plan_failures:
        review.notes.append(f"{plan_failures} of {len(scope.candidates)} findings have no plan; "
                            "see each finding for the reason.")
    H.run(review, source, info, column_types,
          enabled=settings.hypothetical_enabled() if hypothetical is None else hypothetical,
          off_note=H.OFF_RUN if hypothetical is False else H.OFF_CONFIG)
    review.hygiene = hygiene_rules.build_hygiene(index_list, table_list, fk_list, settings,
                                                 review.generated_at, info.has_last_idx_scan, referenced,
                                                 info.db_stats_reset)
    active = [s for s in scope.statements if (s.rolname, s.queryid) not in scope.inactive]
    hide_check.run(review, source, info, active, {t.relid: t for t in table_list}, indexes_by_table, column_types)
    H.suggest(review, info)
    measure.run(review, source, settings, column_types)
    projection.apply(review)
    writes = F.write_statements(scope.statements, scope.inactive)
    indexes = F.stored_indexes(index_list)
    decisions = store.decisions(snap.source_key)
    attempts = store.attempts(snap.source_key)
    for f in review.findings:
        f.decision = decisions.get(f.statement.queryid)
        f.attempts = attempts.get(f.statement.queryid, [])
    previous = pick_previous_review(store.reviews(snap.source_key), period.start, review.generated_at,
                                    F.PREVIOUS_REVIEW_TOLERANCE)
    if previous is not None:
        review.previous_review = store.load_review(previous.id)
        review.reset_since_previous = F.stats_reset_since(review.previous_review, period, info.stats_reset,
                                                          info.postmaster_start)
        statements, since = period.statements, period.start
        if period.start < review.previous_review.period_end:
            at = _snapshot_at(store, candidates, review.previous_review.period_end, snap.stats_reset)
            if at is not None:
                statements, since = compute_period(snap, at).statements, at.taken_at
                review.followup_since = at.taken_at
        window_of = _index_window_finder(store, snap, info, candidates,
                                         {(s.rolname, s.queryid) for s in scope.statements}, scope.inactive)

        def follow(earlier: StoredReview) -> list[Followup]:
            return F.follow_up(earlier, decisions, statements, frozenset(expected), indexes, writes,
                               review.reset_since_previous, since, window_of)

        awaiting = store.awaiting(previous.id)
        origins = {key: origin_id for key, (origin_id, _) in awaiting.items()}
        carried = []
        for origin_id in dict.fromkeys(origins.values()):
            origin = store.load_review(origin_id)
            origin.findings = [f for f in origin.findings if origins.get((f.rolname, f.queryid)) == origin_id]
            carried += follow(origin)
        review.followups = F.with_carried(follow(review.previous_review), carried)
        ranks = {(f.statement.rolname, f.statement.queryid): f.rank for f in review.findings}
        for fu in review.followups:
            fu.current_rank = ranks.get((fu.rolname, fu.queryid))
        earlier = {(f.rolname, f.queryid) for f in review.previous_review.findings}
        for f in review.findings:
            f.new = (f.statement.rolname, f.statement.queryid) not in earlier
    if remember:
        review.stored_id = store.save_review(snap.source_key, review, writes, indexes)
        if previous is not None:
            carried_over = {key: awaiting[key] for fu in review.followups
                            if fu.previous_review_at != previous.generated_at
                            and (key := (fu.rolname, fu.queryid)) in awaiting}
            idle = F.awaiting_verdict(review.followups, {key: n for key, (_, n) in carried_over.items()})
            store.save_awaiting(review.stored_id, {key: (carried_over.get(key, (previous.id, 0))[0], n)
                                                   for key, n in idle.items()})
    return review


def _index_window_finder(store: StateStore, snap: Snapshot, info: ServerInfo, candidates: list[SnapshotMeta],
                         reviewed: set[tuple[str, str]], inactive: frozenset[tuple[str, str]]) -> F.IndexWindowFinder:
    """Finds the longest period up to `snap` in which every stored snapshot lists an index equivalent to a candidate.
    A period cannot reach back past a statistics reset; when the index was there before the reset, it starts at it."""
    lists: dict[int, list[StoredIndex] | None] = {}

    def find(candidate) -> F.IndexWindow | None:
        first, at_reset = None, False
        for meta in reversed(candidates):
            if meta.id not in lists:
                lists[meta.id] = store.snapshot_indexes(meta.id)
            if F.equivalent_index(lists[meta.id] or [], candidate) is None:
                break
            if snap.stats_reset and meta.taken_at < snap.stats_reset:
                at_reset = info.stats_reset_source == "pg_stat_statements_info.stats_reset"
                break
            first = meta
        if first is None and not at_reset:
            return None
        period = compute_period(snap, None if at_reset else store.load(first.id))
        writes = F.write_statements([s for s in period.statements if (s.rolname, s.queryid) in reviewed], inactive)
        return F.IndexWindow(period.start, period.statements, writes)

    return find


def _snapshot_at(store: StateStore, candidates: list, at: datetime, stats_reset: datetime | None) -> Snapshot | None:
    """The stored snapshot taken when the previous review's period ended, counting from the same pg_stat_statements
    reset as the current one."""
    for meta in candidates:
        if abs((meta.taken_at - at).total_seconds()) <= SNAPSHOT_MATCH_S and meta.stats_reset == stats_reset:
            return store.load(meta.id)
    return None


def _facts_of(query: str, plan: dict | None, facts: ProductionFacts, tables: S.TableIndex) -> ProductionFacts:
    """`facts` for one statement: a table name that exists in several schemas means the one the statement reads, or
    nothing when it does not say which."""
    names = {bare_name(t) for t in analyze_sql(query).tables}
    if plan is not None:
        names |= {node.relation for node in build_tree(plan).walk() if node.relation}
    shared = {name: tables.scanned(name, query) for name in names if len(tables.matching(name)) > 1}
    if not shared:
        return facts
    read = {name: found[0] for name, found in shared.items() if len(found) == 1}
    schemas = {name: t.schema for name, t in read.items()}
    columns = {key: stat for key, stat in facts.columns.items()
               if key[0] not in shared or stat.schema == schemas.get(key[0])}
    indexes = {name: [ix for ix in found if name not in shared or ix.schema == schemas.get(name)]
               for name, found in (facts.indexes or {}).items()}
    return ProductionFacts({**facts.tables, **read}, columns, indexes)


def _planner_stats(source: Source, plans: list, review: Review) -> S.PlannerStats:
    """pg_stats for the columns the plans' scans compare in their conditions, and the extended statistics on those
    tables. The most common values are read only for the columns of constant conditions (a partial-index condition
    can hold them)."""
    wanted: dict[str, set[str]] = {}
    values: set[str] = set()
    for plan in plans:
        if plan.plan is None:
            continue
        for node in build_tree(plan.plan).walk():
            if node.type in SCAN_TYPES and node.relation:
                columns = wanted.setdefault(node.relation, set())
                columns.update(S.equality_columns(node))
                alias = node.data.get("Alias")
                texts = index_conditions(node) + ([node.data["Filter"]] if node.data.get("Filter") else [])
                for text in texts:
                    cond = parse_condition(text, alias, node.relation)
                    columns.update(cond.columns)
                    values.update(cond.constant_columns)
    wanted = {table: columns for table, columns in wanted.items() if columns}
    if not wanted:
        return S.PlannerStats(extended=[])
    try:
        return S.PlannerStats(collect.column_stats(source, wanted, values),
                              collect.extended_stats(source, list(wanted)))
    except SourceError as exc:
        review.notes.append(f"Could not read the planner statistics of the findings' tables ({exc}); statistics "
                            "candidates are left out.")
        return S.PlannerStats()


def describe_index(ix: IndexInfo) -> str:
    text = f"{ix.name} ({', '.join(ix.columns)})"
    if ix.is_primary:
        text += " primary key"
    elif ix.is_unique:
        text += " unique"
    if ix.method != "btree":
        text += f" {ix.method}"
    if ix.predicate:
        text += f" where {ix.predicate}"
    if not ix.is_valid:
        text += " invalid"
    return text


def _plan_note(plan) -> str:
    if plan.plan is None:
        return f"plan not available: {plan.error}" if plan.error else ""
    return f"{plan.method} {plan.note}".strip() if plan.note else plan.method


def statements_for_overview(source: Source, info: ServerInfo) -> list[StatementStat]:
    stmts, _ = collect.statements(source, info)
    return stmts
