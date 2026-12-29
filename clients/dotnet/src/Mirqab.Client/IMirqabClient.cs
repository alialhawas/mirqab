namespace Mirqab.Client;

/// <summary>Runs Mirqab reviews. Implemented by <see cref="MirqabClient"/>; mock it in tests.</summary>
public interface IMirqabClient
{
    /// <summary>Runs one review and returns it.</summary>
    /// <param name="options">How to run the engine.</param>
    /// <param name="cancellationToken">Cancels the run and stops the engine's process tree, waiting up to
    /// <see cref="MirqabOptions.StopGracePeriod"/> for it to clean up.</param>
    /// <returns>The review.</returns>
    /// <exception cref="MirqabException">The engine could not be started, failed, timed out or printed an unusable document.</exception>
    /// <exception cref="OperationCanceledException"><paramref name="cancellationToken"/> was cancelled.</exception>
    Task<Review> RunAsync(MirqabOptions options, CancellationToken cancellationToken = default);
}
