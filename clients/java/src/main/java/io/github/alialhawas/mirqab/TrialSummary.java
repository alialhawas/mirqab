package io.github.alialhawas.mirqab;

import java.util.List;

/**
 * The staging trial step of a review.
 *
 * @param database the trial database, or {@code null}
 * @param host the trial database host and port, or {@code null}
 * @param role the role used on the trial database, or {@code null}
 * @param tested the number of candidate indexes that were tested
 * @param candidates the number of findings with a candidate index
 * @param statisticsTested the number of statistics candidates that were tested (0 in documents of older engines)
 * @param statistics the number of findings with a statistics candidate (0 in documents of older engines)
 * @param reason why the trial did not run, or {@code null} when it ran
 * @param warnings problems noticed on the trial database
 * @param statisticsDistinct the number of statistics candidates with different SQL (0 in documents of older engines)
 */
public record TrialSummary(
        String database,
        String host,
        String role,
        int tested,
        int candidates,
        int statisticsTested,
        int statistics,
        String reason,
        List<String> warnings,
        int statisticsDistinct) {

    /**
     * Copies the list so it cannot be changed.
     *
     * @param database see {@link #database()}
     * @param host see {@link #host()}
     * @param role see {@link #role()}
     * @param tested see {@link #tested()}
     * @param candidates see {@link #candidates()}
     * @param statisticsTested see {@link #statisticsTested()}
     * @param statistics see {@link #statistics()}
     * @param reason see {@link #reason()}
     * @param warnings see {@link #warnings()}
     * @param statisticsDistinct see {@link #statisticsDistinct()}
     */
    public TrialSummary {
        warnings = Lists.copy(warnings);
    }
}
