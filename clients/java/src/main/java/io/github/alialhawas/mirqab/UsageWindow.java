package io.github.alialhawas.mirqab;

import java.time.Instant;

/**
 * How long the index usage counters ({@code pg_stat_user_indexes}) cover, independent of the statement period.
 *
 * @param kind where the start comes from
 * @param since the start of the window, or {@code null} when unknown
 * @param days the length in days, or {@code null} when unknown
 * @param sentence the sentence the reports show
 */
public record UsageWindow(UsageWindowKind kind, Instant since, Double days, String sentence) {
}
