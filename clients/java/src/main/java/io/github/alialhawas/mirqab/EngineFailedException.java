package io.github.alialhawas.mirqab;

/**
 * The engine finished without printing a usable document: it crashed, rejected its arguments (for
 * example an engine older than 0.4.0 has no {@code --json}), or printed something that is not a review.
 *
 * @serial exclude
 */
public final class EngineFailedException extends MirqabException {

    private static final long serialVersionUID = 1L;

    private final int exitCode;
    private final String stderrTail;

    EngineFailedException(String problem, int exitCode, String stderrTail, Throwable cause) {
        super("Mirqab engine " + problem + " (exit code " + exitCode + ")."
                + (stderrTail.isEmpty() ? " It wrote nothing to stderr." : " Last lines of stderr:\n" + stderrTail),
                cause);
        this.exitCode = exitCode;
        this.stderrTail = stderrTail;
    }

    /**
     * The engine's exit code.
     *
     * @return the exit code
     */
    public int exitCode() {
        return exitCode;
    }

    /**
     * The last lines the engine wrote to stderr; empty when it wrote nothing.
     *
     * @return the end of stderr
     */
    public String stderrTail() {
        return stderrTail;
    }
}
