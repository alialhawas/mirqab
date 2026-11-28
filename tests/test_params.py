import re

from mirqab.analyze.params import substitute_params
from mirqab.sqllex import mask_sql

PRESENCE = {
    ("UserPresenceSessions", "ConnectionId"): "text",
    ("UserPresenceSessions", "EndReason"): "text",
    ("UserPresenceSessions", "DisconnectedAt"): "timestamp without time zone",
}
CONVERSATIONS = {
    ("ConversationEvents", "ConversationId"): "uuid",
    ("ConversationEvents", "WorkspaceId"): "uuid",
    ("ConversationEvents", "SourceType"): "text",
    ("ConversationEvents", "ChannelId"): "uuid",
    ("Conversations", "Id"): "uuid",
    ("Conversations", "WorkspaceId"): "uuid",
    ("Conversations", "Status"): "text",
}
CONTACTS = {
    ("Contacts", "Id"): "uuid",
    ("Contacts", "WorkspaceId"): "uuid",
    ("Contacts", "IsDeleted"): "boolean",
    ("Contacts", "CreationTime"): "timestamp with time zone",
}


def no_params_left(sql: str) -> bool:
    return not re.search(r"(?<![\w$])\$\d", mask_sql(sql))


def test_case_a_update():
    sql = ('UPDATE "UserPresenceSessions" AS u SET "EndReason" = $1, "DisconnectedAt" = $2 '
           'WHERE u."ConnectionId" = $3 AND u."DisconnectedAt" IS NULL')
    result = substitute_params(sql, PRESENCE)
    assert result.sql == (
        'UPDATE "UserPresenceSessions" AS u SET "EndReason" = (SELECT NULL::text), '
        '"DisconnectedAt" = (SELECT NULL::timestamp without time zone) '
        'WHERE u."ConnectionId" = (SELECT NULL::text) AND u."DisconnectedAt" IS NULL')
    assert result.untyped == []


def test_case_b_count_with_join_limit_and_select_literal():
    sql = ('SELECT count(*)::int FROM ( SELECT $6 FROM "ConversationEvents" AS c INNER JOIN "Conversations" AS c0 '
           'ON c."ConversationId" = c0."Id" AND c."WorkspaceId" = c0."WorkspaceId" WHERE c."WorkspaceId" = $1 '
           'AND $2 = c."SourceType" AND c."ChannelId" = $3 AND c0."Status" = $4 LIMIT $5 ) AS s')
    result = substitute_params(sql, CONVERSATIONS)
    assert result.sql == (
        'SELECT count(*)::int FROM ( SELECT 1 FROM "ConversationEvents" AS c INNER JOIN "Conversations" AS c0 '
        'ON c."ConversationId" = c0."Id" AND c."WorkspaceId" = c0."WorkspaceId" '
        'WHERE c."WorkspaceId" = (SELECT NULL::uuid) AND (SELECT NULL::text) = c."SourceType" '
        'AND c."ChannelId" = (SELECT NULL::uuid) AND c0."Status" = (SELECT NULL::text) LIMIT 50 ) AS s')
    assert result.untyped == []


def test_case_c_any_limit_offset():
    sql = ('SELECT c."Id" FROM "Contacts" AS c WHERE NOT (c."IsDeleted") AND c."WorkspaceId" = $1 '
           'AND c."Id" = ANY ($2) ORDER BY c."CreationTime" DESC LIMIT $3 OFFSET $4')
    result = substitute_params(sql, CONTACTS, rows_per_call=12.4)
    assert result.sql == (
        'SELECT c."Id" FROM "Contacts" AS c WHERE NOT (c."IsDeleted") AND c."WorkspaceId" = (SELECT NULL::uuid) '
        'AND c."Id" = ANY ((SELECT NULL::uuid[])::uuid[]) ORDER BY c."CreationTime" DESC LIMIT 12 OFFSET 0')


def test_case_d_literals_comments_and_dollar_quotes_untouched():
    sql = ("SELECT * FROM t WHERE note = 'literal $1 text' AND id = $1 AND body = $$ keep $2 $$ "
           "AND \"col$3\" = 1 /* $4 */")
    result = substitute_params(sql, {("t", "id"): "bigint"})
    assert result.sql == ("SELECT * FROM t WHERE note = 'literal $1 text' AND id = (SELECT NULL::bigint) "
                          "AND body = $$ keep $2 $$ AND \"col$3\" = 1 /* $4 */")


def test_limit_uses_rows_per_call_capped():
    sql = "SELECT * FROM t LIMIT $1"
    assert substitute_params(sql, {}, rows_per_call=0.2).sql == "SELECT * FROM t LIMIT 1"
    assert substitute_params(sql, {}, rows_per_call=40_000).sql == "SELECT * FROM t LIMIT 1000"
    assert substitute_params(sql, {}).sql == "SELECT * FROM t LIMIT 50"


def test_other_contexts():
    types = {("t", "a"): "integer", ("t", "d"): "date", ("t", "name"): "text", ("u", "x"): "uuid",
             ("t", "j"): "jsonb"}
    sql = ("SELECT $1 AS one FROM t JOIN u ON $2 WHERE $3 AND t.a IN ($4,$5) AND t.d BETWEEN $6 AND $7 "
           "AND t.name ILIKE $8 AND x <> $9 AND t.a >= $10::bigint AND t.d > DATE $11 AND lower(t.name) = $12")
    result = substitute_params(sql, types)
    assert result.replacements[1] == "1"
    assert result.replacements[2] == "true" and result.replacements[3] == "true"
    assert result.replacements[4] == result.replacements[5] == "(SELECT NULL::integer)"
    assert result.replacements[6] == result.replacements[7] == "(SELECT NULL::date)"
    assert result.replacements[8] == "(SELECT NULL::text)"
    assert result.replacements[9] == "(SELECT NULL::uuid)"
    assert result.replacements[10] == "(SELECT NULL::BIGINT)"
    assert "t.d > (SELECT NULL::date)" in result.sql
    assert result.untyped == [12]
    assert result.replacements[12] == "(SELECT NULL)"
    assert no_params_left(result.sql)


def test_insert_values_and_on_conflict():
    types = {("T", "A"): "uuid", ("T", "B"): "jsonb"}
    sql = 'INSERT INTO "T" ("A", "B") VALUES ($1,$2) ON CONFLICT ("A") DO UPDATE SET "B" = $3'
    assert substitute_params(sql, types).sql == (
        'INSERT INTO "T" ("A", "B") VALUES ((SELECT NULL::uuid),(SELECT NULL::jsonb)) '
        'ON CONFLICT ("A") DO UPDATE SET "B" = (SELECT NULL::jsonb)')


def test_unqualified_column_ambiguous_between_tables_stays_untyped():
    types = {("a", "id"): "uuid", ("b", "id"): "bigint"}
    result = substitute_params("SELECT 1 FROM a JOIN b ON a.k = b.k WHERE id = $1", types, untyped_fallback=False)
    assert result.untyped == [1]
    assert result.sql == "SELECT 1 FROM a JOIN b ON a.k = b.k WHERE id = $1"


def test_unparseable_statement_falls_back_to_untyped_values():
    result = substitute_params("SELECT weird syntax here = $1 ((", {})
    assert result.untyped == [1]
    assert no_params_left(result.sql)


def test_text_without_params_is_unchanged():
    assert substitute_params("SELECT 1", {}).sql == "SELECT 1"


def test_arithmetic_with_an_integer_makes_the_parameter_an_integer():
    types = {**CONTACTS, ("Contacts", "PhoneNumber"): "text", ("Contacts", "AdditionalPhoneNumbers"): "text[]",
             ("Contacts", "Score"): "bigint"}
    sql = ('SELECT c."Id" FROM "Contacts" AS c WHERE NOT (c."IsDeleted") AND c."WorkspaceId" = $1 AND '
           '((c."PhoneNumber" LIKE $2 AND strpos(c."PhoneNumber", $3) - $6 >= $7) OR '
           '(cardinality(c."AdditionalPhoneNumbers") > $8 AND array_to_string(c."AdditionalPhoneNumbers", $9, $10) '
           'LIKE $4)) AND c."Score" + $11 > 5 AND length(c."PhoneNumber") * $12 < 9')
    result = substitute_params(sql, types)
    assert 'strpos(c."PhoneNumber", (SELECT NULL)) - (SELECT NULL::integer) >= (SELECT NULL::integer)' in result.sql
    assert result.replacements[8] == "(SELECT NULL::integer)"
    assert result.replacements[11] == "(SELECT NULL::bigint)"
    assert result.replacements[12] == "(SELECT NULL::integer)"
    assert result.untyped == [3, 4, 9, 10]
    assert no_params_left(result.sql)


def test_arithmetic_without_a_known_integer_stays_untyped():
    result = substitute_params("SELECT 1 FROM t WHERE t.x - $1 > $2 AND t.y / $3 = 1", {("t", "x"): "numeric"},
                               untyped_fallback=False)
    assert result.untyped == [1, 2, 3]
