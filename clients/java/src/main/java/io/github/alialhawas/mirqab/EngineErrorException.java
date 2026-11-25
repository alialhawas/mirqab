package io.github.alialhawas.mirqab;

import java.util.OptionalInt;

/**
 * The engine returned an error document ({@code {"schema": 1, "error": "…"}}): the run failed before a
 * review existed, for example because of the configuration, the connection or the read-only check.
 *
 * @serial exclude
 */
public final class EngineErrorException extends MirqabException {

    private static final long serialVersionUID = 1L;

    private final String engineMessage;
    private final Integer exitCode;

    EngineErrorException(String engineMessage, Integer exitCode) {
        super("Mirqab engine error" + (exitCode == null ? "" : " (exit code " + exitCode + ")") + ": "
                + engineMessage);
        this.engineMessage = engineMessage;
        this.exitCode = exitCode;
    }

    /**
     * The engine's message, as it wrote it. The engine masks secrets in it.
     *
     * @return the message
     */
    public String engineMessage() {
        return engineMessage;
    }

    /**
     * The engine's exit code; empty when the document was given to {@link MirqabClient#parse(String)}.
     *
     * @return the exit code, if known
     */
    public OptionalInt exitCode() {
        return exitCode == null ? OptionalInt.empty() : OptionalInt.of(exitCode);
    }
}
