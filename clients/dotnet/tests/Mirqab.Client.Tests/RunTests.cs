using System.Diagnostics;
using System.Text.Json.Nodes;

namespace Mirqab.Client.Tests;

public class RunTests
{
    private const string Secret = "mb_secret_value_123";
    private const string CleansUpOnSigterm = """
        trap 'sleep 1; echo "dropped the trial index" >&2; : > "$FAKE_DIR/cleaned"; exit 143' TERM
        sleep 60 &
        echo $! > "$FAKE_DIR/child.pid"
        wait
        """;

    // Long enough for a loaded machine to start the fake engine.
    private static readonly TimeSpan StartedBy = TimeSpan.FromSeconds(3);
    private readonly MirqabClient _client = new();

    [UnixFact]
    public async Task Default_options_run_a_dry_run_with_json()
    {
        using var engine = FakeEngine.PrintingFixture(Fixtures.Review);

        var review = await _client.RunAsync(new MirqabOptions { Command = [engine.ScriptPath] });

        Assert.Equal(["run", "--json", "--dry-run"], engine.RecordedArguments);
        Assert.Equal(6, review.Findings.Count);
        Assert.Equal("utf-8", engine.RecordedEncoding);
        Assert.Equal("<unset>", engine.RecordedSecret);
    }

    [UnixFact]
    public async Task Every_option_maps_to_its_flag()
    {
        using var engine = FakeEngine.PrintingFixture(Fixtures.Review);

        await _client.RunAsync(new MirqabOptions
        {
            Command = [engine.ScriptPath],
            PostToSlack = true,
            Llm = false,
            Trial = true,
            PeriodDays = 7,
            ReportPath = "/tmp/my report.md",
            ConfigPath = "/etc/mirqab/config.toml",
            StatePath = "state dir/state.db",
        });

        Assert.Equal(
            ["run", "--json", "--no-llm", "--trial", "--period-days", "7", "--output", "/tmp/my report.md",
             "--config", "/etc/mirqab/config.toml", "--state", "state dir/state.db"],
            engine.RecordedArguments);
    }

    [UnixFact]
    public async Task Trial_false_passes_no_trial_and_command_prefix_arguments_come_first()
    {
        using var engine = FakeEngine.PrintingFixture(Fixtures.Review);

        await _client.RunAsync(new MirqabOptions
        {
            Command = ["/bin/sh", engine.ScriptPath, "--from", "mirqab==0.4.0"],
            Trial = false,
        });

        Assert.Equal(["--from", "mirqab==0.4.0", "run", "--json", "--dry-run", "--no-trial"], engine.RecordedArguments);
    }

    [UnixTheory]
    [InlineData(false, false, true, new[] { "run", "--json", "--dry-run" })]
    [InlineData(false, true, true, new[] { "run", "--json", "--no-slack" })]
    [InlineData(true, false, true, new[] { "run", "--json" })]
    [InlineData(true, true, true, new[] { "run", "--json" })]
    [InlineData(false, false, false, new[] { "run", "--json", "--dry-run", "--no-hypothetical" })]
    [InlineData(false, true, false, new[] { "run", "--json", "--no-slack", "--no-hypothetical" })]
    [InlineData(true, false, false, new[] { "run", "--json", "--no-hypothetical" })]
    public async Task Posting_storing_and_hypothetical_options_select_the_flags(
        bool postToSlack, bool storeReview, bool hypothetical, string[] expected)
    {
        using var engine = FakeEngine.PrintingFixture(Fixtures.Review);

        await _client.RunAsync(new MirqabOptions
        {
            Command = [engine.ScriptPath],
            PostToSlack = postToSlack,
            StoreReview = storeReview,
            Hypothetical = hypothetical,
        });

        Assert.Equal(expected, engine.RecordedArguments);
    }

    [UnixFact]
    public async Task Passes_environment_and_working_directory()
    {
        using var engine = FakeEngine.PrintingFixture(Fixtures.Review);
        var workingDirectory = Directory.CreateTempSubdirectory("mirqab-cwd-").FullName;
        try
        {
            await _client.RunAsync(new MirqabOptions
            {
                Command = [engine.ScriptPath],
                Environment = new Dictionary<string, string?>
                {
                    ["MIRQAB_METABASE_API_KEY"] = Secret,
                    ["PYTHONIOENCODING"] = null,
                },
                WorkingDirectory = workingDirectory,
            });

            Assert.Equal(Secret, engine.RecordedSecret);
            Assert.Equal("<unset>", engine.RecordedEncoding);
            Assert.EndsWith("/" + Path.GetFileName(workingDirectory), engine.RecordedWorkingDirectory, StringComparison.Ordinal);
        }
        finally
        {
            Directory.Delete(workingDirectory, recursive: true);
        }
    }

    [UnixFact]
    public async Task Returns_the_review_when_the_engine_fails_after_printing_it()
    {
        var json = Fixtures.Modified(Fixtures.Review, root =>
            root["slack"] = new JsonObject { ["posted"] = false, ["messages"] = 0, ["error"] = "channel_not_found" });
        using var engine = FakeEngine.PrintingText(json, exitCode: 1, before: "echo 'error: channel_not_found' >&2");

        var review = await _client.RunAsync(new MirqabOptions { Command = [engine.ScriptPath], PostToSlack = true });

        Assert.False(review.Slack.Posted);
        Assert.Equal("channel_not_found", review.Slack.Error);
        Assert.Equal(6, review.Findings.Count);
    }

    [UnixFact]
    public async Task Error_document_raises_engine_error()
    {
        using var engine = FakeEngine.PrintingText("{\"schema\": 1, \"error\": \"The source can change data.\"}\n", exitCode: 1,
            before: "echo 'problems: CREATE on schema public' >&2");

        var ex = await Assert.ThrowsAsync<MirqabException>(() => _client.RunAsync(Secretive(engine)));

        Assert.Equal(MirqabErrorKind.EngineError, ex.Kind);
        Assert.Equal("Mirqab failed: The source can change data.", ex.Message);
        Assert.Equal(1, ex.ExitCode);
        Assert.Equal("problems: CREATE on schema public", ex.StandardErrorTail);
        Assert.DoesNotContain(Secret, ex.ToString(), StringComparison.Ordinal);
    }

    [UnixFact]
    public async Task Non_zero_exit_without_document_reports_the_last_stderr_lines()
    {
        using var engine = FakeEngine.Create("i=1; while [ $i -le 50 ]; do echo \"stderr line $i\" >&2; i=$((i+1)); done\nexit 2");

        var ex = await Assert.ThrowsAsync<MirqabException>(() => _client.RunAsync(Secretive(engine)));

        Assert.Equal(MirqabErrorKind.EngineFailed, ex.Kind);
        Assert.Equal(2, ex.ExitCode);
        Assert.StartsWith("Mirqab exited with code 2 without printing a review. Last lines of stderr:", ex.Message, StringComparison.Ordinal);
        Assert.Contains("stderr line 50", ex.Message, StringComparison.Ordinal);
        var tail = ex.StandardErrorTail!.Split(Environment.NewLine);
        Assert.Equal(20, tail.Length);
        Assert.Equal("stderr line 31", tail[0]);
        Assert.DoesNotContain(Secret, ex.ToString(), StringComparison.Ordinal);
    }

    [UnixFact]
    public async Task Non_zero_exit_with_unparseable_stdout_is_engine_failed()
    {
        using var engine = FakeEngine.PrintingText("Usage: mirqab run [OPTIONS]\n", exitCode: 2, before: "echo \"No such option: --json\" >&2");

        var ex = await Assert.ThrowsAsync<MirqabException>(() => _client.RunAsync(new MirqabOptions { Command = [engine.ScriptPath] }));

        Assert.Equal(MirqabErrorKind.EngineFailed, ex.Kind);
        Assert.Contains("No such option: --json", ex.Message, StringComparison.Ordinal);
    }

    [UnixFact]
    public async Task Zero_exit_with_invalid_or_empty_stdout_is_invalid_document()
    {
        using var garbage = FakeEngine.PrintingText("{\"schema\": 1, \"findi");
        using var empty = FakeEngine.Create("exit 0");

        var invalid = await Assert.ThrowsAsync<MirqabException>(() => _client.RunAsync(new MirqabOptions { Command = [garbage.ScriptPath] }));
        var nothing = await Assert.ThrowsAsync<MirqabException>(() => _client.RunAsync(new MirqabOptions { Command = [empty.ScriptPath] }));

        Assert.Equal(MirqabErrorKind.InvalidDocument, invalid.Kind);
        Assert.Equal(MirqabErrorKind.InvalidDocument, nothing.Kind);
        Assert.Contains("printed nothing on stdout", nothing.Message, StringComparison.Ordinal);
    }

    [UnixFact]
    public async Task Unsupported_schema_from_the_engine()
    {
        using var engine = FakeEngine.PrintingText("{\"schema\": 2, \"anything\": true}");

        var ex = await Assert.ThrowsAsync<MirqabException>(() => _client.RunAsync(new MirqabOptions { Command = [engine.ScriptPath] }));

        Assert.Equal(MirqabErrorKind.UnsupportedSchema, ex.Kind);
        Assert.Equal(0, ex.ExitCode);
    }

    [UnixFact]
    public async Task Timeout_kills_the_process_tree()
    {
        using var engine = FakeEngine.Create("sleep 60 &\necho $! > \"$FAKE_DIR/child.pid\"\nwait");
        var stopwatch = Stopwatch.StartNew();

        var ex = await Assert.ThrowsAsync<MirqabException>(() =>
            _client.RunAsync(new MirqabOptions { Command = [engine.ScriptPath], Timeout = StartedBy }));

        Assert.Equal(MirqabErrorKind.TimedOut, ex.Kind);
        Assert.InRange(stopwatch.Elapsed, StartedBy, TimeSpan.FromSeconds(20));
        Assert.True(await engine.ChildExitsWithinAsync(TimeSpan.FromSeconds(5)), "the engine's child process survived the timeout");
    }

    [UnixFact]
    public async Task Timeout_lets_the_engine_clean_up()
    {
        using var engine = FakeEngine.Create(CleansUpOnSigterm);

        var ex = await Assert.ThrowsAsync<MirqabException>(() =>
            _client.RunAsync(new MirqabOptions { Command = [engine.ScriptPath], Timeout = StartedBy }));

        Assert.Equal(MirqabErrorKind.TimedOut, ex.Kind);
        Assert.Equal("dropped the trial index", ex.StandardErrorTail);
        Assert.True(File.Exists(Path.Combine(engine.Directory, "cleaned")), "the engine was killed before it cleaned up");
    }

    [UnixFact]
    public async Task Timeout_lets_an_engine_behind_a_wrapper_clean_up()
    {
        using var engine = FakeEngine.Create(CleansUpOnSigterm);

        await Assert.ThrowsAsync<MirqabException>(() => _client.RunAsync(new MirqabOptions
        {
            Command = ["/bin/sh", "-c", "\"$0\" \"$@\"; exit $?", engine.ScriptPath],
            Timeout = StartedBy,
        }));

        Assert.True(File.Exists(Path.Combine(engine.Directory, "cleaned")), "the engine was killed before it cleaned up");
    }

    [UnixFact]
    public async Task Cancellation_lets_the_engine_clean_up()
    {
        using var engine = FakeEngine.Create(CleansUpOnSigterm);
        using var cts = new CancellationTokenSource();

        var run = _client.RunAsync(new MirqabOptions { Command = [engine.ScriptPath] }, cts.Token);
        await engine.WaitForChildPidAsync();
        cts.Cancel();

        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => run);
        Assert.True(File.Exists(Path.Combine(engine.Directory, "cleaned")), "the engine was killed before it cleaned up");
    }

    [UnixFact]
    public async Task An_engine_that_ignores_sigterm_is_killed_after_the_grace_period()
    {
        using var engine = FakeEngine.Create("trap '' TERM\nsleep 60 &\necho $! > \"$FAKE_DIR/child.pid\"\nwait");
        var stopwatch = Stopwatch.StartNew();

        var ex = await Assert.ThrowsAsync<MirqabException>(() => _client.RunAsync(new MirqabOptions
        {
            Command = [engine.ScriptPath],
            Timeout = StartedBy,
            StopGracePeriod = TimeSpan.FromSeconds(1),
        }));

        Assert.Equal(MirqabErrorKind.TimedOut, ex.Kind);
        Assert.InRange(stopwatch.Elapsed, StartedBy + TimeSpan.FromSeconds(1), TimeSpan.FromSeconds(20));
        Assert.True(await engine.ChildExitsWithinAsync(TimeSpan.FromSeconds(5)), "the engine's child process survived the grace period");
    }

    [UnixFact]
    public async Task Cancellation_kills_the_process_tree_and_throws_operation_canceled()
    {
        using var engine = FakeEngine.Create("sleep 60 &\necho $! > \"$FAKE_DIR/child.pid\"\nwait");
        using var cts = new CancellationTokenSource();

        var run = _client.RunAsync(new MirqabOptions { Command = [engine.ScriptPath] }, cts.Token);
        await engine.WaitForChildPidAsync();
        cts.Cancel();

        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => run);
        Assert.True(await engine.ChildExitsWithinAsync(TimeSpan.FromSeconds(5)), "the engine's child process survived cancellation");
    }

    [Fact]
    public async Task Already_cancelled_token_does_not_start_the_engine()
    {
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() =>
            _client.RunAsync(new MirqabOptions { Command = ["/nonexistent/mirqab"] }, new CancellationToken(canceled: true)));
    }

    [UnixFact]
    public async Task Large_stderr_does_not_block_the_engine()
    {
        using var engine = FakeEngine.PrintingFixture(Fixtures.Review,
            before: "yes 'progress: collecting statement statistics' | head -n 200000 >&2");

        var review = await _client.RunAsync(new MirqabOptions { Command = [engine.ScriptPath], Timeout = TimeSpan.FromSeconds(60) });

        Assert.Equal(6, review.Findings.Count);
    }

    [Fact]
    public async Task Missing_engine_says_how_to_install_it()
    {
        var options = new MirqabOptions
        {
            Command = [Path.Combine(Path.GetTempPath(), "no-such-dir-" + Guid.NewGuid().ToString("N"), "mirqab")],
            Environment = new Dictionary<string, string?> { ["MIRQAB_METABASE_API_KEY"] = Secret },
        };

        var ex = await Assert.ThrowsAsync<MirqabException>(() => _client.RunAsync(options));

        Assert.Equal(MirqabErrorKind.EngineNotFound, ex.Kind);
        Assert.Contains("uv tool install mirqab", ex.Message, StringComparison.Ordinal);
        Assert.Contains("pipx install mirqab", ex.Message, StringComparison.Ordinal);
        Assert.DoesNotContain(Secret, ex.ToString(), StringComparison.Ordinal);
    }

    [Fact]
    public async Task Invalid_options_are_rejected_before_starting()
    {
        await Assert.ThrowsAsync<ArgumentException>(() => _client.RunAsync(new MirqabOptions { Command = [] }));
        await Assert.ThrowsAsync<ArgumentOutOfRangeException>(() => _client.RunAsync(new MirqabOptions { PeriodDays = 0 }));
        await Assert.ThrowsAsync<ArgumentOutOfRangeException>(() => _client.RunAsync(new MirqabOptions { Timeout = TimeSpan.Zero }));
        await Assert.ThrowsAsync<ArgumentOutOfRangeException>(() => _client.RunAsync(new MirqabOptions { StopGracePeriod = TimeSpan.FromSeconds(-1) }));
    }

    private static MirqabOptions Secretive(FakeEngine engine) => new()
    {
        Command = [engine.ScriptPath],
        Environment = new Dictionary<string, string?> { ["MIRQAB_METABASE_API_KEY"] = Secret },
    };
}
