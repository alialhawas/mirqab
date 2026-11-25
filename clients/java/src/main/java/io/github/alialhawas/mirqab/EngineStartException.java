package io.github.alialhawas.mirqab;

/**
 * The engine process could not be started, usually because {@code mirqab} is not installed or not on
 * the {@code PATH}.
 *
 * @serial exclude
 */
public final class EngineStartException extends MirqabException {

    private static final long serialVersionUID = 1L;

    private final String program;

    EngineStartException(String program, Throwable cause) {
        super("Could not start the Mirqab engine '" + program + "': " + cause.getMessage()
                + ". Install it with `uv tool install mirqab` or `pipx install mirqab`, or set "
                + "MirqabOptions command to the full path of the executable (or to [\"uvx\", \"mirqab\"]).", cause);
        this.program = program;
    }

    /**
     * The program that could not be started: the first element of {@link MirqabOptions#command()}.
     *
     * @return the program
     */
    public String program() {
        return program;
    }
}
