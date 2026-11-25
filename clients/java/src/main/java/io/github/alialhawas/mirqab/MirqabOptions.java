package io.github.alialhawas.mirqab;

import java.nio.file.Path;
import java.time.Duration;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;

/**
 * How {@link MirqabClient#run(MirqabOptions)} starts the engine. Immutable; create it with
 * {@link #builder()}.
 *
 * <p>By default the client runs {@code mirqab run --json --dry-run}: nothing is posted to Slack, the
 * engine's own configuration decides the rest, and the run may take up to 15 minutes.
 */
public final class MirqabOptions {

    /** The default limit on one run. */
    public static final Duration DEFAULT_TIMEOUT = Duration.ofMinutes(15);

    private final List<String> command;
    private final Path configPath;
    private final Path statePath;
    private final Integer periodDays;
    private final boolean postToSlack;
    private final Boolean trial;
    private final boolean llm;
    private final Path reportPath;
    private final Duration timeout;
    private final Map<String, String> environment;
    private final Path workingDirectory;

    private MirqabOptions(Builder b) {
        command = List.copyOf(b.command);
        configPath = b.configPath;
        statePath = b.statePath;
        periodDays = b.periodDays;
        postToSlack = b.postToSlack;
        trial = b.trial;
        llm = b.llm;
        reportPath = b.reportPath;
        timeout = b.timeout;
        environment = Map.copyOf(b.environment);
        workingDirectory = b.workingDirectory;
    }

    /**
     * Starts a builder with the defaults.
     *
     * @return a new builder
     */
    public static Builder builder() {
        return new Builder();
    }

    /**
     * The options with every default.
     *
     * @return default options
     */
    public static MirqabOptions defaults() {
        return builder().build();
    }

    /**
     * The command that starts the engine, before its arguments; {@code ["mirqab"]} by default.
     *
     * @return the command
     */
    public List<String> command() {
        return command;
    }

    /**
     * The engine's config file ({@code --config}), or {@code null} for the engine's default.
     *
     * @return the config path
     */
    public Path configPath() {
        return configPath;
    }

    /**
     * The engine's state database ({@code --state}), or {@code null} for the engine's default.
     *
     * @return the state path
     */
    public Path statePath() {
        return statePath;
    }

    /**
     * The review window in days ({@code --period-days}), or {@code null} for the configured period.
     *
     * @return the period
     */
    public Integer periodDays() {
        return periodDays;
    }

    /**
     * Whether the engine posts to Slack; when {@code false} (the default) the client passes {@code --dry-run}.
     *
     * @return {@code true} to post
     */
    public boolean postToSlack() {
        return postToSlack;
    }

    /**
     * The staging trial switch: {@code true} passes {@code --trial}, {@code false} passes {@code --no-trial},
     * {@code null} (the default) lets the engine decide (it skips trials in a dry run).
     *
     * @return the trial switch
     */
    public Boolean trial() {
        return trial;
    }

    /**
     * Whether the configured language model may write explanations; {@code false} passes {@code --no-llm}.
     *
     * @return {@code true} by default
     */
    public boolean llm() {
        return llm;
    }

    /**
     * Where the engine writes the Markdown report ({@code --output}), or {@code null} for
     * {@code mirqab-YYYY-MM-DD.md} in the working directory.
     *
     * @return the report path
     */
    public Path reportPath() {
        return reportPath;
    }

    /**
     * The limit on one run; 15 minutes by default.
     *
     * @return the timeout
     */
    public Duration timeout() {
        return timeout;
    }

    /**
     * Extra environment variables for the engine, for secrets such as {@code MIRQAB_METABASE_API_KEY}.
     * They are added to this process's environment and never appear in messages or {@link #toString()}.
     *
     * @return the extra variables
     */
    public Map<String, String> environment() {
        return environment;
    }

    /**
     * The engine's working directory, or {@code null} for this process's.
     *
     * @return the working directory
     */
    public Path workingDirectory() {
        return workingDirectory;
    }

    /**
     * The full command line {@link MirqabClient#run(MirqabOptions)} starts: {@link #command()}, then
     * {@code run --json} and the flags these options select, in a fixed order.
     *
     * @return the command line
     */
    public List<String> commandLine() {
        List<String> line = new ArrayList<>(command);
        line.add("run");
        line.add("--json");
        if (!postToSlack) {
            line.add("--dry-run");
        }
        if (configPath != null) {
            line.add("--config");
            line.add(configPath.toString());
        }
        if (statePath != null) {
            line.add("--state");
            line.add(statePath.toString());
        }
        if (periodDays != null) {
            line.add("--period-days");
            line.add(periodDays.toString());
        }
        if (reportPath != null) {
            line.add("--output");
            line.add(reportPath.toString());
        }
        if (trial != null) {
            line.add(trial ? "--trial" : "--no-trial");
        }
        if (!llm) {
            line.add("--no-llm");
        }
        return List.copyOf(line);
    }

    /**
     * Describes the options; environment values are left out.
     *
     * @return the description
     */
    @Override
    public String toString() {
        return "MirqabOptions{commandLine=" + commandLine() + ", timeout=" + timeout
                + ", workingDirectory=" + workingDirectory
                + ", environment=" + environment.keySet().stream().sorted().toList() + " (values hidden)}";
    }

    /** Builds {@link MirqabOptions}. Every setting is optional. */
    public static final class Builder {

        private List<String> command = List.of("mirqab");
        private Path configPath;
        private Path statePath;
        private Integer periodDays;
        private boolean postToSlack;
        private Boolean trial;
        private boolean llm = true;
        private Path reportPath;
        private Duration timeout = DEFAULT_TIMEOUT;
        private final Map<String, String> environment = new LinkedHashMap<>();
        private Path workingDirectory;

        private Builder() {
        }

        /**
         * Sets the command that starts the engine, for example {@code "uvx", "mirqab"} or a full path.
         *
         * @param command the program and any leading arguments
         * @return this builder
         */
        public Builder command(String... command) {
            return command(List.of(command));
        }

        /**
         * Sets the command that starts the engine, for example {@code List.of("uvx", "mirqab")}.
         *
         * @param command the program and any leading arguments; not empty
         * @return this builder
         */
        public Builder command(List<String> command) {
            if (command.isEmpty()) {
                throw new IllegalArgumentException("command must name the engine executable");
            }
            this.command = List.copyOf(command);
            return this;
        }

        /**
         * Sets the engine's config file ({@code --config}).
         *
         * @param configPath the path, or {@code null} for the engine's default
         * @return this builder
         */
        public Builder configPath(Path configPath) {
            this.configPath = configPath;
            return this;
        }

        /**
         * Sets the engine's state database ({@code --state}).
         *
         * @param statePath the path, or {@code null} for the engine's default
         * @return this builder
         */
        public Builder statePath(Path statePath) {
            this.statePath = statePath;
            return this;
        }

        /**
         * Sets the review window ({@code --period-days}).
         *
         * @param periodDays at least 1, or {@code null} for the configured period
         * @return this builder
         */
        public Builder periodDays(Integer periodDays) {
            if (periodDays != null && periodDays < 1) {
                throw new IllegalArgumentException("periodDays must be at least 1");
            }
            this.periodDays = periodDays;
            return this;
        }

        /**
         * Sets whether the engine posts to Slack; without it the client passes {@code --dry-run}.
         *
         * @param postToSlack {@code true} to post
         * @return this builder
         */
        public Builder postToSlack(boolean postToSlack) {
            this.postToSlack = postToSlack;
            return this;
        }

        /**
         * Sets the staging trial switch ({@code --trial} / {@code --no-trial}).
         *
         * @param trial {@code true}, {@code false}, or {@code null} for the engine's default
         * @return this builder
         */
        public Builder trial(Boolean trial) {
            this.trial = trial;
            return this;
        }

        /**
         * Sets whether the language model may write explanations ({@code false} passes {@code --no-llm}).
         *
         * @param llm {@code false} to use only the built-in explanations
         * @return this builder
         */
        public Builder llm(boolean llm) {
            this.llm = llm;
            return this;
        }

        /**
         * Sets where the Markdown report is written ({@code --output}).
         *
         * @param reportPath the path, or {@code null} for the engine's default
         * @return this builder
         */
        public Builder reportPath(Path reportPath) {
            this.reportPath = reportPath;
            return this;
        }

        /**
         * Sets the limit on one run.
         *
         * @param timeout a positive duration
         * @return this builder
         */
        public Builder timeout(Duration timeout) {
            if (timeout.isZero() || timeout.isNegative()) {
                throw new IllegalArgumentException("timeout must be positive");
            }
            this.timeout = timeout;
            return this;
        }

        /**
         * Adds environment variables for the engine, replacing earlier values for the same names.
         *
         * @param environment names and values; never logged
         * @return this builder
         */
        public Builder environment(Map<String, String> environment) {
            environment.forEach(this::environment);
            return this;
        }

        /**
         * Adds one environment variable for the engine.
         *
         * @param name the variable name
         * @param value the value; never logged
         * @return this builder
         */
        public Builder environment(String name, String value) {
            environment.put(Objects.requireNonNull(name, "name"), Objects.requireNonNull(value, "value"));
            return this;
        }

        /**
         * Sets the engine's working directory, where relative paths and the default report land.
         *
         * @param workingDirectory an existing directory, or {@code null} for this process's
         * @return this builder
         */
        public Builder workingDirectory(Path workingDirectory) {
            this.workingDirectory = workingDirectory;
            return this;
        }

        /**
         * Creates the options.
         *
         * @return the options
         */
        public MirqabOptions build() {
            return new MirqabOptions(this);
        }
    }
}
