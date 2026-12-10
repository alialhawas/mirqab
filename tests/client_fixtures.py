"""Builds clients/fixtures/*.json from the test fakes with the real pipeline, trial, LLM and export code.

Rewrite the files after a deliberate change with: uv run python tests/client_fixtures.py
"""

import itertools
import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx
from fakes import (
    DAYS,
    NOW,
    SOURCE_KEY,
    TRIAL_STATS,
    TRIAL_TABLES,
    FakeHypopg,
    FakeSource,
    FakeTrialDatabase,
    demo_explains,
    demo_responses,
    demo_statements,
    existing_index_row,
    hypopg_row,
    index_row,
    plan_fixture,
    remember_previous,
    statistics_plan,
    stmt_row,
    table_row,
)

from mirqab import export, llm, trial
from mirqab.config import MEASURE_ALL, Config, ReviewSettings, TrialSettings
from mirqab.models import Attempt, Review
from mirqab.pipeline import build_review
from mirqab.production_run import MEASURED_PREFIX
from mirqab.report_slack import render_slack
from mirqab.state import StateStore

FIXTURES = Path(__file__).resolve().parent.parent / "clients" / "fixtures"
SECRETS = ("fixtureREADERsecret", "fixtureTRIALsecret")
CONFIG = Config(source_type="postgres", postgres_dsn=f"postgresql://reader:{SECRETS[0]}@db.internal:5432/shop",
                trial_dsn=f"postgresql://mirqab_trial:{SECRETS[1]}@staging.internal:5432/staging",
                trial=TrialSettings(confirmed_not_production=True), llm_provider="openai",
                llm_model="fixture-model", llm_base_url="http://llm.local/v1")
MEASURED_CONFIG = replace(CONFIG, review=ReviewSettings(measure_findings=MEASURE_ALL))
EVENTS_SORT = "105"
ORDERS_SUBPLANS_ID = "104"
MEASURED_PLANS = [(MEASURED_PREFIX + "SELECT * FROM orders", "measured_orders_seq_scan.json"),
                  (MEASURED_PREFIX + "SELECT o.id, (SELECT count(*)", "measured_orders_subplans.json")]


def _source(now, unchanged=frozenset(), *, with_pss: bool = True, hypopg: bool = False,
            measured: bool = False) -> FakeSource:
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
    explains = demo_explains()
    if measured:
        responses.update(trial_stats=TRIAL_STATS, trial_reltuples=[], compare_functions=[])
        explains = [(needle, plan_fixture(name)) for needle, name in MEASURED_PLANS] + explains
    return FakeSource(responses, explains, hypopg=FakeHypopg(uses=("orders",)) if hypopg else None)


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
    store.set_attempt(SOURCE_KEY, ORDERS_SUBPLANS_ID,
                      Attempt("index", "needs an index with included columns", NOW - timedelta(hours=6)))
    build_review(_source(NOW), CONFIG, store)
    source = _source(NOW + timedelta(hours=2), frozenset({EVENTS_SORT}), hypopg=True, measured=True)
    review = build_review(source, MEASURED_CONFIG, store)
    store.close()
    existing = {"UserPresenceSessions": [existing_index_row("IX_UserPresenceSessions_ConnectionId_Open",
                                                            ["ConnectionId"], '("DisconnectedAt" IS NULL)')]}
    clock = itertools.count(0.0, 0.25)
    with mock.patch.object(trial, "open_trial",
                           lambda dsn, settings: FakeTrialDatabase(settings=settings, existing_indexes=existing,
                                                                   build_wait=1.5)), \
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


WHATSAPP = ('SELECT w."ContactId", w."ProviderId" FROM "WhatsAppMessages" AS w WHERE w."WorkspaceId" = $1 '
            'AND w."ChannelId" = $2 AND w."CreationTime" >= $3 AND NOT w."FromMe" AND NOT w."IsGroupMessage" '
            'AND NOT w."IsTest"')
SUGGESTIONS = ('SELECT c."Id", c."ContactId", c."CreationTime" FROM "CallContactSuggestions" AS c '
               'INNER JOIN "Calls" AS c0 ON c."CallId" = c0."Id" WHERE c."WorkspaceId" = $1 '
               'AND c0."WorkspaceId" = $1 AND c0."ChannelId" = $2 AND c0."UserId" = $3 AND c."Status" = $4 '
               'ORDER BY c."CreationTime" DESC, c."Id" DESC LIMIT 20')
STATISTICS_COLUMNS = {
    "WhatsAppMessages": [("Id", "uuid"), ("WorkspaceId", "uuid"), ("ChannelId", "uuid"), ("ContactId", "uuid"),
                         ("ProviderId", "character varying(64)"), ("CreationTime", "timestamp with time zone"),
                         ("FromMe", "boolean"), ("IsGroupMessage", "boolean"), ("IsTest", "boolean"),
                         ("Body", "text")],
    "CallContactSuggestions": [("Id", "uuid"), ("WorkspaceId", "uuid"), ("CallId", "uuid"), ("ContactId", "uuid"),
                               ("Status", "text"), ("CreationTime", "timestamp with time zone")],
    "Calls": [("Id", "uuid"), ("WorkspaceId", "uuid"), ("ChannelId", "uuid"), ("UserId", "uuid"),
              ("CreationTime", "timestamp with time zone")],
}
UUID = "4f1d2c3b-0000-4000-8000-000000000001"


def _column_rows() -> list[dict]:
    return [{"schema": "public", "table_name": table, "position": i + 1, "column_name": col, "data_type": type_}
            for table, cols in STATISTICS_COLUMNS.items() for i, (col, type_) in enumerate(cols)]


def _statistics_source() -> FakeSource:
    responses = demo_responses(NOW)
    responses["settings"] = [{**responses["settings"][0], "db_stats_reset": NOW - timedelta(days=67)}]
    responses["statements"] = [stmt_row("app", 401, WHATSAPP, 30_000 * DAYS, 12.0, blocks_per_call=4_200,
                                        rows_per_call=3),
                               stmt_row("app", 402, SUGGESTIONS, 8_000 * DAYS, 90.0, blocks_per_call=24_000,
                                        rows_per_call=20)]
    responses["tables"] = [table_row(1, "WhatsAppMessages", 40_000_000, total_mb=30_000),
                           table_row(2, "CallContactSuggestions", 6_000_000, total_mb=2_000),
                           table_row(3, "Calls", 9_000_000, total_mb=5_000)]
    responses["indexes"] = [
        index_row(11, 1, "WhatsAppMessages", "IX_WhatsAppMessages_InboundLookup",
                  ["WorkspaceId", "ChannelId", "ContactId", "CreationTime"], mb=2_400, predicate='(NOT "FromMe")'),
        index_row(21, 2, "CallContactSuggestions", "IX_CallContactSuggestions_CallId", ["CallId"], mb=300,
                  unique=True),
        index_row(31, 3, "Calls", "IX_Calls_WorkspaceId_ChannelId_UserId", ["WorkspaceId", "ChannelId", "UserId"],
                  mb=600),
    ]
    responses["foreign_keys"] = []
    responses["columns"] = _column_rows()
    responses["column_stats"] = [
        {"schema": "public", "table_name": t, "column_name": c, "inherited": False, "null_frac": 0.0,
         "n_distinct": n, "top_freq": top}
        for t, c, n, top in (("WhatsAppMessages", "WorkspaceId", 900, 0.05),
                             ("WhatsAppMessages", "ChannelId", 1_400, 0.04),
                             ("CallContactSuggestions", "WorkspaceId", 900, 0.04),
                             ("CallContactSuggestions", "Status", 3, 0.589), ("Calls", "WorkspaceId", 900, 0.04),
                             ("Calls", "ChannelId", 40, 0.08), ("Calls", "UserId", 12_000, 0.002))]
    explains = [('"WhatsAppMessages" AS w', plan_fixture("whatsapp_inbound_lookup.json")),
                ('"CallContactSuggestions" AS c', plan_fixture("call_contact_suggestions_join.json"))]
    return FakeSource(responses, explains)


def _statistics_trial_db(settings) -> FakeTrialDatabase:
    calls_cond = '(("WorkspaceId" = $1) AND ("ChannelId" = $2) AND ("UserId" = $3))'
    calls = (statistics_plan("Index Scan", 2, 1_800, 24_000, 310.0, "IX_Calls_WorkspaceId_ChannelId_UserId",
                             "Calls", calls_cond, None),
             statistics_plan("Bitmap Heap Scan", 1_650, 1_800, 2_900, 41.0, "IX_Calls_WorkspaceId_ChannelId_UserId",
                             "Calls", calls_cond, None))
    whatsapp_cond = '(("WorkspaceId" = $1) AND ("ChannelId" = $2) AND ("CreationTime" >= $3))'
    whatsapp = (statistics_plan("Index Scan", 3, 2_400, 4_200, 48.0, "IX_WhatsAppMessages_InboundLookup",
                                "WhatsAppMessages", whatsapp_cond, '((NOT "IsGroupMessage") AND (NOT "IsTest"))'),) * 2
    stats = [{"schema": "public", "table_name": t, "column_name": c, "common_value": v, "middle_bound": m,
              "upper_quarter_bound": m, "last_bound": m}
             for t, c, v, m in (("WhatsAppMessages", "WorkspaceId", UUID, None),
                                ("WhatsAppMessages", "ChannelId", UUID, None),
                                ("WhatsAppMessages", "CreationTime", None, "2026-11-20 00:00:00+00"),
                                ("CallContactSuggestions", "WorkspaceId", UUID, None),
                                ("CallContactSuggestions", "Status", "Pending", None),
                                ("Calls", "WorkspaceId", UUID, None), ("Calls", "ChannelId", UUID, None),
                                ("Calls", "UserId", UUID, None))]
    return FakeTrialDatabase(settings=settings, statistics_plans={'"Calls"': calls, '"WhatsAppMessages"': whatsapp},
                             responses={"columns": _column_rows(), "trial_stats": stats})


def statistics_review() -> Review:
    store = StateStore(":memory:")
    source = _statistics_source()
    review = build_review(source, CONFIG, store)
    store.close()
    tables = {name: {"schema": "public", "name": name, "relkind": "r", "reltuples": rows, "total_bytes": 2**30,
                     "owns": True, "schema_create": True,
                     "columns": json.dumps([c for c, _ in STATISTICS_COLUMNS[name]])}
              for name, rows in (("WhatsAppMessages", 4_000_000.0), ("CallContactSuggestions", 600_000.0),
                                 ("Calls", 900_000.0))}
    clock = itertools.count(0.0, 0.25)
    with mock.patch.dict(TRIAL_TABLES, tables), \
            mock.patch.object(trial, "open_trial", lambda dsn, settings: _statistics_trial_db(settings)), \
            mock.patch.object(trial, "time", SimpleNamespace(monotonic=lambda: next(clock))):
        trial.run_trials(review, CONFIG, source)
    return _delivered(review)


def documents() -> dict[str, str]:
    return {name: export.dumps(export.review_to_dict(build())) + "\n"
            for name, build in (("review.json", full_review), ("review-stopped.json", stopped_review),
                                ("review-statistics.json", statistics_review))}


def main() -> None:
    FIXTURES.mkdir(parents=True, exist_ok=True)
    for name, text in documents().items():
        (FIXTURES / name).write_text(text)
        print(f"wrote {FIXTURES / name}")


if __name__ == "__main__":
    main()
