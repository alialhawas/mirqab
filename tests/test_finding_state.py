import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jsonschema
import pytest
from fakes import (
    NOW,
    ORDERS_PR,
    PRESENCE_PR,
    SOURCE_KEY,
    demo_source,
    previous_review,
    remember_previous,
)
from typer.testing import CliRunner

from mirqab import cli, export, llm
from mirqab.config import Config, save_config
from mirqab.models import (
    DECISION_DECLINED,
    DECISION_PR,
    Attempt,
    Decision,
)
from mirqab.pipeline import build_review
from mirqab.state import StateStore

CFG = Config(source_type="postgres", postgres_dsn="x")
SCHEMA_DOC = json.loads((Path(__file__).resolve().parent.parent / "docs" / "review.schema.json").read_text())
DSN = "postgresql://reader:hunter2hunter2@db.internal:5432/shop"
TRIED_AT = datetime(2026, 11, 21, 9, 30, tzinfo=UTC)
INCLUDE = "needs an index with included columns"
NOT_CONFIRMED = "the trial did not confirm the index"


def recorded_store() -> StateStore:
    store = StateStore(":memory:")
    store.set_decision(SOURCE_KEY, "103", Decision(DECISION_PR, pr_url=ORDERS_PR, decided_at=NOW - timedelta(days=1)))
    store.set_decision(SOURCE_KEY, "106", Decision(DECISION_DECLINED, reason="cached in app instead",
                                                   decided_at=NOW - timedelta(days=1)))
    store.set_attempt(SOURCE_KEY, "105", Attempt("rewrite", NOT_CONFIRMED, TRIED_AT - timedelta(days=1)))
    store.set_attempt(SOURCE_KEY, "105", Attempt("index", INCLUDE, TRIED_AT))
    store.set_attempt(SOURCE_KEY, "103", Attempt("index", "an attempt never replaces a decision", TRIED_AT))
    return store


@pytest.fixture
def recorded():
    return build_review(demo_source(), CFG, recorded_store())


def by_queryid(review):
    return {f.statement.queryid: f for f in review.findings}


# --- state store ------------------------------------------------------------------------------------------------


def test_attempts_are_kept_per_actor_oldest_first():
    store = recorded_store()
    attempts = store.attempts(SOURCE_KEY)
    assert [(a.by, a.reason, a.attempted_at) for a in attempts["105"]] == [
        ("rewrite", NOT_CONFIRMED, TRIED_AT - timedelta(days=1)), ("index", INCLUDE, TRIED_AT)]
    assert store.attempts("other") == {}


def test_recording_again_replaces_that_actors_attempt():
    store = recorded_store()
    store.set_attempt(SOURCE_KEY, "105", Attempt("rewrite", "still no plan change", TRIED_AT + timedelta(days=1)))
    attempts = store.attempts(SOURCE_KEY)["105"]
    assert [(a.by, a.reason) for a in attempts] == [("index", INCLUDE), ("rewrite", "still no plan change")]


def test_clearing_removes_one_actor_or_all():
    store = recorded_store()
    assert store.clear_attempts(SOURCE_KEY, "105", "rewrite") == 1
    assert store.clear_attempts(SOURCE_KEY, "105", "rewrite") == 0
    assert [a.by for a in store.attempts(SOURCE_KEY)["105"]] == ["index"]
    assert store.clear_attempts(SOURCE_KEY, "103") == 1
    assert set(store.attempts(SOURCE_KEY)) == {"105"}


def test_attempts_leave_decisions_alone():
    store = recorded_store()
    decisions = store.decisions(SOURCE_KEY)
    assert decisions["103"].pr_url == ORDERS_PR and decisions["106"].reason == "cached in app instead"
    store.clear_attempts(SOURCE_KEY, "103")
    assert store.decisions(SOURCE_KEY) == decisions


# --- pipeline ---------------------------------------------------------------------------------------------------


def test_every_finding_carries_its_decision_and_attempts_without_a_previous_review(recorded):
    assert recorded.previous_review is None and recorded.followups == []
    found = by_queryid(recorded)
    assert found["103"].decision.kind == DECISION_PR and found["103"].decision.pr_url == ORDERS_PR
    assert found["106"].decision.reason == "cached in app instead"
    assert [a.by for a in found["105"].attempts] == ["rewrite", "index"] and found["105"].decision is None
    assert [a.by for a in found["103"].attempts] == ["index"]
    assert found["101"].decision is None and found["101"].attempts == []


def test_a_dry_run_shows_them_too_and_an_empty_store_has_none():
    review = build_review(demo_source(), CFG, recorded_store(), remember=False)
    assert review.stored_id is None and by_queryid(review)["103"].decision.pr_url == ORDERS_PR
    fresh = build_review(demo_source(), CFG, StateStore(":memory:"))
    assert all(f.decision is None and f.attempts == [] for f in fresh.findings)


def test_followups_still_carry_their_decisions():
    store = StateStore(":memory:")
    remember_previous(store)
    review = build_review(demo_source(), CFG, store)
    assert by_queryid(review)["101"].decision.pr_url == PRESENCE_PR
    assert {fu.queryid: fu.decision.pr_url for fu in review.followups if fu.decision and fu.decision.pr_url} == {
        "101": PRESENCE_PR, "103": ORDERS_PR}


# --- export and LLM input -------------------------------------------------------------------------------------


def test_the_json_carries_decision_and_attempts_and_reads_them_back(recorded):
    doc = json.loads(export.dumps(export.review_to_dict(recorded)))
    jsonschema.Draft202012Validator(SCHEMA_DOC).validate(doc)
    found = {f["queryid"]: f for f in doc["findings"]}
    assert found["103"]["decision"] == {"kind": "pr", "reason": None, "pr_url": ORDERS_PR,
                                        "decided_at": "2026-11-21T06:00:00Z"}
    assert found["106"]["decision"]["kind"] == "declined"
    assert found["105"]["decision"] is None and found["105"]["attempts"] == [
        {"by": "rewrite", "reason": NOT_CONFIRMED, "attempted_at": "2026-11-20T09:30:00Z"},
        {"by": "index", "reason": INCLUDE, "attempted_at": "2026-11-21T09:30:00Z"}]
    assert found["101"]["attempts"] == []
    loaded = export.review_from_dict(doc)
    assert by_queryid(loaded)["103"].decision == by_queryid(recorded)["103"].decision
    assert by_queryid(loaded)["105"].attempts == by_queryid(recorded)["105"].attempts
    assert json.loads(export.dumps(export.review_to_dict(loaded))) == doc


def test_a_document_of_an_earlier_engine_loads_without_them(recorded):
    doc = json.loads(export.dumps(export.review_to_dict(recorded)))
    for f in doc["findings"]:
        del f["decision"], f["attempts"]
    loaded = export.review_from_dict(doc)
    assert all(f.decision is None and f.attempts == [] for f in loaded.findings)


def test_the_llm_evidence_has_them(recorded):
    items = {f["id"]: f for f in llm.evidence(recorded)["findings"]}
    assert items[2]["decision"] == "pull request recorded" and ORDERS_PR not in json.dumps(items)
    assert items[3]["decision"] == "declined: cached in app instead"
    assert items[5]["automatic_attempts_without_pull_request"] == [
        f"rewrite (2026-11-20): {NOT_CONFIRMED}", f"index (2026-11-21): {INCLUDE}"]
    assert "decision" not in items[1] and "automatic_attempts_without_pull_request" not in items[1]


# --- mirqab attempt ---------------------------------------------------------------------------------------------


@pytest.fixture
def state(tmp_path, monkeypatch):
    save_config(Config(source_type="postgres"), tmp_path / "config.toml")
    monkeypatch.setenv("MIRQAB_POSTGRES_DSN", DSN)
    monkeypatch.setattr(cli, "source_name", lambda cfg: "fake://demo")
    path = tmp_path / "state.db"
    store = StateStore(path)
    store.add_review(previous_review())
    store.close()
    return path


def attempt(state, *args):
    return CliRunner().invoke(cli.app, ["attempt", *args, "--config", str(state.parent / "config.toml"),
                                        "--state", str(state)])


def test_attempt_records_by_rank_and_by_queryid(state):
    result = attempt(state, "2", "--by", "index", "--reason", f"  {INCLUDE}\n ")
    assert result.exit_code == 0, result.output
    assert result.output == ("Recorded for finding 2 of the review of 2026-11-07 (route=/api/orders controller=orders "
                             f"action=index, queryid 104, database shop): tried by index, no pull request ({INCLUDE}). "
                             "Later reviews show it until `mirqab attempt 104 --by index --clear`.\n")
    assert attempt(state, "104", "--by", "index", "--reason", NOT_CONFIRMED).exit_code == 0
    assert attempt(state, "104", "--by", "rewrite-2", "--reason", "no   equivalent\trewrite").exit_code == 0
    attempts = StateStore(state).attempts(SOURCE_KEY)["104"]
    assert [(a.by, a.reason) for a in attempts] == [("index", NOT_CONFIRMED), ("rewrite-2", "no equivalent rewrite")]
    assert all(a.attempted_at is not None for a in attempts)
    assert StateStore(state).decisions(SOURCE_KEY) == {}


def test_attempt_caps_the_reason(state):
    assert attempt(state, "2", "--by", "index", "--reason", "y" * 500).exit_code == 0
    reason = StateStore(state).attempts(SOURCE_KEY)["104"][0].reason
    assert len(reason) == 300 and reason.endswith("…")


def test_attempt_clear(state):
    attempt(state, "2", "--by", "index", "--reason", INCLUDE)
    attempt(state, "2", "--by", "rewrite", "--reason", NOT_CONFIRMED)
    result = attempt(state, "2", "--clear", "--by", "rewrite")
    assert result.exit_code == 0 and result.output.startswith("Cleared 1 attempt by rewrite for finding 2 ")
    result = attempt(state, "2", "--clear", "--by", "rewrite")
    assert result.exit_code == 0 and result.output.startswith("No attempt by rewrite was recorded for finding 2 ")
    attempt(state, "2", "--by", "rewrite", "--reason", NOT_CONFIRMED)
    result = attempt(state, "104", "--clear")
    assert result.exit_code == 0 and result.output.startswith("Cleared 2 attempts for finding 2 ")
    assert StateStore(state).attempts(SOURCE_KEY) == {}


@pytest.mark.parametrize("args", [
    ["2"], ["2", "--by", "index"], ["2", "--by", "index", "--reason", "   "], ["2", "--reason", "x"],
    ["2", "--by", "Index", "--reason", "x"], ["2", "--by", "an_index", "--reason", "x"],
    ["2", "--by", "x" * 33, "--reason", "x"], ["2", "--by", "", "--reason", "x"],
    ["2", "--clear", "--reason", "x"]])
def test_attempt_refuses_bad_input(state, args):
    result = attempt(state, *args)
    assert result.exit_code == 2, result.output
    assert StateStore(state).attempts(SOURCE_KEY) == {}


def test_attempt_on_an_unknown_finding_fails_like_decide(state):
    result = attempt(state, "999", "--by", "index", "--reason", "x")
    assert result.exit_code == 1
    message = "no stored review of fake://demo has finding 999"
    assert message in " ".join(result.output.split())
    decide = CliRunner().invoke(cli.app, ["decide", "999", "--declined", "x", "--config",
                                          str(state.parent / "config.toml"), "--state", str(state)])
    assert decide.exit_code == 1 and " ".join(decide.output.split()) == " ".join(result.output.split())
