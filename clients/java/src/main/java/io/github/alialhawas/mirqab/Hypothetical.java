package io.github.alialhawas.mirqab;

/**
 * What the reviewed database's own planner did with a finding's candidate index, created as a hypopg hypothetical
 * index. Costs are the planner's estimates in its own units; nothing was executed.
 *
 * @param status the outcome
 * @param reason why the planner was not asked ({@link HypotheticalStatus#UNTESTED},
 *     {@link HypotheticalStatus#NOT_RUN}), or {@code null}
 * @param costBefore the planner's estimated total cost without the index, or {@code null}
 * @param costAfter the planner's estimated total cost with the hypothetical index, or {@code null}
 * @param indexBytes hypopg's estimate of the index size, or {@code null}
 * @param planNode the plan node that uses the index, or that reads the table, or {@code null}
 */
public record Hypothetical(
        HypotheticalStatus status,
        String reason,
        Double costBefore,
        Double costAfter,
        Long indexBytes,
        String planNode) {
}
