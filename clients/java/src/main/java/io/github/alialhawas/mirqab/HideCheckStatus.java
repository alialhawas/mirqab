package io.github.alialhawas.mirqab;

import com.fasterxml.jackson.annotation.JsonCreator;

/** What the reviewed database's planner does without a drop candidate, hidden with hypopg. */
public enum HideCheckStatus {
    /** Every busiest statement that used the index switches to another plan without its cost more than doubling. */
    SAFE_TO_DROP("safe_to_drop"),
    /** A statement falls back to a Seq Scan or its estimated cost more than doubles. */
    KEEP("keep"),
    /** None of the busiest statements on the table use the index; {@link HideCheck#reason()} says so. */
    NOT_USED("not_used"),
    /** The planner could not be asked; {@link HideCheck#reason()} says why. */
    UNTESTED("untested"),
    /** hypopg is missing, older than 1.4.0, or turned off; {@link HideCheck#reason()} says which. */
    NOT_RUN("not_run"),
    /** A status this client does not know, written by a newer engine. */
    UNKNOWN("");

    private final String jsonValue;

    HideCheckStatus(String jsonValue) {
        this.jsonValue = jsonValue;
    }

    /**
     * The value as the engine writes it, for example {@code "safe_to_drop"}.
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
    public static HideCheckStatus fromJson(String value) {
        for (HideCheckStatus status : values()) {
            if (status != UNKNOWN && status.jsonValue.equals(value)) {
                return status;
            }
        }
        return UNKNOWN;
    }
}
