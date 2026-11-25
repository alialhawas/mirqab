package io.github.alialhawas.mirqab;

import java.time.Instant;

/**
 * The time window a review covers.
 *
 * @param start the start of the window
 * @param end the end of the window
 * @param days the window's length in days
 * @param firstRun {@code true} when there was no earlier snapshot, so the figures cover the time since
 *     the statistics were last reset
 */
public record Period(Instant start, Instant end, double days, boolean firstRun) {
}
