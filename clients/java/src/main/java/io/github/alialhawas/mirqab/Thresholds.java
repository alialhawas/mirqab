package io.github.alialhawas.mirqab;

/**
 * The limits a statement had to pass to become a finding.
 *
 * @param minCalls the minimum number of calls in the period
 * @param minSharePct the minimum share (0 to 100) of the reviewed roles' database time
 */
public record Thresholds(long minCalls, double minSharePct) {
}
