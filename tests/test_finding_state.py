import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fakes import (
    NOW,
    ORDERS_PR,
    SOURCE_KEY,
    previous_review,
)
from typer.testing import CliRunner

from mirqab import cli
from mirqab.config import Config, save_config
from mirqab.models import (
    DECISION_DECLINED,
    DECISION_PR,
    Attempt,
    Decision,
)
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
