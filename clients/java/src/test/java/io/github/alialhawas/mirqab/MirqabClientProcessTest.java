package io.github.alialhawas.mirqab;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTimeoutPreemptively;
import static org.junit.jupiter.api.Assertions.assertTrue;

import com.fasterxml.jackson.databind.node.ObjectNode;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.attribute.PosixFilePermissions;
import java.time.Duration;
import java.util.List;
import java.util.Optional;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.condition.DisabledOnOs;
import org.junit.jupiter.api.condition.OS;
import org.junit.jupiter.api.io.TempDir;

@DisabledOnOs(OS.WINDOWS)
class MirqabClientProcessTest {

    private static final String FAKE_ENGINE = String.join("\n",
            "#!/bin/sh",
            "dir=$(dirname \"$0\")",
            ": > \"$dir/args\"",
            "for a in \"$@\"; do printf '%s\\n' \"$a\" >> \"$dir/args\"; done",
            "pwd > \"$dir/cwd\"",
            "printf '%s' \"$MIRQAB_METABASE_API_KEY\" > \"$dir/secret\"",
            "printf '%s' \"$PYTHONIOENCODING\" > \"$dir/encoding\"",
            "if [ -n \"$FAKE_STDERR_BYTES\" ]; then head -c \"$FAKE_STDERR_BYTES\" /dev/zero | tr '\\0' x >&2; fi",
            "i=1",
            "while [ \"$i\" -le \"${FAKE_STDERR_LINES:-0}\" ]; do echo \"progress line $i\" >&2; i=$((i + 1)); done",
            "case \"$FAKE_ON_TERM\" in",
            "  clean) trap 'sleep 1; echo \"dropped the trial index\" >&2; : > \"$dir/cleaned\"; exit 143' TERM ;;",
            "  ignore) trap '' TERM ;;",
            "esac",
            "if [ -n \"$FAKE_SLEEP\" ]; then sleep \"$FAKE_SLEEP\" & echo $! > \"$dir/child\"; wait $!; fi",
            "if [ -n \"$FAKE_STDOUT\" ]; then cat \"$FAKE_STDOUT\"; fi",
            "exit \"${FAKE_EXIT:-0}\"",
            "");

    /** Long enough for a loaded machine to start the fake engine. */
    private static final Duration STARTED_BY = Duration.ofSeconds(3);

    @TempDir
    Path dir;

    private Path engine;
    private final MirqabClient client = new MirqabClient();

    @BeforeEach
    void writeFakeEngine() throws IOException {
        engine = dir.resolve("mirqab");
        Files.writeString(engine, FAKE_ENGINE, StandardCharsets.UTF_8);
        Files.setPosixFilePermissions(engine, PosixFilePermissions.fromString("rwx------"));
    }

    private MirqabOptions.Builder printing(String fixture) {
        return MirqabOptions.builder()
                .command(engine.toString())
                .timeout(Duration.ofSeconds(30))
                .environment("FAKE_STDOUT", Fixtures.path(fixture).toString());
    }

    private List<String> recordedArguments() throws IOException {
        return Files.readAllLines(dir.resolve("args"), StandardCharsets.UTF_8);
    }

    private Path writeDocument(String name, String json) throws IOException {
        Path path = dir.resolve(name);
        Files.writeString(path, json, StandardCharsets.UTF_8);
        return path;
    }

    @Test
    void passesOnlyJsonAndDryRunByDefault() throws IOException {
        Review review = client.run(printing("review.json").build());

        assertEquals(6, review.findings().size());
        assertEquals(List.of("run", "--json", "--dry-run"), recordedArguments());
    }

    @Test
    void passesEveryOption() throws IOException {
        client.run(printing("review.json")
                .configPath(Path.of("/etc/mirqab/config.toml"))
                .statePath(Path.of("/var/lib/mirqab/state.db"))
                .periodDays(7)
                .reportPath(Path.of("reports/mirqab.md"))
                .trial(true)
                .llm(false)
                .postToSlack(true)
                .build());

        assertEquals(List.of("run", "--json", "--config", "/etc/mirqab/config.toml", "--state",
                "/var/lib/mirqab/state.db", "--period-days", "7", "--output", "reports/mirqab.md", "--trial",
                "--no-llm"), recordedArguments());
    }

    @Test
    void passesNoTrialInADryRun() throws IOException {
        client.run(printing("review.json").trial(false).build());

        assertEquals(List.of("run", "--json", "--dry-run", "--no-trial"), recordedArguments());
    }

    @Test
    void postsToSlackWithoutOtherFlags() throws IOException {
        client.run(printing("review.json").postToSlack(true).build());

        assertEquals(List.of("run", "--json"), recordedArguments());
    }

    @Test
    void keepsLeadingCommandArguments() throws IOException {
        client.run(printing("review.json").command("/bin/sh", engine.toString()).periodDays(30).build());

        assertEquals(List.of("run", "--json", "--dry-run", "--period-days", "30"), recordedArguments());
    }

    @Test
    void passesTheEnvironmentAndWorkingDirectory() throws IOException {
        Path work = Files.createDirectory(dir.resolve("work"));

        client.run(printing("review.json")
                .environment("MIRQAB_METABASE_API_KEY", "mb_test_key")
                .workingDirectory(work)
                .build());

        assertEquals("mb_test_key", Files.readString(dir.resolve("secret")));
        assertEquals("utf-8", Files.readString(dir.resolve("encoding")));
        assertEquals(work.toRealPath().toString(), Files.readString(dir.resolve("cwd")).strip());
    }

    @Test
    void returnsTheReviewWhenSlackPostingFailed() throws IOException {
        ObjectNode doc = Fixtures.tree("review.json");
        ObjectNode slack = (ObjectNode) doc.get("slack");
        slack.put("posted", false).put("messages", 0).put("error", "channel_not_found");
        Path document = writeDocument("slack-failed.json", doc.toString());

        Review review = client.run(printing("review.json")
                .postToSlack(true)
                .environment("FAKE_STDOUT", document.toString())
                .environment("FAKE_EXIT", "1")
                .build());

        assertEquals("channel_not_found", review.slack().error());
        assertFalse(review.slack().posted());
        assertEquals(6, review.findings().size());
    }

    @Test
    void reportsAnErrorDocument() throws IOException {
        Path document = writeDocument("error.json", "{\"schema\": 1, \"error\": \"Slack is not configured\"}\n");

        EngineErrorException e = assertThrows(EngineErrorException.class, () -> client.run(printing("review.json")
                .environment("FAKE_STDOUT", document.toString())
                .environment("FAKE_EXIT", "2")
                .build()));

        assertEquals("Slack is not configured", e.engineMessage());
        assertEquals(2, e.exitCode().getAsInt());
    }

    @Test
    void reportsAFailureWithTheEndOfStderr() {
        EngineFailedException e = assertThrows(EngineFailedException.class, () -> client.run(MirqabOptions.builder()
                .command(engine.toString())
                .environment("FAKE_STDERR_LINES", "50")
                .environment("FAKE_EXIT", "3")
                .environment("MIRQAB_METABASE_API_KEY", "mb_never_shown")
                .build()));

        assertEquals(3, e.exitCode());
        List<String> lines = e.stderrTail().lines().toList();
        assertEquals(20, lines.size());
        assertEquals("progress line 31", lines.get(0));
        assertEquals("progress line 50", lines.get(19));
        assertTrue(e.getMessage().contains("exit code 3"), e.getMessage());
        assertTrue(e.getMessage().contains("progress line 50"), e.getMessage());
        assertFalse(e.getMessage().contains("mb_never_shown"), e.getMessage());
        assertFalse(e.getMessage().contains("MIRQAB_METABASE_API_KEY"), e.getMessage());
    }

    @Test
    void reportsOutputThatIsNotJson() throws IOException {
        Path document = writeDocument("garbage.txt", "Traceback (most recent call last):\n");

        EngineFailedException e = assertThrows(EngineFailedException.class, () -> client.run(printing("review.json")
                .environment("FAKE_STDOUT", document.toString())
                .build()));

        assertEquals(0, e.exitCode());
        assertTrue(e.getMessage().contains("not JSON"), e.getMessage());
    }

    @Test
    void reportsJsonThatIsNotAReview() throws IOException {
        ObjectNode doc = Fixtures.tree("review.json");
        doc.remove("findings");
        Path document = writeDocument("partial.json", doc.toString());

        EngineFailedException e = assertThrows(EngineFailedException.class, () -> client.run(printing("review.json")
                .environment("FAKE_STDOUT", document.toString())
                .environment("FAKE_EXIT", "1")
                .build()));

        assertTrue(e.getMessage().contains("findings"), e.getMessage());
    }

    @Test
    void rejectsAnUnsupportedSchemaFromTheEngine() throws IOException {
        Path document = writeDocument("future.json", "{\"schema\": 2, \"everything\": \"different\"}");

        assertThrows(UnsupportedSchemaException.class, () -> client.run(printing("review.json")
                .environment("FAKE_STDOUT", document.toString())
                .build()));
    }

    @Test
    void explainsHowToInstallAMissingEngine() {
        EngineStartException e = assertThrows(EngineStartException.class, () -> client.run(MirqabOptions.builder()
                .command(dir.resolve("not-installed").toString())
                .environment("MIRQAB_METABASE_API_KEY", "mb_never_shown")
                .build()));

        assertTrue(e.getMessage().contains("uv tool install mirqab"), e.getMessage());
        assertTrue(e.getMessage().contains("pipx install mirqab"), e.getMessage());
        assertFalse(e.getMessage().contains("mb_never_shown"), e.getMessage());
        assertEquals(dir.resolve("not-installed").toString(), e.program());
    }

    @Test
    void rejectsAMissingWorkingDirectory() {
        MirqabException e = assertThrows(MirqabException.class, () -> client.run(printing("review.json")
                .workingDirectory(dir.resolve("missing"))
                .build()));

        assertTrue(e.getMessage().contains("working directory"), e.getMessage());
    }

    @Test
    void stopsTheEngineAtTheTimeout() throws Exception {
        long started = System.nanoTime();

        EngineTimeoutException e = assertThrows(EngineTimeoutException.class, () -> client.run(printing("review.json")
                .environment("FAKE_SLEEP", "60")
                .timeout(STARTED_BY)
                .build()));

        Duration elapsed = Duration.ofNanos(System.nanoTime() - started);
        assertEquals(STARTED_BY, e.timeout());
        assertTrue(elapsed.compareTo(Duration.ofSeconds(20)) < 0, "took " + elapsed);
        assertChildHasExited();
    }

    @Test
    void letsTheEngineCleanUpAtTheTimeout() {
        assertThrows(EngineTimeoutException.class, () -> client.run(printing("review.json")
                .environment("FAKE_SLEEP", "60")
                .environment("FAKE_ON_TERM", "clean")
                .timeout(STARTED_BY)
                .build()));

        assertTrue(Files.exists(dir.resolve("cleaned")), "the engine was killed before it cleaned up");
    }

    @Test
    void letsAnEngineBehindAWrapperCleanUpAtTheTimeout() {
        assertThrows(EngineTimeoutException.class, () -> client.run(printing("review.json")
                .command("/bin/sh", "-c", "\"$0\" \"$@\"; exit $?", engine.toString())
                .environment("FAKE_SLEEP", "60")
                .environment("FAKE_ON_TERM", "clean")
                .timeout(STARTED_BY)
                .build()));

        assertTrue(Files.exists(dir.resolve("cleaned")), "the engine was killed before it cleaned up");
    }

    @Test
    void killsAnEngineThatIgnoresSigtermAfterTheGracePeriod() throws Exception {
        long started = System.nanoTime();

        assertThrows(EngineTimeoutException.class, () -> client.run(printing("review.json")
                .environment("FAKE_SLEEP", "60")
                .environment("FAKE_ON_TERM", "ignore")
                .timeout(STARTED_BY)
                .stopGracePeriod(Duration.ofSeconds(1))
                .build()));

        Duration elapsed = Duration.ofNanos(System.nanoTime() - started);
        assertTrue(elapsed.compareTo(STARTED_BY.plusSeconds(1)) >= 0, "took " + elapsed);
        assertTrue(elapsed.compareTo(Duration.ofSeconds(20)) < 0, "took " + elapsed);
        assertChildHasExited();
    }

    private void assertChildHasExited() throws IOException {
        long child = Long.parseLong(Files.readString(dir.resolve("child")).strip());
        assertTimeoutPreemptively(Duration.ofSeconds(5), () -> {
            while (ProcessHandle.of(child).map(ProcessHandle::isAlive).orElse(false)) {
                Thread.sleep(50);
            }
        });
        assertEquals(Optional.empty(), ProcessHandle.of(child).filter(ProcessHandle::isAlive));
    }

    @Test
    void drainsALargeStderrWhileWaiting() {
        Review review = assertTimeoutPreemptively(Duration.ofSeconds(60), () -> client.run(printing("review.json")
                .environment("FAKE_STDERR_BYTES", String.valueOf(8 * 1024 * 1024))
                .build()));

        assertEquals(6, review.findings().size());
    }
}
