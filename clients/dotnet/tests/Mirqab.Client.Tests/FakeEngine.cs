using System.Diagnostics;

namespace Mirqab.Client.Tests;

internal sealed class FakeEngine : IDisposable
{
    private FakeEngine(string directory, string script)
    {
        Directory = directory;
        ScriptPath = script;
    }

    public string Directory { get; }

    public string ScriptPath { get; }

    public IReadOnlyList<string> RecordedArguments => File.ReadAllLines(Path.Combine(Directory, "args.txt"));

    public string RecordedSecret => File.ReadAllText(Path.Combine(Directory, "secret.txt"));

    public string RecordedEncoding => File.ReadAllText(Path.Combine(Directory, "encoding.txt"));

    public string RecordedWorkingDirectory => File.ReadAllText(Path.Combine(Directory, "cwd.txt")).Trim();

    public string ChildPidFile => Path.Combine(Directory, "child.pid");

    public static FakeEngine PrintingFixture(string fixture, int exitCode = 0, string before = "") =>
        Create($"{before}\ncat '{Fixtures.PathOf(fixture)}'\nexit {exitCode}");

    public static FakeEngine PrintingText(string stdout, int exitCode = 0, string before = "")
    {
        var engine = Create($"{before}\ncat \"$FAKE_DIR/stdout.txt\"\nexit {exitCode}");
        File.WriteAllText(Path.Combine(engine.Directory, "stdout.txt"), stdout);
        return engine;
    }

    public static FakeEngine Create(string body)
    {
        var directory = Path.Combine(Path.GetTempPath(), "mirqab-fake-" + Guid.NewGuid().ToString("N"));
        System.IO.Directory.CreateDirectory(directory);
        var script = Path.Combine(directory, "mirqab");
        File.WriteAllText(script, $$"""
            #!/bin/sh
            FAKE_DIR='{{directory}}'
            : > "$FAKE_DIR/args.txt"
            for a in "$@"; do printf '%s\n' "$a" >> "$FAKE_DIR/args.txt"; done
            printf '%s' "${MIRQAB_METABASE_API_KEY-<unset>}" > "$FAKE_DIR/secret.txt"
            printf '%s' "${PYTHONIOENCODING-<unset>}" > "$FAKE_DIR/encoding.txt"
            pwd > "$FAKE_DIR/cwd.txt"
            {{body}}

            """);
        if (!OperatingSystem.IsWindows())
        {
            File.SetUnixFileMode(script, UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute);
        }

        return new FakeEngine(directory, script);
    }

    public bool ChildIsAlive()
    {
        var pid = int.Parse(File.ReadAllText(ChildPidFile).Trim(), System.Globalization.CultureInfo.InvariantCulture);
        try
        {
            using var process = Process.GetProcessById(pid);
            return !process.HasExited;
        }
        catch (ArgumentException)
        {
            return false;
        }
    }

    public async Task WaitForChildPidAsync()
    {
        for (var i = 0; i < 100 && !File.Exists(ChildPidFile); i++)
        {
            await Task.Delay(50);
        }
    }

    public async Task<bool> ChildExitsWithinAsync(TimeSpan limit)
    {
        var stopwatch = Stopwatch.StartNew();
        while (stopwatch.Elapsed < limit)
        {
            if (!ChildIsAlive())
            {
                return true;
            }

            await Task.Delay(50);
        }

        return false;
    }

    public void Dispose()
    {
        try
        {
            System.IO.Directory.Delete(Directory, recursive: true);
        }
        catch (IOException)
        {
        }
    }
}
