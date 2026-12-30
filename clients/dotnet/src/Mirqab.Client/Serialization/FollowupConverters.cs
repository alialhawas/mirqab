using System.Text.Json;
using System.Text.Json.Serialization;

namespace Mirqab.Client.Serialization;

internal abstract class StringEnumConverter<T> : JsonConverter<T>
    where T : struct, Enum
{
    protected abstract IReadOnlyDictionary<string, T> Values { get; }

    public override T Read(ref Utf8JsonReader reader, Type typeToConvert, JsonSerializerOptions options)
    {
        if (reader.TokenType != JsonTokenType.String)
        {
            throw new JsonException($"Expected a string for {typeof(T).Name}, found {reader.TokenType}.");
        }

        return Values.TryGetValue(reader.GetString()!, out var value) ? value : default;
    }

    public override void Write(Utf8JsonWriter writer, T value, JsonSerializerOptions options)
    {
        writer.WriteStringValue(Values.FirstOrDefault(pair => EqualityComparer<T>.Default.Equals(pair.Value, value)).Key ?? "unknown");
    }
}

internal sealed class FollowupStatusConverter : StringEnumConverter<FollowupStatus>
{
    private static readonly Dictionary<string, FollowupStatus> Map = new()
    {
        ["applied"] = FollowupStatus.Applied,
        ["declined"] = FollowupStatus.Declined,
        ["in_progress"] = FollowupStatus.InProgress,
        ["stopped"] = FollowupStatus.Stopped,
        ["open"] = FollowupStatus.Open,
    };

    protected override IReadOnlyDictionary<string, FollowupStatus> Values => Map;
}

internal sealed class FollowupResultConverter : StringEnumConverter<FollowupResult>
{
    private static readonly Dictionary<string, FollowupResult> Map = new()
    {
        ["improved"] = FollowupResult.Improved,
        ["worse"] = FollowupResult.Worse,
        ["mixed"] = FollowupResult.Mixed,
        ["too_early"] = FollowupResult.TooEarly,
        ["no_clear_change"] = FollowupResult.NoClearChange,
    };

    protected override IReadOnlyDictionary<string, FollowupResult> Values => Map;
}

internal sealed class DecisionKindConverter : StringEnumConverter<DecisionKind>
{
    private static readonly Dictionary<string, DecisionKind> Map = new()
    {
        ["declined"] = DecisionKind.Declined,
        ["pr"] = DecisionKind.PullRequest,
    };

    protected override IReadOnlyDictionary<string, DecisionKind> Values => Map;
}

internal sealed class HypotheticalStatusConverter : StringEnumConverter<HypotheticalStatus>
{
    private static readonly Dictionary<string, HypotheticalStatus> Map = new()
    {
        ["would_use"] = HypotheticalStatus.WouldUse,
        ["would_not_use"] = HypotheticalStatus.WouldNotUse,
        ["untested"] = HypotheticalStatus.Untested,
        ["not_run"] = HypotheticalStatus.NotRun,
    };

    protected override IReadOnlyDictionary<string, HypotheticalStatus> Values => Map;
}

internal sealed class HideCheckStatusConverter : StringEnumConverter<HideCheckStatus>
{
    private static readonly Dictionary<string, HideCheckStatus> Map = new()
    {
        ["safe_to_drop"] = HideCheckStatus.SafeToDrop,
        ["keep"] = HideCheckStatus.Keep,
        ["not_used"] = HideCheckStatus.NotUsed,
        ["untested"] = HideCheckStatus.Untested,
        ["not_run"] = HideCheckStatus.NotRun,
    };

    protected override IReadOnlyDictionary<string, HideCheckStatus> Values => Map;
}

internal sealed class NotCountedReasonConverter : StringEnumConverter<NotCountedReason>
{
    private static readonly Dictionary<string, NotCountedReason> Map = new()
    {
        ["staging_not_used"] = NotCountedReason.StagingNotUsed,
        ["staging_no_gain"] = NotCountedReason.StagingNoGain,
        ["underestimated_rows"] = NotCountedReason.UnderestimatedRows,
        ["untested"] = NotCountedReason.Untested,
    };

    protected override IReadOnlyDictionary<string, NotCountedReason> Values => Map;
}

internal sealed class MeasuredRunStatusConverter : StringEnumConverter<MeasuredRunStatus>
{
    private static readonly Dictionary<string, MeasuredRunStatus> Map = new()
    {
        ["measured"] = MeasuredRunStatus.Measured,
        ["skipped"] = MeasuredRunStatus.Skipped,
        ["failed"] = MeasuredRunStatus.Failed,
    };

    protected override IReadOnlyDictionary<string, MeasuredRunStatus> Values => Map;
}

internal sealed class IndexEvidenceGroupConverter : StringEnumConverter<IndexEvidenceGroup>
{
    private static readonly Dictionary<string, IndexEvidenceGroup> Map = new()
    {
        ["small"] = IndexEvidenceGroup.Small,
        ["median"] = IndexEvidenceGroup.Median,
        ["p95"] = IndexEvidenceGroup.P95,
        ["large"] = IndexEvidenceGroup.Large,
    };

    protected override IReadOnlyDictionary<string, IndexEvidenceGroup> Values => Map;
}
