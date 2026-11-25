using System.Text.Json;

namespace Mirqab.Client.Serialization;

internal static class ReviewParser
{
    public const int SupportedSchema = 1;

    public static JsonDocument ParseDocument(Func<JsonDocument> parse)
    {
        try
        {
            return parse();
        }
        catch (JsonException ex)
        {
            throw new MirqabException(MirqabErrorKind.InvalidDocument,
                $"The Mirqab output is not valid JSON: {ex.Message}", innerException: ex);
        }
    }

    public static Review ToReview(JsonDocument document, int? exitCode = null, string? standardErrorTail = null)
    {
        var root = document.RootElement;
        if (root.ValueKind != JsonValueKind.Object)
        {
            throw new MirqabException(MirqabErrorKind.InvalidDocument,
                $"The Mirqab output is a JSON {root.ValueKind}, not an object.", exitCode, standardErrorTail);
        }

        if (!root.TryGetProperty("schema", out var schema))
        {
            throw new MirqabException(MirqabErrorKind.InvalidDocument,
                "The Mirqab output has no \"schema\" field; it is not a Mirqab document.", exitCode, standardErrorTail);
        }

        if (schema.ValueKind != JsonValueKind.Number || !schema.TryGetInt32(out var version) || version != SupportedSchema)
        {
            throw new MirqabException(MirqabErrorKind.UnsupportedSchema,
                $"The Mirqab document has schema {schema.GetRawText()}, but Mirqab.Client supports schema {SupportedSchema} only. " +
                "Use a Mirqab.Client version that matches the engine.", exitCode, standardErrorTail);
        }

        if (root.TryGetProperty("error", out var error) && !root.TryGetProperty("mirqab_version", out _))
        {
            var message = error.ValueKind == JsonValueKind.String ? error.GetString() : error.GetRawText();
            throw new MirqabException(MirqabErrorKind.EngineError, $"Mirqab failed: {message}", exitCode, standardErrorTail);
        }

        try
        {
            return root.Deserialize(ReviewJsonContext.Default.Review)
                ?? throw new JsonException("The review is null.");
        }
        catch (JsonException ex)
        {
            throw new MirqabException(MirqabErrorKind.InvalidDocument,
                $"The Mirqab review does not match schema {SupportedSchema}: {ex.Message}", exitCode, standardErrorTail, ex);
        }
    }
}
