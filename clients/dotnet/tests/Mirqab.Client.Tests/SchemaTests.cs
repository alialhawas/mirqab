using System.Reflection;
using System.Runtime.CompilerServices;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace Mirqab.Client.Tests;

public class SchemaTests
{
    [Fact]
    public void Every_schema_property_has_a_counterpart()
    {
        using var schema = JsonDocument.Parse(File.ReadAllText(Path.Combine(AppContext.BaseDirectory, "schema", "review.schema.json")));
        var definitions = schema.RootElement.GetProperty("$defs");
        var problems = new List<string>();
        var compared = new HashSet<Type>();

        Compare(definitions.GetProperty("review"), typeof(Review), "review");

        Assert.Empty(problems);
        Assert.Contains(typeof(MeasuredNode), compared);
        Assert.Contains(typeof(IndexSample), compared);

        void Compare(JsonElement node, Type type, string path)
        {
            node = Resolve(node);
            if (node.TryGetProperty("items", out var items))
            {
                if (type.IsGenericType)
                {
                    Compare(items, type.GetGenericArguments()[0], path + "[]");
                }
                else
                {
                    problems.Add($"{path} is an array, but {type.Name} is not a list");
                }

                return;
            }

            if (!node.TryGetProperty("properties", out var properties))
            {
                return;
            }

            compared.Add(type);
            var members = type.GetProperties()
                .Where(member => member.GetCustomAttribute<JsonIgnoreAttribute>() is null)
                .ToDictionary(JsonName);
            var required = node.TryGetProperty("required", out var names)
                ? names.EnumerateArray().Select(name => name.GetString()).ToHashSet()
                : [];
            foreach (var property in properties.EnumerateObject())
            {
                if (!members.TryGetValue(property.Name, out var member))
                {
                    problems.Add($"{path}.{property.Name} is missing in {type.Name}");
                    continue;
                }

                if (!required.Contains(property.Name) && member.GetCustomAttribute<RequiredMemberAttribute>() is not null)
                {
                    problems.Add($"{path}.{property.Name} is optional, but {type.Name}.{member.Name} is required");
                }

                Compare(property.Value, member.PropertyType, $"{path}.{property.Name}");
            }
        }

        JsonElement Resolve(JsonElement node)
        {
            if (node.TryGetProperty("$ref", out var reference))
            {
                return Resolve(definitions.GetProperty(reference.GetString()!["#/$defs/".Length..]));
            }

            return node.TryGetProperty("oneOf", out var choices)
                ? Resolve(choices.EnumerateArray().First(choice => !IsNull(choice)))
                : node;
        }
    }

    private static bool IsNull(JsonElement node) =>
        node.TryGetProperty("type", out var type) && type.ValueKind == JsonValueKind.String && type.GetString() == "null";

    private static string JsonName(PropertyInfo member) =>
        member.GetCustomAttribute<JsonPropertyNameAttribute>()?.Name ?? JsonNamingPolicy.SnakeCaseLower.ConvertName(member.Name);
}
