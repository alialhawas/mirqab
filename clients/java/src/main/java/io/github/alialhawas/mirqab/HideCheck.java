package io.github.alialhawas.mirqab;

import java.util.List;

/**
 * What the reviewed database's own planner does without a duplicate or unused index, hidden with
 * {@code hypopg_hide_index} in Mirqab's session for plain {@code EXPLAIN} only. Costs are the planner's estimates;
 * nothing was executed or dropped.
 *
 * @param status the outcome
 * @param reason why the index is not used, or why it was not checked, or {@code null}
 * @param statements the statements whose plan used the index, planned again while it was hidden
 */
public record HideCheck(HideCheckStatus status, String reason, List<Statement> statements) {

    /**
     * Copies the list so it cannot be changed.
     *
     * @param status see {@link #status()}
     * @param reason see {@link #reason()}
     * @param statements see {@link #statements()}
     */
    public HideCheck {
        statements = Lists.copy(statements);
    }

    /**
     * One statement planned again while the index was hidden.
     *
     * @param queryid the {@code pg_stat_statements} query id, as a string
     * @param rolname the role that ran it
     * @param label a short name for the statement
     * @param outcome {@code switches}, {@code slower}, {@code seq_scan}, {@code unproven} (through Metabase the plan
     *     ran in another session) or {@code untested}; a newer engine may add values
     * @param usesAfter the index the plan uses instead, or {@code null}
     * @param nodeAfter the plan node that reads the table instead, or {@code null}
     * @param costBefore the estimated total cost with the index, or {@code null}
     * @param costAfter the estimated total cost without it, or {@code null}
     * @param reason why the statement could not be checked, or {@code null}
     */
    public record Statement(
            String queryid,
            String rolname,
            String label,
            String outcome,
            String usesAfter,
            String nodeAfter,
            Double costBefore,
            Double costAfter,
            String reason) {
    }
}
