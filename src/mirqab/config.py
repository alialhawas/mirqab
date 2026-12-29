import math
import os
import re
import tomllib
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import psycopg
import tomli_w
from psycopg.conninfo import conninfo_to_dict

ENV_SECRETS = {
    "metabase_api_key": "MIRQAB_METABASE_API_KEY",
    "postgres_dsn": "MIRQAB_POSTGRES_DSN",
    "slack_token": "MIRQAB_SLACK_TOKEN",
    "slack_webhook_url": "MIRQAB_SLACK_WEBHOOK_URL",
    "llm_api_key": "MIRQAB_LLM_API_KEY",
    "trial_dsn": "MIRQAB_TRIAL_DSN",
}

LLM_PROVIDERS = ("anthropic", "openai", "none")
HYPOTHETICAL_MODES = ("auto", "off")
MEASURE_OFF = "off"
MEASURE_UNEXPLAINED = "unexplained"
MEASURE_ALL = "all"
MEASURE_MODES = (MEASURE_OFF, MEASURE_UNEXPLAINED, MEASURE_ALL)
SLACK_STYLES = ("short", "full")
# The numeric settings: the type, whether 0 is allowed (PostgreSQL reads a timeout of 0 as no limit), and the unit named
# in the error.
NUMBER_SETTINGS = {
    "review": {
        "period_days": (int, True, "days"),
        "min_calls": (int, True, "calls"),
        "min_time_share_pct": (int | float, True, "percent"),
        "max_findings": (int, True, "findings"),
        "unused_index_min_mb": (int | float, True, "megabytes"),
        "unused_index_days": (int, True, "days"),
        "big_table_rows": (int, True, "rows"),
        "measure_timeout_ms": (int, False, "milliseconds"),
        "measure_max_mean_ms": (int | float, False, "milliseconds"),
    },
    "trial": {
        "runs": (int, True, "runs"),
        "statement_timeout_ms": (int, False, "milliseconds"),
        "build_timeout_s": (int, False, "seconds"),
    },
    "compare": {
        "max_production_mean_ms": (int | float, True, "milliseconds"),
        "max_cost_ratio": (int | float, True, ""),
        "min_block_reduction_pct": (int | float, True, "percent"),
        "production_timeout_ms": (int, False, "milliseconds"),
    },
}
TRIAL_RECONFIRM = "correct it, or run `mirqab init --trial` with it to check and confirm that database"
# Keys of the JSON documents whose text values come from a fixed set in docs/*.schema.json, plus the engine version.
FIXED_VALUE_KEYS = frozenset({"mirqab_version", "compares", "confidence", "group", "kind", "method",
                              "not_counted_reason", "origin", "outcome", "result", "rule", "status", "verdict"})


class ConfigError(Exception):
    pass


def default_config_path() -> Path:
    if env := os.environ.get("MIRQAB_CONFIG"):
        return Path(env).expanduser()
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "mirqab" / "config.toml"


def default_state_path() -> Path:
    if env := os.environ.get("MIRQAB_STATE"):
        return Path(env).expanduser()
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return base / "mirqab" / "state.db"


@dataclass
class ReviewSettings:
    period_days: int = 14
    app_roles: list[str] = field(default_factory=list)
    min_calls: int = 1000
    min_time_share_pct: float = 1.0
    max_findings: int = 8
    unused_index_min_mb: float = 10
    unused_index_days: int = 30
    big_table_rows: int = 100_000
    hypothetical_indexes: str = "auto"
    measure_findings: str = MEASURE_OFF
    measure_timeout_ms: int = 10_000
    measure_max_mean_ms: float = 2000.0

    def hypothetical_enabled(self) -> bool:
        return self.hypothetical_indexes != "off"


@dataclass
class TrialSettings:
    confirmed_not_production: bool = False
    confirmed_target: str = ""
    runs: int = 3
    statement_timeout_ms: int = 30_000
    build_timeout_s: int = 600
    index_evidence: bool = False


@dataclass
class CompareSettings:
    production_analyze: bool = True
    max_production_mean_ms: float = 2000.0
    max_cost_ratio: float = 10.0
    min_block_reduction_pct: float = 50.0
    production_timeout_ms: int = 10_000


@dataclass
class Config:
    source_type: str = ""
    metabase_url: str = ""
    metabase_api_key: str = ""
    metabase_database_id: int = 0
    postgres_dsn: str = ""
    slack_method: str = ""
    slack_token: str = ""
    slack_channel: str = ""
    slack_webhook_url: str = ""
    slack_style: str = "short"
    llm_provider: str = ""
    llm_model: str = ""
    llm_base_url: str = ""
    llm_api_key: str = ""
    trial_dsn: str = ""
    trial_dsn_overridden: bool = field(default=False, repr=False, compare=False)
    review: ReviewSettings = field(default_factory=ReviewSettings)
    trial: TrialSettings = field(default_factory=TrialSettings)
    compare: CompareSettings = field(default_factory=CompareSettings)

    def secrets(self) -> list[str]:
        return [s for s in (self.metabase_api_key, self.postgres_dsn, self.slack_token,
                            self.slack_webhook_url, self.llm_api_key, dsn_password(self.postgres_dsn),
                            self.trial_dsn, dsn_password(self.trial_dsn)) if s]

    def trial_configured(self) -> bool:
        return bool(self.trial_dsn and self.trial.confirmed_not_production and not self.trial_mismatch())

    def trial_mismatch(self) -> str:
        """Why the confirmation that the trial database is not production does not cover the connection string in use,
        or "" when it does (or no trial was confirmed)."""
        if not (self.trial_dsn and self.trial.confirmed_not_production):
            return ""
        target, confirmed = dsn_target(self.trial_dsn), self.trial.confirmed_target
        if (target == confirmed) if confirmed else not self.trial_dsn_overridden:
            return ""
        where = target or "a database Mirqab cannot identify"
        if confirmed:
            return f"{confirmed} was confirmed as not production, but the trial connection string points at {where}"
        return (f"MIRQAB_TRIAL_DSN points at {where}, and the config file does not say that this is the database that "
                "was confirmed as not production")

    def trial_refusal(self) -> str:
        """`trial_mismatch` with what to do about it."""
        mismatch = self.trial_mismatch()
        return f"{mismatch}; {TRIAL_RECONFIRM}" if mismatch else ""

    def confirm_trial(self, dsn: str) -> None:
        self.trial_dsn = dsn
        self.trial.confirmed_not_production, self.trial.confirmed_target = True, dsn_target(dsn)

    def clear_trial(self) -> None:
        self.trial_dsn = ""
        self.trial = TrialSettings()

    def llm_enabled(self) -> bool:
        return self.llm_provider in ("anthropic", "openai")

    def slack_configured(self) -> bool:
        if self.slack_method == "bot":
            return bool(self.slack_token and self.slack_channel)
        if self.slack_method == "webhook":
            return bool(self.slack_webhook_url)
        return False


def _checked_numbers(section: str, raw: dict, path: Path) -> dict:
    """The section with its numbers checked; a whole number written as a float (14.0, 1e3) becomes an int."""
    checked = dict(raw)
    for name, (kinds, zero, unit) in NUMBER_SETTINGS[section].items():
        if name not in raw:
            continue
        value = raw[name]
        if kinds is int and isinstance(value, float) and value.is_integer():
            value = int(value)
        if isinstance(value, bool) or not isinstance(value, kinds) or not 0 <= value < math.inf \
                or (value == 0 and not zero):
            what = ("zero or " if zero else "") + ("a positive whole number" if kinds is int else "a positive number")
            raise ConfigError(f"[{section}] {name} in {path} must be {what}" + (f" of {unit}" if unit else ""))
        checked[name] = value
    return checked


def _check_switches(section: str, raw: dict, settings: type, path: Path) -> None:
    for name, setting in settings.__dataclass_fields__.items():
        if setting.type is bool and not isinstance(raw.get(name, False), bool):
            raise ConfigError(f"[{section}] {name} in {path} must be true or false")


def load_config(path: Path | None = None, *, env: dict[str, str] | None = None) -> Config:
    env = os.environ if env is None else env
    path = path or default_config_path()
    raw: dict = {}
    if path.exists():
        try:
            raw = tomllib.loads(path.read_text())
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{path} is not valid TOML: {exc}") from None
    source = raw.get("source", {})
    slack = raw.get("slack", {})
    llm = raw.get("llm", {})
    review_raw = raw.get("review", {})
    known = ReviewSettings.__dataclass_fields__
    unknown = sorted(set(review_raw) - set(known))
    if unknown:
        raise ConfigError(f"unknown [review] settings in {path}: {', '.join(unknown)}")
    if review_raw.get("hypothetical_indexes", "auto") not in HYPOTHETICAL_MODES:
        raise ConfigError(f'[review] hypothetical_indexes in {path} must be "auto" or "off"')
    if review_raw.get("measure_findings", MEASURE_OFF) not in MEASURE_MODES:
        raise ConfigError(f'[review] measure_findings in {path} must be "off", "unexplained" or "all"')
    review_raw = _checked_numbers("review", review_raw, path)
    _check_switches("review", review_raw, ReviewSettings, path)
    trial_raw = dict(raw.get("trial", {}))
    trial_dsn = trial_raw.pop("dsn", "")
    unknown = sorted(set(trial_raw) - set(TrialSettings.__dataclass_fields__))
    if unknown:
        raise ConfigError(f"unknown [trial] settings in {path}: {', '.join(unknown)}")
    trial_raw = _checked_numbers("trial", trial_raw, path)
    _check_switches("trial", trial_raw, TrialSettings, path)
    if not isinstance(trial_raw.get("confirmed_target", ""), str):
        raise ConfigError(f"[trial] confirmed_target in {path} must be text")
    compare_raw = raw.get("compare", {})
    unknown = sorted(set(compare_raw) - set(CompareSettings.__dataclass_fields__))
    if unknown:
        raise ConfigError(f"unknown [compare] settings in {path}: {', '.join(unknown)}")
    compare_raw = _checked_numbers("compare", compare_raw, path)
    _check_switches("compare", compare_raw, CompareSettings, path)
    if slack.get("style", "short") not in SLACK_STYLES:
        raise ConfigError(f'[slack] style in {path} must be "short" or "full"')
    provider = llm.get("provider", "")
    if provider and provider not in LLM_PROVIDERS:
        raise ConfigError(f"[llm] provider in {path} must be one of {', '.join(LLM_PROVIDERS)}")
    cfg = Config(
        source_type=source.get("type", ""),
        metabase_url=source.get("url", ""),
        metabase_api_key=source.get("api_key", ""),
        metabase_database_id=int(source.get("database_id", 0) or 0),
        postgres_dsn=source.get("dsn", ""),
        slack_method=slack.get("method", ""),
        slack_token=slack.get("token", ""),
        slack_channel=slack.get("channel", ""),
        slack_webhook_url=slack.get("webhook_url", ""),
        slack_style=slack.get("style", "short"),
        llm_provider=provider,
        llm_model=llm.get("model", ""),
        llm_base_url=llm.get("base_url", ""),
        llm_api_key=llm.get("api_key", ""),
        trial_dsn=trial_dsn,
        review=ReviewSettings(**review_raw),
        trial=TrialSettings(**trial_raw),
        compare=CompareSettings(**compare_raw),
    )
    for attr, var in ENV_SECRETS.items():
        if env.get(var):
            setattr(cfg, attr, env[var])
    cfg.trial_dsn_overridden = cfg.trial_dsn != trial_dsn and (
        not trial_dsn or dsn_target(cfg.trial_dsn) != dsn_target(trial_dsn))
    if not cfg.source_type:
        if cfg.postgres_dsn:
            cfg.source_type = "postgres"
        elif cfg.metabase_url and cfg.metabase_api_key:
            cfg.source_type = "metabase"
    if not cfg.slack_method:
        if cfg.slack_token and cfg.slack_channel:
            cfg.slack_method = "bot"
        elif cfg.slack_webhook_url:
            cfg.slack_method = "webhook"
    return cfg


def to_toml(cfg: Config, *, include_secrets: bool = True) -> str:
    def keep(value):
        return value if include_secrets else ""

    source: dict = {"type": cfg.source_type}
    if cfg.source_type == "metabase":
        source |= {"url": cfg.metabase_url, "database_id": cfg.metabase_database_id,
                   "api_key": keep(cfg.metabase_api_key)}
    elif cfg.source_type == "postgres":
        source |= {"dsn": keep(cfg.postgres_dsn)}
    slack: dict = {"method": cfg.slack_method}
    if cfg.slack_method == "bot":
        slack |= {"token": keep(cfg.slack_token), "channel": cfg.slack_channel}
    elif cfg.slack_method == "webhook":
        slack |= {"webhook_url": keep(cfg.slack_webhook_url)}
    if cfg.slack_method and cfg.slack_style != "short":
        slack["style"] = cfg.slack_style
    doc = {"source": _drop_empty(source), "slack": _drop_empty(slack)}
    if cfg.llm_provider:
        llm: dict = {"provider": cfg.llm_provider}
        if cfg.llm_enabled():
            llm |= {"model": cfg.llm_model, "api_key": keep(cfg.llm_api_key)}
        if cfg.llm_provider == "openai":
            llm["base_url"] = cfg.llm_base_url
        doc["llm"] = _drop_empty(llm)
    doc["review"] = asdict(cfg.review)
    if cfg.trial.confirmed_not_production:
        doc["trial"] = _drop_empty({"dsn": keep(cfg.trial_dsn), **asdict(cfg.trial)})
    if cfg.compare != CompareSettings():
        doc["compare"] = asdict(cfg.compare)
    return tomli_w.dumps(doc)


def save_config(cfg: Config, path: Path | None = None) -> Path:
    path = path or default_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(to_toml(cfg))
    os.chmod(path, 0o600)
    return path


def _drop_empty(d: dict) -> dict:
    return {k: v for k, v in d.items() if v not in ("", None)}


def dsn_password(dsn: str) -> str:
    if not dsn:
        return ""
    if m := re.match(r"^[a-z]+://[^:/@]*:([^@]*)@", dsn):
        return m.group(1)
    if m := re.search(r"\bpassword\s*=\s*('(?:[^'\\]|\\.)*'|\S+)", dsn):
        return m.group(1).strip("'")
    return ""


def dsn_target(dsn: str) -> str:
    """The database a connection string reaches, as host:port/dbname without role or password; "" when it cannot be
    read. What the string leaves out comes from the PG* variables, as in libpq. With a service, the service file comes
    before those variables and is not read here: the target is then the service name and what the string itself says."""
    try:
        parts = conninfo_to_dict(dsn)
    except psycopg.ProgrammingError:
        return ""

    def part(key: str, var: str) -> str:
        return str(parts.get(key) or ("" if service else os.environ.get(var)) or "")

    service = str(parts.get("service") or os.environ.get("PGSERVICE") or "")
    host = (part("hostaddr", "PGHOSTADDR") or part("host", "PGHOST")).lower()
    port = part("port", "PGPORT")
    database = part("dbname", "PGDATABASE") or part("user", "PGUSER")
    if service:
        address = f" {host}:{port}" if host or port else ""
        return f"service={service}{address}/{database}"
    return f"{host or 'localhost'}:{port or '5432'}/{database}"


def mask(secret: str) -> str:
    if not secret:
        return "(not set)"
    if len(secret) <= 12:
        return "****"
    return f"{secret[:4]}…{secret[-4:]}"


def mask_dsn(dsn: str) -> str:
    dsn = re.sub(r"^([a-z]+://[^:/@]*:)[^@]*@", r"\1****@", dsn)
    return re.sub(r"\b(password\s*=\s*)('(?:[^'\\]|\\.)*'|\S+)", r"\1****", dsn)


def redact(text: str, secrets: list[str]) -> str:
    for secret in sorted(set(secrets), key=len, reverse=True):
        if secret and len(secret) >= 4:
            text = text.replace(secret, "****")
    return text


def redact_document(document: Any, secrets: list[str]) -> Any:
    """`redact` for a JSON document, before it is serialised: only text values are masked. Keys, dates and the values of
    FIXED_VALUE_KEYS stay as they are, so the result still follows the document's schema."""
    if isinstance(document, dict):
        return {k: v if k in FIXED_VALUE_KEYS and isinstance(v, str) else redact_document(v, secrets)
                for k, v in document.items()}
    if isinstance(document, list):
        return [redact_document(v, secrets) for v in document]
    if isinstance(document, str) and not _is_iso_date(document):
        return redact(document, secrets)
    return document


def _is_iso_date(text: str) -> bool:
    if not re.match(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:|$)", text):
        return False
    try:
        datetime.fromisoformat(text)
    except ValueError:
        return False
    return True
