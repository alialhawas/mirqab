import stat

import pytest

from mirqab.config import (
    Config,
    ConfigError,
    ReviewSettings,
    TrialSettings,
    load_config,
    mask,
    mask_dsn,
    redact,
    save_config,
    to_toml,
)


def test_save_is_mode_0600_and_round_trips(tmp_path):
    cfg = Config(source_type="metabase", metabase_url="https://mb", metabase_api_key="test-key",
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
    loaded = load_config(path, env={"MIRQAB_LLM_API_KEY": "test-env-key"})
    assert loaded.llm_api_key == "test-env-key"
    assert "test-env-key" in loaded.secrets()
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


STAGING = "postgresql://trial:pw@Staging.internal/app"
STAGING_TARGET = "staging.internal:5432/app"
PRODUCTION = "postgresql://trial:pw@prod.internal:5432/app"


@pytest.mark.parametrize("stored, target, env_dsn, allowed", [
    pytest.param(STAGING, STAGING_TARGET, None, True, id="stored and confirmed"),
    pytest.param("", STAGING_TARGET, STAGING, True, id="confirmed, supplied by the environment"),
    pytest.param("", STAGING_TARGET, "host=STAGING.internal port=5432 dbname=app user=other password=x", True,
                 id="same target, other role and spelling"),
    pytest.param(STAGING, STAGING_TARGET, PRODUCTION, False, id="environment points elsewhere"),
    pytest.param(STAGING, STAGING_TARGET, STAGING.replace("/app", "/other"), False, id="other database"),
    pytest.param(STAGING, STAGING_TARGET, STAGING.replace("internal", "internal:5433"), False, id="other port"),
    pytest.param("", STAGING_TARGET, STAGING + "?hostaddr=10.0.0.9", False, id="host name kept, address overridden"),
    pytest.param("", STAGING_TARGET, "not a dsn", False, id="unreadable connection string"),
    pytest.param(STAGING, "", None, True, id="legacy, stored in the file"),
    pytest.param(STAGING, "", STAGING, True, id="legacy, environment repeats the file"),
    pytest.param(STAGING, "", PRODUCTION, False, id="legacy, environment override"),
    pytest.param("", "", STAGING, False, id="legacy, only in the environment"),
])
def test_the_trial_runs_only_on_the_database_that_was_confirmed(tmp_path, monkeypatch, stored, target, env_dsn,
                                                                allowed):
    for var in ("PGHOST", "PGPORT", "PGDATABASE", "PGHOSTADDR", "PGSERVICE"):
        monkeypatch.delenv(var, raising=False)
    path = tmp_path / "c.toml"
    dsn = f'dsn = "{stored}"\n' if stored else ""
    confirmed = f'confirmed_target = "{target}"\n' if target else ""
    path.write_text(f"[trial]\n{dsn}confirmed_not_production = true\n{confirmed}")
    cfg = load_config(path, env={"MIRQAB_TRIAL_DSN": env_dsn} if env_dsn else {})
    assert cfg.trial_configured() is allowed
    assert bool(cfg.trial_refusal()) is not allowed
    assert "pw" not in cfg.trial_refusal()


@pytest.mark.parametrize("confirmed, used, environment, same", [
    pytest.param("service=staging dbname=app", "service=prod dbname=app", {"PGHOST": "bastion"}, False,
                 id="two services behind one PGHOST"),
    pytest.param("service=staging", "service=Staging", {}, False, id="service names are case-sensitive"),
    pytest.param("service=staging host=db", "service=prod host=db", {}, False, id="the service can set hostaddr"),
    pytest.param("service=staging dbname=app", "host=bastion dbname=app", {"PGHOST": "bastion"}, False,
                 id="a service and the host PGHOST names"),
    pytest.param("service=staging host=a", "service=staging host=b", {}, False, id="one service, other host"),
    pytest.param("service=staging port=1", "service=staging port=2", {}, False, id="one service, other port"),
    pytest.param("service=staging dbname=a", "service=staging dbname=b", {}, False, id="one service, other database"),
    pytest.param("service=staging dbname=app", "service=staging dbname=app user=x password=y", {}, True,
                 id="one service, other role"),
    pytest.param("dbname=app", "host=bastion port=6432 dbname=app", {"PGHOST": "bastion", "PGPORT": "6432"}, True,
                 id="no service: PG* variables still count"),
])
def test_a_service_is_part_of_the_confirmed_target(monkeypatch, confirmed, used, environment, same):
    for var in ("PGHOST", "PGPORT", "PGDATABASE", "PGHOSTADDR", "PGSERVICE", "PGUSER"):
        monkeypatch.delenv(var, raising=False)
    for var, value in environment.items():
        monkeypatch.setenv(var, value)
    cfg = Config(source_type="postgres")
    cfg.confirm_trial(confirmed)
    cfg.trial_dsn = used
    assert cfg.trial_configured() is same


@pytest.mark.parametrize("dsn", ["service=staging", "service=staging dbname=app", "dbname=app"])
def test_variables_do_not_replace_what_a_service_supplies(monkeypatch, dsn):
    for var in ("PGHOSTADDR", "PGHOST", "PGPORT", "PGDATABASE", "PGUSER"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("PGSERVICE", "staging")
    cfg = Config(source_type="postgres")
    cfg.confirm_trial(dsn)
    for var, value in (("PGHOST", "bastion"), ("PGPORT", "6432"), ("PGDATABASE", "other"), ("PGUSER", "bob")):
        monkeypatch.setenv(var, value)
    assert cfg.trial_configured()
    if "service" not in dsn:
        monkeypatch.setenv("PGSERVICE", "prod")
        assert not cfg.trial_configured()


def test_confirming_a_trial_database_stores_its_target_without_credentials(tmp_path):
    cfg = Config(source_type="postgres")
    cfg.confirm_trial("postgresql://trial_role:s3cr3t@staging.internal:6432/app")
    assert cfg.trial.confirmed_target == "staging.internal:6432/app" and cfg.trial_configured()
    text = to_toml(cfg, include_secrets=False)
    assert 'confirmed_target = "staging.internal:6432/app"' in text and "trial_role" not in text
    cfg.trial_dsn = PRODUCTION
    assert not cfg.trial_configured()
    path = save_config(Config(trial_dsn=STAGING, trial=TrialSettings(confirmed_not_production=True)),
                       tmp_path / "c.toml")
    assert "confirmed_target" not in path.read_text()


def test_confirmed_target_must_be_text(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text("[trial]\nconfirmed_target = 5\n")
    with pytest.raises(ConfigError, match="confirmed_target"):
        load_config(path, env={})


TIMEOUTS = [("review", "measure_timeout_ms"), ("trial", "statement_timeout_ms"), ("trial", "build_timeout_s"),
            ("compare", "production_timeout_ms")]
POSITIVE = [("review", "measure_max_mean_ms")]
WHOLE_OR_ZERO = [("review", "period_days"), ("review", "min_calls"), ("review", "max_findings"),
                 ("review", "unused_index_days"), ("review", "big_table_rows"), ("trial", "runs")]
NUMBER_OR_ZERO = [("review", "min_time_share_pct"), ("review", "unused_index_min_mb"),
                  ("compare", "max_production_mean_ms"), ("compare", "max_cost_ratio"),
                  ("compare", "min_block_reduction_pct")]
NEVER_VALID = ["-1", "-0.5", "inf", "-inf", "nan", "true", "false", '"14"']


@pytest.mark.parametrize("section, key, value", [
    pytest.param(section, key, value, id=f"{section}.{key} = {value}")
    for keys, values in ((TIMEOUTS, [*NEVER_VALID, "0", "0.0", "14.5"]), (POSITIVE, [*NEVER_VALID, "0", "0.0"]),
                         (WHOLE_OR_ZERO, [*NEVER_VALID, "14.5"]), (NUMBER_OR_ZERO, NEVER_VALID))
    for section, key in keys for value in values
])
def test_a_number_out_of_range_is_refused(tmp_path, section, key, value):
    path = tmp_path / "c.toml"
    path.write_text(f"[{section}]\n{key} = {value}\n")
    with pytest.raises(ConfigError, match=rf"\[{section}\] {key} in .* must be "):
        load_config(path, env={})


WHOLE = [("7", 7), ("14.0", 14), ("1e3", 1000)]


@pytest.mark.parametrize("section, key, value, expected", [
    pytest.param(section, key, value, expected, id=f"{section}.{key} = {value}")
    for keys, values in ((TIMEOUTS, WHOLE), (POSITIVE, [("1", 1), ("0.5", 0.5)]),
                         (WHOLE_OR_ZERO, [*WHOLE, ("0", 0), ("0.0", 0)]),
                         (NUMBER_OR_ZERO, [("0", 0), ("0.0", 0.0), ("0.5", 0.5), ("7", 7)]))
    for section, key in keys for value, expected in values
])
def test_a_number_in_range_is_loaded(tmp_path, section, key, value, expected):
    path = tmp_path / "c.toml"
    path.write_text(f"[{section}]\n{key} = {value}\n")
    loaded = getattr(getattr(load_config(path, env={}), section), key)
    assert (loaded, type(loaded)) == (expected, type(expected))


SWITCHES = [("trial", "confirmed_not_production"), ("trial", "index_evidence"), ("compare", "production_analyze")]


@pytest.mark.parametrize("section, key, value", [
    pytest.param(section, key, value, id=f"{section}.{key} = {value}")
    for section, key in SWITCHES for value in ('"false"', "0", "1", "[]")
])
def test_a_switch_that_is_not_true_or_false_is_refused(tmp_path, section, key, value):
    path = tmp_path / "c.toml"
    path.write_text(f"[{section}]\n{key} = {value}\n")
    with pytest.raises(ConfigError, match=rf"\[{section}\] {key} in .* must be true or false"):
        load_config(path, env={})


@pytest.mark.parametrize("section, key", SWITCHES)
@pytest.mark.parametrize("value", [True, False])
def test_a_switch_is_loaded(tmp_path, section, key, value):
    path = tmp_path / "c.toml"
    path.write_text(f"[{section}]\n{key} = {str(value).lower()}\n")
    assert getattr(getattr(load_config(path, env={}), section), key) is value
