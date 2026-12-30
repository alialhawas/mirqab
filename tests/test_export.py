import json
import re
from pathlib import Path

import httpx
import jsonschema
import pytest
from client_fixtures import FIXTURES, SECRETS, documents, full_review, stopped_review
from fakes import TRIAL_STATS, FakeSlack, demo_source, readonly_row
from typer.testing import CliRunner

from mirqab import api, cli, export
from mirqab.config import FIXED_VALUE_KEYS, Config, save_config
from mirqab.report_deck import render_deck
from mirqab.report_html import render_html
from mirqab.report_markdown import render_markdown
from mirqab.slack import BotTransport
from mirqab.sources import make_source

SCHEMA = json.loads((Path(__file__).resolve().parent.parent / "docs" / "review.schema.json").read_text())
VALIDATOR = jsonschema.Draft202012Validator(SCHEMA)
DSN = "postgresql://reader:hunter2hunter2@db.internal:5432/shop"
TOKEN = "xoxb-9999-8888-TOPSECRETTOKEN"


def test_schema_is_valid_draft_2020_12():
    jsonschema.Draft202012Validator.check_schema(SCHEMA)
    assert SCHEMA["$schema"] == "https://json-schema.org/draft/2020-12/schema"


def test_fixtures_are_up_to_date():
    for name, text in documents().items():
        path = FIXTURES / name
        assert path.exists() and path.read_text() == text, (
            f"{path} is out of date; run `uv run python tests/client_fixtures.py` and review the diff")


@pytest.mark.parametrize("name", ["review.json", "review-stopped.json", "review-statistics.json"])
def test_fixtures_validate_and_carry_no_secrets_or_sample_values(name):
    text = (FIXTURES / name).read_text()
    VALIDATOR.validate(json.loads(text))
    for secret in SECRETS:
        assert secret not in text
    distinctive = {"4711", "3999", "conn-500", "conn-750", "conn-999"}
    assert distinctive <= {str(r[k]) for r in TRIAL_STATS for k in r}
    assert not any(value in text for value in distinctive)


def test_error_document_validates():
    VALIDATOR.validate(export.error_to_dict("Slack is not configured"))
    with pytest.raises(jsonschema.ValidationError):
        VALIDATOR.validate({"schema": 1, "error": "x", "database": "shop"})


def test_full_fixture_covers_what_the_wrappers_test():
    doc = json.loads((FIXTURES / "review.json").read_text())
    statuses = {f["trial"]["status"] for f in doc["findings"] if f["trial"]}
    assert {"confirmed", "already_present"} <= statuses
    confirmed = next(f for f in doc["findings"] if f["trial"] and f["trial"]["status"] == "confirmed")
    assert confirmed["candidate_index"].startswith("CREATE INDEX CONCURRENTLY")
    assert isinstance(confirmed["trial"]["blocks_before"], float) and confirmed["trial"]["build_ms"] == 250.0
    present = next(f for f in doc["findings"] if f["trial"] and f["trial"]["status"] == "already_present")
    assert present["trial"]["existing_index"] == "IX_CheckoutSessions_ConnectionId_Open"
    assert any(f["candidate_index"] is None and f["trial"] is None for f in doc["findings"])
    assert doc["inactive"] and doc["previous_reading"] == "2026-11-22T06:00:00Z"
    kinds = {(f["status"], f["result"], f["revert_sql"] is not None) for f in doc["followups"]}
    assert {("applied", "improved", False), ("applied", "worse", True), ("declined", "no_clear_change", False),
            ("stopped", None, False), ("in_progress", "no_clear_change", False)} <= kinds
    assert {f["status"] for f in doc["followups"]} == {"applied", "declined", "in_progress", "stopped", "open"}
    assert all(doc["hygiene"][k] for k in ("unused", "duplicates", "invalid", "fk_missing"))
    assert any(f["explained"] for f in doc["findings"]) and doc["llm"]["model"] == "fixture-model"
    assert doc["stopped"] is None and doc["schema"] == 1 and doc["generated_at"].endswith("Z")
    assert isinstance(doc["findings"][0]["calls"], int) and isinstance(doc["findings"][0]["share_pct"], float)
    hypothetical = {f["hypothetical"]["status"]: f["hypothetical"] for f in doc["findings"] if f["hypothetical"]}
    assert set(hypothetical) == {"would_use", "would_not_use"}
    assert hypothetical["would_use"]["cost_after"] == 8.4 and hypothetical["would_use"]["index_bytes"] == 120 * 2**20
    assert hypothetical["would_not_use"]["index_bytes"] is None and hypothetical["would_not_use"]["reason"] is None
    assert all(f["hypothetical"] is None for f in doc["findings"] if f["candidate_index"] is None)
    assert doc["hypopg"] == {"installed_version": "1.4.5", "available_version": "1.4.5", "used": True, "note": None,
                             "suggestion": None}
    duplicate = doc["hygiene"]["duplicates"][0]["hide_check"]
    assert duplicate["status"] == "safe_to_drop" and duplicate["statements"][0]["uses_after"] == (
        "IX_CheckoutSessions_UserId_ConnectedAt")
    assert {u["hide_check"]["status"] for u in doc["hygiene"]["unused"]} == {"not_used"}
    stopped = json.loads((FIXTURES / "review-stopped.json").read_text())
    assert stopped["stopped"].startswith("pg_stat_statements is not installed")
    assert stopped["period"] is None and stopped["findings"] == [] and stopped["followups"] == []
    assert stopped["hypopg"] is None


def test_review_to_dict_matches_the_document_the_fixtures_hold():
    assert export.review_to_dict(full_review())["findings"][1]["trial"]["status"] == "confirmed"
    assert export.review_to_dict(stopped_review())["slack"] == {
        "posted": True, "messages": 1, "error": None, "channel_id": None, "thread_ts": None, "attached": [],
        "not_attached": None}


# --- mirqab run --json ----------------------------------------------------------------------------------------


@pytest.fixture
def env(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    save_config(Config(source_type="postgres", slack_method="bot", slack_channel="C0123"), config)
    monkeypatch.setenv("MIRQAB_POSTGRES_DSN", DSN)
    monkeypatch.setenv("MIRQAB_SLACK_TOKEN", TOKEN)
    monkeypatch.setattr(cli, "make_source", lambda cfg: demo_source())
    return tmp_path, config


def run(tmp, config, *extra):
    return CliRunner().invoke(cli.app, ["run", "--json", "--config", str(config), "--state", str(tmp / "s.db"),
                                        "--output", str(tmp / "r.md"), *extra])


def test_json_dry_run_prints_one_document_and_nothing_else(env):
    tmp, config = env
    result = run(tmp, config, "--dry-run", "--no-llm")
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    VALIDATOR.validate(doc)
    assert doc["database"] == "shop" and len(doc["findings"]) == 7
    assert doc["slack"] == {"posted": False, "messages": 0, "error": None,
                            "channel_id": None, "thread_ts": None, "attached": [], "not_attached": None}
    assert doc["report_path"] == str(tmp / "r.md") and (tmp / "r.md").exists()
    assert "----- Slack message 1 of" in result.stderr and "nothing was posted to Slack" in result.stderr
    assert "hunter2" not in result.stdout and TOKEN not in result.stdout


def test_json_run_posts_and_reports_the_count(env, monkeypatch):
    tmp, config = env
    slack = FakeSlack()
    monkeypatch.setattr(api, "BotTransport", lambda token, channel: BotTransport(
        token, channel, transport=slack.transport))
    result = run(tmp, config)
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    VALIDATOR.validate(doc)
    names = ["mirqab-shop-2026-11-22-slides.html", "mirqab-shop-2026-11-22-details.html"]
    assert doc["slack"] == {"posted": True, "messages": 1, "error": None, "channel_id": "C0123ABCD",
                            "thread_ts": "1700000000.000001", "attached": names, "not_attached": None}
    assert len(slack.messages) == 1
    assert "Posted 1 Slack message(s)." in result.stderr
    assert ("Attached the slides (mirqab-shop-2026-11-22-slides.html) and the full report "
            "(mirqab-shop-2026-11-22-details.html) in the summary's thread.") in result.stderr
    assert slack.uploaded == [(tmp / "r-slides.html").read_bytes(), (tmp / "r-details.html").read_bytes()]


def test_run_without_files_write_posts_the_summary_and_the_note_and_still_succeeds(env, monkeypatch):
    tmp, config = env
    slack = FakeSlack(scopes=("chat:write",))
    monkeypatch.setattr(api, "BotTransport", lambda token, channel: BotTransport(
        token, channel, transport=slack.transport))
    result = run(tmp, config)
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    note = ("The slides and the HTML report were not attached: the bot token lacks the files:write scope. To attach "
            "them, add the files:write bot scope under OAuth & Permissions in the Slack app, then reinstall the app "
            "to the workspace.")
    assert doc["slack"] == {"posted": True, "messages": 2, "error": None, "channel_id": "C0123ABCD",
                            "thread_ts": "1700000000.000001", "attached": [], "not_attached": note}
    assert len(slack.messages) == 2 and slack.completed == []
    assert slack.messages[1]["text"] == f"_{note}_"
    assert "Posted 2 Slack message(s)." in result.stderr
    assert [line for line in result.stderr.splitlines() if "not attached" in line] == [f"note: {note}"]
    assert TOKEN not in result.stderr


@pytest.mark.parametrize("name", ["review.json", "review-stopped.json", "review-statistics.json"])
def test_a_saved_review_loads_back_to_the_same_document(name):
    doc = json.loads((FIXTURES / name).read_text())
    review = export.review_from_dict(doc)
    assert json.loads(export.dumps(export.review_to_dict(review))) == doc
    assert render_html(review).startswith("<!doctype html>")
    assert render_deck(review).startswith("<!DOCTYPE html>")
    assert render_markdown(review).startswith("# Mirqab review: shop")


def test_load_review_takes_a_parsed_document_too():
    doc = json.loads((FIXTURES / "review.json").read_text())
    assert export.review_to_dict(export.load_review(doc)) == export.review_to_dict(export.load_review(
        FIXTURES / "review.json"))


def test_a_document_that_is_not_a_review_is_refused(tmp_path):
    with pytest.raises(export.ReviewDocumentError, match="error document"):
        export.review_from_dict(export.error_to_dict("Slack is not configured"))
    with pytest.raises(export.ReviewDocumentError, match="schema"):
        export.review_from_dict({"schema": 2})
    bad = tmp_path / "bad.json"
    bad.write_text("not json")
    with pytest.raises(export.ReviewDocumentError, match="is not JSON"):
        export.load_review(bad)


def test_report_command_renders_the_slides_and_html_or_markdown_without_a_database(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "make_source", lambda cfg: (_ for _ in ()).throw(AssertionError("no database")))
    saved = FIXTURES / "review.json"
    review = export.load_review(saved)
    out = tmp_path / "r.html"
    result = CliRunner().invoke(cli.app, ["report", str(saved), "--output", str(out)])
    assert result.exit_code == 0, result.output
    slides, details = tmp_path / "r-slides.html", tmp_path / "r-details.html"
    assert result.output == f"Reports written to {slides} and {details}\n"
    assert slides.read_text(encoding="utf-8") == render_deck(review)
    assert details.read_text(encoding="utf-8") == render_html(review)
    assert not out.exists()
    md = tmp_path / "r.md"
    assert CliRunner().invoke(cli.app, ["report", str(saved), "--output", str(md)]).exit_code == 0
    assert md.read_text() == render_markdown(review)
    monkeypatch.chdir(tmp_path)
    assert CliRunner().invoke(cli.app, ["report", str(saved)]).exit_code == 0
    assert (tmp_path / "mirqab-shop-2026-11-22-slides.html").exists()
    assert (tmp_path / "mirqab-shop-2026-11-22-details.html").exists()
    missing = CliRunner().invoke(cli.app, ["report", str(tmp_path / "none.json")])
    assert missing.exit_code == 1 and "could not read" in missing.output


def test_json_slack_failure_still_prints_the_review_and_fails(env, monkeypatch):
    tmp, config = env
    monkeypatch.setattr(api, "BotTransport", lambda token, channel: BotTransport(
        token, channel, transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"ok": False, "error": "channel_not_found"}))))
    result = run(tmp, config)
    assert result.exit_code == 1
    doc = json.loads(result.stdout)
    VALIDATOR.validate(doc)
    assert doc["slack"]["posted"] is False and doc["slack"]["error"].startswith("Slack refused the message")


def test_json_failures_before_a_review_print_an_error_document(env, monkeypatch):
    tmp, config = env
    monkeypatch.delenv("MIRQAB_SLACK_TOKEN")
    result = run(tmp, config)
    assert result.exit_code == 2
    assert json.loads(result.stdout) == {"schema": 1, "error": "Slack is not configured: run `mirqab init`, set "
                                                             "MIRQAB_SLACK_TOKEN and a channel, or use --dry-run / "
                                                             "--no-slack."}
    source = demo_source()
    source.responses["readonly"] = [readonly_row(role="postgres", rolsuper=True)]
    monkeypatch.setattr(cli, "make_source", lambda cfg: source)
    result = run(tmp, config, "--dry-run")
    assert result.exit_code == 1
    doc = json.loads(result.stdout)
    VALIDATOR.validate(doc)
    assert doc == {"schema": 1, "error": "refusing to continue: Mirqab needs access that cannot change data."}
    assert "Role postgres is a superuser." in result.stderr
    monkeypatch.delenv("MIRQAB_POSTGRES_DSN")
    monkeypatch.setattr(cli, "make_source", make_source)
    result = run(tmp, config, "--dry-run")
    assert result.exit_code == 1
    assert json.loads(result.stdout) == {"schema": 1, "error": "PostgreSQL source needs a DSN (MIRQAB_POSTGRES_DSN)"}


def test_json_output_redacts_secrets_in_errors(env, monkeypatch):
    tmp, config = env

    def broken(cfg):
        raise cli.SourceError(f"connection refused for {cfg.postgres_dsn}")

    monkeypatch.setattr(cli, "make_source", broken)
    result = run(tmp, config, "--dry-run")
    assert result.exit_code == 1
    assert "hunter2" not in result.stdout and json.loads(result.stdout)["error"].startswith("connection refused")


def test_cli_and_library_produce_the_same_document(env, monkeypatch, tmp_path):
    tmp, config = env
    result = run(tmp, config, "--dry-run", "--no-llm")
    from_cli = json.loads(result.stdout)
    monkeypatch.setattr(api, "make_source", lambda cfg: demo_source())
    review = api.run_review(api.load_config(config), state_path=tmp_path / "other.db", llm=False)
    from_api = api.review_to_dict(review)
    for doc in (from_cli, from_api):
        doc.pop("report_path"), doc.pop("slack")
    assert from_cli == from_api


# --- secrets in the JSON documents ----------------------------------------------------------------------------


def shape(value):
    """Keys, list lengths, and every value that is not text."""
    if isinstance(value, dict):
        return {k: shape(v) for k, v in value.items()}
    if isinstance(value, list):
        return [shape(v) for v in value]
    return str if isinstance(value, str) else value


def timestamps(value):
    if isinstance(value, dict):
        return [t for v in value.values() for t in timestamps(v)]
    if isinstance(value, list):
        return [t for v in value for t in timestamps(v)]
    return [value] if isinstance(value, str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value) else []


@pytest.mark.parametrize("password", [
    pytest.param("mirqab", id="part of a key"),
    pytest.param("orders", id="a table name"),
    pytest.param("2026", id="part of every timestamp"),
    pytest.param("true", id="a JSON literal"),
    pytest.param("null", id="the other JSON literal"),
    pytest.param("confirmed", id="a status the schema fixes"),
    pytest.param("0.9.", id="part of the version"),
    pytest.param('quo"te\\d', id="characters JSON escapes"),
])
def test_masking_a_secret_keeps_the_document_valid(password, capsys):
    cfg = Config(source_type="postgres", postgres_dsn=f"host=db user=reader password={password} dbname=shop")
    if '"' in password:
        cfg = Config(source_type="postgres", slack_token=password)
    review = full_review()
    review.delivery.error = f"login failed with {password} for reader"
    original = export.review_to_dict(review)
    cli._emit(review, cfg)
    embedded = export.EMBEDDED.search(export.embedded_review(review, cfg.secrets())).group(1)
    for text in (capsys.readouterr().out, embedded):
        doc = json.loads(text)
        VALIDATOR.validate(doc)
        assert shape(doc) == shape(original)
        assert timestamps(doc) == timestamps(original) and timestamps(doc)
        assert doc["mirqab_version"] == original["mirqab_version"]
        assert doc["slack"]["error"] == "login failed with **** for reader"


@pytest.mark.parametrize("name", ["review.schema.json", "compare.schema.json"])
def test_every_key_with_a_fixed_set_of_values_is_left_unmasked(name):
    schema = json.loads((Path(__file__).resolve().parent.parent / "docs" / name).read_text())

    def fixed(node):
        if isinstance(node, list):
            return {k for v in node for k in fixed(v)}
        if not isinstance(node, dict):
            return set()
        here = {k for k, v in node.get("properties", {}).items() if isinstance(v, dict) and "enum" in v}
        return here | {k for v in node.values() for k in fixed(v)}

    assert fixed(schema) and fixed(schema) <= FIXED_VALUE_KEYS
