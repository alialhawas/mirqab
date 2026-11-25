package io.github.alialhawas.mirqab;

/**
 * Base class of every failure this client reports. It is unchecked.
 *
 * <p>Thrown directly when a document is not valid JSON or does not match the review shape; the
 * subclasses cover the engine-related failures. Messages never contain the environment passed with
 * {@link MirqabOptions.Builder#environment(java.util.Map)}.
 */
public class MirqabException extends RuntimeException {

    private static final long serialVersionUID = 1L;

    /**
     * Creates an exception.
     *
     * @param message the description
     */
    public MirqabException(String message) {
        super(message);
    }

    /**
     * Creates an exception with a cause.
     *
     * @param message the description
     * @param cause the underlying failure
     */
    public MirqabException(String message, Throwable cause) {
        super(message, cause);
    }
}
