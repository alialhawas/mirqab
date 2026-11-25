using System.Text;
using System.Text.Json.Nodes;

namespace Mirqab.Client.Tests;

public class ParseTests
{
    [Fact]
    public void Parses_review_header_period_roles_and_thresholds()
    {
        var review = MirqabClient.Parse(Fixtures.Read(Fixtures.Review));

        Assert.Equal(1, review.Schema);
        Assert.Equal("0.4.0", review.MirqabVersion);
        Assert.Equal("shop", review.Database);
        Assert.Equal("fake://demo", review.Source);
        Assert.Equal("17.2", review.ServerVersion);
        Assert.Equal(new DateTimeOffset(2026, 11, 22, 8, 0, 0, TimeSpan.Zero), review.GeneratedAt);
        Assert.Null(review.Stopped);
        Assert.False(review.IsStopped);

        Assert.NotNull(review.Period);
        Assert.Equal(new DateTimeOffset(2026, 11, 8, 6, 0, 0, TimeSpan.Zero), review.Period.Start);
        Assert.Equal(14.083, review.Period.Days);
        Assert.True(review.Period.FirstRun);
        Assert.Equal(90.848, review.CoveredSharePct);
        Assert.Equal(3, review.Notes.Count);

        Assert.Equal(["app"], review.Roles.Reviewed);
        Assert.True(review.Roles.AutoSelected);
        Assert.Equal(new IgnoredRole { Role = "metabase", Reason = "mostly ad-hoc queries by people or BI tools" }, review.Roles.Ignored[1]);
        Assert.Equal(1000, review.Thresholds.MinCalls);
        Assert.Equal(1.0, review.Thresholds.MinSharePct);
        Assert.Equal(new DateTimeOffset(2026, 11, 22, 6, 0, 0, TimeSpan.Zero), review.PreviousReading);
    }

    [Fact]
    public void Parses_finding_with_confirmed_trial()
    {
        var finding = MirqabClient.Parse(Fixtures.Read(Fixtures.Review)).Findings[1];

        Assert.Equal(2, finding.Rank);
        Assert.Equal("SELECT on orders", finding.Label);
        Assert.Equal("103", finding.QueryId);
        Assert.Equal("seq_scan_big_table", finding.Rule);
        Assert.Equal(126750, finding.Calls);
        Assert.Equal(0.62, finding.DiskShare);
        Assert.Equal(2, finding.Flags.Count);
        Assert.Equal("CREATE INDEX CONCURRENTLY orders_customer_id_status_idx ON orders (customer_id, status);", finding.CandidateIndex);
        Assert.Equal("Statement 2 reads orders.", finding.Explained?.WhatItDoes);

        var trial = Assert.IsType<Trial>(finding.Trial);
        Assert.Equal(TrialStatus.Confirmed, trial.Status);
        Assert.Equal(2_000_000, trial.TrialRows);
        Assert.Equal(2_400_000, trial.ProductionRows);
        Assert.Equal(250.0, trial.BuildMs);
        Assert.Equal(2_200_000, trial.IndexBytes);
        Assert.Equal(5200.0, trial.BlocksBefore);
        Assert.Equal(24.0, trial.BlocksAfter);
        Assert.Equal(7629.0, trial.CostBefore);
        Assert.False(trial.TimedOutAfter);
        Assert.Null(trial.ExistingIndex);
        Assert.Null(trial.ExistingIndexUsed);
        Assert.Empty(trial.MissingSamples);
    }

    [Fact]
    public void Parses_finding_with_already_present_trial()
    {
        var finding = MirqabClient.Parse(Fixtures.Read(Fixtures.Review)).Findings[0];

        Assert.Equal("index_then_filter", finding.Rule);
        Assert.Equal(["UserPresenceSessions"], finding.Tables);
        var trial = Assert.IsType<Trial>(finding.Trial);
        Assert.Equal(TrialStatus.AlreadyPresent, trial.Status);
        Assert.Equal("IX_UserPresenceSessions_ConnectionId_Open", trial.ExistingIndex);
        Assert.True(trial.ExistingIndexUsed);
        Assert.Null(trial.BlocksBefore);
        Assert.Null(trial.MsBefore);
        Assert.Null(trial.BuildMs);
        Assert.Equal(24.0, trial.BlocksAfter);
        Assert.Equal(0.3, trial.MsAfter);
    }

    [Fact]
    public void Parses_finding_without_candidate()
    {
        var finding = MirqabClient.Parse(Fixtures.Read(Fixtures.Review)).Findings[2];

        Assert.Equal("GetCurrentUser", finding.Label);
        Assert.Equal("high_frequency", finding.Rule);
        Assert.Equal(12_675_000, finding.Calls);
        Assert.Null(finding.CandidateIndex);
        Assert.Null(finding.Explained);
        Assert.Null(finding.Trial);
        Assert.Empty(finding.Flags);
        Assert.StartsWith("-- GetCurrentUser\n", finding.Statement, StringComparison.Ordinal);
    }

    [Fact]
    public void Parses_inactive_statements_other_users_llm_trial_summary_and_slack()
    {
        var review = MirqabClient.Parse(Fixtures.Read(Fixtures.Review));

        var inactive = Assert.Single(review.Inactive);
        Assert.Equal(new InactiveStatement { Label = "SELECT on events", SharePct = 6.952, CallsPerDay = 9940.828, ExpectedCalls = 828.4 }, inactive);

        var other = Assert.Single(review.OtherUsers);
        Assert.Equal("metabase", other.Role);
        Assert.Equal(2, other.SlowStatements);
        Assert.Equal(60000.0, other.Heaviest[0].MeanMs);
        Assert.Equal(25, other.Heaviest[1].Calls);

        Assert.Equal(new LlmInfo { Model = "fixture-model", Overview = "Two statements take most of the database time." }, review.Llm);
        Assert.NotNull(review.Trial);
        Assert.Equal("staging.internal:5432", review.Trial.Host);
        Assert.Equal(2, review.Trial.Tested);
        Assert.Null(review.Trial.Reason);
        Assert.Equal(new SlackDelivery { Posted = true, Messages = 11, Error = null }, review.Slack);
        Assert.Equal("mirqab-2026-11-22.md", review.ReportPath);
    }

    [Fact]
    public void Parses_followups_of_the_previous_review()
    {
        var followups = MirqabClient.Parse(Fixtures.Read(Fixtures.Review)).Followups;

        Assert.Equal(6, followups.Count);
        var previous = new DateTimeOffset(2026, 11, 7, 6, 0, 0, TimeSpan.Zero);

        var worse = followups[0];
        Assert.Equal("UPDATE on UserPresenceSessions", worse.Label);
        Assert.Equal("101", worse.QueryId);
        Assert.Equal(1, worse.PreviousRank);
        Assert.Equal(previous, worse.PreviousReviewAt);
        Assert.Equal(FollowupStatus.Applied, worse.Status);
        Assert.Equal("IX_UserPresenceSessions_ConnectionId", worse.Index);
        Assert.Equal(new Decision { Kind = DecisionKind.PullRequest, Reason = null, PrUrl = "https://github.com/example/shop/pull/41" }, worse.Decision);
        Assert.Equal(FollowupResult.Worse, worse.Result);
        Assert.Equal(new PerCall { MeanMs = 12.0, BlocksPerCall = 480.0 }, worse.Before);
        Assert.Equal(new PerCall { MeanMs = 36.0, BlocksPerCall = 507.0 }, worse.After);
        Assert.False(worse.WritesSlower);
        Assert.Equal(-1_991_998.9, worse.ReadMsSavedPerDay);
        Assert.Equal(4150.0, worse.WriteMsAddedPerDay);
        Assert.Empty(worse.Notes);
        Assert.True(worse.RevertSuggested);
        Assert.Equal("DROP INDEX CONCURRENTLY IF EXISTS \"public\".\"IX_UserPresenceSessions_ConnectionId\";", worse.RevertSql);

        var improved = followups[1];
        Assert.Equal(FollowupStatus.Applied, improved.Status);
        Assert.Equal("orders_customer_id_idx", improved.Index);
        Assert.Equal(FollowupResult.Improved, improved.Result);
        Assert.Equal(400.0, improved.After?.BlocksPerCall);
        Assert.Null(improved.Decision);
        Assert.Null(improved.WriteMsAddedPerDay);
        Assert.True(improved.ReadMsSavedPerDay > 0);
        Assert.False(improved.RevertSuggested);

        var declined = followups[2];
        Assert.Equal(FollowupStatus.Declined, declined.Status);
        Assert.Equal(new Decision { Kind = DecisionKind.Declined, Reason = "cached in app instead", PrUrl = null }, declined.Decision);
        Assert.Equal(FollowupResult.NoClearChange, declined.Result);
        Assert.Null(declined.ReadMsSavedPerDay);

        var stopped = followups[3];
        Assert.Equal(FollowupStatus.Stopped, stopped.Status);
        Assert.Null(stopped.Result);
        Assert.Null(stopped.After);
        Assert.Equal(3000.0, stopped.Before?.BlocksPerCall);

        Assert.Equal(FollowupStatus.InProgress, followups[4].Status);
        Assert.Equal(FollowupStatus.Open, followups[5].Status);
    }

    [Fact]
    public void Maps_unknown_followup_values()
    {
        var json = Fixtures.Modified(Fixtures.Review, root =>
        {
            var followup = root["followups"]![0]!.AsObject();
            followup["status"] = "half_applied";
            followup["result"] = "mixed";
            followup["decision"]!["kind"] = "postponed";
            followup["new_metric"] = 1;
            followup["notes"] = new JsonArray("an equivalent index (x) already existed at the previous review");
        });

        var followup = MirqabClient.Parse(json).Followups[0];

        Assert.Equal(FollowupStatus.Unknown, followup.Status);
        Assert.Equal(FollowupResult.Unknown, followup.Result);
        Assert.Equal(DecisionKind.Unknown, followup.Decision?.Kind);
        Assert.Equal(["an equivalent index (x) already existed at the previous review"], followup.Notes);
    }

    [Fact]
    public void Parses_all_four_hygiene_groups()
    {
        var hygiene = MirqabClient.Parse(Fixtures.Read(Fixtures.Review)).Hygiene;

        Assert.Equal(2, hygiene.Unused.Count);
        Assert.Equal("orders_legacy_ref_idx", hygiene.Unused[0].Index);
        Assert.Equal(325_058_560, hygiene.Unused[0].Bytes);
        Assert.Null(hygiene.Unused[0].LastScan);
        Assert.Equal(new DateTimeOffset(2026, 8, 24, 8, 0, 0, TimeSpan.Zero), hygiene.Unused[1].LastScan);
        Assert.Equal(12_000_000, hygiene.Unused[1].TableWrites);

        var duplicate = Assert.Single(hygiene.Duplicates);
        Assert.Equal("IX_UserPresenceSessions_UserId_ConnectedAt", duplicate.CoveredBy);
        Assert.Equal(100, duplicate.Scans);

        Assert.Equal(new InvalidIndex { Index = "orders_created_at_idx", Table = "orders", Schema = "public", Bytes = 52_428_800 }, Assert.Single(hygiene.Invalid));

        var fk = Assert.Single(hygiene.ForeignKeysWithoutIndex);
        Assert.Equal("FK_events_users", fk.Constraint);
        Assert.Equal(["user_id"], fk.Columns);
        Assert.Equal("\"Users\"", fk.ReferencedTable);
        Assert.Equal(12_000_000, fk.TableRows);
    }

    [Fact]
    public void Parses_stopped_review()
    {
        var review = MirqabClient.Parse(Fixtures.Read(Fixtures.Stopped));

        Assert.True(review.IsStopped);
        Assert.StartsWith("pg_stat_statements is not installed", review.Stopped, StringComparison.Ordinal);
        Assert.Null(review.Period);
        Assert.Null(review.PreviousReading);
        Assert.Null(review.Llm);
        Assert.Null(review.Trial);
        Assert.Empty(review.Findings);
        Assert.Empty(review.Followups);
        Assert.Empty(review.Hygiene.ForeignKeysWithoutIndex);
        Assert.Empty(review.Roles.Reviewed);
        Assert.Equal(1, review.Slack.Messages);
    }

    [Fact]
    public void Parses_from_stream()
    {
        using var stream = File.OpenRead(Fixtures.PathOf(Fixtures.Review));

        var review = MirqabClient.Parse(stream);

        Assert.Equal(6, review.Findings.Count);
        Assert.Equal(TrialStatus.Confirmed, review.Findings[1].Trial?.Status);
    }

    [Fact]
    public void Ignores_unknown_properties_and_maps_unknown_trial_status()
    {
        var json = Fixtures.Modified(Fixtures.Review, root =>
        {
            root["added_in_a_later_engine"] = new JsonObject { ["nested"] = 1 };
            root["hygiene"]!["bloat"] = new JsonArray();
            var finding = root["findings"]![1]!.AsObject();
            finding["new_metric"] = 3.5;
            finding["trial"]!["status"] = "partially_used";
            finding["trial"]!["new_field"] = "x";
        });

        var review = MirqabClient.Parse(json);

        Assert.Equal(TrialStatus.Unknown, review.Findings[1].Trial?.Status);
        Assert.Equal(6, review.Findings.Count);
    }

    [Theory]
    [InlineData("2")]
    [InlineData("\"1\"")]
    [InlineData("1.5")]
    public void Rejects_unsupported_schema(string schema)
    {
        var json = Fixtures.Read(Fixtures.Review).Replace("\"schema\": 1,", $"\"schema\": {schema},", StringComparison.Ordinal);

        var ex = Assert.Throws<MirqabException>(() => MirqabClient.Parse(json));

        Assert.Equal(MirqabErrorKind.UnsupportedSchema, ex.Kind);
        Assert.Contains($"schema {schema}", ex.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void Error_document_raises_engine_error()
    {
        var ex = Assert.Throws<MirqabException>(() => MirqabClient.Parse("{\"schema\": 1, \"error\": \"cannot connect to Metabase\"}"));

        Assert.Equal(MirqabErrorKind.EngineError, ex.Kind);
        Assert.Equal("Mirqab failed: cannot connect to Metabase", ex.Message);
        Assert.Null(ex.ExitCode);
    }

    [Theory]
    [InlineData("not json")]
    [InlineData("[]")]
    [InlineData("{\"error\": \"no schema\"}")]
    public void Rejects_documents_that_are_not_mirqab_documents(string json)
    {
        var ex = Assert.Throws<MirqabException>(() => MirqabClient.Parse(json));

        Assert.Equal(MirqabErrorKind.InvalidDocument, ex.Kind);
    }

    [Fact]
    public void Rejects_review_missing_a_required_field()
    {
        var json = Fixtures.Modified(Fixtures.Review, root => root.Remove("findings"));

        var ex = Assert.Throws<MirqabException>(() => MirqabClient.Parse(json));

        Assert.Equal(MirqabErrorKind.InvalidDocument, ex.Kind);
        Assert.Contains("findings", ex.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void Rejects_review_with_a_wrong_type()
    {
        var json = Fixtures.Modified(Fixtures.Review, root => root["findings"]![0]!["calls"] = "many");

        var ex = Assert.Throws<MirqabException>(() => MirqabClient.Parse(json));

        Assert.Equal(MirqabErrorKind.InvalidDocument, ex.Kind);
        Assert.IsAssignableFrom<System.Text.Json.JsonException>(ex.InnerException);
    }

    [Fact]
    public void Parses_non_ascii_text_from_utf8_stream()
    {
        var json = Fixtures.Modified(Fixtures.Review, root => root["findings"]![0]!["label"] = "تحديث الجلسات");
        using var stream = new MemoryStream(Encoding.UTF8.GetBytes(json));

        Assert.Equal("تحديث الجلسات", MirqabClient.Parse(stream).Findings[0].Label);
    }
}
