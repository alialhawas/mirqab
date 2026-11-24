from datetime import timedelta

import pytest
from fakes import DAYS, NOW, FakeSource, demo_explains, demo_responses, demo_statements

from mirqab.analyze import statements as S
from mirqab.config import Config
from mirqab.pipeline import build_review
from mirqab.report_markdown import render_markdown
from mirqab.report_slack import render_slack
from mirqab.state import StateStore

RESET = NOW - timedelta(days=DAYS)
ORDERS_SEQ, STAGES_UPDATE, PRESENCE_READ = "103", "102", "108"
CFG = Config(source_type="postgres", postgres_dsn="postgresql://u:x@db/app")


def source(now, *, unchanged=(), stats_reset=RESET):
    """Counters at `now`: every statement keeps its daily rate since `stats_reset`, except `unchanged` ones,
    which still show the totals they had at NOW."""
    scale = (now - stats_reset) / timedelta(days=DAYS)
    before = {r["queryid"]: r for r in demo_statements()}

    def rows():
        return [before[r["queryid"]] if r["queryid"] in unchanged else r for r in demo_statements(scale)]

    responses = demo_responses(now, stats_reset=stats_reset)
    responses["statements"] = rows
    return FakeSource(responses, demo_explains())


def review_after(store, gap, **kw):
    build_review(source(NOW), CFG, store)
    return build_review(source(NOW + gap, **kw), CFG, store)


def queryids(review):
    return [f.statement.queryid for f in review.findings]


def test_statement_with_unchanged_calls_is_not_ranked_and_is_listed(tmp_path):
    store = StateStore(tmp_path / "state.db")
    first = build_review(source(NOW), CFG, store)
    assert ORDERS_SEQ in queryids(first)
    review = build_review(source(NOW + timedelta(hours=2), unchanged={ORDERS_SEQ, PRESENCE_READ}), CFG, store)

    assert ORDERS_SEQ not in queryids(review)
    assert len(review.findings) == len(first.findings) - 1
    assert review.previous_reading == NOW
    assert not review.inactive_unchecked and S.FIRST_RUN_NOTE not in review.notes
    [stopped] = review.inactive
    assert stopped.label == "SELECT on orders"
    assert stopped.rate == "8,947 calls/day"
    assert round(stopped.expected_calls) == round(126_000 / (DAYS + 2 / 24) * 2 / 24)
    assert review.scope_total_ms == pytest.approx(sum(s.total_exec_time for s in review.period.statements
                                                      if s.rolname == "app" and s.calls > 0))
    assert stopped.share_pct == pytest.approx(100 * 126_000 * 140.0 / review.scope_total_ms)

    presence = next(f for f in review.findings if f.statement.queryid == "101")
    assert presence.consequences.readers == []

    report = render_slack(review)
    summary, details = report.summary, report.details[0]
    assert "\nNot ranked: 1 statement that stopped running since the last reading.\nIndexes: " in summary
    assert summary.index("Not ranked") > summary.index(f"*{len(review.findings)}. ")
    assert "No longer running" not in summary and "SELECT on orders" not in summary
    assert details.endswith(
        "*No longer running*\n1 statement had no calls since the previous reading (2026-11-22 06:00 UTC), "
        "where about 746 were expected. It is not ranked: its code was probably changed or removed.\n"
        f"• SELECT on orders · {stopped.share_pct:.0f}% of database time in the period · "
        "8,947 calls/day in the period")
    markdown = render_markdown(review)
    assert "## No longer running" in markdown
    assert "- SELECT on orders · " in markdown and "about 746 calls expected since the previous reading" in markdown


def test_too_few_expected_calls_keeps_the_statement_ranked(tmp_path):
    review = review_after(StateStore(tmp_path / "state.db"), timedelta(hours=2), unchanged={STAGES_UPDATE})
    assert 150 * 2 / 24 < S.INACTIVE_MIN_EXPECTED_CALLS
    assert STAGES_UPDATE in queryids(review)
    assert review.inactive == []
    report = render_slack(review)
    assert "Not ranked" not in report.summary and "No longer running" not in report.details[0]


def test_previous_reading_younger_than_30_minutes_is_ignored(tmp_path):
    review = review_after(StateStore(tmp_path / "state.db"), timedelta(minutes=29), unchanged={ORDERS_SEQ})
    assert ORDERS_SEQ in queryids(review)
    assert review.inactive == [] and review.previous_reading is None
    assert review.inactive_unchecked


def test_snapshot_from_before_the_statistics_reset_is_ignored(tmp_path):
    store = StateStore(tmp_path / "state.db")
    build_review(source(NOW), CFG, store)
    later = NOW + timedelta(hours=3)
    review = build_review(source(later, stats_reset=NOW + timedelta(hours=1), unchanged={ORDERS_SEQ}), CFG, store)
    assert review.period.first_run
    assert ORDERS_SEQ in queryids(review)
    assert review.inactive == [] and review.previous_reading is None
    assert review.inactive_unchecked


def test_a_real_baseline_does_not_use_the_previous_reading(tmp_path, monkeypatch):
    store = StateStore(tmp_path / "state.db")
    reset = NOW - timedelta(days=2 * DAYS)
    build_review(source(NOW - timedelta(days=DAYS), stats_reset=reset), CFG, store)

    def never(*args):
        raise AssertionError("inactive_statements must not run when a baseline exists")

    monkeypatch.setattr(S, "inactive_statements", never)
    review = build_review(source(NOW, stats_reset=reset), CFG, store)
    assert not review.period.first_run
    assert review.inactive == [] and review.previous_reading is None and not review.inactive_unchecked
    assert S.FIRST_RUN_NOTE not in review.notes


def test_first_run_note_only_without_a_previous_reading(tmp_path):
    store = StateStore(tmp_path / "state.db")
    first = build_review(source(NOW), CFG, store)
    assert first.inactive_unchecked and S.FIRST_RUN_NOTE in first.notes
    report = render_slack(first)
    assert f"\n• {S.FIRST_RUN_NOTE}\n" in report.details[0] and S.FIRST_RUN_NOTE not in report.summary
    assert f"- Note: {S.FIRST_RUN_NOTE}" in render_markdown(first)

    second = build_review(source(NOW + timedelta(hours=1)), CFG, store)
    assert not second.inactive_unchecked and S.FIRST_RUN_NOTE not in second.notes
    assert S.FIRST_RUN_NOTE not in "\n".join(render_slack(second).thread_messages())
    assert second.inactive == []
