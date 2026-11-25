package io.github.alialhawas.mirqab;

import java.time.Duration;

/**
 * The engine did not finish within {@link MirqabOptions#timeout()}; its process tree was destroyed.
 *
 * @serial exclude
 */
public final class EngineTimeoutException extends MirqabException {

    private static final long serialVersionUID = 1L;

    private final Duration timeout;

    EngineTimeoutException(Duration timeout) {
        super("Mirqab engine did not finish within " + timeout + "; the process was stopped.");
        this.timeout = timeout;
    }

    /**
     * The limit that was exceeded.
     *
     * @return the timeout
     */
    public Duration timeout() {
        return timeout;
    }
}
