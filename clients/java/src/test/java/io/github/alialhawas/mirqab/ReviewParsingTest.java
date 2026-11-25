package io.github.alialhawas.mirqab;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertInstanceOf;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.io.ByteArrayInputStream;
import java.nio.charset.StandardCharsets;
import java.time.Instant;
import java.util.List;
import org.junit.jupiter.api.Test;

class ReviewParsingTest {

    private static Review review() {
        return MirqabClient.parse(Fixtures.text("review.json"));
    }

    @Test
    void readsTheTopLevelFields() {
        Review review = review();

        assertEquals(1, review.schema());
        assertEquals("0.4.0", review.mirqabVersion());
        assertEquals("shop", review.database());
        assertEquals("fake://demo", review.source());
        assertEquals("17.2", review.serverVersion());
        assertEquals(Instant.parse("2026-11-22T08:00:00Z"), review.generatedAt());
        assertNull(review.stopped());
        assertEquals(90.848, review.coveredSharePct());
        assertEquals(3, review.notes().size());
        assertTrue(review.notes().get(0).startsWith("first run:"));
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
        assertEquals(new TrialSummary("staging", "staging.internal:5432", "mirqab_trial", 2, 2, null, List.of()),
                review.trial());
        assertEquals(new SlackDelivery(true, 10, null), review.slack());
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
        assertEquals("CREATE INDEX CONCURRENTLY orders_customer_id_status_idx ON orders (customer_id, status);",
                finding.candidateIndex());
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
    void readsAFindingWhoseIndexIsAlreadyPresent() {
        Finding finding = review().findings().get(0);

        assertEquals("index_then_filter", finding.rule());
        assertEquals(1_168_916L, finding.calls());
        Trial trial = finding.trial();
        assertEquals(TrialStatus.ALREADY_PRESENT, trial.status());
        assertEquals("IX_UserPresenceSessions_ConnectionId_Open", trial.existingIndex());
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
    void readsAllFourHygieneGroups() {
        Hygiene hygiene = review().hygiene();

        assertEquals(new Hygiene.UnusedIndex("orders_legacy_ref_idx", "orders", "public", 325_058_560L, 0, null,
                2_400_000L), hygiene.unused().get(0));
        assertEquals(Instant.parse("2026-08-24T08:00:00Z"), hygiene.unused().get(1).lastScan());
        assertEquals(new Hygiene.DuplicateIndex("IX_UserPresenceSessions_UserId", "UserPresenceSessions", "public",
                83_886_080L, 100, "IX_UserPresenceSessions_UserId_ConnectedAt"), hygiene.duplicates().get(0));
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
        assertNull(review.previousReading());
        assertEquals(0.0, review.coveredSharePct());
        assertTrue(review.findings().isEmpty());
        assertTrue(review.inactive().isEmpty());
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
        trial.putArray("new_list").add("x");
        ((ObjectNode) doc.get("hygiene")).putArray("bloat").addObject().put("table", "orders");
        ((ObjectNode) doc.get("hygiene").get("unused").get(0)).put("new_field", "x");
        ((ObjectNode) doc.get("slack")).put("thread_ts", "1.2");

        Review review = MirqabClient.parse(doc.toString());

        assertEquals(TrialStatus.UNKNOWN, review.findings().get(1).trial().status());
        assertEquals(24.0, review.findings().get(1).trial().blocksAfter());
        assertEquals(2, review.hygiene().unused().size());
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
}
