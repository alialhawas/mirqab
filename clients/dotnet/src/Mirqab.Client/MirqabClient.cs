using System.ComponentModel;
using System.Diagnostics;
using System.Globalization;
using System.Text;
using System.Text.Json;
using Mirqab.Client.Serialization;

namespace Mirqab.Client;

/// <summary>
/// Runs the Mirqab engine (<c>mirqab run --json</c>) as a process and reads its review. The engine must be
/// installed on the machine that runs this code (<c>uv tool install mirqab</c> or <c>pipx install mirqab</c>).
/// </summary>
public sealed class MirqabClient : IMirqabClient
{
    private const int StandardErrorTailLines = 20;
    private const int MaxLineLength = 2000;
    private static readonly TimeSpan DrainAfterKill = TimeSpan.FromSeconds(5);
    private static readonly UTF8Encoding Utf8 = new(encoderShouldEmitUTF8Identifier: false);

    /// <inheritdoc />
    public async Task<Review> RunAsync(MirqabOptions options, CancellationToken cancellationToken = default)
    {
        ArgumentNullException.ThrowIfNull(options);
        Validate(options);
        cancellationToken.ThrowIfCancellationRequested();

        using var process = new Process { StartInfo = CreateStartInfo(options) };
        try
        {
            process.Start();
        }
        catch (Win32Exception ex)
        {
            throw new MirqabException(MirqabErrorKind.EngineNotFound,
                $"Could not start the Mirqab engine \"{options.Command[0]}\" ({ex.Message}). Install it with " +
                "`uv tool install mirqab` or `pipx install mirqab`, or set MirqabOptions.Command to its full path " +
                "or to [\"uvx\", \"mirqab\"].", innerException: ex);
        }

        try
        {
            process.StandardInput.Close();
            var stdoutTask = process.StandardOutput.ReadToEndAsync(CancellationToken.None);
            var stderrTask = ReadTailAsync(process.StandardError);

            using var timeout = new CancellationTokenSource();
            using var linked = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, timeout.Token);
            if (options.Timeout != System.Threading.Timeout.InfiniteTimeSpan)
            {
                timeout.CancelAfter(options.Timeout);
            }

            try
            {
                await process.WaitForExitAsync(linked.Token).ConfigureAwait(false);
                await Task.WhenAll(stdoutTask, stderrTask).WaitAsync(linked.Token).ConfigureAwait(false);
            }
            catch (OperationCanceledException) when (linked.IsCancellationRequested)
            {
                await ProcessTree.StopAsync(process, options.StopGracePeriod).ConfigureAwait(false);
                await Task.WhenAny(Task.WhenAll(stdoutTask, stderrTask), Task.Delay(DrainAfterKill, CancellationToken.None)).ConfigureAwait(false);
                cancellationToken.ThrowIfCancellationRequested();
                throw new MirqabException(MirqabErrorKind.TimedOut,
                    $"Mirqab did not finish within {options.Timeout}; its process tree was stopped.",
                    standardErrorTail: stderrTask.IsCompletedSuccessfully ? NullIfEmpty(stderrTask.Result) : null);
            }

            return Interpret(process.ExitCode, stdoutTask.Result, NullIfEmpty(stderrTask.Result));
        }
        finally
        {
            ProcessTree.Kill(process);
        }
    }

    /// <summary>Reads a document printed by <c>mirqab run --json</c>.</summary>
    /// <param name="json">The document.</param>
    /// <returns>The review.</returns>
    /// <exception cref="MirqabException">
    /// The text is not a Mirqab document (<see cref="MirqabErrorKind.InvalidDocument"/>), has another schema version
    /// (<see cref="MirqabErrorKind.UnsupportedSchema"/>) or is an error document (<see cref="MirqabErrorKind.EngineError"/>).
    /// </exception>
    public static Review Parse(string json)
    {
        ArgumentNullException.ThrowIfNull(json);
        using var document = ReviewParser.ParseDocument(() => JsonDocument.Parse(json));
        return ReviewParser.ToReview(document);
    }

    /// <summary>Reads a document printed by <c>mirqab run --json</c> from a UTF-8 stream.</summary>
    /// <param name="utf8Json">The stream; it is read to the end and not closed.</param>
    /// <returns>The review.</returns>
    /// <exception cref="MirqabException">See <see cref="Parse(string)"/>.</exception>
    public static Review Parse(Stream utf8Json)
    {
        ArgumentNullException.ThrowIfNull(utf8Json);
        using var document = ReviewParser.ParseDocument(() => JsonDocument.Parse(utf8Json));
        return ReviewParser.ToReview(document);
    }

    internal static IReadOnlyList<string> BuildArguments(MirqabOptions options)
    {
        var args = new List<string>();
        args.AddRange(options.Command.Skip(1));
        args.Add("run");
        args.Add("--json");
        if (!options.PostToSlack)
        {
            args.Add(options.StoreReview ? "--no-slack" : "--dry-run");
        }

        if (!options.Llm)
        {
            args.Add("--no-llm");
        }

        if (!options.Hypothetical)
        {
            args.Add("--no-hypothetical");
        }

        if (options.Trial is bool trial)
        {
            args.Add(trial ? "--trial" : "--no-trial");
        }

        if (options.PeriodDays is int days)
        {
            args.Add("--period-days");
            args.Add(days.ToString(CultureInfo.InvariantCulture));
        }

        AddPath(args, "--output", options.ReportPath);
        AddPath(args, "--config", options.ConfigPath);
        AddPath(args, "--state", options.StatePath);
        return args;
    }

    private static void AddPath(List<string> args, string flag, string? path)
    {
        if (path is not null)
        {
            args.Add(flag);
            args.Add(path);
        }
    }

    private static void Validate(MirqabOptions options)
    {
        if (options.Command is null || options.Command.Count == 0 || string.IsNullOrWhiteSpace(options.Command[0]))
        {
            throw new ArgumentException("MirqabOptions.Command must name the engine, for example [\"mirqab\"].", nameof(options));
        }

        if (options.PeriodDays is < 1)
        {
            throw new ArgumentOutOfRangeException(nameof(options), options.PeriodDays, "MirqabOptions.PeriodDays must be at least 1.");
        }

        if (options.Timeout <= TimeSpan.Zero && options.Timeout != System.Threading.Timeout.InfiniteTimeSpan)
        {
            throw new ArgumentOutOfRangeException(nameof(options), options.Timeout, "MirqabOptions.Timeout must be positive or Timeout.InfiniteTimeSpan.");
        }

        if (options.StopGracePeriod < TimeSpan.Zero)
        {
            throw new ArgumentOutOfRangeException(nameof(options), options.StopGracePeriod, "MirqabOptions.StopGracePeriod must not be negative.");
        }
    }

    private static ProcessStartInfo CreateStartInfo(MirqabOptions options)
    {
        var startInfo = new ProcessStartInfo(options.Command[0])
        {
            UseShellExecute = false,
            RedirectStandardInput = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            StandardOutputEncoding = Utf8,
            StandardErrorEncoding = Utf8,
            CreateNoWindow = true,
        };
        foreach (var argument in BuildArguments(options))
        {
            startInfo.ArgumentList.Add(argument);
        }

        if (options.WorkingDirectory is not null)
        {
            startInfo.WorkingDirectory = options.WorkingDirectory;
        }

        // The engine prints non-ASCII text unescaped; without this, Python on Windows encodes stdout with the ANSI code page.
        startInfo.Environment.TryAdd("PYTHONIOENCODING", "utf-8");
        if (options.Environment is not null)
        {
            foreach (var (name, value) in options.Environment)
            {
                if (value is null)
                {
                    startInfo.Environment.Remove(name);
                }
                else
                {
                    startInfo.Environment[name] = value;
                }
            }
        }

        return startInfo;
    }

    private static Review Interpret(int exitCode, string stdout, string? stderrTail)
    {
        if (string.IsNullOrWhiteSpace(stdout))
        {
            throw exitCode == 0
                ? new MirqabException(MirqabErrorKind.InvalidDocument,
                    "Mirqab exited with code 0 but printed nothing on stdout; `mirqab run --json` needs engine 0.4.0 or newer." +
                    StderrSuffix(stderrTail), exitCode, stderrTail)
                : new MirqabException(MirqabErrorKind.EngineFailed,
                    $"Mirqab exited with code {exitCode} without printing a review." + StderrSuffix(stderrTail), exitCode, stderrTail);
        }

        JsonDocument document;
        try
        {
            document = JsonDocument.Parse(stdout);
        }
        catch (JsonException ex)
        {
            throw exitCode == 0
                ? new MirqabException(MirqabErrorKind.InvalidDocument,
                    $"Mirqab printed output that is not valid JSON: {ex.Message}" + StderrSuffix(stderrTail), exitCode, stderrTail, ex)
                : new MirqabException(MirqabErrorKind.EngineFailed,
                    $"Mirqab exited with code {exitCode} without printing a parseable review." + StderrSuffix(stderrTail),
                    exitCode, stderrTail, ex);
        }

        using (document)
        {
            return ReviewParser.ToReview(document, exitCode, stderrTail);
        }
    }

    private static string StderrSuffix(string? stderrTail) =>
        stderrTail is null ? " It wrote nothing to stderr." : $" Last lines of stderr:{Environment.NewLine}{stderrTail}";

    private static async Task<string> ReadTailAsync(StreamReader reader)
    {
        var lines = new Queue<string>(StandardErrorTailLines);
        while (await reader.ReadLineAsync().ConfigureAwait(false) is { } line)
        {
            if (lines.Count == StandardErrorTailLines)
            {
                lines.Dequeue();
            }

            lines.Enqueue(line.Length > MaxLineLength ? string.Concat(line.AsSpan(0, MaxLineLength), "…") : line);
        }

        return string.Join(Environment.NewLine, lines);
    }

    private static string? NullIfEmpty(string text) => string.IsNullOrWhiteSpace(text) ? null : text;
}
