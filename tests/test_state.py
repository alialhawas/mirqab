import json
from datetime import UTC, datetime, timedelta

from mirqab.models import Snapshot, StatementStat, StoredIndex, StoredReview
from mirqab.state import SnapshotMeta, StateStore, compute_period, pick_baseline, pick_previous

T0 = datetime(2026, 11, 1, tzinfo=UTC)


def stat(qid, calls, total, role="app", since=None, query="SELECT 1"):
    return StatementStat(role, qid, calls, total, calls, calls * 10, calls, total * 0.1, query, since)


def snap(taken_at, stmts, reset=None):
    return Snapshot(taken_at=taken_at, stats_reset=reset, statements=stmts, source_key="k")


def test_delta_between_two_snapshots():
    base = snap(T0, [stat("1", 1000, 5000.0), stat("2", 10, 10.0)])
    cur = snap(T0 + timedelta(days=14), [stat("1", 15_000, 75_000.0), stat("2", 10, 10.0)])
    period = compute_period(cur, base)
    by_id = {s.queryid: s for s in period.statements}
    assert not period.first_run
    assert by_id["1"].calls == 14_000
    assert by_id["1"].total_exec_time == 70_000.0
    assert by_id["1"].calls_per_day == 1000
    assert by_id["1"].shared_blks_hit == 140_000
    assert by_id["2"].calls == 0
    assert period.days == 14


def test_first_run_uses_totals_since_reset():
    reset = T0 - timedelta(days=3)
    cur = snap(T0, [stat("1", 3000, 300.0)], reset=reset)
    period = compute_period(cur, None, reason="first run")
    assert period.first_run
    assert period.start == reset
    assert period.statements[0].calls == 3000
    assert round(period.statements[0].calls_per_day) == 1000


def test_counters_going_backwards_use_zero_baseline():
    base = snap(T0, [stat("1", 50_000, 9_000.0)])
    cur = snap(T0 + timedelta(days=14), [stat("1", 700, 70.0)])
    s = compute_period(cur, base).statements[0]
    assert s.calls == 700
    assert s.total_exec_time == 70.0


def test_statement_recreated_after_baseline_uses_zero_baseline_and_its_own_window():
    base = snap(T0, [stat("1", 100, 100.0)])
    since = T0 + timedelta(days=7)
    cur = snap(T0 + timedelta(days=14), [stat("1", 700, 700.0, since=since)])
    s = compute_period(cur, base).statements[0]
    assert s.calls == 700
    assert s.days == 7


def test_new_statement_has_zero_baseline():
    base = snap(T0, [stat("1", 100, 100.0)])
    cur = snap(T0 + timedelta(days=14), [stat("1", 200, 200.0), stat("9", 42, 4.2)])
    by_id = {s.queryid: s for s in compute_period(cur, base).statements}
    assert by_id["9"].calls == 42


def test_pick_closest_baseline_within_half_to_double_period():
    now = T0 + timedelta(days=30)
    metas = [SnapshotMeta(i, now - timedelta(days=d), None) for i, d in enumerate([1, 6, 13, 16, 27, 40])]
    best = pick_baseline(metas, now, 14)
    assert best.id == 2
    assert pick_baseline([metas[0], metas[5]], now, 14) is None
    assert pick_baseline([metas[1]], now, 14) is None
    assert pick_baseline([metas[4]], now, 14).id == 4


def test_pick_baseline_ignores_snapshots_before_a_reset():
    now = T0 + timedelta(days=30)
    metas = [SnapshotMeta(1, now - timedelta(days=14), None)]
    assert pick_baseline(metas, now, 14, stats_reset=now - timedelta(days=5)) is None


def test_store_round_trip(tmp_path):
    store = StateStore(tmp_path / "s" / "state.db")
    sid = store.save(snap(T0, [stat("1", 5, 1.5, since=T0)], reset=T0 - timedelta(days=1)))
    loaded = store.load(sid)
    assert loaded.statements[0].calls == 5
    assert loaded.statements[0].stats_since == T0
    assert loaded.stats_reset == T0 - timedelta(days=1)
    assert [m.id for m in store.list("k")] == [sid]
    assert store.list("other") == []


def test_pick_previous_takes_the_latest_reading_old_enough_and_after_the_reset():
    now = T0 + timedelta(days=2)
    metas = [SnapshotMeta(i, now - age, None) for i, age in
             enumerate([timedelta(days=1), timedelta(hours=1), timedelta(minutes=31), timedelta(minutes=10)])]
    gap = timedelta(minutes=30)
    assert pick_previous(metas, now, gap).id == 2
    assert pick_previous(metas[3:], now, gap) is None
    assert pick_previous(metas[:2], now, gap, stats_reset=now - timedelta(hours=2)).id == 1
    assert pick_previous(metas[:1], now, gap, stats_reset=now - timedelta(hours=2)) is None


def test_index_lists_round_trip_and_ones_stored_before_uniqueness_was_kept_still_load():
    store = StateStore(":memory:")
    unique = StoredIndex("public", "orders", "uq", "btree", ["ref"], "", False, ["text_ops"], [], True, True, [1])
    listed, unlisted = store.save(snap(T0, []), [unique]), store.save(snap(T0, []))
    assert store.snapshot_indexes(listed) == [unique] and store.snapshot_indexes(unlisted) is None
    review_id = store.add_review(StoredReview(0, "k", T0, T0 - timedelta(days=14), T0, indexes=[unique]))
    assert store.load_review(review_id).indexes == [unique]
    old = {k: v for k, v in vars(unique).items() if k not in ("is_unique", "backs_constraint", "sort_options")}
    store.conn.execute("UPDATE review_indexes SET indexes = ?", (json.dumps([old]),))
    (loaded,) = store.load_review(review_id).indexes
    assert loaded.name == "uq" and loaded.sort_options == []
    assert (loaded.is_unique, loaded.backs_constraint) == (False, False)
