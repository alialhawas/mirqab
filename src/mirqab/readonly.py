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
memberships AS (
    SELECT r.oid,
           r.rolname || ' (' || concat_ws(', ', CASE WHEN r.rolsuper THEN 'SUPERUSER' END,
                                                CASE WHEN r.rolcreatedb THEN 'CREATEDB' END,
                                                CASE WHEN r.rolcreaterole THEN 'CREATEROLE' END,
                                                CASE WHEN r.rolreplication THEN 'REPLICATION' END,
                                                CASE WHEN r.rolbypassrls THEN 'BYPASSRLS' END) || ')' AS name,
           r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls AS admin
      FROM pg_roles r, me
     WHERE r.oid <> me.oid AND NOT me.rolsuper AND pg_has_role(me.oid, r.oid, 'MEMBER')
),
identities AS (
    SELECT oid FROM me UNION ALL SELECT oid FROM memberships
),
relations AS (
    SELECT c.oid, c.relowner, c.relkind,
           CASE WHEN s.nspname = 'public' THEN c.relname ELSE s.nspname || '.' || c.relname END AS name
      FROM pg_class c
      JOIN user_schemas s ON s.oid = c.relnamespace
     WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
),
access AS (
    SELECT t.name, t.relkind,
           t.relkind IN ('r', 'p', 'v', 'f') AND EXISTS (
               SELECT 1 FROM identities i
                WHERE has_table_privilege(i.oid, t.oid, 'INSERT, UPDATE, DELETE, TRUNCATE')) AS writes,
           t.relkind IN ('r', 'p', 'v', 'f') AND EXISTS (
               SELECT 1 FROM pg_attribute a WHERE a.attrelid = t.oid AND a.attacl IS NOT NULL) AND EXISTS (
               SELECT 1 FROM identities i
                WHERE has_any_column_privilege(i.oid, t.oid, 'INSERT, UPDATE')) AS writes_columns,
           CASE WHEN t.relkind = 'S' THEN EXISTS (
               SELECT 1 FROM identities i
                WHERE has_sequence_privilege(i.oid, t.oid, 'USAGE, UPDATE')) ELSE false END AS advances,
           t.relowner IN (SELECT i.oid FROM identities i) AS owns
      FROM relations t
),
writable AS (
    SELECT name FROM access WHERE writes AND relkind IN ('r', 'p')
),
writable_views AS (
    SELECT name FROM access WHERE writes AND relkind = 'v'
),
writable_foreign AS (
    SELECT name FROM access WHERE writes AND relkind = 'f'
),
column_writable AS (
    SELECT name FROM access WHERE writes_columns AND NOT writes
),
sequences AS (
    SELECT name FROM access WHERE advances
),
owned AS (
    SELECT name FROM access WHERE owns AND relkind IN ('r', 'p')
),
owned_other AS (
    SELECT name FROM access WHERE owns AND relkind NOT IN ('r', 'p') AND NOT writes AND NOT advances
),
creatable AS (
    SELECT s.nspname
      FROM user_schemas s
     WHERE EXISTS (SELECT 1 FROM identities i WHERE has_schema_privilege(i.oid, s.oid, 'CREATE'))
)
SELECT me.rolname AS role,
       me.rolsuper AS rolsuper,
       me.rolcreatedb AS rolcreatedb,
       me.rolcreaterole AS rolcreaterole,
       me.rolreplication AS rolreplication,
       me.rolbypassrls AS rolbypassrls,
       current_database() AS database,
       current_setting('server_version_num')::int AS version_num,
       current_setting('standard_conforming_strings') AS standard_conforming_strings,
       (SELECT json_agg(r.rolname::text ORDER BY r.rolname)::text
          FROM pg_roles r
         WHERE r.rolname IN ('pg_write_all_data', 'pg_write_server_files', 'pg_execute_server_program')
           AND NOT me.rolsuper
           AND pg_has_role(me.oid, r.oid, 'MEMBER')) AS write_roles,
       (SELECT count(*) FROM memberships WHERE admin)::int AS admin_role_count,
       (SELECT json_agg(x.name)::text
          FROM (SELECT name FROM memberships WHERE admin ORDER BY name LIMIT 5) x) AS admin_roles,
       EXISTS (SELECT 1 FROM identities i
                WHERE has_database_privilege(i.oid, current_database(), 'CREATE')) AS database_create,
       (SELECT count(*) FROM creatable)::int AS create_schema_count,
       (SELECT json_agg(x.nspname::text)::text
          FROM (SELECT nspname FROM creatable ORDER BY nspname LIMIT 5) x) AS create_schemas,
       (SELECT count(*) FROM writable)::int AS writable_count,
       (SELECT json_agg(x.name)::text FROM (SELECT name FROM writable ORDER BY name LIMIT 5) x) AS writable,
       (SELECT count(*) FROM writable_views)::int AS writable_view_count,
       (SELECT json_agg(x.name)::text
          FROM (SELECT name FROM writable_views ORDER BY name LIMIT 5) x) AS writable_views,
       (SELECT count(*) FROM writable_foreign)::int AS writable_foreign_count,
       (SELECT json_agg(x.name)::text
          FROM (SELECT name FROM writable_foreign ORDER BY name LIMIT 5) x) AS writable_foreign,
       (SELECT count(*) FROM column_writable)::int AS column_writable_count,
       (SELECT json_agg(x.name)::text
          FROM (SELECT name FROM column_writable ORDER BY name LIMIT 5) x) AS column_writable,
       (SELECT count(*) FROM sequences)::int AS sequence_count,
       (SELECT json_agg(x.name)::text FROM (SELECT name FROM sequences ORDER BY name LIMIT 5) x) AS sequences,
       (SELECT count(*) FROM owned_other)::int AS owned_other_count,
       (SELECT json_agg(x.name)::text
          FROM (SELECT name FROM owned_other ORDER BY name LIMIT 5) x) AS owned_other,
       (SELECT count(*) FROM owned)::int AS owned_count,
       (SELECT json_agg(x.name)::text FROM (SELECT name FROM owned ORDER BY name LIMIT 5) x) AS owned,
       (SELECT json_agg(s.nspname::text ORDER BY s.nspname)::text FROM user_schemas s) AS schemas
  FROM me"""

PUBLIC_CREATE_HINT = ("PostgreSQL 14 and older give every role CREATE on schema public; "
                      "REVOKE CREATE ON SCHEMA public FROM PUBLIC removes it")

# Result columns with a count and up to five names: what the role can do, the word for one and for several, and a
# closing sentence.
OBJECT_PROBLEMS = (
    ("writable_count", "writable", "can INSERT, UPDATE, DELETE or TRUNCATE on", "table", "tables", ""),
    ("writable_view_count", "writable_views", "can INSERT, UPDATE or DELETE on", "view", "views",
     " Writing to a simple view changes the table behind it."),
    ("writable_foreign_count", "writable_foreign", "can INSERT, UPDATE, DELETE or TRUNCATE on", "foreign table",
     "foreign tables", ""),
    ("column_writable_count", "column_writable", "can INSERT or UPDATE columns of", "table or view",
     "tables or views", ""),
    ("sequence_count", "sequences", "has USAGE or UPDATE on", "sequence", "sequences",
     " nextval and setval change them; SELECT is enough to read one."),
    ("owned_count", "owned", "owns", "table", "tables", " An owner can change and drop them."),
    ("owned_other_count", "owned_other", "owns", "view, materialized view, foreign table or sequence",
     "views, materialized views, foreign tables or sequences", " An owner can change and drop them."),
)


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
    count = int(r.get("admin_role_count") or 0)
    if count:
        problems.append(f"Role {role} is a member of {fmt.plural(count, 'role')} with administrator attributes"
                        f"{_example(count, to_list(r.get('admin_roles')))} and can switch to them with SET ROLE.")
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
    for count_column, names_column, can, word, words, closing in OBJECT_PROBLEMS:
        count = int(r.get(count_column) or 0)
        if count:
            problems.append(f"Role {role} {can} {fmt.plural(count, word, words)}"
                            f"{_example(count, to_list(r.get(names_column)))}.{closing}")
    role_ok = not problems
    if r.get("standard_conforming_strings") == "off":
        problems.append("standard_conforming_strings is off, so a backslash in a string can hide what a statement does "
                        f"from Mirqab's checks. Run ALTER ROLE {ident(role)} SET standard_conforming_strings = on; and "
                        "reconnect.")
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
