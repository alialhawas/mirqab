using System.Text.Json.Nodes;

namespace Mirqab.Client.Tests;

internal static class Fixtures
{
    public const string Review = "review.json";
    public const string Stopped = "review-stopped.json";
    public const string Statistics = "review-statistics.json";

    public static string PathOf(string name) => Path.Combine(AppContext.BaseDirectory, "fixtures", name);

    public static string Read(string name) => File.ReadAllText(PathOf(name));

    public static string Modified(string name, Action<JsonObject> change)
    {
        var root = JsonNode.Parse(Read(name))!.AsObject();
        change(root);
        return root.ToJsonString();
    }
}

internal sealed class UnixFactAttribute : FactAttribute
{
    public UnixFactAttribute()
    {
        if (OperatingSystem.IsWindows())
        {
            Skip = "The fake engine is a POSIX shell script.";
        }
    }
}

internal sealed class UnixTheoryAttribute : TheoryAttribute
{
    public UnixTheoryAttribute()
    {
        if (OperatingSystem.IsWindows())
        {
            Skip = "The fake engine is a POSIX shell script.";
        }
    }
}
