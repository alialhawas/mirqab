package io.github.alialhawas.mirqab;

import com.fasterxml.jackson.annotation.JsonCreator;

/** The outcome of testing a candidate index on the staging trial database. */
public enum TrialStatus {
    /** The planner uses the index and the measured cost falls clearly. */
    CONFIRMED("confirmed"),
    /** The planner uses the index, but the gain is small, absent, or the statement was already cheap. */
    USED_SMALL_GAIN("used_small_gain"),
    /** The planner does not use the index. */
    NOT_USED("not_used"),
    /** The trial database already has an equivalent index, so none was built. */
    ALREADY_PRESENT("already_present"),
    /** The index could not be tested; {@link Trial#reason()} says why. */
    UNTESTED("untested"),
    /** A status this client does not know, written by a newer engine. */
    UNKNOWN("");

    private final String jsonValue;

    TrialStatus(String jsonValue) {
        this.jsonValue = jsonValue;
    }

    /**
     * The value as the engine writes it, for example {@code "used_small_gain"}.
     *
     * @return the JSON value, or an empty string for {@link #UNKNOWN}
     */
    public String jsonValue() {
        return jsonValue;
    }

    /**
     * Maps an engine value to a status.
     *
     * @param value the JSON value
     * @return the matching status, or {@link #UNKNOWN} when the value is not known to this client
     */
    @JsonCreator
    public static TrialStatus fromJson(String value) {
        for (TrialStatus status : values()) {
            if (status != UNKNOWN && status.jsonValue.equals(value)) {
                return status;
            }
        }
        return UNKNOWN;
    }
}
