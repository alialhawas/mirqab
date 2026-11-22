"""Replace $n placeholders with values a plain EXPLAIN can plan.

Used when the source cannot send $n (Metabase binds them as real JDBC parameters) or the server
has no EXPLAIN (GENERIC_PLAN) (PostgreSQL < 16).
"""

import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

from mirqab.analyze.sqltext import bare_name
from mirqab.sqllex import mask_sql

ColumnTypes = dict[tuple[str, str], str]

_PARAM = re.compile(r"(?<![\w$])\$(\d+)(?!\w)")
_TYPED_LITERAL = re.compile(r"\b(timestamptz|timestamp|date|time|interval)\s+\$(\d+)(?!\w)", re.IGNORECASE)
_COMPARISONS = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Like, exp.ILike)
_BOOLEAN_PARENTS = (exp.Where, exp.And, exp.Or, exp.Not, exp.Having)
MAX_LIMIT = 1000
DEFAULT_LIMIT = 50


@dataclass
class Substitution:
    sql: str
    replacements: dict[int, str] = field(default_factory=dict)
    untyped: list[int] = field(default_factory=list)


def _identifier(ident) -> str:
    if isinstance(ident, exp.Identifier):
        return ident.this if ident.quoted else ident.this.lower()
    return str(ident or "")


def _table_name(table: exp.Table) -> str:
    return _identifier(table.args.get("this"))


def _alias(table: exp.Table) -> str:
    alias = table.args.get("alias")
    return _identifier(alias.this) if alias is not None else ""


def _sources(node: exp.Expression) -> list[exp.Table]:
    """Tables named directly in this scope's FROM / JOIN / USING / target, not in nested subqueries."""
    found: list[exp.Table] = []
    for key in ("this", "from_", "from", "joins", "using", "tables"):
        value = node.args.get(key)
        for item in value if isinstance(value, list) else [value]:
            if item is None:
                continue
            if isinstance(item, exp.Schema):
                item = item.this
            if isinstance(item, (exp.From, exp.Join)):
                item = item.this
            if isinstance(item, exp.Table):
                found.append(item)
    return found


def _scopes(node: exp.Expression):
    current = node.parent
    while current is not None:
        if isinstance(current, (exp.Select, exp.Update, exp.Delete, exp.Insert)):
            yield current
        current = current.parent


class _Resolver:
    def __init__(self, tree: exp.Expression, types: ColumnTypes):
        self.types = types
        self.by_table: dict[str, dict[str, str]] = {}
        for (table, column), type_ in types.items():
            self.by_table.setdefault(bare_name(table), {})[column] = type_
        self.all_tables = list(tree.find_all(exp.Table))

    def column_type(self, column: exp.Column) -> str | None:
        name = _identifier(column.this)
        qualifier = _identifier(column.args.get("table")) if column.args.get("table") else ""
        for scope in _scopes(column):
            tables = _sources(scope)
            if qualifier:
                for t in tables:
                    if qualifier in (_alias(t), _table_name(t)):
                        return self.by_table.get(_table_name(t), {}).get(name)
            else:
                hits = [self.by_table[_table_name(t)][name] for t in tables
                        if name in self.by_table.get(_table_name(t), {})]
                if len(set(hits)) == 1:
                    return hits[0]
        if qualifier:
            for t in self.all_tables:
                if qualifier in (_alias(t), _table_name(t)):
                    return self.by_table.get(_table_name(t), {}).get(name)
            return None
        hits = {self.by_table[_table_name(t)][name] for t in self.all_tables
                if name in self.by_table.get(_table_name(t), {})}
        return hits.pop() if len(hits) == 1 else None


def _strip(node: exp.Expression) -> exp.Expression:
    while isinstance(node, (exp.Paren, exp.Cast)):
        node = node.this
    return node


def _infer(param: exp.Parameter, resolver: _Resolver, limit_value: int) -> str | None:
    node: exp.Expression = param
    parent = node.parent
    while isinstance(parent, exp.Paren) and not isinstance(parent.parent, exp.Any):
        node, parent = parent, parent.parent
    if isinstance(parent, exp.Cast):
        return _null(parent.to.sql(dialect="postgres"))
    if isinstance(parent, exp.Limit):
        return str(limit_value)
    if isinstance(parent, exp.Offset):
        return "0"
    if isinstance(parent, exp.Select) and node.arg_key == "expressions":
        return "1"
    if isinstance(parent, exp.Alias) and isinstance(parent.parent, exp.Select):
        return "1"
    if isinstance(parent, _COMPARISONS):
        other = parent.expression if node.arg_key == "this" else parent.this
        while isinstance(other, exp.Paren):
            other = other.this
        if isinstance(other, exp.Cast) and isinstance(_strip(other), exp.Column):
            return _null(other.to.sql(dialect="postgres"))
        if isinstance(_strip(other), exp.Column):
            type_ = resolver.column_type(_strip(other))
            return _null(type_) if type_ else None
        return None
    if isinstance(parent, exp.Paren) and isinstance(parent.parent, exp.Any):
        comparison = parent.parent.parent
        if isinstance(comparison, _COMPARISONS):
            column = _strip(comparison.this if parent.parent.arg_key == "expression" else comparison.expression)
            if isinstance(column, exp.Column) and (type_ := resolver.column_type(column)):
                array = type_ if type_.endswith("[]") else f"{type_}[]"
                return f"{_null(array)}::{array}"
        return None
    if isinstance(parent, exp.In) and node.arg_key == "expressions":
        column = _strip(parent.this)
        if isinstance(column, exp.Column) and (type_ := resolver.column_type(column)):
            return _null(type_)
        return None
    if isinstance(parent, exp.Between) and node.arg_key in ("low", "high"):
        column = _strip(parent.this)
        if isinstance(column, exp.Column) and (type_ := resolver.column_type(column)):
            return _null(type_)
        return None
    if isinstance(parent, exp.Tuple) and isinstance(parent.parent, exp.Values):
        insert = parent.parent.parent
        if isinstance(insert, exp.Insert):
            return _insert_value(insert, parent, node, resolver)
    if isinstance(parent, _BOOLEAN_PARENTS) or (isinstance(parent, exp.Join) and node.arg_key == "on"):
        return "true"
    return None


def _insert_value(insert: exp.Insert, row: exp.Tuple, node: exp.Expression, resolver: _Resolver) -> str | None:
    target = insert.this
    columns: list[str] = []
    table = target.this if isinstance(target, exp.Schema) else target
    if isinstance(target, exp.Schema):
        columns = [_identifier(c) for c in target.expressions]
    if not isinstance(table, exp.Table):
        return None
    known = resolver.by_table.get(_table_name(table), {})
    if not columns:
        columns = list(known)
    index = row.expressions.index(node) if node in row.expressions else -1
    if 0 <= index < len(columns) and (type_ := known.get(columns[index])):
        return _null(type_)
    return None


def _null(type_: str) -> str:
    return f"(SELECT NULL::{type_})"


def _spaced(sql: str) -> str:
    masked = mask_sql(sql)
    out, last = [], 0
    for m in _PARAM.finditer(masked):
        out += [sql[last:m.start()], f" ${m.group(1)} "]
        last = m.end()
    return "".join(out) + sql[last:]


def substitute_params(sql: str, column_types: ColumnTypes, rows_per_call: float | None = None,
                      *, untyped_fallback: bool = True) -> Substitution:
    limit_value = DEFAULT_LIMIT if rows_per_call is None else min(MAX_LIMIT, max(1, round(rows_per_call)))
    masked = mask_sql(sql)
    numbers = sorted({int(m.group(1)) for m in _PARAM.finditer(masked)})
    if not numbers:
        return Substitution(sql)
    replacements: dict[int, str] = {}
    for m in _TYPED_LITERAL.finditer(masked):
        replacements.setdefault(int(m.group(2)), _null(m.group(1).lower()))
    try:
        tree = sqlglot.parse_one(_spaced(_rewrite_typed_literals(sql, masked)), read="postgres")
    except Exception:
        tree = None
    if tree is not None:
        resolver = _Resolver(tree, column_types)
        for param in tree.find_all(exp.Parameter):
            if not param.name.isdigit() or int(param.name) in replacements:
                continue
            value = _infer(param, resolver, limit_value)
            if value is not None:
                replacements[int(param.name)] = value
    untyped = [n for n in numbers if n not in replacements]
    if untyped_fallback:
        for n in untyped:
            replacements[n] = "(SELECT NULL)"
    return Substitution(_apply(sql, masked, replacements), replacements, untyped)


def _rewrite_typed_literals(sql: str, masked: str) -> str:
    out, last = [], 0
    for m in _TYPED_LITERAL.finditer(masked):
        out += [sql[last:m.start()], f"CAST(${m.group(2)} AS {m.group(1)})"]
        last = m.end()
    return "".join(out) + sql[last:]


def _apply(sql: str, masked: str, replacements: dict[int, str]) -> str:
    """Replace placeholders found in code only; literals, comments and identifiers stay untouched."""
    spans = [(m.start(), m.end(), int(m.group(2))) for m in _TYPED_LITERAL.finditer(masked)]
    for m in _PARAM.finditer(masked):
        if not any(s <= m.start() < e for s, e, _ in spans):
            spans.append((m.start(), m.end(), int(m.group(1))))
    out, last = [], 0
    for start, end, n in sorted(spans):
        if n in replacements:
            out += [sql[last:start], replacements[n]]
            last = end
    out.append(sql[last:])
    return "".join(out)
