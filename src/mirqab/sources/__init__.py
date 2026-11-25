from mirqab.config import Config, ConfigError
from mirqab.sources.base import Source, SourceError, UnsafeQueryError, check_read_only, query_all

__all__ = ["Source", "SourceError", "UnsafeQueryError", "check_read_only", "make_source", "query_all", "source_name"]


def make_source(cfg: Config) -> Source:
    if cfg.source_type == "metabase":
        if not (cfg.metabase_url and cfg.metabase_api_key and cfg.metabase_database_id):
            raise ConfigError("Metabase source needs url, api key (MIRQAB_METABASE_API_KEY) and database id")
        from mirqab.sources.metabase import MetabaseSource

        return MetabaseSource(cfg.metabase_url, cfg.metabase_api_key, cfg.metabase_database_id)
    if cfg.source_type == "postgres":
        if not cfg.postgres_dsn:
            raise ConfigError("PostgreSQL source needs a DSN (MIRQAB_POSTGRES_DSN)")
        from mirqab.sources.postgres import PostgresSource

        return PostgresSource(cfg.postgres_dsn)
    raise ConfigError("no database configured: run `mirqab init` or set MIRQAB_POSTGRES_DSN")


def source_name(cfg: Config) -> str:
    """The configured source's `Source.name`, without connecting to it."""
    if cfg.source_type == "metabase" and cfg.metabase_url and cfg.metabase_database_id:
        from mirqab.sources.metabase import metabase_name

        return metabase_name(cfg.metabase_url, cfg.metabase_database_id)
    if cfg.source_type == "postgres" and cfg.postgres_dsn:
        from mirqab.sources.postgres import describe_dsn

        return describe_dsn(cfg.postgres_dsn)
    raise ConfigError("no database configured: run `mirqab init` or set MIRQAB_POSTGRES_DSN")
