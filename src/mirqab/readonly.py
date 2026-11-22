from dataclasses import dataclass, field

from mirqab import fmt
from mirqab.collect import ident, to_bool, to_list
from mirqab.sources.base import Source

READER_ROLE = "mirqab_reader"

WRITE_ROLES = ("pg_write_all_data", "pg_write_server_files", "pg_execute_server_program")

READONLY_SQL = """/* mirqab:readonly */
WITH me AS (
    SELECT r.oid, r.rolname, r.rolsuper, r.rolcreatedb, r.rolcreaterole, r.rolreplication, r.rolbypassrls
      FROM pg_roles r
     WHERE r.rolname = current_user
),
user_schemas AS (
    SELECT n.oid, n.nspname
      FROM pg_namespace n
     WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
       AND n.nspname NOT LIKE 'pg\\_%'
),
user_tables AS (
    SELECT c.oid, c.relowner,
           CASE WHEN s.nspname = 'public' THEN c.relname ELSE s.nspname || '.' || c.relname END AS name
      FROM pg_class c
      JOIN user_schemas s ON s.oid = c.relnamespace
     WHERE c.relkind IN ('r', 'p')
),
writable AS (
    SELECT t.name FROM user_tables t WHERE has_table_privilege(t.oid, 'INSERT, UPDATE, DELETE, TRUNCATE')
),
owned AS (
    SELECT t.name
      FROM user_tables t, me
     WHERE t.relowner = me.oid OR (NOT me.rolsuper AND pg_has_role(t.relowner, 'USAGE'))
),
creatable AS (
    SELECT s.nspname FROM user_schemas s WHERE has_schema_privilege(s.oid, 'CREATE')
)
SELECT me.rolname AS role,
       me.rolsuper AS rolsuper,
       me.rolcreatedb AS rolcreatedb,
       me.rolcreaterole AS rolcreaterole,
       me.rolreplication AS rolreplication,
       me.rolbypassrls AS rolbypassrls,
       current_database() AS database,
       current_setting('server_version_num')::int AS version_num,
       (SELECT json_agg(r.rolname::text ORDER BY r.rolname)::text
          FROM pg_roles r
         WHERE r.rolname IN ('pg_write_all_data', 'pg_write_server_files', 'pg_execute_server_program')
           AND NOT me.rolsuper
           AND pg_has_role(me.oid, r.oid, 'MEMBER')) AS write_roles,
       has_database_privilege(current_database(), 'CREATE') AS database_create,
       (SELECT count(*) FROM creatable)::int AS create_schema_count,
       (SELECT json_agg(x.nspname::text)::text
          FROM (SELECT nspname FROM creatable ORDER BY nspname LIMIT 5) x) AS create_schemas,
       (SELECT count(*) FROM writable)::int AS writable_count,
       (SELECT json_agg(x.name)::text FROM (SELECT name FROM writable ORDER BY name LIMIT 5) x) AS writable,
       (SELECT count(*) FROM owned)::int AS owned_count,
       (SELECT json_agg(x.name)::text FROM (SELECT name FROM owned ORDER BY name LIMIT 5) x) AS owned,
       (SELECT json_agg(s.nspname::text ORDER BY s.nspname)::text FROM user_schemas s) AS schemas
  FROM me"""

PUBLIC_CREATE_HINT = ("PostgreSQL 14 and older give every role CREATE on schema public; "
                      "REVOKE CREATE ON SCHEMA public FROM PUBLIC removes it")


@dataclass
class ReadOnlyReport:
    role: str
    ok: bool
    problems: list[str] = field(default_factory=list)
    database: str = ""
    schemas: list[str] = field(default_factory=list)
    role_ok: bool = True


def _names(names: list[str]) -> str:
    return ", ".join(f'"{n}"' for n in names)


def _example(count: int, names: list[str]) -> str:
    return f" (for example {_names(names)})" if names and count else ""


def assess(source: Source) -> ReadOnlyReport:
    rows = source.query(READONLY_SQL)
    if not rows:
        return ReadOnlyReport(role="unknown", ok=False, problems=["Could not read the attributes of the current role."])
    r = rows[0]
    role = str(r["role"])
    problems: list[str] = []
    if to_bool(r["rolsuper"]):
        problems.append(f"Role {role} is a superuser.")
    attributes = [("rolcreatedb", "can create databases (CREATEDB)"),
                  ("rolcreaterole", "can create and change roles (CREATEROLE)"),
                  ("rolreplication", "can start replication (REPLICATION)"),
                  ("rolbypassrls", "bypasses row-level security (BYPASSRLS)")]
    for column, text in attributes:
        if to_bool(r[column]):
            problems.append(f"Role {role} {text}.")
    write_roles = to_list(r.get("write_roles"))
    if write_roles:
        problems.append(f"Role {role} is a member of {', '.join(write_roles)}, which can change data "
                        "or run programs on the server.")
    database = str(r.get("database") or "")
    if to_bool(r["database_create"]):
        problems.append(f'Role {role} can create schemas in database "{database}".')
    count = int(r.get("create_schema_count") or 0)
    if count:
        schemas = to_list(r.get("create_schemas"))
        text = (f"Role {role} can create objects in {fmt.plural(count, 'schema')}"
                f"{_example(count, schemas)}.")
        if "public" in schemas and not to_bool(r["rolsuper"]) and int(r.get("version_num") or 0) < 150000:
            text += f" {PUBLIC_CREATE_HINT}."
        problems.append(text)
    count = int(r.get("writable_count") or 0)
    if count:
        problems.append(f"Role {role} can INSERT, UPDATE, DELETE or TRUNCATE on {fmt.plural(count, 'table')}"
                        f"{_example(count, to_list(r.get('writable')))}.")
    count = int(r.get("owned_count") or 0)
    if count:
        problems.append(f"Role {role} owns {fmt.plural(count, 'table')}{_example(count, to_list(r.get('owned')))}. "
                        "An owner can change and drop them.")
    role_ok = not problems
    problems += source.access_problems()
    return ReadOnlyReport(role=role, ok=not problems, problems=problems, database=database,
                          schemas=to_list(r.get("schemas")), role_ok=role_ok)


def reader_role_sql(database: str = "", schemas: list[str] | None = None) -> str:
    db = ident(database) if database else '"<db>"'
    names = [ident(s) for s in schemas] if schemas else ['"<schema>"']
    lines = [f"CREATE ROLE {READER_ROLE} LOGIN PASSWORD '<choose a password>';",
             f"GRANT CONNECT ON DATABASE {db} TO {READER_ROLE};",
             f"GRANT pg_read_all_stats TO {READER_ROLE};"]
    for schema in names:
        lines += [f"GRANT USAGE ON SCHEMA {schema} TO {READER_ROLE};",
                  f"GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO {READER_ROLE};",
                  f"ALTER DEFAULT PRIVILEGES IN SCHEMA {schema} GRANT SELECT ON TABLES TO {READER_ROLE};"]
    lines.append(f"ALTER ROLE {READER_ROLE} SET default_transaction_read_only = on;")
    return "\n".join(lines)


def next_step(source_type: str) -> str:
    if source_type == "metabase":
        return ("In Metabase, open Admin → Databases and add (or edit) the connection so it uses this role. "
                "Then give Mirqab that database's id.")
    return f"Use this role in the DSN, for example postgresql://{READER_ROLE}:<password>@<host>:5432/<db>."


def guidance(report: ReadOnlyReport, source_type: str) -> str:
    lines = [f"Mirqab only works through access that cannot change data. Found for role {report.role}:"]
    lines += [f"- {p}" for p in report.problems]
    if not report.role_ok:
        lines += ["", "Create a dedicated read-only role (run as an administrator; replace the password):", "",
                  reader_role_sql(report.database, report.schemas), "", next_step(source_type)]
    return "\n".join(lines)
