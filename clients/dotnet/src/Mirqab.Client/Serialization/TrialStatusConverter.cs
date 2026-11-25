using System.Text.Json;
using System.Text.Json.Serialization;

namespace Mirqab.Client.Serialization;

internal sealed class TrialStatusConverter : JsonConverter<TrialStatus>
{
    public override TrialStatus Read(ref Utf8JsonReader reader, Type typeToConvert, JsonSerializerOptions options)
    {
        if (reader.TokenType != JsonTokenType.String)
        {
            throw new JsonException($"Expected a string for the trial status, found {reader.TokenType}.");
        }

        return reader.GetString() switch
        {
            "confirmed" => TrialStatus.Confirmed,
            "used_small_gain" => TrialStatus.UsedSmallGain,
            "not_used" => TrialStatus.NotUsed,
            "already_present" => TrialStatus.AlreadyPresent,
            "untested" => TrialStatus.Untested,
            _ => TrialStatus.Unknown,
        };
    }

    public override void Write(Utf8JsonWriter writer, TrialStatus value, JsonSerializerOptions options)
    {
        writer.WriteStringValue(value switch
        {
            TrialStatus.Confirmed => "confirmed",
            TrialStatus.UsedSmallGain => "used_small_gain",
            TrialStatus.NotUsed => "not_used",
            TrialStatus.AlreadyPresent => "already_present",
            TrialStatus.Untested => "untested",
            _ => "unknown",
        });
    }
}
