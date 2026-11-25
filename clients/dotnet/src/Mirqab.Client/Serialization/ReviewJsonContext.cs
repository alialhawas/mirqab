using System.Text.Json.Serialization;

namespace Mirqab.Client.Serialization;

[JsonSourceGenerationOptions(
    PropertyNamingPolicy = JsonKnownNamingPolicy.SnakeCaseLower,
    GenerationMode = JsonSourceGenerationMode.Metadata)]
[JsonSerializable(typeof(Review))]
internal sealed partial class ReviewJsonContext : JsonSerializerContext;
