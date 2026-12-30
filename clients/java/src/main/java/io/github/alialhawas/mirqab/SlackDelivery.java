package io.github.alialhawas.mirqab;

import java.util.List;

/**
 * What happened when the review was posted to Slack.
 *
 * @param posted {@code true} when the messages were sent
 * @param messages the number of messages sent
 * @param error why posting failed, or {@code null}; the engine exits with code 1 when this is set, and
 *     {@link MirqabClient#run(MirqabOptions)} still returns the review
 * @param channelId the channel id the bot posted the summary to; {@code null} for a webhook, when nothing was posted,
 *     and in documents of older engines
 * @param threadTs the Slack timestamp of the bot's summary, the thread later replies go into; {@code null} for a
 *     webhook, when nothing was posted, and in documents of older engines
 * @param attached the file names attached in the summary's thread, in order (empty in documents of older engines)
 * @param notAttached why the files were not attached, or {@code null} when they were, when nothing was posted, and in
 *     documents of older engines
 */
public record SlackDelivery(
        boolean posted,
        int messages,
        String error,
        String channelId,
        String threadTs,
        List<String> attached,
        String notAttached) {

    /**
     * Copies the list so it cannot be changed.
     *
     * @param posted see {@link #posted()}
     * @param messages see {@link #messages()}
     * @param error see {@link #error()}
     * @param channelId see {@link #channelId()}
     * @param threadTs see {@link #threadTs()}
     * @param attached see {@link #attached()}
     * @param notAttached see {@link #notAttached()}
     */
    public SlackDelivery {
        attached = Lists.copy(attached);
    }

    /**
     * A delivery without a channel, a thread or attached files.
     *
     * @param posted see {@link #posted()}
     * @param messages see {@link #messages()}
     * @param error see {@link #error()}
     */
    public SlackDelivery(boolean posted, int messages, String error) {
        this(posted, messages, error, null, null, List.of(), null);
    }
}
