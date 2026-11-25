package io.github.alialhawas.mirqab;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import java.nio.file.Path;
import java.time.Duration;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;

class MirqabOptionsTest {

    @Test
    void hasSafeDefaults() {
        MirqabOptions options = MirqabOptions.defaults();

        assertEquals(List.of("mirqab"), options.command());
        assertFalse(options.postToSlack());
        assertTrue(options.llm());
        assertNull(options.trial());
        assertNull(options.periodDays());
        assertNull(options.configPath());
        assertNull(options.statePath());
        assertNull(options.reportPath());
        assertNull(options.workingDirectory());
        assertEquals(Duration.ofMinutes(15), options.timeout());
        assertTrue(options.environment().isEmpty());
        assertEquals(List.of("mirqab", "run", "--json", "--dry-run"), options.commandLine());
    }

    @Test
    void buildsTheCommandLineInAFixedOrder() {
        MirqabOptions options = MirqabOptions.builder()
                .command("uvx", "mirqab")
                .configPath(Path.of("/etc/mirqab.toml"))
                .statePath(Path.of("/var/lib/mirqab/state.db"))
                .periodDays(7)
                .reportPath(Path.of("out/report.md"))
                .trial(false)
                .llm(false)
                .postToSlack(true)
                .build();

        assertEquals(List.of("uvx", "mirqab", "run", "--json", "--config", "/etc/mirqab.toml",
                "--state", "/var/lib/mirqab/state.db", "--period-days", "7", "--output", "out/report.md",
                "--no-trial", "--no-llm"), options.commandLine());
    }

    @Test
    void validatesItsInput() {
        MirqabOptions.Builder builder = MirqabOptions.builder();

        assertThrows(IllegalArgumentException.class, () -> builder.command(List.of()));
        assertThrows(IllegalArgumentException.class, () -> builder.periodDays(0));
        assertThrows(IllegalArgumentException.class, () -> builder.timeout(Duration.ZERO));
        assertThrows(IllegalArgumentException.class, () -> builder.timeout(Duration.ofSeconds(-1)));
        assertThrows(NullPointerException.class, () -> builder.environment("KEY", null));
    }

    @Test
    void neverShowsEnvironmentValues() {
        MirqabOptions options = MirqabOptions.builder()
                .environment(Map.of("MIRQAB_METABASE_API_KEY", "mb_secret_value"))
                .environment("MIRQAB_SLACK_TOKEN", "xoxb-secret")
                .build();

        String text = options.toString();

        assertTrue(text.contains("MIRQAB_METABASE_API_KEY"), text);
        assertFalse(text.contains("mb_secret_value"), text);
        assertFalse(text.contains("xoxb-secret"), text);
        assertThrows(UnsupportedOperationException.class, () -> options.environment().put("A", "B"));
    }
}
