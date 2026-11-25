package io.github.alialhawas.mirqab;

/**
 * What happened when the review was posted to Slack.
 *
 * @param posted {@code true} when the messages were sent
 * @param messages the number of messages sent
 * @param error why posting failed, or {@code null}; the engine exits with code 1 when this is set, and
 *     {@link MirqabClient#run(MirqabOptions)} still returns the review
 */
public record SlackDelivery(boolean posted, int messages, String error) {
}
