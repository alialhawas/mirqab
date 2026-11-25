package io.github.alialhawas.mirqab;

/**
 * A statement that was significant in the previous reading and has stopped running.
 *
 * @param label the statement's label
 * @param sharePct its share (0 to 100) of the reviewed roles' database time in the previous reading
 * @param callsPerDay its calls per day in the previous reading
 * @param expectedCalls the calls expected since then at that rate
 */
public record InactiveStatement(String label, double sharePct, double callsPerDay, double expectedCalls) {
}
