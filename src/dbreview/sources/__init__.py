from dbreview.config import Config, ConfigError
from dbreview.sources.base import Source, SourceError, UnsafeQueryError, check_read_only, query_all

__all__ = ["Source", "SourceError", "UnsafeQueryError", "check_read_only", "make_source", "query_all"]


def make_source(cfg: Config) -> Source:
    if cfg.source_type == "metabase":
        if not (cfg.metabase_url and cfg.metabase_api_key and cfg.metabase_database_id):
            raise ConfigError("Metabase source needs url, api key (DBREVIEW_METABASE_API_KEY) and database id")
        from dbreview.sources.metabase import MetabaseSource

        return MetabaseSource(cfg.metabase_url, cfg.metabase_api_key, cfg.metabase_database_id)
    if cfg.source_type == "postgres":
        if not cfg.postgres_dsn:
            raise ConfigError("PostgreSQL source needs a DSN (DBREVIEW_POSTGRES_DSN)")
        from dbreview.sources.postgres import PostgresSource

        return PostgresSource(cfg.postgres_dsn)
    raise ConfigError("no database configured: run `dbreview init` or set DBREVIEW_POSTGRES_DSN")
