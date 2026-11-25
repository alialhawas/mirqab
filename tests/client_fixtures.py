"""Builds clients/fixtures/*.json from the test fakes with the real pipeline, trial, LLM and export code.

Rewrite the files after a deliberate change with: uv run python tests/client_fixtures.py
"""

import itertools
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx
from fakes import (
    DAYS,
    NOW,
    FakeHypopg,
    FakeSource,
    FakeTrialDatabase,
    demo_explains,
    demo_responses,
    demo_statements,
    existing_index_row,
    hypopg_row,
    remember_previous,
)

from mirqab import export, llm, trial
from mirqab.config import Config, TrialSettings
from mirqab.models import Review
from mirqab.pipeline import build_review
from mirqab.report_slack import render_slack
from mirqab.state import StateStore

FIXTURES = Path(__file__).resolve().parent.parent / "clients" / "fixtures"
SECRETS = ("fixtureREADERsecret", "fixtureTRIALsecret")
CONFIG = Config(source_type="postgres", postgres_dsn=f"postgresql://reader:{SECRETS[0]}@db.internal:5432/shop",
                trial_dsn=f"postgresql://mirqab_trial:{SECRETS[1]}@staging.internal:5432/staging",
                trial=TrialSettings(confirmed_not_production=True), llm_provider="openai",
                llm_model="fixture-model", llm_base_url="http://llm.local/v1")
EVENTS_SORT = "105"


def _source(now, unchanged=frozenset(), *, with_pss: bool = True, hypopg: bool = False) -> FakeSource:
    reset = NOW - timedelta(days=DAYS)
    scale = (now - reset) / timedelta(days=DAYS)
    before = {r["queryid"]: r for r in demo_statements()}
    responses = demo_responses(now, stats_reset=reset)
    responses["statements"] = lambda: [before[r["queryid"]] if r["queryid"] in unchanged else r
                                       for r in demo_statements(scale)]
    if not with_pss:
        responses["extension"] = []
    if hypopg:
        responses["hypopg"] = [hypopg_row("1.4.5")]
    return FakeSource(responses, demo_explains(), hypopg=FakeHypopg(uses=("orders",)) if hypopg else None)


def _llm_answer(review: Review) -> httpx.MockTransport:
    findings = [{"id": f.rank, "what_it_does": f"Statement {f.rank} reads {', '.join(f.tables)}.",
                 "why_slow": f"It reads {f.statement.blocks_per_call:,.0f} blocks per call.",
                 "what_to_try": "Test the candidate on a copy first." if f.candidate_index else "Review the query.",
                 "watch_out": "Every write to the table maintains one more index."}
                for f in review.findings[:2]]
    body = {"overview": "Two statements take most of the database time.", "findings": findings}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"model": "fixture-model", "choices": [
            {"finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps(body)}}]})

    return httpx.MockTransport(handler)


def _delivered(review: Review) -> Review:
    review.delivery.report_path = f"mirqab-{review.generated_at:%Y-%m-%d}.md"
    review.delivery.posted = True
    review.delivery.messages = len(render_slack(review).thread_messages())
    return review


def full_review() -> Review:
    store = StateStore(":memory:")
    remember_previous(store)
    build_review(_source(NOW), CONFIG, store)
    source = _source(NOW + timedelta(hours=2), frozenset({EVENTS_SORT}), hypopg=True)
    review = build_review(source, CONFIG, store)
    store.close()
    existing = {"UserPresenceSessions": [existing_index_row("IX_UserPresenceSessions_ConnectionId_Open",
                                                            ["ConnectionId"], '("DisconnectedAt" IS NULL)')]}
    clock = itertools.count(0.0, 0.25)
    with mock.patch.object(trial, "open_trial",
                           lambda dsn, settings: FakeTrialDatabase(settings=settings, existing_indexes=existing)), \
            mock.patch.object(trial, "time", SimpleNamespace(monotonic=lambda: next(clock))):
        trial.run_trials(review, CONFIG, source)
    review.llm, reason = llm.explain(review, CONFIG, transport=_llm_answer(review))
    if review.llm is None:
        raise RuntimeError(reason)
    return _delivered(review)


def stopped_review() -> Review:
    store = StateStore(":memory:")
    review = build_review(_source(NOW, with_pss=False), CONFIG, store)
    store.close()
    return _delivered(review)


def documents() -> dict[str, str]:
    return {name: export.dumps(export.review_to_dict(build())) + "\n"
            for name, build in (("review.json", full_review), ("review-stopped.json", stopped_review))}


def main() -> None:
    FIXTURES.mkdir(parents=True, exist_ok=True)
    for name, text in documents().items():
        (FIXTURES / name).write_text(text)
        print(f"wrote {FIXTURES / name}")


if __name__ == "__main__":
    main()
