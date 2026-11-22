import re
from dataclasses import dataclass, field
from functools import lru_cache
from urllib.parse import unquote

import sqlglot
from sqlglot import exp

from dbreview.sqllex import mask_sql, split_comments

WRITE_KINDS = {"INSERT", "UPDATE", "DELETE", "MERGE"}
PLANNABLE_KINDS = {"SELECT", "INSERT", "UPDATE", "DELETE"}
UTILITY_KEYWORDS = {"BEGIN", "COMMIT", "ROLLBACK", "START", "END", "SET", "RESET", "SHOW", "SAVEPOINT",
                    "RELEASE", "DISCARD", "DEALLOCATE", "PREPARE", "EXECUTE", "LISTEN", "UNLISTEN",
                    "NOTIFY", "FETCH", "CLOSE", "DECLARE", "VACUUM", "ANALYZE", "COPY", "LOCK"}

_IDENT = r'(?:"(?:[^"]|"")+"|[A-Za-z_][A-Za-z_0-9$]*)'
_TABLE_REF = re.compile(rf"\b(FROM|JOIN|UPDATE|INTO)\s+(?:ONLY\s+)?({_IDENT}(?:\s*\.\s*{_IDENT})?)", re.I)
_PARAM = re.compile(r"\$(\d+)")
_NOT_TABLES = {"select", "lateral", "unnest", "generate_series", "jsonb_to_recordset", "json_to_recordset",
               "jsonb_array_elements", "json_array_elements", "values", "rows", "only"}


@dataclass
class SqlInfo:
    kind: str
    tables: list[str] = field(default_factory=list)
    target: str | None = None
    parsed: bool = False


def first_keyword(sql: str) -> str:
    masked = mask_sql(sql).lstrip(" \n\t(")
    m = re.match(r"[A-Za-z]+", masked)
    return m.group(0).upper() if m else ""


def _unquote(name: str) -> str:
    name = name.strip()
    if name.startswith('"') and name.endswith('"'):
        return name[1:-1].replace('""', '"')
    return name.lower()


def _qualified(parts: list[str]) -> str:
    return ".".join(parts)


def _table_name(table: exp.Table) -> str:
    parts = []
    for key in ("db", "this"):
        ident = table.args.get(key)
        if isinstance(ident, exp.Identifier):
            parts.append(ident.this if ident.quoted else ident.this.lower())
    return _qualified(parts)


def _space_params(sql: str) -> str:
    return _PARAM.sub(lambda m: f" ${m.group(1)} ", sql)


@lru_cache(maxsize=4096)
def analyze_sql(sql: str) -> SqlInfo:
    _, body, _ = split_comments(sql)
    keyword = first_keyword(body)
    try:
        tree = sqlglot.parse_one(_space_params(body), read="postgres")
    except Exception:
        tree = None
    if tree is not None and not isinstance(tree, exp.Command):
        kind = _kind_of(tree, keyword)
        ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
        tables: list[str] = []
        for t in tree.find_all(exp.Table):
            if not t.name or (t.name.lower() in ctes and not t.db):
                continue
            name = _table_name(t)
            if name and name not in tables:
                tables.append(name)
        target = None
        writer = tree if isinstance(tree, (exp.Update, exp.Delete, exp.Insert)) else \
            tree.find(exp.Update, exp.Delete, exp.Insert)
        if writer is not None:
            kind = _kind_of(writer, keyword)
            node = writer.this
            if isinstance(node, exp.Schema):
                node = node.this
            if isinstance(node, exp.Table) and node.name:
                target = _table_name(node)
        if target and target in tables:
            tables.remove(target)
            tables.insert(0, target)
        if tables or kind != "OTHER":
            return SqlInfo(kind, tables, target, parsed=True)
    return _regex_info(body, keyword)


def _kind_of(tree: exp.Expression, keyword: str) -> str:
    if isinstance(tree, (exp.Select, exp.Union, exp.Intersect, exp.Except)):
        return "SELECT"
    for cls, name in ((exp.Insert, "INSERT"), (exp.Update, "UPDATE"), (exp.Delete, "DELETE"),
                      (exp.Merge, "MERGE")):
        if isinstance(tree, cls):
            return name
    return keyword if keyword in PLANNABLE_KINDS | {"MERGE"} else "OTHER"


def _regex_info(body: str, keyword: str) -> SqlInfo:
    masked = mask_sql(body, identifiers=False)
    tables: list[str] = []
    target = None
    for m in _TABLE_REF.finditer(masked):
        parts = [_unquote(p) for p in re.findall(_IDENT, m.group(2))]
        if parts[-1].lower() in _NOT_TABLES:
            continue
        name = _qualified(parts)
        if keyword in WRITE_KINDS and target is None and m.group(1).upper() in ("UPDATE", "INTO", "FROM"):
            target = name
        if name not in tables:
            tables.append(name)
    if keyword == "WITH":
        kind = next((k for k in ("INSERT", "UPDATE", "DELETE") if re.search(rf"\b{k}\b", masked, re.I)), "SELECT")
    else:
        kind = keyword if keyword in PLANNABLE_KINDS | {"MERGE"} else "OTHER"
    return SqlInfo(kind, tables, target, parsed=False)


def is_utility(sql: str) -> bool:
    _, body, _ = split_comments(sql)
    return first_keyword(body) in UTILITY_KEYWORDS


_SQLCOMMENTER = re.compile(r"(\w+)\s*=\s*'((?:[^'\\]|\\.)*)'")
_PREFERRED_KEYS = ("route", "controller", "action", "framework", "application", "job", "db_driver")


def extract_caller(sql: str) -> str:
    leading, _, trailing = split_comments(sql)
    comments = [c for c in leading + trailing if not c.lower().startswith("metabase::")]
    for comment in comments:
        pairs = dict(_SQLCOMMENTER.findall(comment))
        if pairs:
            values = {k: unquote(v) for k, v in pairs.items()}
            picked = [f"{k}={values[k]}" for k in _PREFERRED_KEYS if k in values and k != "db_driver"]
            if not picked:
                picked = [f"{k}={v}" for k, v in values.items() if k not in ("traceparent", "tracestate")]
            if picked:
                return " ".join(picked[:3])
    tags = [c for c in comments if c and not c.startswith("dbreview:")]
    return " / ".join(tags[:3])


def short_query(sql: str, limit: int = 160) -> str:
    _, body, _ = split_comments(sql)
    text = " ".join(body.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def bare_name(table: str) -> str:
    return table.rsplit(".", 1)[-1]
