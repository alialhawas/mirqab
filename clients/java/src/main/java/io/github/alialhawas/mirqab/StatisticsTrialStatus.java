package io.github.alialhawas.mirqab;

import com.fasterxml.jackson.annotation.JsonCreator;

/** The outcome of testing a statistics candidate on the staging trial database. */
public enum StatisticsTrialStatus {
    /** The plan changes and blocks per call fall by at least half. */
    CONFIRMED("confirmed"),
    /** The plan changes, but blocks per call fall by less, stay or rise. */
    SMALL_GAIN("small_gain"),
    /** The trial database misestimates the scan and the planner still keeps its plan. */
    PLAN_UNCHANGED("plan_unchanged"),
    /**
     * The plan is unchanged and the trial database already estimates the scan well, so the trial cannot show whether
     * the statistics help.
     */
    NOT_REPRODUCED("not_reproduced"),
    /** The candidate could not be tested; {@link StatisticsTrial#reason()} says why. */
    UNTESTED("untested"),
    /** A status this client does not know, written by a newer engine. */
    UNKNOWN("");

    private final String jsonValue;

    StatisticsTrialStatus(String jsonValue) {
        this.jsonValue = jsonValue;
    }

    /**
     * The value as the engine writes it.
     *
     * @return the JSON value, or an empty string for {@link #UNKNOWN}
     */
    public String jsonValue() {
        return jsonValue;
    }

    /**
     * Maps an engine value to a constant.
     *
     * @param value the JSON value
     * @return the matching constant, or {@link #UNKNOWN} when the value is not known to this client
     */
    @JsonCreator
    public static StatisticsTrialStatus fromJson(String value) {
        for (StatisticsTrialStatus item : values()) {
            if (item != UNKNOWN && item.jsonValue.equals(value)) {
                return item;
            }
        }
        return UNKNOWN;
    }
}
