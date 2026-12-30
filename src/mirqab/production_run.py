"""The one kind of statement Mirqab executes on the reviewed database: `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` of one
plain SELECT, once. `mirqab compare` sends it for a rewrite and its original, and `mirqab run` for each finding
`[review] measure_findings` selects (`mirqab.measure`); both through `Source.query_measured`, in a READ ONLY
transaction with `SET LOCAL statement_timeout` that is rolled back.

`check_measured` is the guard `Source.query_measured` applies before sending it, on a source that bounds the run with a
server-side timeout (a direct connection; Metabase refuses the run). The text must be exactly that EXPLAIN prefix
and one SELECT that sqlglot parses with no data-modifying statement, no INTO, no row lock, and calls only to functions
in `READ_ONLY_FUNCTIONS` or to functions `approved_functions` found in pg_catalog as immutable or stable.
"""

import re

import sqlglot
from sqlglot import exp

from mirqab.sources.base import Source, SourceError, UnsafeQueryError, check_read_only
from mirqab.sqllex import IDENT_CHAR, IDENT_START, fold, mask_sql

MEASURED_PREFIX = "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) "

READ_ONLY_FUNCTIONS = frozenset("""
count sum avg min max array_agg string_agg bool_and bool_or every json_agg jsonb_agg json_object_agg
jsonb_object_agg percentile_cont percentile_disc mode stddev stddev_pop stddev_samp variance var_pop var_samp
row_number rank dense_rank percent_rank cume_dist ntile lag lead first_value last_value nth_value
coalesce nullif greatest least
lower upper length char_length character_length octet_length bit_length substring substr position strpos trim
btrim ltrim rtrim replace concat concat_ws left right lpad rpad split_part starts_with format md5 encode decode
regexp_replace regexp_match regexp_matches regexp_like regexp_count regexp_substr translate initcap reverse repeat
to_char to_number quote_ident quote_literal quote_nullable
abs ceil ceiling floor round trunc mod power sqrt cbrt sign div exp ln log log10 width_bucket
now current_date current_time current_timestamp localtime localtimestamp statement_timestamp
transaction_timestamp date_trunc date_part date_bin extract age make_interval make_date make_time make_timestamp
make_timestamptz to_timestamp to_date timezone justify_days justify_hours justify_interval isfinite
array_length array_lower array_upper array_ndims array_dims cardinality unnest array_position array_positions
array_remove array_replace array_append array_prepend array_cat array_to_string string_to_array
generate_series generate_subscripts
to_json to_jsonb row_to_json array_to_json json_build_object jsonb_build_object json_build_array
jsonb_build_array json_object jsonb_object json_extract_path json_extract_path_text jsonb_extract_path
jsonb_extract_path_text json_array_elements json_array_elements_text jsonb_array_elements jsonb_array_elements_text
json_array_length jsonb_array_length json_typeof jsonb_typeof json_each json_each_text jsonb_each jsonb_each_text
json_object_keys jsonb_object_keys jsonb_strip_nulls json_strip_nulls jsonb_path_exists jsonb_path_match
jsonb_path_query jsonb_path_query_array jsonb_path_query_first jsonb_set jsonb_insert jsonb_pretty
to_tsvector to_tsquery plainto_tsquery phraseto_tsquery websearch_to_tsquery ts_rank ts_rank_cd ts_headline
grouping rollup cube
varchar char character varying bpchar numeric decimal float float4 float8 real int int2 int4 int8 integer
smallint bigint boolean bool text uuid date time timetz timestamp timestamptz interval bit varbit jsonb json
""".split())

_KEYWORDS = frozenset("""
select from where and or not in exists any some all values as on join using over filter within cast array row
lateral by when then else case is like ilike similar between having union intersect except limit offset distinct
with recursive materialized escape collate table only group order partition rows range groups preceding following
current unbounded window ordinality sets to at zone fetch first next
""".split())

_IDENT = rf'(?:"(?:[^"]|"")+"|[{IDENT_START}][{IDENT_CHAR}]*)'
_CALL = re.compile(rf'(?<![{IDENT_CHAR}."])(?P<qualifier>(?:{_IDENT}\s*\.\s*)*)(?P<name>{_IDENT})\s*\(')
_WORD_BEFORE = re.compile(rf"(::|[{IDENT_START}][{IDENT_CHAR}]*)\s*$")
_REFUSED_NODES = tuple(getattr(exp, name) for name in (
    "Insert", "Update", "Delete", "Merge", "Into", "Lock", "Command", "Create", "Drop", "Alter", "TruncateTable",
    "Copy", "Grant", "Use", "Transaction", "Commit", "Rollback") if hasattr(exp, name))

# Stable built-ins that run the SQL text they are given; a static check cannot see what that text does.
RUNS_SQL_TEXT = frozenset({"query_to_xml", "query_to_xmlschema", "query_to_xml_and_xmlschema", "cursor_to_xml",
                           "cursor_to_xmlschema", "ts_stat", "ts_rewrite"})

FUNCTIONS_SQL = """/* mirqab:compare_functions */
SELECT p.proname::text AS name, n.nspname::text AS schema, p.provolatile::text AS volatility
  FROM pg_proc p
  JOIN pg_namespace n ON n.oid = p.pronamespace
 WHERE p.proname IN ({names})"""


def _name(token: str) -> str:
    return token[1:-1].replace('""', '"') if token.startswith('"') else fold(token)


def called_functions(sql: str) -> list[tuple[str | None, str]]:
    """Every `name(` and `schema.name(` in the statement outside literals and comments, as (schema, name); keywords
    followed by a parenthesis, type modifiers after `::` or `AS`, and column lists after `AS alias` are left out."""
    masked = mask_sql(sql, identifiers=False)
    found: list[tuple[str | None, str]] = []
    for m in _CALL.finditer(masked):
        name = m.group("name")
        parts = re.findall(_IDENT, m.group("qualifier"))
        schema = ".".join(_name(part) for part in parts) if parts else None
        if schema is None and not name.startswith('"') and fold(name) in _KEYWORDS:
            continue
        before = _WORD_BEFORE.search(masked[:m.start()])
        if before is not None and (before.group(1) == "::" or fold(before.group(1)) == "as"):
            continue
        found.append((schema, _name(name)))
    return found


def unknown_functions(sql: str) -> list[str]:
    """The unqualified (or pg_catalog-qualified) functions the statement calls that are not in READ_ONLY_FUNCTIONS."""
    out: list[str] = []
    for schema, name in called_functions(sql):
        if schema in (None, "pg_catalog") and name not in READ_ONLY_FUNCTIONS and name not in out:
            out.append(name)
    return out


def approved_functions(source: Source, names: list[str]) -> frozenset[str]:
    """Of `names`, those that exist only in pg_catalog (so no other schema can shadow them) and are all immutable or
    stable there, read from the reviewed database's pg_proc. Empty when it cannot be read."""
    if not names:
        return frozenset()
    literals = ", ".join("'" + n.replace("'", "''") + "'" for n in sorted(set(names)))
    try:
        rows = source.query(FUNCTIONS_SQL.format(names=literals))
    except SourceError:
        return frozenset()
    by_name: dict[str, list[dict]] = {}
    for row in rows:
        by_name.setdefault(str(row["name"]), []).append(row)
    out = set()
    for name, found in by_name.items():
        if name not in RUNS_SQL_TEXT and all(str(r["schema"]) == "pg_catalog" and str(r["volatility"]) in ("i", "s")
                                             for r in found):
            try:
                check_read_only(f"SELECT {_quote(name)}()")
            except UnsafeQueryError:
                continue
            out.add(name)
    return frozenset(out)


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def check_production_select(sql: str, approved: frozenset[str] = frozenset()) -> None:
    """Refuse anything but one plain SELECT that can neither write nor lock (see the module docstring)."""
    check_read_only(sql)
    body = mask_sql(sql).strip().rstrip(";").strip()
    if not re.match(r"(?:\(\s*)*(SELECT|WITH)\b", body, re.IGNORECASE):
        raise UnsafeQueryError("refusing to run a statement that is not a SELECT on production")
    try:
        trees = [t for t in sqlglot.parse(sql, read="postgres") if t is not None]
    except Exception:
        raise UnsafeQueryError("refusing a statement that cannot be parsed") from None
    if len(trees) != 1:
        raise UnsafeQueryError("refusing to run more than one statement")
    tree = trees[0]
    if not isinstance(tree, exp.Select):
        raise UnsafeQueryError(f"refusing a {type(tree).__name__.upper()} on production: only one plain SELECT runs")
    for node in tree.walk():
        if isinstance(node, _REFUSED_NODES):
            what = "a row lock (FOR UPDATE/SHARE)" if isinstance(node, exp.Lock) else type(node).__name__.upper()
            raise UnsafeQueryError(f"refusing a SELECT with {what} on production")
    for schema, name in called_functions(sql):
        if schema not in (None, "pg_catalog"):
            raise UnsafeQueryError(f"refusing to call {schema}.{name}() on production: only built-in functions")
        if name in RUNS_SQL_TEXT:
            raise UnsafeQueryError(f"refusing to call {name}() on production: it runs the SQL text it is given")
        if name not in READ_ONLY_FUNCTIONS and name not in approved:
            raise UnsafeQueryError(f"refusing to call {name}() on production: it is not a known read-only "
                                   "built-in function")


def check_measured(text: str, approved: frozenset[str] = frozenset()) -> None:
    """The guard of `Source.query_measured`: exactly MEASURED_PREFIX followed by a statement that passes
    `check_production_select`."""
    if not text.startswith(MEASURED_PREFIX):
        raise UnsafeQueryError("refusing a measured statement that is not EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)")
    check_production_select(text[len(MEASURED_PREFIX):], approved)
