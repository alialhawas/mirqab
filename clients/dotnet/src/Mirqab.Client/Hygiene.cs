using System.Text.Json.Serialization;

namespace Mirqab.Client;

/// <summary>Index clean-up found by the review.</summary>
public sealed record Hygiene
{
    /// <summary>Indexes that are not scanned (or not for a long time).</summary>
    public required IReadOnlyList<UnusedIndex> Unused { get; init; }

    /// <summary>Indexes another index already covers.</summary>
    public required IReadOnlyList<DuplicateIndex> Duplicates { get; init; }

    /// <summary>Invalid indexes, usually left by a failed <c>CREATE INDEX CONCURRENTLY</c>.</summary>
    public required IReadOnlyList<InvalidIndex> Invalid { get; init; }

    /// <summary>Foreign keys whose columns have no index (JSON <c>fk_missing</c>).</summary>
    [JsonPropertyName("fk_missing")]
    public required IReadOnlyList<ForeignKeyWithoutIndex> ForeignKeysWithoutIndex { get; init; }
}

/// <summary>An index that is not used.</summary>
public sealed record UnusedIndex
{
    /// <summary>The index name.</summary>
    public required string Index { get; init; }

    /// <summary>The table name.</summary>
    public required string Table { get; init; }

    /// <summary>The schema name.</summary>
    public required string Schema { get; init; }

    /// <summary>Size in bytes.</summary>
    public required long Bytes { get; init; }

    /// <summary>Index scans counted.</summary>
    public required long Scans { get; init; }

    /// <summary>The last scan (PostgreSQL 16+), or <c>null</c>.</summary>
    public required DateTimeOffset? LastScan { get; init; }

    /// <summary>Writes to the table, each of which maintains this index.</summary>
    public required long TableWrites { get; init; }

    /// <summary>What the production planner does with the index hidden, or <c>null</c> (older engines).</summary>
    public HideCheck? HideCheck { get; init; }
}

/// <summary>An index another index already covers.</summary>
public sealed record DuplicateIndex
{
    /// <summary>The redundant index name.</summary>
    public required string Index { get; init; }

    /// <summary>The table name.</summary>
    public required string Table { get; init; }

    /// <summary>The schema name.</summary>
    public required string Schema { get; init; }

    /// <summary>Size in bytes.</summary>
    public required long Bytes { get; init; }

    /// <summary>Index scans counted.</summary>
    public required long Scans { get; init; }

    /// <summary>The index that covers it.</summary>
    public required string CoveredBy { get; init; }

    /// <summary>What the production planner does with the index hidden, or <c>null</c> (older engines).</summary>
    public HideCheck? HideCheck { get; init; }
}

/// <summary>An invalid index.</summary>
public sealed record InvalidIndex
{
    /// <summary>The index name.</summary>
    public required string Index { get; init; }

    /// <summary>The table name.</summary>
    public required string Table { get; init; }

    /// <summary>The schema name.</summary>
    public required string Schema { get; init; }

    /// <summary>Size in bytes.</summary>
    public required long Bytes { get; init; }
}

/// <summary>A foreign key whose referencing columns have no index.</summary>
public sealed record ForeignKeyWithoutIndex
{
    /// <summary>The constraint name.</summary>
    public required string Constraint { get; init; }

    /// <summary>The referencing table name.</summary>
    public required string Table { get; init; }

    /// <summary>The schema name.</summary>
    public required string Schema { get; init; }

    /// <summary>The referencing columns.</summary>
    public required IReadOnlyList<string> Columns { get; init; }

    /// <summary>The referenced table, as PostgreSQL prints it (quoted when needed, for example <c>"Users"</c>).</summary>
    public required string ReferencedTable { get; init; }

    /// <summary>Estimated rows in the referencing table.</summary>
    public required long TableRows { get; init; }
}
