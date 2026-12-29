import json
from datetime import UTC, datetime, timedelta

import pytest
from fakes import NOW, demo_source
from typer.testing import CliRunner

from mirqab import cli, onboarding
from mirqab.config import Config, save_config
from mirqab.models import Snapshot, StoredReview
from mirqab.slack import TokenCheck
from mirqab.sources.base import SourceError
from mirqab.state import SnapshotMeta, StateStore

DSN = "postgresql://reader:hunter2hunter2@db.internal:5432/shop"
TOKEN = "xoxb-9999-8888-TOPSECRETTOKEN"
LIVE_KEY = "fake://demo#shop"
OFFLINE_KEY = "postgres://db.internal:5432/shop#shop"
SECRET_VARS = ("MIRQAB_POSTGRES_DSN", "MIRQAB_METABASE_API_KEY", "MIRQAB_SLACK_TOKEN", "MIRQAB_SLACK_WEBHOOK_URL",
               "MIRQAB_LLM_API_KEY", "MIRQAB_TRIAL_DSN")


def metas(*ages: float, reset: datetime | None = None, now: datetime = NOW) -> list[SnapshotMeta]:
    return [SnapshotMeta(i, now - timedelta(days=a), reset) for i, a in enumerate(ages)]


def store_snapshots(path, key: str, ages, now: datetime = NOW, reset: datetime | None = None) -> None:
    store = StateStore(path)
    for age in ages:
        store.save(Snapshot(taken_at=now - timedelta(days=age), stats_reset=reset, statements=[], source_key=key))
    store.close()


@pytest.mark.parametrize("ages, collected, full_in_days, baseline_age", [
    ((), 0, 14, None),
    ((0, 1, 2, 3, 4, 5), 5, 9, None),
    (tuple(range(10)), 9, 5, 9),
    (tuple(range(21)), 14, 0, 14),
    ((0, 40), 0, 14, None),
])
def test_history_follows_the_baseline_rule(ages, collected, full_in_days, baseline_age):
    hist = onboarding.history(metas(*ages), NOW, 14)
    assert hist.days_collected == collected
    assert hist.full_review_at == NOW + timedelta(days=full_in_days)
    assert hist.baseline == (None if baseline_age is None else NOW - timedelta(days=baseline_age))
    assert not hist.stale


def test_history_ignores_snapshots_before_the_statistics_reset_and_flags_a_stale_schedule():
    hist = onboarding.history(metas(*range(11), reset=NOW - timedelta(days=4, hours=1)), NOW, 14)
    assert (hist.count, hist.ignored, hist.days_collected) == (11, 6, 4)
    assert onboarding.history(metas(3, 4), NOW, 14).stale


def test_history_with_a_shorter_period():
    hist = onboarding.history(metas(*range(5)), NOW, 7)
    assert hist.days_collected == 4 and hist.baseline == NOW - timedelta(days=4)
    assert hist.full_review_at == NOW + timedelta(days=3)


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    save_config(Config(source_type="postgres", slack_method="bot", slack_channel="C0123"), config)
    monkeypatch.setenv("MIRQAB_POSTGRES_DSN", DSN)
    monkeypatch.setenv("MIRQAB_SLACK_TOKEN", TOKEN)
    monkeypatch.setattr(cli, "make_source", lambda cfg: demo_source())
    return tmp_path, config


def status(config, state, *extra):
    return CliRunner(env={"COLUMNS": "200"}).invoke(
        cli.app, ["status", "--config", str(config), "--state", str(state), *extra])


def test_status_all_ready_exits_zero(cli_env):
    tmp, config = cli_env
    state = tmp / "s.db"
    store_snapshots(state, LIVE_KEY, range(16))
    store = StateStore(state)
    store.add_review(StoredReview(0, LIVE_KEY, NOW - timedelta(days=1), NOW - timedelta(days=15),
                                  NOW - timedelta(days=1)))
    store.close()
    result = status(config, state)
    assert result.exit_code == 0, result.output
    out = result.output
    assert "✗" not in out
    assert "✓  Config file" in out and "✓  Database" in out
    assert "fake://demo, database shop as mirqab, PostgreSQL 17.2" in out
    assert "role mirqab cannot change data" in out and "installed (1.11)" in out
    assert "○  hypopg (optional)" in out
    assert "bot → C0123" in out
    assert ("16 snapshots from 2026-11-07 to 2026-11-22 (1 taken before the last statistics reset is ignored); "
            "the newest is 1 minute old") in out
    assert "14 of 14 days collected; a full review is ready. A review now covers 14 days" in out
    assert "2026-11-21, 0 findings, covering 2026-11-07 to 2026-11-21" in out
    assert TOKEN not in out and "hunter2" not in out


def test_status_while_the_history_builds_up(cli_env):
    tmp, config = cli_env
    state = tmp / "s.db"
    store_snapshots(state, LIVE_KEY, range(5))
    result = status(config, state)
    assert result.exit_code == 0, result.output
    assert "4 of 14 days collected; first full review around 2026-12-02" in result.output
    assert "until then `mirqab run` reports totals since the statistics were last reset" in result.output
    assert "○  Last review" in result.output


def test_status_flags_a_stale_snapshot_schedule(cli_env):
    tmp, config = cli_env
    state = tmp / "s.db"
    store_snapshots(state, LIVE_KEY, [3, 4])
    result = status(config, state)
    assert result.exit_code == 1
    assert "✗  Snapshots" in result.output and "the newest is 3 days old" in result.output
    assert "schedule `mirqab snapshot` daily" in result.output


def test_status_works_offline_from_the_state_file(cli_env, monkeypatch):
    tmp, config = cli_env

    def refuse(cfg):
        raise SourceError(f"could not connect to PostgreSQL: connection refused ({cfg.postgres_dsn})")

    monkeypatch.setattr(cli, "make_source", refuse)
    state = tmp / "s.db"
    now = datetime.now(UTC)
    store_snapshots(state, OFFLINE_KEY, range(5), now=now)
    result = status(config, state)
    assert result.exit_code == 1
    out = result.output
    assert "✗  Database" in out and "connection refused" in out
    assert "hunter2" not in out and "****" in out
    assert "not checked: no connection" in out
    first_full = (now - timedelta(days=4) + timedelta(days=14)).strftime("%Y-%m-%d")
    assert f"4 of 14 days collected; first full review around {first_full}" in out
    assert "5 snapshots from" in out


def test_status_json(cli_env):
    tmp, config = cli_env
    state = tmp / "s.db"
    store_snapshots(state, LIVE_KEY, range(10))
    result = status(config, state, "--json")
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    assert doc["ok"] is True
    checks = {c["name"]: c for c in doc["checks"]}
    assert checks["database"]["status"] == "ok" and checks["hypopg"]["status"] == "optional"
    assert checks["window"]["text"].startswith("9 of 14 days collected")
    assert doc["snapshots"]["days_collected"] == 9 and doc["snapshots"]["count"] == 10
    assert doc["snapshots"]["full_review_at"] == "2026-11-27T06:00:00Z"
    assert doc["snapshots"]["baseline"] == "2026-11-13T06:00:00Z"
    assert doc["last_review"] is None
    assert TOKEN not in result.stdout


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    path = tmp_path / "cfg" / "config.toml"
    monkeypatch.setenv("MIRQAB_CONFIG", str(path))
    for var in SECRET_VARS:
        monkeypatch.delenv(var, raising=False)
    return path


def tty(monkeypatch, value: bool = True) -> None:
    monkeypatch.setattr(onboarding, "interactive", lambda: value)


def test_status_without_any_configuration(fresh):
    result = CliRunner().invoke(cli.app, ["status"])
    assert result.exit_code == 1
    assert "✗  Config file" in result.output and "✗  Database" in result.output
    assert "not configured" in result.output and "run `mirqab init`" in result.output


def test_status_reports_an_invalid_config_file(fresh):
    fresh.parent.mkdir(parents=True)
    fresh.write_text("[source\n")
    result = CliRunner().invoke(cli.app, ["status"])
    assert result.exit_code == 1
    assert "is not valid TOML" in result.output


def test_bare_command_without_a_tty_prints_the_help(fresh):
    result = CliRunner().invoke(cli.app, [])
    assert result.exit_code == 2
    assert "Usage" in result.output and "Welcome" not in result.output and "mirqab status" not in result.output


def test_bare_command_with_a_config_points_at_status(fresh, monkeypatch):
    save_config(Config(source_type="postgres"), fresh)
    for interactive in (False, True):
        tty(monkeypatch, interactive)
        result = CliRunner().invoke(cli.app, [])
        assert result.exit_code == 2
        assert "Usage" in result.output and "Welcome" not in result.output
        assert "Run `mirqab status` to see where you stand." in result.output


def test_bare_command_in_a_tty_welcomes_a_new_user(fresh, monkeypatch):
    tty(monkeypatch)
    result = CliRunner().invoke(cli.app, [], input="n\n")
    assert result.exit_code == 0, result.output
    out = result.output
    assert "Welcome to Mirqab." in out
    assert "Read-only: it never changes the database it reviews." in out
    for step in ("mirqab init", "mirqab check", "mirqab run --dry-run", "mirqab snapshot", "first full review"):
        assert step in out
    assert "nothing is sent" not in out and "--no-llm" in out
    assert "Start set-up now? [Y/n]" in out
    assert "Run `mirqab init` when you are ready." in out
    assert not fresh.exists()


def test_help_never_welcomes(fresh, monkeypatch):
    tty(monkeypatch)
    result = CliRunner().invoke(cli.app, ["--help"])
    assert result.exit_code == 0
    assert "Welcome" not in result.output


INIT_ANSWERS = ["postgres", DSN, "", "bot", TOKEN, "C0123", "n", "anthropic", "", "sk-ant-SECRETSECRET", "n", "n",
                "7", "y"]


@pytest.fixture
def init_ready(fresh, monkeypatch):
    monkeypatch.setattr(cli, "make_source", lambda cfg: demo_source())
    monkeypatch.setattr(cli, "check_token", lambda token: TokenCheck(team="Acme", bot="mirqab"))
    return fresh


def test_welcome_starts_the_set_up(init_ready, monkeypatch):
    tty(monkeypatch)
    result = CliRunner().invoke(cli.app, [], input="\n".join(["y", *INIT_ANSWERS]) + "\n")
    assert result.exit_code == 0, result.output
    assert "1/5 Database" in result.output and "5/5 Review period" in result.output
    assert init_ready.exists()


def test_init_ends_with_a_summary_and_the_checklist_without_secrets(init_ready):
    result = CliRunner(env={"COLUMNS": "200"}).invoke(cli.app, ["init"], input="\n".join(INIT_ANSWERS) + "\n")
    assert result.exit_code == 0, result.output
    out = result.output
    for heading in ("1/5 Database", "2/5 Slack", "3/5 LLM", "4/5 Staging trial (optional)", "5/5 Review period"):
        assert heading in out
    tail = out[out.index("Summary"):]
    assert "postgres: postgres://db.internal:5432/shop" in tail
    assert "Application roles  app" in tail
    assert "bot → C0123" in tail
    assert "anthropic, model claude-opus-5-5, API key set" in tail
    assert "Staging trial      off" in tail and "7 days" in tail
    where = tail[tail.index("Where you stand"):]
    assert "✓  Config file" in where and "✓  Read-only access" in where
    assert "0 of 7 days collected" in where
    for command in ("mirqab run --dry-run", "mirqab snapshot", "mirqab schedule", "mirqab status"):
        assert command in where
    assert "nothing is sent" not in where and "--no-llm" in where
    for secret in ("hunter2", TOKEN, "SECRETSECRET", "xoxb", "sk-a"):
        assert secret not in tail
    assert "hunter2" not in out and TOKEN not in out and "SECRETSECRET" not in out


@pytest.mark.parametrize("command, code", [
    (["check"], 1), (["snapshot"], 1), (["run", "--dry-run"], 1), (["run"], 2),
    (["compare", "--queryid", "101", "--after", "-"], 1),
])
def test_commands_explain_a_missing_set_up(fresh, command, code):
    result = CliRunner().invoke(cli.app, command, input="SELECT 1")
    assert result.exit_code == code, result.output
    assert f"error: Mirqab is not set up: there is no config file at {fresh}" in " ".join(result.output.split())
    assert "Run `mirqab init` for a guided set-up, or set MIRQAB_POSTGRES_DSN" in result.output
    assert "Run `mirqab init` now?" not in result.output


def test_run_json_reports_a_missing_set_up_as_a_document(fresh):
    result = CliRunner().invoke(cli.app, ["run", "--dry-run", "--json"])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["error"].startswith("Mirqab is not set up")


def test_commands_offer_init_in_a_tty(init_ready, monkeypatch):
    tty(monkeypatch)
    result = CliRunner().invoke(cli.app, ["check"], input="n\n")
    assert result.exit_code == 1
    assert "Run `mirqab init` now? [Y/n]" in result.output
    assert not init_ready.exists()
    result = CliRunner().invoke(cli.app, ["snapshot"], input="\n".join(["y", *INIT_ANSWERS]) + "\n")
    assert result.exit_code == 0, result.output
    assert "1/5 Database" in result.output and init_ready.exists()


def test_environment_only_configuration_is_unchanged(fresh, monkeypatch):
    tty(monkeypatch)
    monkeypatch.setenv("MIRQAB_POSTGRES_DSN", DSN)
    monkeypatch.setattr(cli, "make_source", lambda cfg: demo_source())
    result = CliRunner().invoke(cli.app, ["snapshot"])
    assert result.exit_code == 0, result.output
    assert "not set up" not in result.output and "Stored snapshot of 14 statements" in result.output
    result = CliRunner().invoke(cli.app, ["run"])
    assert result.exit_code == 2
    assert "Slack is not configured" in result.output and "not set up" not in result.output
