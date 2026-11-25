package io.github.alialhawas.mirqab;

/**
 * The document's {@code schema} is missing or is not {@link MirqabClient#SCHEMA_VERSION}, so this client
 * cannot read it safely. Upgrade the client to match the engine.
 *
 * @serial exclude
 */
public final class UnsupportedSchemaException extends MirqabException {

    private static final long serialVersionUID = 1L;

    private final String found;

    UnsupportedSchemaException(String found) {
        super("Unsupported Mirqab document schema " + found + "; this client reads schema "
                + MirqabClient.SCHEMA_VERSION + ". Use a mirqab-client version that matches the engine.");
        this.found = found;
    }

    /**
     * The {@code schema} value found, as JSON text, or {@code "(missing)"}.
     *
     * @return the value
     */
    public String found() {
        return found;
    }
}
