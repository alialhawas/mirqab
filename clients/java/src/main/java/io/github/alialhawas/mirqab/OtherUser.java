package io.github.alialhawas.mirqab;

import java.util.List;

/**
 * A database role that was not reviewed but used a noticeable share of database time.
 *
 * @param role the role name
 * @param sharePct its share (0 to 100) of all database time in the period
 * @param hours its database time in the period, in hours
 * @param slowStatements the number of its statements that would have qualified as findings
 * @param heaviest its heaviest statements
 */
public record OtherUser(String role, double sharePct, double hours, long slowStatements, List<HeavyStatement> heaviest) {

    /**
     * Copies the list so it cannot be changed.
     *
     * @param role see {@link #role()}
     * @param sharePct see {@link #sharePct()}
     * @param hours see {@link #hours()}
     * @param slowStatements see {@link #slowStatements()}
     * @param heaviest see {@link #heaviest()}
     */
    public OtherUser {
        heaviest = Lists.copy(heaviest);
    }

    /**
     * One of another role's heaviest statements.
     *
     * @param statement the statement text
     * @param calls the number of calls in the period
     * @param meanMs mean time per call, in milliseconds
     * @param blocksPerCall shared blocks read per call
     */
    public record HeavyStatement(String statement, long calls, double meanMs, double blocksPerCall) {
    }
}
