package io.github.alialhawas.mirqab;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertInstanceOf;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.io.ByteArrayInputStream;
import java.nio.charset.StandardCharsets;
import java.time.Instant;
import java.util.List;
import org.junit.jupiter.api.Test;

class ReviewParsingTest {

    private static final Instant DECIDED_AT = Instant.parse("2026-11-09T06:00:00Z");

    private static Review review() {
        return MirqabClient.parse(Fixtures.text("review.json"));
    }

    @Test
    void readsTheTopLevelFields() {
        Review review = review();

        assertEquals(1, review.schema());
        assertEquals("0.10.0", review.mirqabVersion());
        assertEquals("shop", review.database());
        assertEquals("fake://demo", review.source());
        assertEquals("17.2", review.serverVersion());
        assertEquals(Instant.parse("2026-11-22T08:00:00Z"), review.generatedAt());
        assertNull(review.stopped());
        assertEquals(90.848, review.coveredSharePct());
        assertEquals(3, review.notes().size());
        assertTrue(review.notes().get(0).startsWith("no snapshot since the statement statistics were last reset:"));
        assertEquals(Instant.parse("2026-11-22T06:00:00Z"), review.previousReading());
        assertEquals("mirqab-2026-11-22.md", review.reportPath());

        Period period = review.period();
        assertEquals(Instant.parse("2026-11-08T06:00:00Z"), period.start());
        assertEquals(Instant.parse("2026-11-22T08:00:00Z"), period.end());
        assertEquals(14.083, period.days());
        assertTrue(period.firstRun());

        assertEquals(List.of("app"), review.roles().reviewed());
        assertTrue(review.roles().autoSelected());
        assertEquals(new Roles.IgnoredRole("metabase", "mostly ad-hoc queries by people or BI tools"),
                review.roles().ignored().get(1));
        assertEquals(new Thresholds(1000, 1.0), review.thresholds());

        assertEquals(new LlmInfo("fixture-model", "Two statements take most of the database time."), review.llm());
        assertEquals(new TrialSummary("staging", "staging.internal:5432", "mirqab_trial", 2, 2, 0, 0, null, List.of(), 0),
                review.trial());
        assertEquals(new SlackDelivery(true, 11, null, null, null, List.of(), null), review.slack());
        assertEquals(new Hypopg("1.4.5", "1.4.5", true, null, null), review.hypopg());
    }

    @Test
    void readsAFindingWithAConfirmedTrial() {
        Finding finding = review().findings().get(1);

        assertEquals(2, finding.rank());
        assertEquals("SELECT on orders", finding.label());
        assertEquals("SELECT", finding.kind());
        assertEquals(List.of("orders"), finding.tables());
        assertEquals("app", finding.role());
        assertEquals("103", finding.queryid());
        assertEquals("seq_scan_big_table", finding.rule());
        assertEquals(19.581, finding.sharePct());
        assertEquals(126750L, finding.calls());
        assertEquals(9000.0, finding.callsPerDay());
        assertEquals(140.0, finding.meanMs());
        assertEquals(25000.0, finding.blocksPerCall());
        assertEquals(1.0, finding.rowsPerCall());
        assertEquals(0.62, finding.diskShare());
        assertEquals(2, finding.flags().size());
        assertEquals("CREATE INDEX CONCURRENTLY orders_customer_id_partial ON orders (customer_id) WHERE status = 'open';",
                finding.candidateIndex());
        assertNull(finding.statistics());
        assertEquals("generic plan", finding.planNote());
        assertEquals("SELECT * FROM orders WHERE customer_id = $1 AND status = 'open'", finding.statement());
        assertEquals("It reads 25,000 blocks per call.", finding.explained().whySlow());

        Trial trial = finding.trial();
        assertEquals(TrialStatus.CONFIRMED, trial.status());
        assertEquals("The planner uses the index, and blocks per call fall from 5,200 to 24.", trial.sentence());
        assertNull(trial.reason());
        assertEquals(2_000_000L, trial.trialRows());
        assertEquals(2_400_000L, trial.productionRows());
        assertEquals(250.0, trial.buildMs());
        assertEquals(2_200_000L, trial.indexBytes());
        assertEquals(5200.0, trial.blocksBefore());
        assertEquals(24.0, trial.blocksAfter());
        assertEquals(210.0, trial.msBefore());
        assertEquals(0.3, trial.msAfter());
        assertEquals(7629.0, trial.costBefore());
        assertEquals(8.4, trial.costAfter());
        assertFalse(trial.timedOutBefore());
        assertFalse(trial.timedOutAfter());
        assertNull(trial.existingIndex());
        assertNull(trial.existingIndexUsed());
        assertEquals(List.of(), trial.missingSamples());
        assertEquals(List.of(), trial.unanalyzedTables());
    }

    @Test
    void readsWhatTheProductionPlannerWouldDo() {
        Review review = review();

        assertEquals(new Hypothetical(HypotheticalStatus.WOULD_USE, null, 61230.77, 8.4, 125_829_120L,
                "Bitmap Index Scan"), review.findings().get(1).hypothetical());
        Hypothetical notUsed = review.findings().get(0).hypothetical();
        assertEquals(HypotheticalStatus.WOULD_NOT_USE, notUsed.status());
        assertEquals(1191.44, notUsed.costBefore());
        assertEquals(1191.44, notUsed.costAfter());
        assertNull(notUsed.indexBytes());
        assertEquals("ModifyTable", notUsed.planNode());
        assertNull(review.findings().get(2).hypothetical());
    }

    @Test
    void readsUntestedAndNotRunPlannerResults() {
        ObjectNode doc = Fixtures.tree("review.json");
        ObjectNode untested = (ObjectNode) doc.get("findings").get(0).get("hypothetical");
        untested.put("status", "untested").put("reason", "Metabase used different database sessions");
        untested.putNull("cost_before").putNull("cost_after").putNull("plan_node");
        ObjectNode notRun = (ObjectNode) doc.get("findings").get(1).get("hypothetical");
        notRun.put("status", "not_run").put("reason", "hypopg is not installed");
        notRun.putNull("cost_before").putNull("cost_after").putNull("index_bytes").putNull("plan_node");
        ((ObjectNode) doc.get("hypopg")).putNull("installed_version").put("used", false)
                .put("note", "hypopg 1.4.5 is available on shop but not installed.");

        Review review = MirqabClient.parse(doc.toString());

        assertEquals(new Hypothetical(HypotheticalStatus.UNTESTED, "Metabase used different database sessions", null,
                null, null, null), review.findings().get(0).hypothetical());
        assertEquals(new Hypothetical(HypotheticalStatus.NOT_RUN, "hypopg is not installed", null, null, null, null),
                review.findings().get(1).hypothetical());
        assertEquals(new Hypopg(null, "1.4.5", false, "hypopg 1.4.5 is available on shop but not installed.", null),
                review.hypopg());
    }

    @Test
    void readsEveryKnownHypotheticalStatus() {
        for (HypotheticalStatus status : HypotheticalStatus.values()) {
            if (status != HypotheticalStatus.UNKNOWN) {
                assertEquals(status, HypotheticalStatus.fromJson(status.jsonValue()));
            }
        }
        assertEquals(HypotheticalStatus.UNKNOWN, HypotheticalStatus.fromJson("would_love_it"));
    }

    @Test
    void readsAFindingWhoseIndexIsAlreadyPresent() {
        Finding finding = review().findings().get(0);

        assertEquals("index_then_filter", finding.rule());
        assertEquals(1_168_916L, finding.calls());
        Trial trial = finding.trial();
        assertEquals(TrialStatus.ALREADY_PRESENT, trial.status());
        assertEquals("IX_CheckoutSessions_ConnectionId_Open", trial.existingIndex());
        assertEquals(Boolean.TRUE, trial.existingIndexUsed());
        assertNull(trial.buildMs());
        assertNull(trial.indexBytes());
        assertNull(trial.blocksBefore());
        assertNull(trial.msBefore());
        assertNull(trial.costBefore());
        assertEquals(24.0, trial.blocksAfter());
        assertEquals(0.3, trial.msAfter());
        assertEquals(8.4, trial.costAfter());
    }

    @Test
    void readsAFindingWithoutACandidate() {
        Finding finding = review().findings().get(2);

        assertEquals(3, finding.rank());
        assertEquals("GetCurrentUser", finding.label());
        assertEquals("high_frequency", finding.rule());
        assertEquals(12_675_000L, finding.calls());
        assertEquals(List.of(), finding.flags());
        assertNull(finding.candidateIndex());
        assertNull(finding.explained());
        assertNull(finding.trial());
        assertEquals("plan not available: permission denied for table ledger_entries",
                review().findings().get(4).planNote());
    }

    @Test
    void readsInactiveStatementsAndOtherUsers() {
        Review review = review();

        assertEquals(List.of(new InactiveStatement("SELECT on events", 6.952, 9940.828, 828.4)), review.inactive());
        OtherUser metabase = review.otherUsers().get(0);
        assertEquals("metabase", metabase.role());
        assertEquals(2.316, metabase.sharePct());
        assertEquals(0.875, metabase.hours());
        assertEquals(2, metabase.slowStatements());
        assertEquals(new OtherUser.HeavyStatement("SELECT count(*) FROM events", 25, 30000.0, 200000.0),
                metabase.heaviest().get(1));
    }

    @Test
    void readsTheFollowupsOfThePreviousReview() {
        List<Followup> followups = review().followups();

        assertEquals(6, followups.size());
        Instant previous = Instant.parse("2026-11-07T06:00:00Z");

        Followup worse = followups.get(0);
        assertEquals("UPDATE on CheckoutSessions", worse.label());
        assertEquals("101", worse.queryid());
        assertEquals(1, worse.previousRank());
        assertEquals(previous, worse.previousReviewAt());
        assertEquals(FollowupStatus.APPLIED, worse.status());
        assertEquals("IX_CheckoutSessions_ConnectionId", worse.index());
        assertEquals(new Followup.Decision(Followup.DecisionKind.PR, null, "https://github.com/example/shop/pull/41",
                        DECIDED_AT),
                worse.decision());
        assertEquals(Followup.Result.WORSE, worse.result());
        assertEquals(new Followup.PerCall(12.0, 480.0), worse.before());
        assertEquals(new Followup.PerCall(36.0, 507.0), worse.after());
        assertFalse(worse.writesSlower());
        assertEquals(-1_991_998.9, worse.readMsSavedPerDay());
        assertEquals(4150.0, worse.writeMsAddedPerDay());
        assertEquals(List.of(), worse.notes());
        assertTrue(worse.revertSuggested());
        assertEquals("DROP INDEX CONCURRENTLY IF EXISTS \"public\".\"IX_CheckoutSessions_ConnectionId\";",
                worse.revertSql());

        Followup improved = followups.get(1);
        assertEquals(FollowupStatus.APPLIED, improved.status());
        assertEquals("orders_customer_id_idx", improved.index());
        assertEquals(Followup.Result.IMPROVED, improved.result());
        assertEquals(new Followup.PerCall(40.0, 400.0), improved.after());
        assertNull(improved.decision());
        assertNull(improved.writeMsAddedPerDay());
        assertTrue(improved.readMsSavedPerDay() > 0);
        assertFalse(improved.revertSuggested());

        Followup declined = followups.get(2);
        assertEquals(FollowupStatus.DECLINED, declined.status());
        assertEquals(new Followup.Decision(Followup.DecisionKind.DECLINED, "cached in app instead", null, DECIDED_AT),
                declined.decision());
        assertEquals(Followup.Result.NO_CLEAR_CHANGE, declined.result());
        assertNull(declined.readMsSavedPerDay());

        Followup stopped = followups.get(3);
        assertEquals(FollowupStatus.STOPPED, stopped.status());
        assertNull(stopped.result());
        assertNull(stopped.after());
        assertEquals(new Followup.PerCall(45.0, 3000.0), stopped.before());

        assertEquals(FollowupStatus.IN_PROGRESS, followups.get(4).status());
        assertEquals(FollowupStatus.OPEN, followups.get(5).status());
        assertEquals(Followup.Result.MIXED, followups.get(5).result());
        assertEquals(new Followup.PerCall(1000.0, 60.0), followups.get(5).before());
    }

    @Test
    void readsEveryKnownFollowupValue() {
        for (FollowupStatus status : FollowupStatus.values()) {
            if (status != FollowupStatus.UNKNOWN) {
                assertEquals(status, FollowupStatus.fromJson(status.jsonValue()));
            }
        }
        for (Followup.Result result : Followup.Result.values()) {
            if (result != Followup.Result.UNKNOWN) {
                assertEquals(result, Followup.Result.fromJson(result.jsonValue()));
            }
        }
        assertEquals(Followup.Result.TOO_EARLY, Followup.Result.fromJson("too_early"));
        assertEquals(Followup.Result.MIXED, Followup.Result.fromJson("mixed"));
        for (Followup.DecisionKind kind : Followup.DecisionKind.values()) {
            if (kind != Followup.DecisionKind.UNKNOWN) {
                assertEquals(kind, Followup.DecisionKind.fromJson(kind.jsonValue()));
            }
        }
    }

    @Test
    void readsAllFourHygieneGroups() {
        Hygiene hygiene = review().hygiene();

        assertEquals(new Hygiene.UnusedIndex("orders_legacy_ref_idx", "orders", "public", 325_058_560L, 0, null,
                2_400_000L, new HideCheck(HideCheckStatus.NOT_USED, "not used by the busiest statements on orders",
                        List.of())), hygiene.unused().get(0));
        assertEquals(Instant.parse("2026-08-24T08:00:00Z"), hygiene.unused().get(1).lastScan());
        assertEquals(new Hygiene.DuplicateIndex("IX_CheckoutSessions_UserId", "CheckoutSessions", "public",
                83_886_080L, 100, "IX_CheckoutSessions_UserId_ConnectedAt",
                new HideCheck(HideCheckStatus.SAFE_TO_DROP, null, List.of(new HideCheck.Statement("108", "app",
                        "SELECT on CheckoutSessions", "switches", "IX_CheckoutSessions_UserId_ConnectedAt",
                        "Index Scan", 12.46, 12.88, null)))), hygiene.duplicates().get(0));
        assertEquals(new Hygiene.InvalidIndex("orders_created_at_idx", "orders", "public", 52_428_800L),
                hygiene.invalid().get(0));
        assertEquals(new Hygiene.UnindexedForeignKey("FK_events_users", "events", "public", List.of("user_id"),
                "\"Users\"", 12_000_000L), hygiene.fkMissing().get(0));
    }

    @Test
    void readsAStoppedReview() {
        Review review = MirqabClient.parse(Fixtures.text("review-stopped.json"));

        assertTrue(review.stopped().startsWith("pg_stat_statements is not installed"));
        assertNull(review.period());
        assertNull(review.llm());
        assertNull(review.trial());
        assertNull(review.hypopg());
        assertNull(review.previousReading());
        assertEquals(0.0, review.coveredSharePct());
        assertTrue(review.findings().isEmpty());
        assertTrue(review.inactive().isEmpty());
        assertTrue(review.followups().isEmpty());
        assertTrue(review.hygiene().unused().isEmpty());
        assertTrue(review.hygiene().fkMissing().isEmpty());
        assertTrue(review.roles().reviewed().isEmpty());
        assertFalse(review.roles().autoSelected());
    }

    @Test
    void parsesFromAStream() {
        Review review = MirqabClient.parse(
                new ByteArrayInputStream(Fixtures.text("review.json").getBytes(StandardCharsets.UTF_8)));

        assertEquals(6, review.findings().size());
    }

    @Test
    void listsCannotBeChanged() {
        Review review = review();

        assertThrows(UnsupportedOperationException.class, () -> review.findings().clear());
        assertThrows(UnsupportedOperationException.class, () -> review.findings().get(0).tables().add("x"));
        assertThrows(UnsupportedOperationException.class, () -> review.hygiene().unused().remove(0));
        assertThrows(UnsupportedOperationException.class, () -> review.followups().clear());
        assertThrows(UnsupportedOperationException.class, () -> review.followups().get(0).notes().add("x"));
    }

    @Test
    void ignoresUnknownPropertiesAndStatuses() {
        ObjectNode doc = Fixtures.tree("review.json");
        doc.put("added_by_a_newer_engine", true);
        doc.putObject("new_section").put("value", 1);
        ObjectNode finding = (ObjectNode) doc.get("findings").get(1);
        finding.put("new_score", 0.5);
        ObjectNode trial = (ObjectNode) finding.get("trial");
        trial.put("status", "measured_twice");
        ((ObjectNode) finding.get("hypothetical")).put("status", "asked_twice").put("new_cost", 1.0);
        ((ObjectNode) doc.get("hypopg")).put("new_flag", true);
        trial.putArray("new_list").add("x");
        ((ObjectNode) doc.get("hygiene")).putArray("bloat").addObject().put("table", "orders");
        ((ObjectNode) doc.get("hygiene").get("unused").get(0)).put("new_field", "x");
        ((ObjectNode) doc.get("hygiene").get("duplicates").get(0).get("hide_check")).put("status", "hidden_twice")
                .put("new_field", 1);
        ((ObjectNode) doc.get("slack")).put("thread_ts", "1.2");
        ObjectNode followup = (ObjectNode) doc.get("followups").get(0);
        followup.put("status", "half_applied").put("result", "judged_twice").put("new_metric", 1);
        ((ObjectNode) followup.get("decision")).put("kind", "postponed");
        followup.putArray("notes").add("an equivalent index (x) already existed at the previous review");

        Review review = MirqabClient.parse(doc.toString());

        assertEquals(FollowupStatus.UNKNOWN, review.followups().get(0).status());
        assertEquals(Followup.Result.UNKNOWN, review.followups().get(0).result());
        assertEquals(Followup.DecisionKind.UNKNOWN, review.followups().get(0).decision().kind());
        assertEquals(List.of("an equivalent index (x) already existed at the previous review"),
                review.followups().get(0).notes());
        assertEquals(TrialStatus.UNKNOWN, review.findings().get(1).trial().status());
        assertEquals(HypotheticalStatus.UNKNOWN, review.findings().get(1).hypothetical().status());
        assertEquals(8.4, review.findings().get(1).hypothetical().costAfter());
        assertEquals(24.0, review.findings().get(1).trial().blocksAfter());
        assertEquals(2, review.hygiene().unused().size());
        HideCheck hidden = review.hygiene().duplicates().get(0).hideCheck();
        assertEquals(HideCheckStatus.UNKNOWN, hidden.status());
        assertEquals(12.88, hidden.statements().get(0).costAfter());
    }

    @Test
    void readsEveryKnownHideCheckStatus() {
        for (HideCheckStatus status : HideCheckStatus.values()) {
            if (status != HideCheckStatus.UNKNOWN) {
                assertEquals(status, HideCheckStatus.fromJson(status.jsonValue()));
            }
        }
        assertEquals(HideCheckStatus.SAFE_TO_DROP, HideCheckStatus.fromJson("safe_to_drop"));
        assertEquals(HideCheckStatus.UNKNOWN, HideCheckStatus.fromJson("dropped_it"));
    }

    @Test
    void readsTheHypopgSuggestion() {
        ObjectNode doc = Fixtures.tree("review.json");
        ((ObjectNode) doc.get("hypopg")).putNull("installed_version").put("used", false)
                .put("suggestion", "Mirqab would ask the production planner ...");
        ((ObjectNode) doc.get("hygiene").get("duplicates").get(0)).putObject("hide_check")
                .put("status", "not_run").put("reason", "hypopg is not installed").putArray("statements");

        Review review = MirqabClient.parse(doc.toString());

        assertEquals("Mirqab would ask the production planner ...", review.hypopg().suggestion());
        assertEquals(new HideCheck(HideCheckStatus.NOT_RUN, "hypopg is not installed", List.of()),
                review.hygiene().duplicates().get(0).hideCheck());
    }

    @Test
    void readsADocumentFromAnOlderEngineWithoutTheNewerFields() {
        ObjectNode doc = Fixtures.tree("review.json");
        doc.remove("hypopg");
        for (JsonNode finding : doc.get("findings")) {
            ((ObjectNode) finding).remove("hypothetical");
        }
        ObjectNode withoutNewerFollowupFields = Fixtures.tree("review.json");
        withoutNewerFollowupFields.remove("hypopg");
        for (JsonNode followup : withoutNewerFollowupFields.get("followups")) {
            ((ObjectNode) followup).remove(List.of("notes", "read_ms_saved_per_day", "write_ms_added_per_day"));
        }
        doc.remove("followups");
        ObjectNode withoutHideChecks = Fixtures.tree("review.json");
        ((ObjectNode) withoutHideChecks.get("hypopg")).remove("suggestion");
        for (String group : List.of("unused", "duplicates")) {
            for (JsonNode entry : withoutHideChecks.get("hygiene").get(group)) {
                ((ObjectNode) entry).remove("hide_check");
            }
        }

        Review review = MirqabClient.parse(doc.toString());
        Review olderFollowups = MirqabClient.parse(withoutNewerFollowupFields.toString());
        Review olderHygiene = MirqabClient.parse(withoutHideChecks.toString());

        assertNull(review.hypopg());
        assertTrue(review.findings().stream().allMatch(f -> f.hypothetical() == null));
        assertEquals(List.of(), review.followups());
        assertEquals(6, review.findings().size());
        Followup worse = olderFollowups.followups().get(0);
        assertEquals(List.of(), worse.notes());
        assertNull(worse.readMsSavedPerDay());
        assertNull(worse.writeMsAddedPerDay());
        assertEquals(FollowupStatus.APPLIED, worse.status());
        assertNull(olderFollowups.hypopg());
        assertNull(olderHygiene.hypopg().suggestion());
        assertTrue(olderHygiene.hygiene().unused().stream().allMatch(u -> u.hideCheck() == null));
        assertNull(olderHygiene.hygiene().duplicates().get(0).hideCheck());
    }

    @Test
    void readsEveryKnownTrialStatus() {
        for (TrialStatus status : TrialStatus.values()) {
            if (status != TrialStatus.UNKNOWN) {
                assertEquals(status, TrialStatus.fromJson(status.jsonValue()));
            }
        }
        assertEquals(TrialStatus.USED_SMALL_GAIN, TrialStatus.fromJson("used_small_gain"));
    }

    @Test
    void rejectsAnUnsupportedSchema() {
        ObjectNode doc = Fixtures.tree("review.json");
        doc.put("schema", 2);

        UnsupportedSchemaException e = assertThrows(UnsupportedSchemaException.class,
                () -> MirqabClient.parse(doc.toString()));

        assertEquals("2", e.found());
        assertTrue(e.getMessage().contains("schema 2"), e.getMessage());
        assertTrue(e.getMessage().contains("reads schema 1"), e.getMessage());
    }

    @Test
    void rejectsAMissingOrNonNumericSchema() {
        ObjectNode missing = Fixtures.tree("review.json");
        missing.remove("schema");
        ObjectNode text = Fixtures.tree("review.json");
        text.put("schema", "1");

        assertEquals("(missing)", assertThrows(UnsupportedSchemaException.class,
                () -> MirqabClient.parse(missing.toString())).found());
        assertEquals("\"1\"", assertThrows(UnsupportedSchemaException.class,
                () -> MirqabClient.parse(text.toString())).found());
    }

    @Test
    void reportsAnErrorDocument() {
        EngineErrorException e = assertThrows(EngineErrorException.class,
                () -> MirqabClient.parse("{\"schema\": 1, \"error\": \"could not connect to the database\"}"));

        assertEquals("could not connect to the database", e.engineMessage());
        assertTrue(e.exitCode().isEmpty());
    }

    @Test
    void rejectsInvalidJson() {
        MirqabException e = assertThrows(MirqabException.class, () -> MirqabClient.parse("{\"schema\": 1,"));

        assertEquals(MirqabException.class, e.getClass());
        assertTrue(e.getMessage().startsWith("Not a Mirqab document: invalid JSON"), e.getMessage());
    }

    @Test
    void rejectsADocumentThatIsNotAnObject() {
        assertEquals(MirqabException.class,
                assertThrows(MirqabException.class, () -> MirqabClient.parse("[1, 2]")).getClass());
        assertEquals(MirqabException.class,
                assertThrows(MirqabException.class, () -> MirqabClient.parse("")).getClass());
    }

    @Test
    void rejectsAReviewWithAMissingRequiredField() {
        ObjectNode doc = Fixtures.tree("review.json");
        ((ObjectNode) doc.get("findings").get(0)).remove("mean_ms");

        MirqabException e = assertThrows(MirqabException.class, () -> MirqabClient.parse(doc.toString()));

        assertTrue(e.getMessage().contains("mean_ms"), e.getMessage());
    }

    @Test
    void rejectsNullForARequiredNumber() {
        ObjectNode doc = Fixtures.tree("review.json");
        ((ObjectNode) doc.get("thresholds")).putNull("min_calls");

        assertThrows(MirqabException.class, () -> MirqabClient.parse(doc.toString()));
    }

    @Test
    void rejectsABadTimestamp() {
        ObjectNode doc = Fixtures.tree("review.json");
        doc.put("generated_at", "yesterday");

        MirqabException e = assertThrows(MirqabException.class, () -> MirqabClient.parse(doc.toString()));

        assertTrue(e.getMessage().contains("generated_at"), e.getMessage());
    }

    @Test
    void acceptsAnEmptyFindingList() {
        ObjectNode doc = Fixtures.tree("review.json");
        ArrayNode findings = (ArrayNode) doc.get("findings");
        findings.removeAll();

        Review review = MirqabClient.parse(doc.toString());

        assertTrue(review.findings().isEmpty());
        assertInstanceOf(List.class, review.findings());
    }

    @Test
    void readsAStatisticsCandidateAndItsTrial() {
        Review review = MirqabClient.parse(Fixtures.text("review-statistics.json"));
        Statistics statistics = review.findings().get(0).statistics();

        assertEquals("CREATE STATISTICS \"Sales_StoreId_RegionId_UserId_stats\" (dependencies) ON \"StoreId\", "
                + "\"RegionId\", \"UserId\" FROM \"public\".\"Sales\";", statistics.sql());
        assertEquals("Sales", statistics.table());
        assertEquals(List.of("StoreId", "RegionId", "UserId"), statistics.columns());
        assertEquals(2.0, statistics.estimatedRows());
        assertEquals(0, statistics.otherStatements());
        StatisticsTrial trial = statistics.trial();
        assertEquals(StatisticsTrialStatus.CONFIRMED, trial.status());
        assertNull(trial.reason());
        assertEquals(2.0, trial.estimateBefore());
        assertEquals(1650.0, trial.estimateAfter());
        assertEquals(1800.0, trial.actualAfter());
        assertEquals(Boolean.TRUE, trial.planChanged());
        assertEquals(24000.0, trial.blocksBefore());
        assertEquals(2900.0, trial.blocksAfter());
        assertEquals(900_000L, trial.trialRows());
        assertEquals(List.of(), trial.missingSamples());
        assertEquals(StatisticsTrialStatus.PLAN_UNCHANGED, review.findings().get(1).statistics().trial().status());
        assertTrue(review.findings().get(1).candidateIndex().contains(" INCLUDE (\"BuyerId\", \"CarrierId\") WHERE "));
        assertEquals(2, review.trial().statistics());
        assertEquals(2, review.trial().statisticsTested());
    }

    @Test
    void readsTheProjections() {
        Review review = review();
        ProjectionTotal total = review.projection();
        assertEquals(19.49, total.shareSavedPct());
        assertEquals(15.851, total.ceilingSharePct());
        assertEquals(2, total.findingsEstimated());
        assertEquals(2, total.findingsWithCeiling());
        assertTrue(total.sentence().startsWith("Expected if every suggestion is applied: ~19% of database time"));

        Projection refused = review.findings().get(0).indexProjection();
        assertEquals(ProjectionKind.INDEX, refused.kind());
        assertEquals(0.0, refused.shareSavedPct());
        assertEquals("production planner", refused.basis());
        assertNull(refused.blocksPerCallAfter());

        Projection index = review.findings().get(1).indexProjection();
        assertEquals("production planner + staging calibration; rows: production planner", index.basis());
        assertEquals(ProjectionConfidence.NORMAL, index.confidence());
        assertFalse(index.ceiling());
        assertEquals(25000.0, index.blocksPerCallBefore());
        assertEquals(115.385, index.blocksPerCallAfter());
        assertEquals(1.1, index.blocksPerRow());
        assertEquals(40.0, index.rowsEstimateAfter());
        assertEquals("Capped at the 99.5% of the statement's blocks that staging measured the index to save.",
                index.reason());
        assertTrue(index.counted());
        assertNull(review.findings().get(1).option());

        FindingOption option = review.findings().get(2).option();
        assertEquals("Reduce the number of calls: cache the result, poll less often, or batch.", option.text());
        assertEquals(ProjectionKind.OPTION, option.projection().kind());
        assertTrue(option.projection().ceiling());
        assertEquals("statement share", option.projection().basis());
        assertNull(review.findings().get(2).indexProjection());

        Review statistics = MirqabClient.parse(Fixtures.text("review-statistics.json"));
        Projection projected = statistics.findings().get(0).statistics().projection();
        assertEquals(ProjectionKind.STATISTICS, projected.kind());
        assertEquals(2.0, projected.rowsEstimateBefore());
        assertEquals(18.75, projected.rowsEstimateAfter());
        assertEquals("staging dependencies + production statistics", projected.basis());
        List<Dependency> dependencies = statistics.findings().get(1).statistics().trial().dependencies();
        assertEquals(List.of(new Dependency(List.of("RegionId"), "StoreId", 1.0)), dependencies);
        assertEquals(ProjectionConfidence.LOW, statistics.findings().get(1).indexProjection().confidence());
        assertFalse(statistics.findings().get(1).indexProjection().counted());
        assertTrue(statistics.findings().get(1).indexProjection().sentence()
                .startsWith("not counted. If production used it: ~33%"));
        assertEquals(0, statistics.projection().findingsEstimated());

        assertNull(MirqabClient.parse(Fixtures.text("review-stopped.json")).projection());
    }

    @Test
    void readsWhyAnEstimateIsNotCountedTheSchemaDifferenceAndTheBuildWait() {
        Review review = review();
        assertNull(review.findings().get(1).indexProjection().notCountedReason());
        assertEquals(java.util.Map.of(), review.projection().notCounted());

        Trial trial = review.findings().get(1).trial();
        assertEquals(1.5, trial.buildWaitS());
        SchemaDifference orders = trial.schemaDifference();
        assertEquals(List.of("orders"), orders.tables());
        assertEquals(List.of(), orders.stagingOnly());
        assertEquals(2, orders.productionOnly().size());
        assertEquals("Indexes on orders: 0 only on staging, 2 only on production.", orders.sentence());
        assertEquals(List.of("IX_CheckoutSessions_ConnectionId_Open"),
                review.findings().get(0).trial().schemaDifference().planUses());

        Review statistics = MirqabClient.parse(Fixtures.text("review-statistics.json"));
        assertEquals(NotCountedReason.STAGING_NOT_USED, statistics.findings().get(1).indexProjection().notCountedReason());
        assertEquals(java.util.Map.of("staging_not_used", 1), statistics.projection().notCounted());
        StatisticsTrial statisticsTrial = statistics.findings().get(0).statistics().trial();
        assertEquals(List.of(), statisticsTrial.unanalyzedTables());
        assertEquals(List.of("SaleItems", "Sales"), statisticsTrial.schemaDifference().tables());
        assertEquals(2, statistics.trial().statisticsDistinct());

        for (NotCountedReason reason : NotCountedReason.values()) {
            if (reason != NotCountedReason.UNKNOWN) {
                assertEquals(reason, NotCountedReason.fromJson(reason.jsonValue()));
            }
        }
        ObjectNode newer = Fixtures.tree("review-statistics.json");
        ((ObjectNode) newer.get("findings").get(1).get("index_projection")).put("not_counted_reason", "a_newer_reason");
        assertEquals(NotCountedReason.UNKNOWN,
                MirqabClient.parse(newer.toString()).findings().get(1).indexProjection().notCountedReason());

        ObjectNode older = Fixtures.tree("review.json");
        ((ObjectNode) older.get("projection")).remove("not_counted");
        ((ObjectNode) older.get("trial")).remove("statistics_distinct");
        for (JsonNode finding : older.get("findings")) {
            ((ObjectNode) finding).remove("new");
            if (finding.get("index_projection") instanceof ObjectNode projection) {
                projection.remove("not_counted_reason");
            }
            if (finding.get("trial") instanceof ObjectNode olderTrial) {
                olderTrial.remove(List.of("build_wait_s", "schema_difference"));
            }
        }
        for (JsonNode followup : older.get("followups")) {
            ((ObjectNode) followup).remove(List.of("current_rank", "after_since"));
        }
        Review parsed = MirqabClient.parse(older.toString());
        assertEquals(java.util.Map.of(), parsed.projection().notCounted());
        assertEquals(0, parsed.trial().statisticsDistinct());
        assertTrue(parsed.findings().stream().allMatch(f -> f.isNew() == null));
        assertNull(parsed.findings().get(1).trial().buildWaitS());
        assertNull(parsed.findings().get(1).trial().schemaDifference());
        assertTrue(parsed.followups().stream().allMatch(f -> f.currentRank() == null && f.afterSince() == null));
    }

    @Test
    void readsNewFindingsAndTheFollowupWindow() {
        Review review = review();
        assertEquals(Boolean.FALSE, review.findings().get(0).isNew());
        assertEquals(Boolean.TRUE, review.findings().get(4).isNew());
        assertEquals(1, review.followups().get(0).currentRank());
        assertEquals(Instant.parse("2026-11-08T06:00:00Z"), review.followups().get(0).afterSince());
        assertNull(review.followups().get(3).currentRank());
        assertNull(review.followups().get(3).afterSince());
    }

    @Test
    void readsTheIndexUsageWindow() {
        UsageWindow reset = MirqabClient.parse(Fixtures.text("review-statistics.json")).hygiene().usageWindow();
        assertEquals(UsageWindowKind.SINCE_RESET, reset.kind());
        assertEquals(Instant.parse("2026-09-16T06:00:00Z"), reset.since());
        assertEquals(67.0, reset.days());
        assertTrue(reset.sentence().startsWith("Index usage counts cover 67 days"));
        assertEquals(UsageWindowKind.LOWER_BOUND, review().hygiene().usageWindow().kind());
    }

    @Test
    void readsDocumentsWithoutTheStatisticsFieldsAndUnknownValues() {
        ObjectNode older = Fixtures.tree("review-statistics.json");
        for (JsonNode finding : older.get("findings")) {
            ((ObjectNode) finding).remove(List.of("statistics", "index_projection", "option"));
        }
        older.remove("projection");
        ((ObjectNode) older.get("hygiene")).remove("usage_window");
        ((ObjectNode) older.get("trial")).remove(List.of("statistics", "statistics_tested"));

        Review review = MirqabClient.parse(older.toString());

        assertNull(review.findings().get(0).statistics());
        assertNull(review.findings().get(1).indexProjection());
        assertNull(review.findings().get(0).option());
        assertNull(review.projection());
        assertNull(review.hygiene().usageWindow());
        assertEquals(0, review.trial().statistics());

        ObjectNode olderTrial = Fixtures.tree("review-statistics.json");
        ObjectNode olderStatistics = (ObjectNode) olderTrial.get("findings").get(0).get("statistics");
        olderStatistics.remove("projection");
        ((ObjectNode) olderStatistics.get("trial")).remove("dependencies");
        Statistics withoutProjection = MirqabClient.parse(olderTrial.toString()).findings().get(0).statistics();
        assertNull(withoutProjection.projection());
        assertEquals(List.of(), withoutProjection.trial().dependencies());

        ObjectNode newer = Fixtures.tree("review-statistics.json");
        ((ObjectNode) newer.get("findings").get(0).get("statistics").get("trial")).put("status", "something_new");
        ((ObjectNode) newer.get("findings").get(0).get("statistics").get("projection")).put("kind", "something_new");
        ((ObjectNode) newer.get("findings").get(1).get("index_projection")).put("confidence", "something_new");
        ((ObjectNode) newer.get("hygiene").get("usage_window")).put("kind", "something_new");

        review = MirqabClient.parse(newer.toString());

        assertEquals(StatisticsTrialStatus.UNKNOWN, review.findings().get(0).statistics().trial().status());
        assertEquals(ProjectionKind.UNKNOWN, review.findings().get(0).statistics().projection().kind());
        assertEquals(ProjectionConfidence.UNKNOWN, review.findings().get(1).indexProjection().confidence());

        ObjectNode notReproduced = Fixtures.tree("review-statistics.json");
        ((ObjectNode) notReproduced.get("findings").get(1).get("statistics").get("trial")).put("status", "not_reproduced");
        assertEquals(StatisticsTrialStatus.NOT_REPRODUCED,
                MirqabClient.parse(notReproduced.toString()).findings().get(1).statistics().trial().status());
        assertEquals(UsageWindowKind.UNKNOWN, review.hygiene().usageWindow().kind());
    }

    @Test
    void readsTheMeasuredRun() {
        List<Finding> findings = review().findings();

        MeasuredRun measured = findings.get(1).measured();
        assertEquals(MeasuredRun.Status.MEASURED, measured.status());
        assertNull(measured.reason());
        assertEquals("most common values from production's pg_stats", measured.sampleValues());
        assertEquals(412.0, measured.ms());
        assertEquals(60000.0, measured.blocks());
        assertEquals(58200.0, measured.blocksRead());
        assertNull(measured.ioMs());
        assertEquals(12.0, measured.rows());
        assertEquals(0.0, measured.tempBlocks());
        assertEquals("Gather", measured.topNode());
        assertEquals(List.of(new MeasuredRun.Node("Seq Scan", "orders", null, null, 3.0, 4.0, 12.0, 1_999_989.0, null,
                60000.0, 20000.0, 100.0)), measured.nodes());
        assertEquals(2, measured.observations().size());
        assertEquals("disk_bound", measured.observations().get(1).kind());
        assertEquals("97% of blocks came from disk.", measured.observations().get(1).shortSentence());
        assertTrue(measured.observations().get(1).sentence().startsWith("Most blocks came from disk:"));
        assertEquals(List.of(), measured.disagreements());
        assertEquals(Boolean.TRUE, measured.ruleSupported());
        assertEquals(Boolean.TRUE, measured.candidateSupported());
        assertEquals("Seq Scan on orders removes 1,999,989 rows by its filter to return 12.", measured.summary());
        assertTrue(measured.caveat().startsWith("One run with one set of parameter values"));

        MeasuredRun skipped = findings.get(0).measured();
        assertEquals(MeasuredRun.Status.SKIPPED, skipped.status());
        assertEquals("only a plain SELECT runs on production, and this is an UPDATE", skipped.reason());
        assertNull(skipped.candidateSupported());
        assertEquals("order_items_order_id_idx", findings.get(3).measured().nodes().get(2).index());
        assertEquals(0.0, findings.get(3).measured().nodes().get(2).heapFetches());
        assertNull(MirqabClient.parse(Fixtures.text("review-statistics.json")).findings().get(0).measured());
    }

    @Test
    void readsAMeasuredPlanThatDoesNotSupportTheCandidate() {
        ObjectNode doc = Fixtures.tree("review.json");
        ObjectNode measured = (ObjectNode) doc.get("findings").get(1).get("measured");
        measured.put("rule_supported", false).put("candidate_supported", false);
        measured.putArray("disagreements").addObject().put("table", "orders").put("planned", "Seq Scan")
                .put("measured", "Index Scan").put("sentence", "The measured plan reads orders with an Index Scan.");
        ((ObjectNode) doc.get("findings").get(0).get("measured")).put("status", "measured_twice");

        List<Finding> findings = MirqabClient.parse(doc.toString()).findings();

        assertEquals(Boolean.FALSE, findings.get(1).measured().ruleSupported());
        assertEquals(Boolean.FALSE, findings.get(1).measured().candidateSupported());
        assertEquals(List.of(new MeasuredRun.Disagreement("orders", "Seq Scan", "Index Scan",
                "The measured plan reads orders with an Index Scan.")), findings.get(1).measured().disagreements());
        assertEquals(MeasuredRun.Status.UNKNOWN, findings.get(0).measured().status());
        assertEquals(MeasuredRun.Status.FAILED, MeasuredRun.Status.fromJson("failed"));
    }

    @Test
    void readsTheRewriteDecisionAndAttemptsOfAFinding() {
        List<Finding> findings = review().findings();

        assertEquals(new Followup.Decision(Followup.DecisionKind.PR, null, "https://github.com/example/shop/pull/42",
                DECIDED_AT), findings.get(1).decision());
        assertEquals(new Followup.Decision(Followup.DecisionKind.DECLINED, "cached in app instead", null, DECIDED_AT),
                findings.get(2).decision());
        assertNull(findings.get(3).decision());
        assertEquals(new Rewrite("repeated_lookup", "The plan runs the same lookup on order_items 3 times per call; "
                + "one join or one subquery reads it once."), findings.get(3).rewrite());
        assertNull(findings.get(1).rewrite());
        assertEquals(List.of(new Attempt("index", "needs an index with included columns",
                Instant.parse("2026-11-22T00:00:00Z"))), findings.get(3).attempts());
        assertEquals(List.of(), findings.get(1).attempts());
    }

    @Test
    void readsIndexEvidence() {
        ObjectNode doc = Fixtures.tree("review.json");
        ObjectNode evidence = ((ObjectNode) doc.get("findings").get(1)).putObject("index_evidence");
        evidence.put("candidate", "CREATE INDEX CONCURRENTLY x ON orders (customer_id);").put("table", "orders")
                .put("role", "app").put("queryid", "103").put("all_visible", 0.97).put("writes", 5_000_000_000L)
                .put("runs", 5);
        evidence.putArray("overlaps").add("orders_customer_id_idx");
        ArrayNode pairs = evidence.putArray("pairs");
        for (String group : List.of("p95", "huge")) {
            ObjectNode pair = pairs.addObject().put("group", group);
            for (String side : List.of("before", "after")) {
                pair.putObject(side).put("rows", 12).put("ms", side.equals("before") ? 20.5 : 0.5).put("max_ms", 21.5)
                        .put("blocks", 40).put("reads", 3).put("heap", 2).put("removed", 7);
            }
        }
        ((ObjectNode) doc.get("findings").get(0)).putObject("index_evidence").put("reason", "candidate not used");

        List<Finding> findings = MirqabClient.parse(doc.toString()).findings();

        IndexEvidence.Sample before = new IndexEvidence.Sample(12, 20.5, 21.5, 40, 3, 2, 7);
        IndexEvidence.Sample after = new IndexEvidence.Sample(12, 0.5, 21.5, 40, 3, 2, 7);
        assertEquals(new IndexEvidence("CREATE INDEX CONCURRENTLY x ON orders (customer_id);", "orders", "app", "103",
                null, 0.97, 5_000_000_000L, 5, List.of("orders_customer_id_idx"),
                List.of(new IndexEvidence.Pair(IndexEvidence.Group.P95, before, after),
                        new IndexEvidence.Pair(IndexEvidence.Group.UNKNOWN, before, after))),
                findings.get(1).indexEvidence());
        assertEquals(new IndexEvidence(null, null, null, null, "candidate not used", null, null, null, List.of(),
                List.of()), findings.get(0).indexEvidence());
        assertNull(findings.get(2).indexEvidence());
    }

    @Test
    void readsWhereTheReviewWasPosted() {
        ObjectNode doc = Fixtures.tree("review.json");
        ObjectNode slack = (ObjectNode) doc.get("slack");
        slack.put("channel_id", "C0123").put("thread_ts", "1764230400.000100")
                .put("not_attached", "the bot lacks files:write");
        slack.putArray("attached").add("mirqab-slides.html").add("mirqab-details.html");

        assertEquals(new SlackDelivery(true, 11, null, "C0123", "1764230400.000100",
                List.of("mirqab-slides.html", "mirqab-details.html"), "the bot lacks files:write"),
                MirqabClient.parse(doc.toString()).slack());
    }

    @Test
    void readsDocumentsWithoutMeasuredRunsDecisionsAndSlackThreads() {
        ObjectNode doc = Fixtures.tree("review.json");
        ((ObjectNode) doc.get("slack")).remove(List.of("channel_id", "thread_ts", "attached", "not_attached"));
        for (JsonNode finding : doc.get("findings")) {
            ((ObjectNode) finding).remove(List.of("measured", "rewrite", "decision", "attempts"));
        }
        ((ObjectNode) doc.get("followups").get(0).get("decision")).remove("decided_at");

        Review review = MirqabClient.parse(doc.toString());

        assertEquals(new SlackDelivery(true, 11, null, null, null, List.of(), null), review.slack());
        for (Finding finding : review.findings()) {
            assertNull(finding.measured());
            assertNull(finding.rewrite());
            assertNull(finding.decision());
            assertEquals(List.of(), finding.attempts());
        }
        assertEquals(Followup.DecisionKind.PR, review.followups().get(0).decision().kind());
        assertNull(review.followups().get(0).decision().decidedAt());
    }

    @Test
    void buildsAFindingWithoutTheNewerFields() {
        Finding finding = new Finding(1, "SELECT on orders", "SELECT", List.of("orders"), "app", "103",
                "seq_scan_big_table", "headline", "reason", "explanation", 19.5, 1000L, 71.0, 140.0, 25000.0, 1.0, 0.62,
                List.of("flag"), null, "generic plan", "SELECT 1", null, null, null, null, null, null, true);

        assertEquals("SELECT on orders", finding.label());
        assertEquals(true, finding.isNew());
        assertNull(finding.rewrite());
        assertNull(finding.measured());
        assertNull(finding.decision());
        assertEquals(List.of(), finding.attempts());
        assertNull(finding.indexEvidence());
    }

    @Test
    void buildsASlackDeliveryWithoutTheNewerFields() {
        SlackDelivery slack = new SlackDelivery(false, 0, "channel_not_found");

        assertEquals("channel_not_found", slack.error());
        assertNull(slack.channelId());
        assertNull(slack.threadTs());
        assertEquals(List.of(), slack.attached());
        assertNull(slack.notAttached());
    }

    @Test
    void buildsADecisionWithoutTheTimeItWasRecorded() {
        Followup.Decision decision = new Followup.Decision(Followup.DecisionKind.DECLINED, "cached in app instead", null);

        assertEquals("cached in app instead", decision.reason());
        assertNull(decision.decidedAt());
    }
}
