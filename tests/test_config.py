import stat

import pytest

from mirqab.config import (
    Config,
    ConfigError,
    ReviewSettings,
    load_config,
    mask,
    mask_dsn,
    redact,
    save_config,
    to_toml,
)


def test_save_is_mode_0600_and_round_trips(tmp_path):
    cfg = Config(source_type="metabase", metabase_url="https://mb", metabase_api_key="mb_key_1234567890abc",
                 metabase_database_id=2, slack_method="bot", slack_token="xoxb-abcdefghijklmnop",
                 slack_channel="C1", review=ReviewSettings(app_roles=["app"], period_days=7))
    path = save_config(cfg, tmp_path / "dir" / "config.toml")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    loaded = load_config(path, env={})
    assert loaded == cfg


def test_env_secrets_take_precedence(tmp_path):
    path = tmp_path / "c.toml"
    save_config(Config(source_type="postgres", postgres_dsn="postgresql://file@db/app"), path)
    env = {"MIRQAB_POSTGRES_DSN": "postgresql://env@db/app", "MIRQAB_SLACK_WEBHOOK_URL": "https://hooks/x"}
    cfg = load_config(path, env=env)
    assert cfg.postgres_dsn == "postgresql://env@db/app"
    assert cfg.slack_method == "webhook"


def test_env_only_configuration(tmp_path):
    cfg = load_config(tmp_path / "missing.toml", env={"MIRQAB_POSTGRES_DSN": "host=db dbname=app"})
    assert cfg.source_type == "postgres"
    assert cfg.review == ReviewSettings()


def test_unknown_review_setting_is_an_error(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text("[review]\nperiod_dayz = 3\n")
    with pytest.raises(ConfigError, match="period_dayz"):
        load_config(path, env={})


def test_masking_and_redaction():
    assert mask("xoxb-1234567890-abcdef") == "xoxb…cdef"
    assert mask("short") == "****"
    assert mask("") == "(not set)"
    assert mask_dsn("postgresql://reader:s3cr3t@db:5432/app") == "postgresql://reader:****@db:5432/app"
    assert mask_dsn("host=db password='a b' dbname=app") == "host=db password=**** dbname=app"
    cfg = Config(postgres_dsn="postgresql://reader:s3cr3t@db/app", slack_token="xoxb-SECRET")
    assert "s3cr3t" not in redact("failed for postgresql://reader:s3cr3t@db/app", cfg.secrets())


def test_toml_without_secrets():
    cfg = Config(source_type="postgres", postgres_dsn="postgresql://u:pw@db/app", slack_method="bot",
                 slack_token="xoxb-secret", slack_channel="C1")
    text = to_toml(cfg, include_secrets=False)
    assert "pw@" not in text and "xoxb" not in text and 'channel = "C1"' in text


def test_llm_settings_round_trip_and_env_key(tmp_path):
    cfg = Config(source_type="postgres", postgres_dsn="postgresql://u:pw@db/app", llm_provider="openai",
                 llm_model="local-model", llm_base_url="http://llm.local/v1", llm_api_key="sk-local-123456789")
    path = save_config(cfg, tmp_path / "c.toml")
    assert load_config(path, env={}) == cfg
    loaded = load_config(path, env={"MIRQAB_LLM_API_KEY": "sk-from-env-987654321"})
    assert loaded.llm_api_key == "sk-from-env-987654321"
    assert "sk-from-env-987654321" in loaded.secrets()
    assert "sk-local" not in to_toml(cfg, include_secrets=False)


def test_llm_none_is_stored_and_disabled(tmp_path):
    path = save_config(Config(source_type="postgres", llm_provider="none"), tmp_path / "c.toml")
    assert '[llm]\nprovider = "none"' in path.read_text()
    cfg = load_config(path, env={})
    assert cfg.llm_provider == "none" and not cfg.llm_enabled()
    assert not load_config(tmp_path / "missing.toml", env={}).llm_enabled()


def test_unknown_llm_provider_is_an_error(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text('[llm]\nprovider = "gemini"\n')
    with pytest.raises(ConfigError, match="provider"):
        load_config(path, env={})


def test_build_dsn_encodes_every_part():
    from mirqab.sources.postgres import build_dsn

    assert build_dsn("db", 5432, "my db", "reader", "p@ss:w/rd") == "postgresql://reader:p%40ss%3Aw%2Frd@db:5432/my%20db"
    assert build_dsn("::1", 5432, "app", "u", "") == "postgresql://u@[::1]:5432/app"
