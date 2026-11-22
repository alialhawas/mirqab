from datetime import timedelta

import pytest
from fakes import NOW, demo_source
from typer.testing import CliRunner

from dbreview import cli
from dbreview.config import Config, save_config
from dbreview.pipeline import build_review
from dbreview.state import StateStore

DSN = "postgresql://reader:hunter2hunter2@db.internal:5432/shop"
TOKEN = "xoxb-9999-8888-TOPSECRETTOKEN"


@pytest.fixture
def env(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    save_config(Config(source_type="postgres", slack_method="bot", slack_channel="C0123"), config)
    monkeypatch.setenv("DBREVIEW_POSTGRES_DSN", DSN)
    monkeypatch.setenv("DBREVIEW_SLACK_TOKEN", TOKEN)
    monkeypatch.setattr(cli, "make_source", lambda cfg: demo_source())
    return tmp_path, config


def test_run_dry_run_end_to_end(env):
    tmp, config = env
    out = tmp / "report.md"
    result = CliRunner().invoke(cli.app, ["run", "--dry-run", "--config", str(config), "--state",
                                          str(tmp / "state.db"), "--output", str(out)])
    assert result.exit_code == 0, result.output
    assert "Slack message 1 of" in result.output
    assert "*Database review: shop — 14 days" in result.output
    assert "nothing was sent" in result.output
    assert "hunter2" not in result.output and TOKEN not in result.output
    markdown = out.read_text()
    assert "`index_then_filter`" in markdown
    assert 'ON "UserPresenceSessions" ("ConnectionId") WHERE "DisconnectedAt" IS NULL' in markdown
    assert "orders_legacy_ref_idx" in markdown
    assert "hunter2" not in markdown


def test_run_without_slack_config_fails_unless_dry_run(env, monkeypatch):
    tmp, config = env
    monkeypatch.delenv("DBREVIEW_SLACK_TOKEN")
    save_config(Config(source_type="postgres"), config)
    result = CliRunner().invoke(cli.app, ["run", "--config", str(config), "--state", str(tmp / "s.db"),
                                          "--output", str(tmp / "r.md")])
    assert result.exit_code == 2
    result = CliRunner().invoke(cli.app, ["run", "--no-slack", "--config", str(config), "--state",
                                          str(tmp / "s.db"), "--output", str(tmp / "r.md")])
    assert result.exit_code == 0, result.output
    assert (tmp / "r.md").exists()


def test_snapshot_and_check(env):
    tmp, config = env
    runner = CliRunner()
    result = runner.invoke(cli.app, ["snapshot", "--config", str(config), "--state", str(tmp / "s.db")])
    assert result.exit_code == 0, result.output
    assert "Stored snapshot of 14 statements" in result.output
    result = runner.invoke(cli.app, ["check", "--config", str(config), "--state", str(tmp / "s.db")])
    assert result.exit_code == 0, result.output
    assert "PostgreSQL 17.2" in result.output
    assert "1 entries hidden" in result.output
    assert TOKEN not in result.output and "xoxb…OKEN" in result.output


def test_schedule_prints_cron_and_workflow_without_secrets(env):
    tmp, config = env
    result = CliRunner().invoke(cli.app, ["schedule", "--config", str(config)])
    assert result.exit_code == 0, result.output
    assert " snapshot --config " in result.output
    assert "604800" in result.output
    assert "${{ secrets.DBREVIEW_SLACK_TOKEN }}" in result.output
    assert TOKEN not in result.output and "hunter2" not in result.output


def test_second_review_uses_the_stored_baseline(tmp_path):
    store = StateStore(tmp_path / "s.db")
    cfg = Config(source_type="postgres", postgres_dsn="x")
    first = build_review(demo_source(now=NOW - timedelta(days=14), scale=1.0), cfg, store)
    assert first.period.first_run
    second = build_review(demo_source(now=NOW, scale=3.0, stats_reset=NOW - timedelta(days=28)), cfg, store)
    assert not second.period.first_run
    assert round(second.period.days) == 14
    top = second.findings[0].statement
    assert top.queryid == "101"
    assert round(top.calls_per_day) == 2 * 83_000


def test_init_interactive_writes_config(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "make_source", lambda cfg: demo_source())
    for var in ("DBREVIEW_POSTGRES_DSN", "DBREVIEW_SLACK_TOKEN", "DBREVIEW_CONFIG"):
        monkeypatch.delenv(var, raising=False)
    path = tmp_path / "cfg" / "config.toml"
    answers = "\n".join(["postgres", DSN, "y", "", "bot", TOKEN, "C0123", "", "7"]) + "\n"
    result = CliRunner().invoke(cli.app, ["init", "--config", str(path)], input=answers)
    assert result.exit_code == 0, result.output
    assert "hunter2" not in result.output and TOKEN not in result.output
    assert "no (monitoring)" in result.output and "no (ad-hoc)" in result.output
    text = path.read_text()
    assert 'app_roles = [\n    "app",\n]' in text or 'app_roles = ["app"]' in text
    assert "period_days = 7" in text
    assert DSN in text and TOKEN in text
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_init_non_interactive_keeps_env_secrets_out_of_the_file(tmp_path, env):
    path = tmp_path / "new.toml"
    result = CliRunner().invoke(cli.app, ["init", "--yes", "--config", str(path), "--source", "postgres",
                                          "--slack-method", "bot", "--slack-channel", "C9"])
    assert result.exit_code == 0, result.output
    text = path.read_text()
    assert "hunter2" not in text and TOKEN not in text
    assert 'channel = "C9"' in text and '"app"' in text
