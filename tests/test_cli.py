from datetime import timedelta

import pytest
from fakes import NOW, demo_source, readonly_row
from typer.testing import CliRunner

from mirqab import cli
from mirqab.config import Config, load_config, save_config
from mirqab.models import Explanation, LlmExplanations
from mirqab.pipeline import build_review
from mirqab.slack import TokenCheck
from mirqab.state import StateStore

DSN = "postgresql://reader:hunter2hunter2@db.internal:5432/shop"
TOKEN = "xoxb-9999-8888-TOPSECRETTOKEN"


@pytest.fixture
def env(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    save_config(Config(source_type="postgres", slack_method="bot", slack_channel="C0123"), config)
    monkeypatch.setenv("MIRQAB_POSTGRES_DSN", DSN)
    monkeypatch.setenv("MIRQAB_SLACK_TOKEN", TOKEN)
    monkeypatch.setattr(cli, "make_source", lambda cfg: demo_source())
    return tmp_path, config


def test_run_dry_run_end_to_end(env):
    tmp, config = env
    out = tmp / "report.md"
    result = CliRunner().invoke(cli.app, ["run", "--dry-run", "--config", str(config), "--state",
                                          str(tmp / "state.db"), "--output", str(out)])
    assert result.exit_code == 0, result.output
    assert '----- Slack style: short ([slack] style is "short" or "full") -----' in result.output
    preview, fallback = result.output.split("----- Notification text and delivery details -----")
    assert "Slack Block Kit preview" in preview and "CheckoutSessions" in preview
    assert "Slides and full report in the thread." in preview and "*Mirqab review: shop*" in fallback
    assert "Slack message 1 of" in result.output and "(summary, " in result.output
    assert "(thread reply 1, detail, " not in result.output and "*What is wrong*" not in result.output
    assert "*Mirqab review: shop* · 2026-11-08 to 2026-11-22 (14 days)\n" in result.output
    assert ("\n\n*1. CheckoutSessions · 46%*\n• *Change:* add a partial index on CheckoutSessions "
            "(ConnectionId)\n\n") in result.output
    assert "\n\n_Slides and full report in this thread. Reply here to ask about a finding._\n" in result.output
    assert ("----- Attached in its thread: the slides (mirqab-shop-2026-11-22-slides.html), then the full report "
            "(mirqab-shop-2026-11-22-details.html) -----") in result.output
    assert ("----- Without the files:write scope the report is not attached; the summary and one thread reply are "
            "posted instead -----") in result.output
    assert "(thread reply, " in result.output and "the bot token lacks the files:write scope. To attach" in \
        result.output
    assert (tmp / "report-details.html").read_text(encoding="utf-8").startswith("<!doctype html>")
    assert 'class="slide cover active"' in (tmp / "report-slides.html").read_text(encoding="utf-8")
    assert "nothing was posted to Slack" in result.output
    assert "hunter2" not in result.output and TOKEN not in result.output
    markdown = out.read_text()
    assert "`index_then_filter`" in markdown
    assert 'ON "CheckoutSessions" ("ConnectionId") WHERE "DisconnectedAt" IS NULL' in markdown
    assert "orders_legacy_ref_idx" in markdown
    assert "hunter2" not in markdown


def test_full_style_dry_run_shows_the_detail_replies(env):
    tmp, config = env
    save_config(Config(source_type="postgres", slack_method="bot", slack_channel="C0123", slack_style="full"),
                config)
    result = CliRunner().invoke(cli.app, ["run", "--dry-run", "--config", str(config), "--state",
                                          str(tmp / "state.db"), "--output", str(tmp / "report.md")])
    assert result.exit_code == 0, result.output
    assert '----- Slack style: full ([slack] style is "short" or "full") -----' in result.output
    assert "(thread reply 1, detail, " in result.output
    assert "_In this thread: the slides and the full report, two HTML files to open in a browser._\n" in result.output
    assert "----- Without the files:write scope the report is not attached; these " in result.output


def test_short_webhook_dry_run_is_the_summary_and_the_report_path(env):
    tmp, config = env
    save_config(Config(source_type="postgres", slack_method="webhook"), config)
    out = tmp / "report.md"
    result = CliRunner().invoke(cli.app, ["run", "--dry-run", "--config", str(config), "--state",
                                          str(tmp / "state.db"), "--output", str(out)])
    assert result.exit_code == 0, result.output
    assert "Slack Block Kit preview" in result.output and f"Full report · {out}" in result.output
    assert "Slack message 1 of 1 (webhook: summary, " in result.output
    assert f"\n_Detail in the full report: {out}_\n" in result.output
    assert "*Report details*" not in result.output and "in the thread" not in result.output


def test_webhook_dry_run_is_one_message_with_the_detail_below(env):
    tmp, config = env
    save_config(Config(source_type="postgres", slack_method="webhook", slack_style="full"), config)
    out = tmp / "report.md"
    result = CliRunner().invoke(cli.app, ["run", "--dry-run", "--config", str(config), "--state",
                                          str(tmp / "state.db"), "--output", str(out)])
    assert result.exit_code == 0, result.output
    assert "Slack message 1 of 1 (webhook: summary, then detail, " in result.output
    assert "\n_Detail below is shortened; the full report has all of it._\n\n*Report details*" in result.output
    assert "in the thread" not in result.output
    assert f"_Full report: {out}_" in result.output


def test_run_without_slack_config_fails_unless_dry_run(env, monkeypatch):
    tmp, config = env
    monkeypatch.delenv("MIRQAB_SLACK_TOKEN")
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
    assert "${{ secrets.MIRQAB_SLACK_TOKEN }}" in result.output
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


@pytest.fixture
def interactive(tmp_path, monkeypatch, no_network_or_browser):
    seen = {}

    def source(cfg):
        seen["dsn"] = cfg.postgres_dsn
        return demo_source()

    monkeypatch.setattr(cli, "make_source", source)
    monkeypatch.setattr(cli, "check_token", lambda token: TokenCheck(team="Acme", bot="mirqab"))
    for var in ("MIRQAB_POSTGRES_DSN", "MIRQAB_SLACK_TOKEN", "MIRQAB_CONFIG"):
        monkeypatch.delenv(var, raising=False)
    seen["opened"] = no_network_or_browser
    return tmp_path / "cfg" / "config.toml", seen


def test_init_interactive_writes_config(interactive):
    path, seen = interactive
    answers = "\n".join(["postgres", DSN, "", "bot", TOKEN, "C0123", "n", "none", "n", "7", "y"]) + "\n"
    result = CliRunner().invoke(cli.app, ["init", "--config", str(path)], input=answers)
    assert result.exit_code == 0, result.output
    assert "hunter2" not in result.output and TOKEN not in result.output
    assert "no (monitoring)" in result.output and "no (ad-hoc)" in result.output
    for heading in ("1/5 Database", "2/5 Slack", "3/5 LLM", "4/5 Staging trial (optional)", "5/5 Review period"):
        assert heading in result.output
    assert "CREATE ROLE mirqab_reader LOGIN PASSWORD '<choose a password>';" in result.output
    assert "Read-only access" in result.output and "cannot change data" in result.output
    assert "Token works: workspace Acme, bot mirqab." in result.output
    assert len(seen["opened"]) == 1 and seen["opened"][0].startswith("https://api.slack.com/apps?new_app=1")
    assert "/invite @Mirqab" in result.output
    text = path.read_text()
    assert 'app_roles = [\n    "app",\n]' in text or 'app_roles = ["app"]' in text
    assert "period_days = 7" in text
    assert DSN in text and TOKEN in text
    assert 'provider = "none"' in text
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_init_builds_the_dsn_from_parts(interactive):
    path, seen = interactive
    answers = "\n".join(["postgres", "", "db.internal", "6543", "shop", "reader", "p@ss:w/rd", "", "none",
                         "none", "", "14", "y"]) + "\n"
    result = CliRunner().invoke(cli.app, ["init", "--config", str(path)], input=answers)
    assert result.exit_code == 0, result.output
    assert seen["dsn"] == "postgresql://reader:p%40ss%3Aw%2Frd@db.internal:6543/shop"
    assert load_config(path, env={}).postgres_dsn == seen["dsn"]
    assert "p@ss:w/rd" not in result.output


def test_init_anthropic_llm_without_secret_storage(interactive, monkeypatch):
    path, _ = interactive
    pinged = []
    monkeypatch.setattr(cli.llm_mod, "ping", lambda cfg: pinged.append(cfg.llm_model) or "")
    answers = "\n".join(["postgres", DSN, "", "none", "anthropic", "", "sk-ant-SECRETSECRET", "y", "n",
                         "14", "n"]) + "\n"
    result = CliRunner().invoke(cli.app, ["init", "--config", str(path)], input=answers)
    assert result.exit_code == 0, result.output
    assert "It never sends table rows" in result.output
    assert pinged == ["claude-opus-5-5"] and "The LLM answered." in result.output
    cfg = load_config(path, env={})
    assert (cfg.llm_provider, cfg.llm_model, cfg.llm_api_key, cfg.postgres_dsn) == ("anthropic", "claude-opus-5-5",
                                                                                   "", "")
    assert "Set MIRQAB_LLM_API_KEY in the environment" in result.output
    assert "Set MIRQAB_POSTGRES_DSN in the environment" in result.output
    assert "SECRETSECRET" not in result.output + path.read_text()


def test_init_refuses_a_role_that_can_write_and_writes_nothing(tmp_path, monkeypatch):
    source = demo_source()
    source.responses["readonly"] = [readonly_row(role="app_owner", writable_count=212,
                                                 writable='["Orders", "Users"]', schemas='["public", "sales"]')]
    monkeypatch.setattr(cli, "make_source", lambda cfg: source)
    monkeypatch.setenv("MIRQAB_POSTGRES_DSN", DSN)
    path = tmp_path / "new.toml"
    result = CliRunner().invoke(cli.app, ["init", "--yes", "--config", str(path), "--source", "postgres",
                                          "--slack-method", "none"])
    assert result.exit_code == 1
    assert not path.exists()
    assert ('Role app_owner can INSERT, UPDATE, DELETE or TRUNCATE on 212 tables (for example "Orders", "Users").'
            in result.output)
    assert 'GRANT CONNECT ON DATABASE "shop" TO mirqab_reader;' in result.output
    assert 'GRANT SELECT ON ALL TABLES IN SCHEMA "sales" TO mirqab_reader;' in result.output
    assert "Use this role in the DSN" in result.output
    assert "No config was written" in result.output


@pytest.mark.parametrize("command", [["check"], ["snapshot"], ["run", "--dry-run"]])
def test_commands_refuse_a_superuser(env, monkeypatch, command):
    tmp, config = env
    source = demo_source()
    source.responses["readonly"] = [readonly_row(role="postgres", rolsuper=True)]
    monkeypatch.setattr(cli, "make_source", lambda cfg: source)
    extra = ["--output", str(tmp / "r.md")] if command[0] == "run" else []
    result = CliRunner().invoke(cli.app, command + ["--config", str(config), "--state", str(tmp / "s.db"), *extra])
    assert result.exit_code == 1, result.output
    assert "Role postgres is a superuser." in result.output
    assert "CREATE ROLE mirqab_reader" in result.output
    assert not (tmp / "r.md").exists()


def test_init_non_interactive_keeps_env_secrets_out_of_the_file(tmp_path, env):
    path = tmp_path / "new.toml"
    result = CliRunner().invoke(cli.app, ["init", "--yes", "--config", str(path), "--source", "postgres",
                                          "--slack-method", "bot", "--slack-channel", "C9"])
    assert result.exit_code == 0, result.output
    text = path.read_text()
    assert "hunter2" not in text and TOKEN not in text
    assert 'channel = "C9"' in text and '"app"' in text


def test_check_shows_read_only_access_and_llm(env):
    tmp, config = env
    result = CliRunner().invoke(cli.app, ["check", "--config", str(config), "--state", str(tmp / "s.db")])
    assert result.exit_code == 0, result.output
    assert "Read-only access" in result.output and "role mirqab cannot change data" in result.output
    assert "none (built-in explanations only)" in result.output


def llm_result():
    return LlmExplanations(model="claude-opus-5-5", overview="Two statements use most of the time.",
                           findings={1: Explanation("Closes a session.", "It reads many rows.",
                                                    "Try the candidate on a copy.", "Writes get slower.")})


def test_run_adds_llm_explanations_unless_no_llm(env, monkeypatch):
    tmp, config = env
    cfg = load_config(config, env={})
    cfg.llm_provider = "anthropic"
    cfg.slack_style = "full"
    save_config(cfg, config)
    calls = []
    monkeypatch.setattr(cli.llm_mod, "explain", lambda review, cfg: calls.append(1) or (llm_result(), ""))
    args = ["run", "--dry-run", "--config", str(config), "--state", str(tmp / "s.db"), "--output", str(tmp / "r.md")]
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    assert calls == [1]
    assert "Two statements use most of the time." in result.output
    assert "*In plain words*" in result.output
    assert "Explanations written by claude-opus-5-5 from the measurements shown. Verify before acting." in result.output
    assert "## Overview" in (tmp / "r.md").read_text()
    result = CliRunner().invoke(cli.app, args + ["--no-llm"])
    assert result.exit_code == 0, result.output
    assert calls == [1] and "In plain words" not in result.output


def test_run_continues_when_the_llm_fails(env, monkeypatch):
    tmp, config = env
    cfg = load_config(config, env={})
    cfg.llm_provider = "openai"
    cfg.llm_model = "some-model"
    cfg.slack_style = "full"
    save_config(cfg, config)
    monkeypatch.setattr(cli.llm_mod, "explain", lambda review, cfg: (None, "the API key was rejected (HTTP 401)"))
    result = CliRunner().invoke(cli.app, ["run", "--dry-run", "--config", str(config), "--state", str(tmp / "s.db"),
                                          "--output", str(tmp / "r.md")])
    assert result.exit_code == 0, result.output
    assert "LLM explanations skipped: the API key was rejected (HTTP 401)" in result.output
    assert "*What is wrong*" in result.output and "In plain words" not in result.output


def test_init_metabase_prints_the_how_to(interactive, monkeypatch):
    path, _ = interactive
    monkeypatch.setattr(cli, "_print_metabase_databases", lambda cfg: None)
    answers = "\n".join(["metabase", "https://mb.example.com", "mb_SECRETKEY123456", "7", "", "webhook",
                         "https://hooks.slack.com/services/T/B/SECRETHOOK", "n", "none", "n", "14", "y"]) + "\n"
    result = CliRunner().invoke(cli.app, ["init", "--config", str(path)], input=answers)
    assert result.exit_code == 0, result.output
    assert "Admin → Settings → Authentication → API keys" in result.output
    assert "Do not use the Administrators group" in result.output
    assert "CREATE ROLE mirqab_reader" in result.output
    assert "Incoming Webhooks" in result.output
    cfg = load_config(path, env={})
    assert (cfg.source_type, cfg.metabase_database_id, cfg.slack_method) == ("metabase", 7, "webhook")
    assert "SECRETKEY" not in result.output and "SECRETHOOK" not in result.output


def test_init_yes_keeps_the_env_llm_key_out_of_the_file(tmp_path, env, monkeypatch):
    monkeypatch.setenv("MIRQAB_LLM_API_KEY", "sk-ant-FROMENV-123456")
    path = tmp_path / "llm.toml"
    result = CliRunner().invoke(cli.app, ["init", "--yes", "--config", str(path), "--source", "postgres",
                                          "--slack-method", "none", "--llm-provider", "anthropic"])
    assert result.exit_code == 0, result.output
    text = path.read_text()
    assert 'provider = "anthropic"' in text and 'model = "claude-opus-5-5"' in text
    assert "FROMENV" not in text
    assert "MIRQAB_LLM_API_KEY is read from the environment" in result.output


def test_init_yes_without_llm_flag_keeps_everything_local(tmp_path, env):
    path = tmp_path / "local.toml"
    result = CliRunner().invoke(cli.app, ["init", "--yes", "--config", str(path), "--source", "postgres",
                                          "--slack-method", "none"])
    assert result.exit_code == 0, result.output
    assert not load_config(path, env={}).llm_enabled()


def test_init_yes_openai_needs_a_model(tmp_path, env):
    result = CliRunner().invoke(cli.app, ["init", "--yes", "--config", str(tmp_path / "o.toml"), "--source",
                                          "postgres", "--slack-method", "none", "--llm-provider", "openai"])
    assert result.exit_code == 2
    assert "--yes needs a value for: Model name" in result.output


def test_output_names_the_markdown_report_the_slides_and_the_html_report_side_by_side():
    from pathlib import Path

    three = (Path("out/r.md"), Path("out/r-slides.html"), Path("out/r-details.html"))
    assert cli.report_paths(Path("out/r.md")) == three
    assert cli.report_paths(Path("out/r.HTML")) == three
    assert cli.report_paths(Path("out/r.htm")) == three
    assert cli.report_paths(Path("report")) == (Path("report.md"), Path("report-slides.html"),
                                                Path("report-details.html"))
    assert cli.report_paths(Path("out/v1.2")) == (Path("out/v1.2.md"), Path("out/v1.2-slides.html"),
                                                  Path("out/v1.2-details.html"))


def test_compare_json_stays_valid_when_a_secret_matches_its_text(monkeypatch, capsys):
    import json
    from pathlib import Path

    import jsonschema
    import typer

    from mirqab.models import CompareStatement, Comparison

    before, after = (CompareStatement(f"SELECT {n}", "SELECT", "file", []) for n in (1, 2))
    comparison = Comparison("101", "shop", "fake://demo", "17.2", NOW, before, after,
                            sentence="could not connect with mirqab")
    config = Config(source_type="postgres", postgres_dsn="postgresql://reader:mirqab@db/shop", slack_token="2026",
                    llm_api_key="null", trial_dsn="postgresql://t:untested@staging/shop")
    monkeypatch.setattr(cli, "_compare", lambda *args: (comparison, config))
    with pytest.raises(typer.Exit):
        cli.compare(queryid="101", after="-", json_out=True)
    doc = json.loads(capsys.readouterr().out)
    schema = Path(__file__).resolve().parent.parent / "docs" / "compare.schema.json"
    jsonschema.Draft202012Validator(json.loads(schema.read_text())).validate(doc)
    assert doc["mirqab_version"] and doc["generated_at"].startswith("2026-")
    assert doc["sentence"] == "could not connect with ****"
