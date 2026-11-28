package io.github.alialhawas.mirqab;

import com.fasterxml.jackson.annotation.JsonCreator;

/** Why an index estimate is left out of the review's total. */
public enum NotCountedReason {
    /** Staging's planner did not use the index and the production planner gave no answer. */
    STAGING_NOT_USED("staging_not_used"),
    /** Staging used the index and measured at least 10 blocks per call on either side, and blocks did not fall. */
    STAGING_NO_GAIN("staging_no_gain"),
    /** The planner's row estimate for the scan is known to be too low and no dependency-corrected count exists. */
    UNDERESTIMATED_ROWS("underestimated_rows"),
    /** Neither the production planner nor staging tested the index. */
    UNTESTED("untested"),
    /** A value this client does not know, written by a newer engine. */
    UNKNOWN("");

    private final String jsonValue;

    NotCountedReason(String jsonValue) {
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
    public static NotCountedReason fromJson(String value) {
        for (NotCountedReason item : values()) {
            if (item != UNKNOWN && item.jsonValue.equals(value)) {
                return item;
            }
        }
        return UNKNOWN;
    }
}
