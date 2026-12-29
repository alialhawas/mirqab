package io.github.alialhawas.mirqab;

import java.time.Instant;

/**
 * An automatic attempt at a finding that opened no pull request, recorded with {@code mirqab attempt}.
 *
 * @param by the short name of the service that tried, such as {@code index} or {@code rewrite}
 * @param reason why it opened no pull request
 * @param attemptedAt when it was recorded, or {@code null}
 */
public record Attempt(String by, String reason, Instant attemptedAt) {
}
