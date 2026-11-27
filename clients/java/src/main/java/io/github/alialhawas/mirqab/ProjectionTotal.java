package io.github.alialhawas.mirqab;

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
 */
public record ProjectionTotal(
        double shareSavedPct,
        double hoursPerDaySaved,
        double ceilingSharePct,
        double ceilingHoursPerDay,
        int findingsEstimated,
        int findingsWithCeiling,
        String sentence) {
}
