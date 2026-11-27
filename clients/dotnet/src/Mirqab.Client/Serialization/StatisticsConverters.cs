using System.Text.Json;
using System.Text.Json.Serialization;

namespace Mirqab.Client.Serialization;

internal sealed class StatisticsTrialStatusConverter : JsonConverter<StatisticsTrialStatus>
{
    public override StatisticsTrialStatus Read(ref Utf8JsonReader reader, Type typeToConvert, JsonSerializerOptions options)
    {
        if (reader.TokenType != JsonTokenType.String)
        {
            throw new JsonException($"Expected a string for the statistics trial status, found {reader.TokenType}.");
        }

        return reader.GetString() switch
        {
            "confirmed" => StatisticsTrialStatus.Confirmed,
            "small_gain" => StatisticsTrialStatus.SmallGain,
            "plan_unchanged" => StatisticsTrialStatus.PlanUnchanged,
            "not_reproduced" => StatisticsTrialStatus.NotReproduced,
            "untested" => StatisticsTrialStatus.Untested,
            _ => StatisticsTrialStatus.Unknown,
        };
    }

    public override void Write(Utf8JsonWriter writer, StatisticsTrialStatus value, JsonSerializerOptions options)
    {
        writer.WriteStringValue(value switch
        {
            StatisticsTrialStatus.Confirmed => "confirmed",
            StatisticsTrialStatus.SmallGain => "small_gain",
            StatisticsTrialStatus.PlanUnchanged => "plan_unchanged",
            StatisticsTrialStatus.NotReproduced => "not_reproduced",
            StatisticsTrialStatus.Untested => "untested",
            _ => "unknown",
        });
    }
}

internal sealed class UsageWindowKindConverter : JsonConverter<UsageWindowKind>
{
    public override UsageWindowKind Read(ref Utf8JsonReader reader, Type typeToConvert, JsonSerializerOptions options)
    {
        if (reader.TokenType != JsonTokenType.String)
        {
            throw new JsonException($"Expected a string for the usage window kind, found {reader.TokenType}.");
        }

        return reader.GetString() switch
        {
            "reset" => UsageWindowKind.SinceReset,
            "lower_bound" => UsageWindowKind.LowerBound,
            "unknown" => UsageWindowKind.NotKnown,
            _ => UsageWindowKind.Unknown,
        };
    }

    public override void Write(Utf8JsonWriter writer, UsageWindowKind value, JsonSerializerOptions options)
    {
        writer.WriteStringValue(value switch
        {
            UsageWindowKind.SinceReset => "reset",
            UsageWindowKind.LowerBound => "lower_bound",
            UsageWindowKind.NotKnown => "unknown",
            _ => "",
        });
    }
}

internal sealed class ProjectionKindConverter : JsonConverter<ProjectionKind>
{
    public override ProjectionKind Read(ref Utf8JsonReader reader, Type typeToConvert, JsonSerializerOptions options)
    {
        if (reader.TokenType != JsonTokenType.String)
        {
            throw new JsonException($"Expected a string for the projection kind, found {reader.TokenType}.");
        }

        return reader.GetString() switch
        {
            "index" => ProjectionKind.Index,
            "statistics" => ProjectionKind.Statistics,
            "option" => ProjectionKind.Option,
            _ => ProjectionKind.Unknown,
        };
    }

    public override void Write(Utf8JsonWriter writer, ProjectionKind value, JsonSerializerOptions options)
    {
        writer.WriteStringValue(value switch
        {
            ProjectionKind.Index => "index",
            ProjectionKind.Statistics => "statistics",
            ProjectionKind.Option => "option",
            _ => "unknown",
        });
    }
}

internal sealed class ProjectionConfidenceConverter : JsonConverter<ProjectionConfidence>
{
    public override ProjectionConfidence Read(ref Utf8JsonReader reader, Type typeToConvert, JsonSerializerOptions options)
    {
        if (reader.TokenType != JsonTokenType.String)
        {
            throw new JsonException($"Expected a string for the projection confidence, found {reader.TokenType}.");
        }

        return reader.GetString() switch
        {
            "normal" => ProjectionConfidence.Normal,
            "low" => ProjectionConfidence.Low,
            _ => ProjectionConfidence.Unknown,
        };
    }

    public override void Write(Utf8JsonWriter writer, ProjectionConfidence value, JsonSerializerOptions options)
    {
        writer.WriteStringValue(value switch
        {
            ProjectionConfidence.Normal => "normal",
            ProjectionConfidence.Low => "low",
            _ => "unknown",
        });
    }
}
