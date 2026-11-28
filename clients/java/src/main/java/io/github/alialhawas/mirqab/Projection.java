package io.github.alialhawas.mirqab;

/**
 * What one suggestion is expected to save on production: an estimate, or with {@link #ceiling()} an upper bound
 * (the statement's share of database time). Numbers that do not apply to the kind are {@code null}.
 *
 * @param kind which suggestion it belongs to
 * @param shareSavedPct percent of database time saved, between 0 and the finding's {@link Finding#sharePct()}
 * @param hoursPerDaySaved hours of database time saved per day
 * @param ceiling {@code true} when {@link #shareSavedPct()} is the most it can save, not an estimate
 * @param basis the evidence: {@code production planner + staging calibration}, {@code production planner only},
 *     {@code production statistics + staging calibration}, {@code production statistics only},
 *     {@code production planner} (it would not use the index), {@code staging dependencies + production statistics}
 *     or {@code statement share}; an index estimate that has rows adds which: {@code ; rows: production planner},
 *     {@code ; rows: production statistics} or {@code ; rows: production statistics corrected by staging
 *     dependencies}
 * @param confidence how far the estimate can be trusted; {@link #reason()} says why when it is low
 * @param blocksPerCallBefore index: the finding's blocks per call today
 * @param blocksPerCallAfter index: rows read through the index times blocks per row, plus the descent of the tree
 * @param blocksPerRow index: blocks read per row, from the staging trial or a default
 * @param rowsEstimateBefore statistics: the production planner's estimate for the driving scan today
 * @param rowsEstimateAfter index: rows read through the index per call; statistics: the production planner's
 *     estimate with the statistics
 * @param reason what the projection rests on and what it assumes, or {@code null}
 * @param counted {@code false} for an index estimate left out of the review's total, for
 *     {@link #notCountedReason()}; always {@code true} for statistics and options
 * @param sentence the sentence the reports show after "Expected on production:"
 * @param notCountedReason why an index estimate is not counted; {@code null} when it is, and in documents of older
 *     engines. With {@link NotCountedReason#UNDERESTIMATED_ROWS} the blocks per call after lie between
 *     {@link #blocksPerCallAfter()} and {@link #blocksPerCallBefore()}
 */
public record Projection(
        ProjectionKind kind,
        double shareSavedPct,
        double hoursPerDaySaved,
        boolean ceiling,
        String basis,
        ProjectionConfidence confidence,
        Double blocksPerCallBefore,
        Double blocksPerCallAfter,
        Double blocksPerRow,
        Double rowsEstimateBefore,
        Double rowsEstimateAfter,
        String reason,
        boolean counted,
        String sentence,
        NotCountedReason notCountedReason) {
}
