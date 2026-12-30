using System.Text;
using System.Text.Json.Nodes;

namespace Mirqab.Client.Tests;

public class ParseTests
{
    private static readonly DateTimeOffset Decided = new(2026, 11, 9, 6, 0, 0, TimeSpan.Zero);

    [Fact]
    public void Parses_review_header_period_roles_and_thresholds()
    {
        var review = MirqabClient.Parse(Fixtures.Read(Fixtures.Review));

        Assert.Equal(1, review.Schema);
        Assert.Equal("0.10.0", review.MirqabVersion);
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
        Assert.Equal("CREATE INDEX CONCURRENTLY orders_customer_id_partial ON orders (customer_id) WHERE status = 'open';", finding.CandidateIndex);
        Assert.Null(finding.Statistics);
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
        Assert.Equal(["CheckoutSessions"], finding.Tables);
        var trial = Assert.IsType<Trial>(finding.Trial);
        Assert.Equal(TrialStatus.AlreadyPresent, trial.Status);
        Assert.Equal("IX_CheckoutSessions_ConnectionId_Open", trial.ExistingIndex);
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
        Assert.Equal(new Hypopg { InstalledVersion = "1.4.5", AvailableVersion = "1.4.5", Used = true, Note = null }, review.Hypopg);
    }

    [Fact]
    public void Parses_what_the_production_planner_would_do()
    {
        var findings = MirqabClient.Parse(Fixtures.Read(Fixtures.Review)).Findings;

        Assert.Equal(new Hypothetical
        {
            Status = HypotheticalStatus.WouldUse,
            Reason = null,
            CostBefore = 61230.77,
            CostAfter = 8.4,
            IndexBytes = 125_829_120,
            PlanNode = "Bitmap Index Scan",
        }, findings[1].Hypothetical);
        var notUsed = Assert.IsType<Hypothetical>(findings[0].Hypothetical);
        Assert.Equal(HypotheticalStatus.WouldNotUse, notUsed.Status);
        Assert.Equal(1191.44, notUsed.CostBefore);
        Assert.Equal(1191.44, notUsed.CostAfter);
        Assert.Null(notUsed.IndexBytes);
        Assert.Equal("ModifyTable", notUsed.PlanNode);
        Assert.Null(findings[2].Hypothetical);
    }

    [Fact]
    public void Parses_untested_and_not_run_planner_results()
    {
        var json = Fixtures.Modified(Fixtures.Review, root =>
        {
            var untested = root["findings"]![0]!["hypothetical"]!.AsObject();
            untested["status"] = "untested";
            untested["reason"] = "Metabase used different database sessions";
            untested["cost_before"] = null;
            untested["cost_after"] = null;
            untested["plan_node"] = null;
            var notRun = root["findings"]![1]!["hypothetical"]!.AsObject();
            notRun["status"] = "not_run";
            notRun["reason"] = "hypopg is not installed";
            notRun["cost_before"] = null;
            notRun["cost_after"] = null;
            notRun["index_bytes"] = null;
            notRun["plan_node"] = null;
            var hypopg = root["hypopg"]!.AsObject();
            hypopg["installed_version"] = null;
            hypopg["used"] = false;
            hypopg["note"] = "hypopg 1.4.5 is available on shop but not installed.";
        });

        var review = MirqabClient.Parse(json);

        Assert.Equal(new Hypothetical
        {
            Status = HypotheticalStatus.Untested,
            Reason = "Metabase used different database sessions",
            CostBefore = null,
            CostAfter = null,
            IndexBytes = null,
            PlanNode = null,
        }, review.Findings[0].Hypothetical);
        Assert.Equal(HypotheticalStatus.NotRun, review.Findings[1].Hypothetical?.Status);
        Assert.Equal("hypopg is not installed", review.Findings[1].Hypothetical?.Reason);
        Assert.Equal(new Hypopg { InstalledVersion = null, AvailableVersion = "1.4.5", Used = false, Note = "hypopg 1.4.5 is available on shop but not installed." }, review.Hypopg);
    }

    [Fact]
    public void Parses_followups_of_the_previous_review()
    {
        var followups = MirqabClient.Parse(Fixtures.Read(Fixtures.Review)).Followups;

        Assert.Equal(6, followups.Count);
        var previous = new DateTimeOffset(2026, 11, 7, 6, 0, 0, TimeSpan.Zero);

        var worse = followups[0];
        Assert.Equal("UPDATE on CheckoutSessions", worse.Label);
        Assert.Equal("101", worse.QueryId);
        Assert.Equal(1, worse.PreviousRank);
        Assert.Equal(previous, worse.PreviousReviewAt);
        Assert.Equal(FollowupStatus.Applied, worse.Status);
        Assert.Equal("IX_CheckoutSessions_ConnectionId", worse.Index);
        Assert.Equal(new Decision { Kind = DecisionKind.PullRequest, Reason = null, PrUrl = "https://github.com/example/shop/pull/41", DecidedAt = Decided }, worse.Decision);
        Assert.Equal(FollowupResult.Worse, worse.Result);
        Assert.Equal(new PerCall { MeanMs = 12.0, BlocksPerCall = 480.0 }, worse.Before);
        Assert.Equal(new PerCall { MeanMs = 36.0, BlocksPerCall = 507.0 }, worse.After);
        Assert.False(worse.WritesSlower);
        Assert.Equal(-1_991_998.9, worse.ReadMsSavedPerDay);
        Assert.Equal(4150.0, worse.WriteMsAddedPerDay);
        Assert.Empty(worse.Notes);
        Assert.True(worse.RevertSuggested);
        Assert.Equal("DROP INDEX CONCURRENTLY IF EXISTS \"public\".\"IX_CheckoutSessions_ConnectionId\";", worse.RevertSql);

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
        Assert.Equal(new Decision { Kind = DecisionKind.Declined, Reason = "cached in app instead", PrUrl = null, DecidedAt = Decided }, declined.Decision);
        Assert.Equal(FollowupResult.NoClearChange, declined.Result);
        Assert.Null(declined.ReadMsSavedPerDay);

        var stopped = followups[3];
        Assert.Equal(FollowupStatus.Stopped, stopped.Status);
        Assert.Null(stopped.Result);
        Assert.Null(stopped.After);
        Assert.Equal(3000.0, stopped.Before?.BlocksPerCall);

        Assert.Equal(FollowupStatus.InProgress, followups[4].Status);
        Assert.Equal(FollowupStatus.Open, followups[5].Status);
        Assert.Equal(FollowupResult.Mixed, followups[5].Result);
        Assert.Equal(new PerCall { MeanMs = 1000.0, BlocksPerCall = 60.0 }, followups[5].Before);
    }

    [Fact]
    public void Parses_a_too_early_result()
    {
        var json = Fixtures.Modified(Fixtures.Review, root => root["followups"]![0]!["result"] = "too_early");

        Assert.Equal(FollowupResult.TooEarly, MirqabClient.Parse(json).Followups[0].Result);
    }

    [Fact]
    public void Maps_unknown_followup_values()
    {
        var json = Fixtures.Modified(Fixtures.Review, root =>
        {
            var followup = root["followups"]![0]!.AsObject();
            followup["status"] = "half_applied";
            followup["result"] = "judged_twice";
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
    public void Parses_a_document_from_an_older_engine_without_the_newer_fields()
    {
        var json = Fixtures.Modified(Fixtures.Review, root =>
        {
            root.Remove("hypopg");
            root.Remove("followups");
            foreach (var finding in root["findings"]!.AsArray())
            {
                finding!.AsObject().Remove("hypothetical");
            }
        });
        var olderFollowupsJson = Fixtures.Modified(Fixtures.Review, root =>
        {
            foreach (var followup in root["followups"]!.AsArray())
            {
                var item = followup!.AsObject();
                item.Remove("notes");
                item.Remove("read_ms_saved_per_day");
                item.Remove("write_ms_added_per_day");
            }
        });

        var review = MirqabClient.Parse(json);
        var olderFollowups = MirqabClient.Parse(olderFollowupsJson).Followups;

        Assert.Null(review.Hypopg);
        Assert.All(review.Findings, finding => Assert.Null(finding.Hypothetical));
        Assert.Empty(review.Followups);
        Assert.Equal(6, review.Findings.Count);
        Assert.Equal(6, olderFollowups.Count);
        Assert.Empty(olderFollowups[0].Notes);
        Assert.Null(olderFollowups[0].ReadMsSavedPerDay);
        Assert.Null(olderFollowups[0].WriteMsAddedPerDay);
        Assert.Equal(FollowupStatus.Applied, olderFollowups[0].Status);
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
        Assert.Equal("IX_CheckoutSessions_UserId_ConnectedAt", duplicate.CoveredBy);
        Assert.Equal(100, duplicate.Scans);
        Assert.Equal(new HideCheck
        {
            Status = HideCheckStatus.SafeToDrop,
            Reason = null,
            Statements =
            [
                new HiddenStatement
                {
                    QueryId = "108",
                    RolName = "app",
                    Label = "SELECT on CheckoutSessions",
                    Outcome = "switches",
                    UsesAfter = "IX_CheckoutSessions_UserId_ConnectedAt",
                    NodeAfter = "Index Scan",
                    CostBefore = 12.46,
                    CostAfter = 12.88,
                    Reason = null,
                },
            ],
        }, duplicate.HideCheck);
        Assert.Equal(new HideCheck { Status = HideCheckStatus.NotUsed, Reason = "not used by the busiest statements on orders" }, hygiene.Unused[0].HideCheck);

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
        Assert.Null(review.Hypopg);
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
            finding["hypothetical"]!["status"] = "asked_twice";
            finding["hypothetical"]!["new_cost"] = 1.0;
            root["hypopg"]!["new_flag"] = true;
            var hideCheck = root["hygiene"]!["duplicates"]![0]!["hide_check"]!.AsObject();
            hideCheck["status"] = "hidden_twice";
            hideCheck["new_field"] = 1;
        });

        var review = MirqabClient.Parse(json);

        Assert.Equal(TrialStatus.Unknown, review.Findings[1].Trial?.Status);
        Assert.Equal(HypotheticalStatus.Unknown, review.Findings[1].Hypothetical?.Status);
        Assert.Equal(8.4, review.Findings[1].Hypothetical?.CostAfter);
        Assert.Equal(6, review.Findings.Count);
        Assert.Equal(HideCheckStatus.Unknown, review.Hygiene.Duplicates[0].HideCheck?.Status);
        Assert.Equal(12.88, review.Hygiene.Duplicates[0].HideCheck?.Statements[0].CostAfter);
    }

    [Fact]
    public void Parses_the_hypopg_suggestion_and_a_not_run_hide_check()
    {
        var json = Fixtures.Modified(Fixtures.Review, root =>
        {
            var hypopg = root["hypopg"]!.AsObject();
            hypopg["installed_version"] = null;
            hypopg["used"] = false;
            hypopg["suggestion"] = "Mirqab would ask the production planner ...";
            root["hygiene"]!["duplicates"]![0]!["hide_check"] = new JsonObject
            {
                ["status"] = "not_run",
                ["reason"] = "hypopg is not installed",
                ["statements"] = new JsonArray(),
            };
        });

        var review = MirqabClient.Parse(json);

        Assert.Equal("Mirqab would ask the production planner ...", review.Hypopg?.Suggestion);
        Assert.Equal(new HideCheck { Status = HideCheckStatus.NotRun, Reason = "hypopg is not installed" }, review.Hygiene.Duplicates[0].HideCheck);
    }

    [Fact]
    public void Parses_documents_without_the_suggestion_or_hide_checks()
    {
        var json = Fixtures.Modified(Fixtures.Review, root =>
        {
            root["hypopg"]!.AsObject().Remove("suggestion");
            foreach (var entry in root["hygiene"]!["unused"]!.AsArray().Concat(root["hygiene"]!["duplicates"]!.AsArray()))
            {
                entry!.AsObject().Remove("hide_check");
            }
            root["hygiene"]!["unused"]![1]!["hide_check"] = new JsonObject { ["status"] = "untested", ["reason"] = "x" };
        });

        var review = MirqabClient.Parse(json);

        Assert.Null(review.Hypopg?.Suggestion);
        Assert.Null(review.Hygiene.Unused[0].HideCheck);
        Assert.Null(review.Hygiene.Duplicates[0].HideCheck);
        Assert.Empty(review.Hygiene.Unused[1].HideCheck!.Statements);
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

    [Fact]
    public void Parses_statistics_candidate_and_its_trial()
    {
        var review = MirqabClient.Parse(Fixtures.Read(Fixtures.Statistics));
        var statistics = Assert.IsType<Statistics>(review.Findings[0].Statistics);

        Assert.Equal("CREATE STATISTICS \"Sales_StoreId_RegionId_UserId_stats\" (dependencies) ON \"StoreId\", \"RegionId\", \"UserId\" FROM \"public\".\"Sales\";", statistics.Sql);
        Assert.Equal("public", statistics.Schema);
        Assert.Equal("Sales", statistics.Table);
        Assert.Equal(["StoreId", "RegionId", "UserId"], statistics.Columns);
        Assert.Equal(2.0, statistics.EstimatedRows);
        Assert.Equal(0, statistics.OtherStatements);

        var trial = Assert.IsType<StatisticsTrial>(statistics.Trial);
        Assert.Equal(StatisticsTrialStatus.Confirmed, trial.Status);
        Assert.Null(trial.Reason);
        Assert.Equal(2.0, trial.EstimateBefore);
        Assert.Equal(1650.0, trial.EstimateAfter);
        Assert.Equal(1800.0, trial.ActualAfter);
        Assert.True(trial.PlanChanged);
        Assert.Equal(24000.0, trial.BlocksBefore);
        Assert.Equal(2900.0, trial.BlocksAfter);
        Assert.Equal(41.0, trial.MsAfter);
        Assert.False(trial.TimedOutAfter);
        Assert.Equal(900_000, trial.TrialRows);
        Assert.Equal(9_000_000, trial.ProductionRows);
        Assert.Empty(trial.MissingSamples);

        Assert.Equal(StatisticsTrialStatus.PlanUnchanged, review.Findings[1].Statistics?.Trial?.Status);
        Assert.Contains(" INCLUDE (\"BuyerId\", \"CarrierId\") WHERE ", review.Findings[1].CandidateIndex);
        Assert.Equal(2, review.Trial?.Statistics);
        Assert.Equal(2, review.Trial?.StatisticsTested);
    }

    [Fact]
    public void Parses_the_projections()
    {
        var review = MirqabClient.Parse(Fixtures.Read(Fixtures.Review));
        var total = Assert.IsType<ProjectionTotal>(review.Projection);
        Assert.Equal(19.49, total.ShareSavedPct);
        Assert.Equal(15.851, total.CeilingSharePct);
        Assert.Equal(2, total.FindingsEstimated);
        Assert.Equal(2, total.FindingsWithCeiling);
        Assert.StartsWith("Expected if every suggestion is applied: ~19% of database time", total.Sentence);

        var refused = Assert.IsType<Projection>(review.Findings[0].IndexProjection);
        Assert.Equal(ProjectionKind.Index, refused.Kind);
        Assert.Equal(0.0, refused.ShareSavedPct);
        Assert.Equal("production planner", refused.Basis);
        Assert.Null(refused.BlocksPerCallAfter);

        var index = Assert.IsType<Projection>(review.Findings[1].IndexProjection);
        Assert.Equal("production planner + staging calibration; rows: production planner", index.Basis);
        Assert.Equal(ProjectionConfidence.Normal, index.Confidence);
        Assert.False(index.Ceiling);
        Assert.Equal(25000.0, index.BlocksPerCallBefore);
        Assert.Equal(115.385, index.BlocksPerCallAfter);
        Assert.Equal(1.1, index.BlocksPerRow);
        Assert.Equal(40.0, index.RowsEstimateAfter);
        Assert.Equal("Capped at the 99.5% of the statement's blocks that staging measured the index to save.", index.Reason);
        Assert.True(index.Counted);
        Assert.Null(review.Findings[1].Option);

        var option = Assert.IsType<FindingOption>(review.Findings[2].Option);
        Assert.Equal("Reduce the number of calls: cache the result, poll less often, or batch.", option.Text);
        Assert.Equal(ProjectionKind.Option, option.Projection?.Kind);
        Assert.True(option.Projection?.Ceiling);
        Assert.Equal("statement share", option.Projection?.Basis);
        Assert.Null(review.Findings[2].IndexProjection);

        var statistics = MirqabClient.Parse(Fixtures.Read(Fixtures.Statistics));
        var projected = Assert.IsType<Projection>(statistics.Findings[0].Statistics?.Projection);
        Assert.Equal(ProjectionKind.Statistics, projected.Kind);
        Assert.Equal(2.0, projected.RowsEstimateBefore);
        Assert.Equal(18.75, projected.RowsEstimateAfter);
        Assert.Equal("staging dependencies + production statistics", projected.Basis);
        var dependency = Assert.Single(statistics.Findings[1].Statistics!.Trial!.Dependencies);
        Assert.Equal(["RegionId"], dependency.Columns);
        Assert.Equal("StoreId", dependency.Column);
        Assert.Equal(1.0, dependency.Degree);
        Assert.Equal(ProjectionConfidence.Low, statistics.Findings[1].IndexProjection?.Confidence);
        Assert.Equal("production statistics only; rows: production statistics corrected by staging dependencies", statistics.Findings[1].IndexProjection?.Basis);
        Assert.False(statistics.Findings[1].IndexProjection?.Counted);
        Assert.StartsWith("not counted. If production used it: ~33%", statistics.Findings[1].IndexProjection?.Sentence);
        Assert.Equal(0, statistics.Projection?.FindingsEstimated);

        Assert.Null(MirqabClient.Parse(Fixtures.Read(Fixtures.Stopped)).Projection);
    }

    [Fact]
    public void Parses_why_an_estimate_is_not_counted_the_schema_difference_and_the_build_wait()
    {
        var review = MirqabClient.Parse(Fixtures.Read(Fixtures.Review));
        Assert.Null(review.Findings[1].IndexProjection?.NotCountedReason);
        Assert.Empty(review.Projection!.NotCounted);

        var trial = review.Findings[1].Trial!;
        Assert.Equal(1.5, trial.BuildWaitSeconds);
        var orders = Assert.IsType<SchemaDifference>(trial.SchemaDifference);
        Assert.Equal(["orders"], orders.Tables);
        Assert.Empty(orders.StagingOnly);
        Assert.Equal(2, orders.ProductionOnly.Count);
        Assert.Empty(orders.PlanUses);
        Assert.Equal("Indexes on orders: 0 only on staging, 2 only on production.", orders.Sentence);
        var presence = review.Findings[0].Trial!.SchemaDifference!;
        Assert.Equal(["IX_CheckoutSessions_ConnectionId_Open"], presence.PlanUses);
        Assert.StartsWith("Staging's plan uses IX_CheckoutSessions_ConnectionId_Open, which production does not have", presence.Sentence);

        var statistics = MirqabClient.Parse(Fixtures.Read(Fixtures.Statistics));
        Assert.Equal(NotCountedReason.StagingNotUsed, statistics.Findings[1].IndexProjection?.NotCountedReason);
        Assert.Equal(1, statistics.Projection!.NotCounted["staging_not_used"]);
        Assert.StartsWith("No saving can be counted yet: staging did not use the index (1 finding)", statistics.Projection.Sentence);
        var statisticsTrial = statistics.Findings[0].Statistics!.Trial!;
        Assert.Empty(statisticsTrial.UnanalyzedTables);
        Assert.Equal(["SaleItems", "Sales"], statisticsTrial.SchemaDifference?.Tables);
        Assert.Equal(2, statistics.Trial?.StatisticsDistinct);

        foreach (var (value, expected) in new[]
                 {
                     ("staging_no_gain", NotCountedReason.StagingNoGain),
                     ("underestimated_rows", NotCountedReason.UnderestimatedRows),
                     ("untested", NotCountedReason.Untested),
                     ("a_newer_reason", NotCountedReason.Unknown),
                 })
        {
            var json = Fixtures.Modified(Fixtures.Statistics, root => root["findings"]![1]!["index_projection"]!["not_counted_reason"] = value);
            Assert.Equal(expected, MirqabClient.Parse(json).Findings[1].IndexProjection?.NotCountedReason);
        }

        var older = Fixtures.Modified(Fixtures.Review, root =>
        {
            root["projection"]!.AsObject().Remove("not_counted");
            root["trial"]!.AsObject().Remove("statistics_distinct");
            foreach (var finding in root["findings"]!.AsArray())
            {
                var item = finding!.AsObject();
                item.Remove("new");
                item["index_projection"]?.AsObject().Remove("not_counted_reason");
                item["trial"]?.AsObject().Remove("build_wait_s");
                item["trial"]?.AsObject().Remove("schema_difference");
            }
        });
        var parsed = MirqabClient.Parse(older);
        Assert.Empty(parsed.Projection!.NotCounted);
        Assert.Equal(0, parsed.Trial?.StatisticsDistinct);
        Assert.All(parsed.Findings, finding => Assert.Null(finding.New));
        Assert.Null(parsed.Findings[1].Trial!.BuildWaitSeconds);
        Assert.Null(parsed.Findings[1].Trial!.SchemaDifference);
    }

    [Fact]
    public void Parses_new_findings_and_the_followup_window()
    {
        var review = MirqabClient.Parse(Fixtures.Read(Fixtures.Review));
        Assert.False(review.Findings[0].New);
        Assert.True(review.Findings[4].New);

        var since = new DateTimeOffset(2026, 11, 8, 6, 0, 0, TimeSpan.Zero);
        Assert.Equal(1, review.Followups[0].CurrentRank);
        Assert.Equal(since, review.Followups[0].AfterSince);
        Assert.Null(review.Followups[3].CurrentRank);
        Assert.Null(review.Followups[3].AfterSince);

        var older = Fixtures.Modified(Fixtures.Review, root =>
        {
            foreach (var followup in root["followups"]!.AsArray())
            {
                followup!.AsObject().Remove("current_rank");
                followup!.AsObject().Remove("after_since");
            }
        });
        Assert.All(MirqabClient.Parse(older).Followups, followup =>
        {
            Assert.Null(followup.CurrentRank);
            Assert.Null(followup.AfterSince);
        });
    }

    [Fact]
    public void Parses_the_index_usage_window()
    {
        var reset = MirqabClient.Parse(Fixtures.Read(Fixtures.Statistics)).Hygiene.UsageWindow;
        Assert.NotNull(reset);
        Assert.Equal(UsageWindowKind.SinceReset, reset.Kind);
        Assert.Equal(new DateTimeOffset(2026, 9, 16, 6, 0, 0, TimeSpan.Zero), reset.Since);
        Assert.Equal(67.0, reset.Days);
        Assert.StartsWith("Index usage counts cover 67 days", reset.Sentence);

        var bound = MirqabClient.Parse(Fixtures.Read(Fixtures.Review)).Hygiene.UsageWindow;
        Assert.Equal(UsageWindowKind.LowerBound, bound?.Kind);
    }

    [Fact]
    public void Documents_without_statistics_fields_and_unknown_statuses_still_parse()
    {
        var older = Fixtures.Modified(Fixtures.Statistics, root =>
        {
            foreach (var finding in root["findings"]!.AsArray())
            {
                finding!.AsObject().Remove("statistics");
                finding!.AsObject().Remove("index_projection");
                finding!.AsObject().Remove("option");
            }
            root.Remove("projection");
            root["hygiene"]!.AsObject().Remove("usage_window");
            root["trial"]!.AsObject().Remove("statistics");
            root["trial"]!.AsObject().Remove("statistics_tested");
        });
        var review = MirqabClient.Parse(older);
        Assert.Null(review.Findings[0].Statistics);
        Assert.Null(review.Findings[1].IndexProjection);
        Assert.Null(review.Findings[0].Option);
        Assert.Null(review.Projection);

        var olderTrial = Fixtures.Modified(Fixtures.Statistics, root =>
        {
            var statistics = root["findings"]![0]!["statistics"]!.AsObject();
            statistics.Remove("projection");
            statistics["trial"]!.AsObject().Remove("dependencies");
        });
        var olderStatistics = MirqabClient.Parse(olderTrial).Findings[0].Statistics!;
        Assert.Null(olderStatistics.Projection);
        Assert.Empty(olderStatistics.Trial!.Dependencies);
        Assert.Null(review.Hygiene.UsageWindow);
        Assert.Equal(0, review.Trial?.Statistics);

        var newer = Fixtures.Modified(Fixtures.Statistics, root =>
        {
            root["findings"]![0]!["statistics"]!["trial"]!["status"] = "something_new";
            root["findings"]![0]!["statistics"]!["projection"]!["kind"] = "something_new";
            root["findings"]![1]!["index_projection"]!["confidence"] = "something_new";
            root["hygiene"]!["usage_window"]!["kind"] = "something_new";
        });
        review = MirqabClient.Parse(newer);
        Assert.Equal(StatisticsTrialStatus.Unknown, review.Findings[0].Statistics?.Trial?.Status);
        Assert.Equal(ProjectionKind.Unknown, review.Findings[0].Statistics?.Projection?.Kind);
        Assert.Equal(ProjectionConfidence.Unknown, review.Findings[1].IndexProjection?.Confidence);

        var notReproduced = Fixtures.Modified(Fixtures.Statistics, root =>
            root["findings"]![1]!["statistics"]!["trial"]!["status"] = "not_reproduced");
        Assert.Equal(StatisticsTrialStatus.NotReproduced, MirqabClient.Parse(notReproduced).Findings[1].Statistics?.Trial?.Status);
        Assert.Equal(UsageWindowKind.Unknown, review.Hygiene.UsageWindow?.Kind);
    }

    [Fact]
    public void Parses_the_measured_run()
    {
        var findings = MirqabClient.Parse(Fixtures.Read(Fixtures.Review)).Findings;

        var measured = Assert.IsType<MeasuredRun>(findings[1].Measured);
        Assert.Equal(MeasuredRunStatus.Measured, measured.Status);
        Assert.Null(measured.Reason);
        Assert.Equal("most common values from production's pg_stats", measured.SampleValues);
        Assert.Equal(412.0, measured.Ms);
        Assert.Equal(60000.0, measured.Blocks);
        Assert.Equal(58200.0, measured.BlocksRead);
        Assert.Null(measured.IoMs);
        Assert.Equal(12.0, measured.Rows);
        Assert.Equal(0.0, measured.TempBlocks);
        Assert.Equal("Gather", measured.TopNode);
        Assert.Equal(new MeasuredNode
        {
            Node = "Seq Scan",
            Relation = "orders",
            Index = null,
            Relationship = null,
            Loops = 3.0,
            RowsPerLoop = 4.0,
            Rows = 12.0,
            RowsRemovedByFilter = 1_999_989.0,
            HeapFetches = null,
            Blocks = 60000.0,
            BlocksPerLoop = 20000.0,
            SharePct = 100.0,
        }, Assert.Single(measured.Nodes));
        Assert.Equal(["filter_after_read", "disk_bound"], measured.Observations.Select(o => o.Kind));
        Assert.Equal("97% of blocks came from disk.", measured.Observations[1].ShortSentence);
        Assert.StartsWith("Most blocks came from disk:", measured.Observations[1].Sentence, StringComparison.Ordinal);
        Assert.Empty(measured.Disagreements);
        Assert.True(measured.RuleSupported);
        Assert.True(measured.CandidateSupported);
        Assert.Equal("Seq Scan on orders removes 1,999,989 rows by its filter to return 12.", measured.Summary);
        Assert.StartsWith("One run with one set of parameter values", measured.Caveat, StringComparison.Ordinal);

        var skipped = Assert.IsType<MeasuredRun>(findings[0].Measured);
        Assert.Equal(MeasuredRunStatus.Skipped, skipped.Status);
        Assert.Equal("only a plain SELECT runs on production, and this is an UPDATE", skipped.Reason);
        Assert.Null(skipped.CandidateSupported);
        Assert.Equal("order_items_order_id_idx", findings[3].Measured?.Nodes[2].Index);
        Assert.Equal(0.0, findings[3].Measured?.Nodes[2].HeapFetches);
        Assert.All(MirqabClient.Parse(Fixtures.Read(Fixtures.Statistics)).Findings, finding => Assert.Null(finding.Measured));
    }

    [Fact]
    public void Parses_a_measured_plan_that_does_not_support_the_candidate()
    {
        var json = Fixtures.Modified(Fixtures.Review, root =>
        {
            var measured = root["findings"]![1]!["measured"]!.AsObject();
            measured["rule_supported"] = false;
            measured["candidate_supported"] = false;
            measured["disagreements"] = new JsonArray(new JsonObject
            {
                ["table"] = "orders",
                ["planned"] = "Seq Scan",
                ["measured"] = "Index Scan",
                ["sentence"] = "The measured plan reads orders with an Index Scan.",
            });
            root["findings"]![0]!["measured"]!["status"] = "measured_twice";
        });

        var findings = MirqabClient.Parse(json).Findings;

        Assert.False(findings[1].Measured?.RuleSupported);
        Assert.False(findings[1].Measured?.CandidateSupported);
        Assert.Equal(new PlanDisagreement
        {
            Table = "orders",
            Planned = "Seq Scan",
            Measured = "Index Scan",
            Sentence = "The measured plan reads orders with an Index Scan.",
        }, Assert.Single(findings[1].Measured!.Disagreements));
        Assert.Equal(MeasuredRunStatus.Unknown, findings[0].Measured?.Status);
    }

    [Fact]
    public void Parses_the_rewrite_decision_and_attempts_of_a_finding()
    {
        var findings = MirqabClient.Parse(Fixtures.Read(Fixtures.Review)).Findings;

        Assert.Equal(new Decision { Kind = DecisionKind.PullRequest, Reason = null, PrUrl = "https://github.com/example/shop/pull/42", DecidedAt = Decided }, findings[1].Decision);
        Assert.Equal(new Decision { Kind = DecisionKind.Declined, Reason = "cached in app instead", PrUrl = null, DecidedAt = Decided }, findings[2].Decision);
        Assert.Null(findings[3].Decision);
        Assert.Equal(new Rewrite
        {
            Reason = "repeated_lookup",
            Detail = "The plan runs the same lookup on order_items 3 times per call; one join or one subquery reads it once.",
        }, findings[3].Rewrite);
        Assert.Null(findings[1].Rewrite);
        Assert.Equal(new Attempt
        {
            By = "index",
            Reason = "needs an index with included columns",
            AttemptedAt = new DateTimeOffset(2026, 11, 22, 0, 0, 0, TimeSpan.Zero),
        }, Assert.Single(findings[3].Attempts));
        Assert.Empty(findings[1].Attempts);
    }

    [Fact]
    public void Parses_index_evidence()
    {
        static JsonObject Sample(double ms) => new()
        {
            ["rows"] = 12, ["ms"] = ms, ["max_ms"] = ms + 1, ["blocks"] = 40, ["reads"] = 3, ["heap"] = 2, ["removed"] = 7,
        };
        var json = Fixtures.Modified(Fixtures.Review, root =>
        {
            root["findings"]![1]!["index_evidence"] = new JsonObject
            {
                ["candidate"] = "CREATE INDEX CONCURRENTLY x ON orders (customer_id);",
                ["table"] = "orders",
                ["role"] = "app",
                ["queryid"] = "103",
                ["all_visible"] = 0.97,
                ["writes"] = 5_000_000_000,
                ["runs"] = 5,
                ["overlaps"] = new JsonArray("orders_customer_id_idx"),
                ["pairs"] = new JsonArray(
                    new JsonObject { ["group"] = "p95", ["before"] = Sample(20.5), ["after"] = Sample(0.5) },
                    new JsonObject { ["group"] = "huge", ["before"] = Sample(1), ["after"] = Sample(1) }),
            };
            root["findings"]![0]!["index_evidence"] = new JsonObject { ["reason"] = "candidate not used" };
        });

        var findings = MirqabClient.Parse(json).Findings;

        var evidence = Assert.IsType<IndexEvidence>(findings[1].IndexEvidence);
        Assert.Equal("CREATE INDEX CONCURRENTLY x ON orders (customer_id);", evidence.Candidate);
        Assert.Equal("orders", evidence.Table);
        Assert.Equal("app", evidence.Role);
        Assert.Equal("103", evidence.QueryId);
        Assert.Equal(0.97, evidence.AllVisible);
        Assert.Equal(5_000_000_000, evidence.Writes);
        Assert.Equal(5, evidence.Runs);
        Assert.Equal(["orders_customer_id_idx"], evidence.Overlaps);
        Assert.Equal(IndexEvidenceGroup.P95, evidence.Pairs[0].Group);
        Assert.Equal(20.5, evidence.Pairs[0].Before.Ms);
        Assert.Equal(new IndexSample { Rows = 12, Ms = 0.5, MaxMs = 1.5, Blocks = 40, Reads = 3, Heap = 2, Removed = 7 }, evidence.Pairs[0].After);
        Assert.Equal(IndexEvidenceGroup.Unknown, evidence.Pairs[1].Group);

        Assert.Equal("candidate not used", findings[0].IndexEvidence?.Reason);
        Assert.Empty(findings[0].IndexEvidence!.Pairs);
        Assert.Empty(findings[0].IndexEvidence!.Overlaps);
        Assert.Null(findings[2].IndexEvidence);
    }

    [Fact]
    public void Parses_where_the_review_was_posted()
    {
        var slack = MirqabClient.Parse(Fixtures.Modified(Fixtures.Review, root =>
        {
            root["slack"]!["channel_id"] = "C0123";
            root["slack"]!["thread_ts"] = "1764230400.000100";
            root["slack"]!["attached"] = new JsonArray("mirqab-slides.html", "mirqab-details.html");
            root["slack"]!["not_attached"] = "the bot lacks files:write";
        })).Slack;

        Assert.Equal("C0123", slack.ChannelId);
        Assert.Equal("1764230400.000100", slack.ThreadTs);
        Assert.Equal(["mirqab-slides.html", "mirqab-details.html"], slack.Attached);
        Assert.Equal("the bot lacks files:write", slack.NotAttached);
    }

    [Fact]
    public void Documents_without_measured_runs_decisions_and_slack_threads_still_parse()
    {
        var review = MirqabClient.Parse(Fixtures.Modified(Fixtures.Review, root =>
        {
            foreach (var field in new[] { "channel_id", "thread_ts", "attached", "not_attached" })
            {
                root["slack"]!.AsObject().Remove(field);
            }

            foreach (var finding in root["findings"]!.AsArray())
            {
                foreach (var field in new[] { "measured", "rewrite", "decision", "attempts" })
                {
                    finding!.AsObject().Remove(field);
                }
            }

            root["followups"]![0]!["decision"]!.AsObject().Remove("decided_at");
        }));

        Assert.Equal(new SlackDelivery { Posted = true, Messages = 11, Error = null }, review.Slack);
        Assert.All(review.Findings, finding =>
        {
            Assert.Null(finding.Measured);
            Assert.Null(finding.Rewrite);
            Assert.Null(finding.Decision);
            Assert.Empty(finding.Attempts);
        });
        Assert.NotNull(review.Followups[0].Decision);
        Assert.Null(review.Followups[0].Decision?.DecidedAt);
    }
}
