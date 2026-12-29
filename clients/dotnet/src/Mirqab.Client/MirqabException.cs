namespace Mirqab.Client;

/// <summary>What went wrong when running or reading a Mirqab review.</summary>
public enum MirqabErrorKind
{
    /// <summary>The engine could not be started, usually because it is not installed or not on <c>PATH</c>.</summary>
    EngineNotFound,

    /// <summary>
    /// The engine printed an error document (<c>{"schema": 1, "error": "…"}</c>): the run failed before a review
    /// existed, for example a configuration, connection or read-only check failure.
    /// </summary>
    EngineError,

    /// <summary>The engine exited with a non-zero code without printing a document. See <see cref="MirqabException.StandardErrorTail"/>.</summary>
    EngineFailed,

    /// <summary>The output is not a valid Mirqab document (not JSON, or a required field is missing or has the wrong type).</summary>
    InvalidDocument,

    /// <summary>The document's <c>schema</c> version is not one this library supports.</summary>
    UnsupportedSchema,

    /// <summary>The engine did not finish within <see cref="MirqabOptions.Timeout"/>; its process tree was stopped.</summary>
    TimedOut,
}

/// <summary>
/// A failure to run Mirqab or to read its output. Messages never contain the environment passed to the engine.
/// Cancellation through a <see cref="CancellationToken"/> is reported as <see cref="OperationCanceledException"/>,
/// not as this exception.
/// </summary>
public sealed class MirqabException : Exception
{
    /// <summary>Creates the exception.</summary>
    /// <param name="kind">What went wrong.</param>
    /// <param name="message">The message.</param>
    /// <param name="exitCode">The engine's exit code, when it ran to completion.</param>
    /// <param name="standardErrorTail">The last lines the engine wrote to stderr, when it ran.</param>
    /// <param name="innerException">The underlying exception, if any.</param>
    public MirqabException(
        MirqabErrorKind kind,
        string message,
        int? exitCode = null,
        string? standardErrorTail = null,
        Exception? innerException = null)
        : base(message, innerException)
    {
        Kind = kind;
        ExitCode = exitCode;
        StandardErrorTail = standardErrorTail;
    }

    /// <summary>What went wrong.</summary>
    public MirqabErrorKind Kind { get; }

    /// <summary>The engine's exit code, or <c>null</c> when it did not run to completion or the document was parsed without a run.</summary>
    public int? ExitCode { get; }

    /// <summary>The last lines the engine wrote to stderr, or <c>null</c>. Mirqab masks secrets in its own output.</summary>
    public string? StandardErrorTail { get; }
}
