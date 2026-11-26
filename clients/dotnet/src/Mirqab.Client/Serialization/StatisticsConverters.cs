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
