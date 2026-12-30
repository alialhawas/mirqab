package io.github.alialhawas.mirqab;

import java.util.Map;

/**
 * The review's expected saving: per finding the largest estimate of its suggestions (they overlap, so they are not
 * added), summed; and separately what the ceilings of suggestions Mirqab cannot estimate could add above that.
 *
 * @param shareSavedPct percent of database time expected to be saved
 * @param hoursPerDaySaved hours of database time expected to be saved per day
 * @param ceilingSharePct percent more that the suggestions Mirqab cannot estimate could save at most
 * @param ceilingHoursPerDay hours per day more that the suggestions Mirqab cannot estimate could save at most
 * @param findingsEstimated findings with an estimate
 * @param findingsWithCeiling findings whose ceiling is above their estimate
 * @param sentence the sentence the report shows, or {@code null}
 * @param notCounted findings whose index estimate is not counted, by {@code not_counted_reason} (empty in documents
 *     of older engines)
 */
public record ProjectionTotal(
        double shareSavedPct,
        double hoursPerDaySaved,
        double ceilingSharePct,
        double ceilingHoursPerDay,
        int findingsEstimated,
        int findingsWithCeiling,
        String sentence,
        Map<String, Integer> notCounted) {

    /**
     * Copies the map so it cannot be changed.
     *
     * @param shareSavedPct see {@link #shareSavedPct()}
     * @param hoursPerDaySaved see {@link #hoursPerDaySaved()}
     * @param ceilingSharePct see {@link #ceilingSharePct()}
     * @param ceilingHoursPerDay see {@link #ceilingHoursPerDay()}
     * @param findingsEstimated see {@link #findingsEstimated()}
     * @param findingsWithCeiling see {@link #findingsWithCeiling()}
     * @param sentence see {@link #sentence()}
     * @param notCounted see {@link #notCounted()}
     */
    public ProjectionTotal {
        notCounted = notCounted == null ? Map.of() : Map.copyOf(notCounted);
    }
}
