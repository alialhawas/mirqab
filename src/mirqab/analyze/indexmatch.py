"""Mirqab's candidate index text, and whether an existing index is equivalent to it.

Shared by the staging trial (an equivalent index on the trial database) and the follow-up of earlier findings
(an equivalent index on the reviewed database)."""

import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

from mirqab.analyze.plans import candidate_index_sql, candidate_statistics_sql
from mirqab.sources.base import UnsafeQueryError

_IDENT = r'(?:"(?:[^"]|"")+"|[a-z_][a-z0-9_]*)'
_CANDIDATE = re.compile(
    rf"CREATE INDEX CONCURRENTLY (?P<name>{_IDENT}) ON (?P<table>{_IDENT}(?:\.{_IDENT})?) "
    rf"\((?P<columns>{_IDENT}(?:, {_IDENT})*)\)(?: INCLUDE \((?P<include>{_IDENT}(?:, {_IDENT})*)\))?"
    rf"(?: WHERE (?P<predicate>[^\n;]+))?;"
)


def _unquote(ident: str) -> str:
    return ident[1:-1].replace('""', '"') if ident.startswith('"') else ident


@dataclass
class CandidateParts:
    schema: str | None
    table: str
    columns: list[str]
    predicate: str | None
    include: list[str] = field(default_factory=list)


def split_candidate(candidate_sql: str) -> CandidateParts:
    """Accept only the exact text `candidate_index_sql` produces; anything else is refused."""
    m = _CANDIDATE.fullmatch(candidate_sql or "")
    if not m:
        raise UnsafeQueryError("refusing a statement that is not a Mirqab candidate index")
    parts = [_unquote(p) for p in re.findall(_IDENT, m.group("table"))]
    columns = [_unquote(c) for c in re.findall(_IDENT, m.group("columns"))]
    include = [_unquote(c) for c in re.findall(_IDENT, m.group("include") or "")]
    predicate = m.group("predicate")
    if candidate_index_sql(".".join(parts), columns, predicate, include) != candidate_sql:
        raise UnsafeQueryError("refusing a candidate index whose text Mirqab did not produce")
    if set(include) & set(columns) or len(set(include)) != len(include):
        raise UnsafeQueryError("refusing a candidate index that includes one of its key columns")
    return CandidateParts(parts[0] if len(parts) == 2 else None, parts[-1], columns, predicate, include)


def unwrap(node: exp.Expression) -> exp.Expression:
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def _conjunct_terms(node: exp.Expression) -> list[exp.Expression]:
    node = unwrap(node)
    if isinstance(node, exp.And):
        return _conjunct_terms(node.left) + _conjunct_terms(node.right)
    return [node]


def _canonical(node: exp.Expression) -> exp.Expression:
    if isinstance(node, exp.Paren) and not isinstance(node.this, exp.Connector):
        return node.this
    if isinstance(node, exp.Cast):
        return node.this
    if isinstance(node, exp.Identifier):
        return exp.Identifier(this=node.this if node.quoted else node.this.lower(), quoted=True)
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal):
        return exp.Literal.string("-" + node.this.this)
    if isinstance(node, exp.Literal):
        return exp.Literal.string(node.this)
    return node


def _canonical_term(node: exp.Expression) -> str:
    tree = node.copy()
    text = tree.sql(dialect="postgres")
    for _ in range(10):
        tree = tree.transform(_canonical)
        new = tree.sql(dialect="postgres")
        if new == text:
            break
        text = new
    return text


def normalize_predicate(text: str | None) -> str | None:
    """A partial-index condition in one canonical spelling: no redundant parentheses or casts, every identifier
    quoted, constants as strings, AND terms sorted. None when the text cannot be parsed."""
    if text is None or not text.strip():
        return ""
    try:
        tree = sqlglot.parse_one(text, read="postgres")
    except Exception:
        return None
    return " AND ".join(sorted(_canonical_term(t) for t in _conjunct_terms(tree)))


def serves_candidate_order(sort_options: list[int]) -> bool:
    """Whether an index with a candidate's key columns serves its scans. `sort_options` as in `IndexInfo`. A candidate
    has `=` columns, whose direction does not matter, then at most one range column, which is read in both directions:
    each column can be ascending (0) or its exact reverse (3), but not have its nulls at the other end."""
    return all(option in (0, 3) for option in sort_options)


def same_shape(method: str, has_expressions: bool, columns: list[str], predicate: str | None,
               wanted_columns: list[str], wanted_predicate: str | None, include: list[str] | None = None,
               wanted_include: list[str] | None = None) -> bool:
    """A btree without expressions on the same key columns, in order, with the same condition, that includes at least
    the wanted INCLUDE columns. `wanted_predicate` is already normalised (`normalize_predicate`)."""
    return same_normalized_shape(method, has_expressions, columns, normalize_predicate(predicate), wanted_columns,
                                 wanted_predicate, include, wanted_include)


def same_normalized_shape(method: str, has_expressions: bool, columns: list[str], predicate: str | None,
                          wanted_columns: list[str], wanted_predicate: str | None, include: list[str] | None = None,
                          wanted_include: list[str] | None = None) -> bool:
    """`same_shape` for a condition that is already normalised."""
    if method != "btree" or has_expressions or columns != wanted_columns:
        return False
    if not set(wanted_include or []) <= set(include or []):
        return False
    return predicate is not None and predicate == wanted_predicate


_QUOTED = r'"(?:[^"]|"")+"'
_STATISTICS = re.compile(
    rf"CREATE STATISTICS (?P<name>{_QUOTED}) \(dependencies\) ON (?P<columns>{_QUOTED}(?:, {_QUOTED})*) "
    rf"FROM (?P<schema>{_QUOTED})\.(?P<table>{_QUOTED});"
)
MAX_STATISTICS_COLUMNS = 8


@dataclass
class StatisticsParts:
    schema: str
    table: str
    columns: list[str]


def split_statistics(candidate_sql: str) -> StatisticsParts:
    """Accept only the exact text `candidate_statistics_sql` produces; anything else is refused."""
    m = _STATISTICS.fullmatch(candidate_sql or "")
    if not m:
        raise UnsafeQueryError("refusing a statement that is not a Mirqab statistics candidate")
    columns = [_unquote(c) for c in re.findall(_QUOTED, m.group("columns"))]
    schema, table = _unquote(m.group("schema")), _unquote(m.group("table"))
    if not 2 <= len(columns) <= MAX_STATISTICS_COLUMNS or len(set(columns)) != len(columns):
        raise UnsafeQueryError("refusing a statistics candidate without two to eight distinct columns")
    if candidate_statistics_sql(schema, table, columns) != candidate_sql:
        raise UnsafeQueryError("refusing a statistics candidate whose text Mirqab did not produce")
    return StatisticsParts(schema, table, columns)
