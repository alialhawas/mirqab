using System.Text.Json.Serialization;
using Mirqab.Client.Serialization;

namespace Mirqab.Client;

/// <summary>
/// Paired staging measurements and catalog facts for a finding's candidate index. A failed probe can carry only a
/// <see cref="Reason"/>, and can collect catalog facts without completing the comparison: check <see cref="Pairs"/>.
/// </summary>
public sealed record IndexEvidence
{
    /// <summary>The proposed index statement, or <c>null</c>.</summary>
    public string? Candidate { get; init; }

    /// <summary>The table, or <c>null</c>.</summary>
    public string? Table { get; init; }

    /// <summary>The role that runs the statement, or <c>null</c>.</summary>
    public string? Role { get; init; }

    /// <summary>The <c>pg_stat_statements</c> query id, as a string (JSON <c>queryid</c>), or <c>null</c>.</summary>
    [JsonPropertyName("queryid")]
    public string? QueryId { get; init; }

    /// <summary>Why the comparison was not completed, or <c>null</c>.</summary>
    public string? Reason { get; init; }

    /// <summary>The fraction (0 to 1) of the reviewed table's pages that are all-visible, or <c>null</c>.</summary>
    public double? AllVisible { get; init; }

    /// <summary>Inserts, non-HOT updates and deletes on the reviewed table, or <c>null</c>.</summary>
    public long? Writes { get; init; }

    /// <summary>Measured runs per side of each pair, or <c>null</c>.</summary>
    public int? Runs { get; init; }

    /// <summary>Valid indexes that share the candidate's first key.</summary>
    public IReadOnlyList<string> Overlaps { get => _overlaps; init => _overlaps = value ?? []; }

    // The source generator assigns null to an absent init-only property, overwriting an initializer.
    private readonly IReadOnlyList<string> _overlaps = [];

    /// <summary>The measurements per staging key group; empty when the comparison was not completed.</summary>
    public IReadOnlyList<IndexEvidencePair> Pairs { get => _pairs; init => _pairs = value ?? []; }

    private readonly IReadOnlyList<IndexEvidencePair> _pairs = [];
}

/// <summary>One staging key group measured without and with the candidate index.</summary>
public sealed record IndexEvidencePair
{
    /// <summary>The key group, by frequency.</summary>
    public required IndexEvidenceGroup Group { get; init; }

    /// <summary>Without the index.</summary>
    public required IndexSample Before { get; init; }

    /// <summary>With the index.</summary>
    public required IndexSample After { get; init; }
}

/// <summary>The measurements of one side of an <see cref="IndexEvidencePair"/>; medians over the runs.</summary>
public sealed record IndexSample
{
    /// <summary>Rows the scan returned.</summary>
    public required double Rows { get; init; }

    /// <summary>Median execution time in milliseconds.</summary>
    public required double Ms { get; init; }

    /// <summary>Maximum execution time in milliseconds.</summary>
    public required double MaxMs { get; init; }

    /// <summary>Shared blocks hit and read.</summary>
    public required double Blocks { get; init; }

    /// <summary>Shared blocks read from outside shared_buffers.</summary>
    public required double Reads { get; init; }

    /// <summary>Heap fetches.</summary>
    public required double Heap { get; init; }

    /// <summary>Rows removed by the filter.</summary>
    public required double Removed { get; init; }
}

/// <summary>A staging key group, by how often its key occurs.</summary>
[JsonConverter(typeof(IndexEvidenceGroupConverter))]
public enum IndexEvidenceGroup
{
    /// <summary>A value this version of the library does not know.</summary>
    Unknown = 0,

    /// <summary>A rare key (<c>small</c>).</summary>
    Small,

    /// <summary>The median key (<c>median</c>).</summary>
    Median,

    /// <summary>The 95th percentile (<c>p95</c>).</summary>
    P95,

    /// <summary>The most frequent key (<c>large</c>).</summary>
    Large,
}
