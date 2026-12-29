package io.github.alialhawas.mirqab;

import com.fasterxml.jackson.core.JsonParser;
import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.DeserializationContext;
import com.fasterxml.jackson.databind.DeserializationFeature;
import com.fasterxml.jackson.databind.JsonMappingException;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.PropertyNamingStrategies;
import com.fasterxml.jackson.databind.deser.std.StdScalarDeserializer;
import com.fasterxml.jackson.databind.json.JsonMapper;
import com.fasterxml.jackson.databind.module.SimpleModule;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.io.UncheckedIOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.time.Duration;
import java.time.Instant;
import java.time.format.DateTimeParseException;
import java.util.Arrays;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Objects;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.stream.Stream;

/**
 * Runs a Mirqab review by starting the {@code mirqab} engine and reading the JSON document it prints.
 *
 * <p>The engine must be installed on the machine that runs this code ({@code uv tool install mirqab} or
 * {@code pipx install mirqab}); this client does not analyse anything itself. Instances are stateless
 * and thread-safe.
 *
 * <pre>{@code
 * Review review = new MirqabClient().run(MirqabOptions.builder().llm(false).build());
 * review.findings().forEach(f -> System.out.println(f.rank() + ". " + f.label()));
 * }</pre>
 */
public final class MirqabClient {

    /** The document schema version this client reads. */
    public static final int SCHEMA_VERSION = 1;

    private static final int STDERR_TAIL_LINES = 20;
    private static final int STDERR_KEPT_BYTES = 64 * 1024;

    private static final ObjectMapper MAPPER = JsonMapper.builder()
            .propertyNamingStrategy(PropertyNamingStrategies.SNAKE_CASE)
            .disable(DeserializationFeature.FAIL_ON_UNKNOWN_PROPERTIES)
            .enable(DeserializationFeature.FAIL_ON_MISSING_CREATOR_PROPERTIES)
            .enable(DeserializationFeature.FAIL_ON_NULL_FOR_PRIMITIVES)
            .addModule(new SimpleModule("mirqab").addDeserializer(Instant.class, new InstantDeserializer()))
            .build();

    /** Creates a client. */
    public MirqabClient() {
    }

    /**
     * Runs {@code mirqab run --json} with the given options and returns the review.
     *
     * <p>When the engine exits with a non-zero code but still prints a complete review (for example
     * because posting to Slack failed), the review is returned and {@code review.slack().error()} says
     * what went wrong.
     *
     * <p>At the timeout, or when the calling thread is interrupted, the engine is asked to stop and has
     * {@link MirqabOptions#stopGracePeriod()} to clean up before its process tree is killed, so this method can take
     * that much longer than the timeout.
     *
     * @param options how to start the engine
     * @return the review
     * @throws EngineStartException if the engine could not be started
     * @throws EngineErrorException if the engine printed an error document
     * @throws EngineFailedException if the engine printed no usable document
     * @throws EngineTimeoutException if the engine did not finish within {@link MirqabOptions#timeout()}
     * @throws UnsupportedSchemaException if the document's schema is not {@value #SCHEMA_VERSION}
     * @throws MirqabException if the working directory is missing or the calling thread is interrupted
     */
    public Review run(MirqabOptions options) {
        Objects.requireNonNull(options, "options");
        List<String> commandLine = options.commandLine();
        ProcessBuilder builder = new ProcessBuilder(commandLine);
        if (options.workingDirectory() != null) {
            if (!Files.isDirectory(options.workingDirectory())) {
                throw new MirqabException("The working directory does not exist: " + options.workingDirectory());
            }
            builder.directory(options.workingDirectory().toFile());
        }
        Map<String, String> environment = builder.environment();
        environment.putIfAbsent("PYTHONIOENCODING", "utf-8");
        environment.putAll(options.environment());

        Process process;
        try {
            process = builder.start();
        } catch (IOException e) {
            throw new EngineStartException(commandLine.get(0), e);
        }
        closeQuietly(process.getOutputStream());

        Collector stdout = new Collector(process.getInputStream(), Integer.MAX_VALUE);
        Collector stderr = new Collector(process.getErrorStream(), STDERR_KEPT_BYTES);
        Thread stdoutThread = stdout.start("mirqab-stdout");
        Thread stderrThread = stderr.start("mirqab-stderr");

        long deadline = System.nanoTime() + options.timeout().toNanos();
        try {
            boolean finished = process.waitFor(options.timeout().toNanos(), TimeUnit.NANOSECONDS)
                    && join(stdoutThread, deadline) && join(stderrThread, deadline);
            if (!finished) {
                stop(process, options.stopGracePeriod());
                throw new EngineTimeoutException(options.timeout());
            }
        } catch (InterruptedException e) {
            stop(process, options.stopGracePeriod());
            Thread.currentThread().interrupt();
            throw new MirqabException("Interrupted while waiting for the Mirqab engine; the process was stopped.", e);
        }

        int exitCode = process.exitValue();
        String stderrTail = stderr.tail(STDERR_TAIL_LINES);
        String text = stdout.text().strip();
        if (stdout.failure != null && text.isEmpty()) {
            throw new EngineFailedException("output could not be read", exitCode, stderrTail, stdout.failure);
        }
        if (text.isEmpty()) {
            throw new EngineFailedException("printed no document on stdout", exitCode, stderrTail, null);
        }
        JsonNode node;
        try {
            node = MAPPER.readTree(text);
        } catch (JsonProcessingException e) {
            throw new EngineFailedException("printed something that is not JSON", exitCode, stderrTail, e);
        }
        try {
            return interpret(node, exitCode);
        } catch (JsonProcessingException e) {
            throw new EngineFailedException("printed a document that is not a valid review (" + describe(e) + ")",
                    exitCode, stderrTail, e);
        }
    }

    /**
     * Reads a document that {@code mirqab run --json} printed earlier.
     *
     * @param json the document
     * @return the review
     * @throws EngineErrorException if the document is an error document
     * @throws UnsupportedSchemaException if the document's schema is not {@value #SCHEMA_VERSION}
     * @throws MirqabException if the text is not JSON or does not have the shape of a review
     */
    public static Review parse(String json) {
        Objects.requireNonNull(json, "json");
        JsonNode node;
        try {
            node = MAPPER.readTree(json);
        } catch (JsonProcessingException e) {
            throw new MirqabException("Not a Mirqab document: invalid JSON (" + describe(e) + ")", e);
        }
        return interpretDocument(node);
    }

    /**
     * Reads a document that {@code mirqab run --json} printed earlier. The stream is read to the end
     * but not closed.
     *
     * @param json the document, UTF-8 encoded
     * @return the review
     * @throws EngineErrorException if the document is an error document
     * @throws UnsupportedSchemaException if the document's schema is not {@value #SCHEMA_VERSION}
     * @throws MirqabException if the content is not JSON or does not have the shape of a review
     * @throws UncheckedIOException if the stream cannot be read
     */
    public static Review parse(InputStream json) {
        Objects.requireNonNull(json, "json");
        JsonNode node;
        try {
            node = MAPPER.readTree(json);
        } catch (JsonProcessingException e) {
            throw new MirqabException("Not a Mirqab document: invalid JSON (" + describe(e) + ")", e);
        } catch (IOException e) {
            throw new UncheckedIOException("Could not read the Mirqab document", e);
        }
        return interpretDocument(node);
    }

    private static Review interpretDocument(JsonNode node) {
        try {
            return interpret(node, null);
        } catch (JsonProcessingException e) {
            throw new MirqabException("Not a valid Mirqab review: " + describe(e), e);
        }
    }

    private static Review interpret(JsonNode node, Integer exitCode) throws JsonProcessingException {
        if (node == null || !node.isObject()) {
            throw new JsonMappingException(null, "expected a JSON object, found "
                    + (node == null ? "nothing" : node.getNodeType().toString().toLowerCase(Locale.ROOT)));
        }
        JsonNode schema = node.get("schema");
        if (schema == null) {
            throw new UnsupportedSchemaException("(missing)");
        }
        if (!schema.isIntegralNumber() || schema.asLong() != SCHEMA_VERSION) {
            throw new UnsupportedSchemaException(schema.toString());
        }
        JsonNode error = node.get("error");
        if (error != null) {
            throw new EngineErrorException(error.isTextual() ? error.textValue() : error.toString(), exitCode);
        }
        try {
            return MAPPER.treeToValue(withOlderEngineDefaults((ObjectNode) node), Review.class);
        } catch (IllegalArgumentException e) {
            throw new JsonMappingException(null, e.getMessage(), e);
        }
    }

    // FAIL_ON_MISSING_CREATOR_PROPERTIES has no per-property opt-out, so the fields that older engines do not write
    // are filled in here.
    private static ObjectNode withOlderEngineDefaults(ObjectNode node) {
        ObjectNode doc = node.deepCopy();
        if (!doc.has("followups")) {
            doc.putArray("followups");
        }
        if (!doc.has("projection")) {
            doc.putNull("projection");
        } else if (doc.get("projection") instanceof ObjectNode total && !total.has("not_counted")) {
            total.putObject("not_counted");
        }
        if (!doc.has("hypopg")) {
            doc.putNull("hypopg");
        } else if (doc.get("hypopg") instanceof ObjectNode hypopg && !hypopg.has("suggestion")) {
            hypopg.putNull("suggestion");
        }
        for (String group : List.of("unused", "duplicates")) {
            for (JsonNode entry : doc.path("hygiene").path(group)) {
                if (entry instanceof ObjectNode e && !e.has("hide_check")) {
                    e.putNull("hide_check");
                }
            }
        }
        if (doc.path("hygiene") instanceof ObjectNode hygiene && !hygiene.has("usage_window")) {
            hygiene.putNull("usage_window");
        }
        if (doc.path("trial") instanceof ObjectNode trial) {
            for (String field : List.of("statistics_tested", "statistics", "statistics_distinct")) {
                if (!trial.has(field)) {
                    trial.put(field, 0);
                }
            }
        }
        putNullIfMissing(doc.path("slack"), "channel_id", "thread_ts", "attached", "not_attached");
        for (JsonNode finding : doc.path("findings")) {
            if (finding instanceof ObjectNode f) {
                putNullIfMissing(f, "rewrite", "measured", "decision", "attempts", "index_evidence");
                putNullIfMissing(f.path("decision"), "decided_at");
                putNullIfMissing(f.path("index_evidence"), "candidate", "table", "role", "queryid", "reason",
                        "all_visible", "writes", "runs", "overlaps", "pairs");
                for (String field : List.of("hypothetical", "statistics", "index_projection", "option", "new")) {
                    if (!f.has(field)) {
                        f.putNull(field);
                    }
                }
                putNullIfMissing(f.path("trial"), "build_wait_s", "schema_difference");
                putNullIfMissing(f.path("index_projection"), "not_counted_reason");
                putNullIfMissing(f.path("option").path("projection"), "not_counted_reason");
                if (f.path("statistics") instanceof ObjectNode statistics) {
                    if (!statistics.has("projection")) {
                        statistics.putNull("projection");
                    }
                    putNullIfMissing(statistics.path("projection"), "not_counted_reason");
                    if (statistics.path("trial") instanceof ObjectNode trial) {
                        for (String field : List.of("dependencies", "unanalyzed_tables")) {
                            if (!trial.has(field)) {
                                trial.putArray(field);
                            }
                        }
                        putNullIfMissing(trial, "schema_difference");
                    }
                }
            }
        }
        for (JsonNode followup : doc.path("followups")) {
            if (followup instanceof ObjectNode f) {
                if (!f.has("notes")) {
                    f.putArray("notes");
                }
                putNullIfMissing(f, "read_ms_saved_per_day", "write_ms_added_per_day", "current_rank", "after_since");
                putNullIfMissing(f.path("decision"), "decided_at");
            }
        }
        return doc;
    }

    private static void putNullIfMissing(JsonNode node, String... fields) {
        if (node instanceof ObjectNode object) {
            for (String field : fields) {
                if (!object.has(field)) {
                    object.putNull(field);
                }
            }
        }
    }

    private static String describe(JsonProcessingException e) {
        String message = e.getOriginalMessage();
        if (message.startsWith("Missing creator property")) {
            message = "a required field is missing";
        }
        if (e instanceof JsonMappingException mapping && !mapping.getPath().isEmpty()) {
            StringBuilder path = new StringBuilder("$");
            for (JsonMappingException.Reference ref : mapping.getPath()) {
                if (ref.getFieldName() != null) {
                    path.append('.').append(ref.getFieldName());
                } else if (ref.getIndex() >= 0) {
                    path.append('[').append(ref.getIndex()).append(']');
                }
            }
            return message + " at " + path;
        }
        return message;
    }

    private static boolean join(Thread thread, long deadline) throws InterruptedException {
        long remaining = deadline - System.nanoTime();
        if (remaining > 0) {
            thread.join(Math.max(1, TimeUnit.NANOSECONDS.toMillis(remaining)));
        }
        return !thread.isAlive();
    }

    // The signal goes through ProcessHandle because Process.destroy() also closes the engine's stdout and stderr, and a
    // write to a closed pipe would interrupt its clean-up.
    private static void stop(Process process, Duration gracePeriod) {
        List<ProcessHandle> tree = Stream.concat(Stream.of(process.toHandle()), process.descendants()).toList();
        tree.forEach(ProcessHandle::destroy);
        CompletableFuture<?>[] exits = tree.stream().map(ProcessHandle::onExit).toArray(CompletableFuture<?>[]::new);
        try {
            CompletableFuture.allOf(exits).get(gracePeriod.toNanos(), TimeUnit.NANOSECONDS);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        } catch (ExecutionException | TimeoutException e) {
            // What is still running is killed below.
        }
        for (ProcessHandle handle : tree) {
            if (handle.isAlive()) {
                handle.descendants().forEach(ProcessHandle::destroyForcibly);
                handle.destroyForcibly();
            }
        }
        process.destroyForcibly();
    }

    private static void closeQuietly(OutputStream stream) {
        try {
            stream.close();
        } catch (IOException ignored) {
            // The engine may already have exited; it never reads stdin in --json mode.
        }
    }

    private static final class Collector implements Runnable {

        private final InputStream in;
        private final int keep;
        private final ByteArrayOutputStream buffer = new ByteArrayOutputStream();
        private volatile IOException failure;

        Collector(InputStream in, int keep) {
            this.in = in;
            this.keep = keep;
        }

        Thread start(String name) {
            Thread thread = new Thread(this, name);
            thread.setDaemon(true);
            thread.start();
            return thread;
        }

        @Override
        public void run() {
            byte[] chunk = new byte[8192];
            try (in) {
                int n;
                while ((n = in.read(chunk)) != -1) {
                    synchronized (buffer) {
                        buffer.write(chunk, 0, n);
                        if (buffer.size() > 2L * keep) {
                            byte[] all = buffer.toByteArray();
                            buffer.reset();
                            buffer.write(all, all.length - keep, keep);
                        }
                    }
                }
            } catch (IOException e) {
                failure = e;
            }
        }

        String text() {
            synchronized (buffer) {
                return buffer.toString(StandardCharsets.UTF_8);
            }
        }

        String tail(int lines) {
            String[] all = text().strip().split("\\R");
            if (all.length == 1 && all[0].isEmpty()) {
                return "";
            }
            return String.join("\n", Arrays.copyOfRange(all, Math.max(0, all.length - lines), all.length));
        }
    }

    private static final class InstantDeserializer extends StdScalarDeserializer<Instant> {

        private static final long serialVersionUID = 1L;

        InstantDeserializer() {
            super(Instant.class);
        }

        @Override
        public Instant deserialize(JsonParser p, DeserializationContext ctxt) throws IOException {
            String text = p.getValueAsString();
            if (text == null) {
                return (Instant) ctxt.handleUnexpectedToken(Instant.class, p);
            }
            try {
                return Instant.parse(text);
            } catch (DateTimeParseException e) {
                return (Instant) ctxt.handleWeirdStringValue(Instant.class, text, "not an ISO 8601 UTC timestamp");
            }
        }
    }
}
