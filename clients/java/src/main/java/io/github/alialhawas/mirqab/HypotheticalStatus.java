package io.github.alialhawas.mirqab;

import com.fasterxml.jackson.annotation.JsonCreator;

/** What the reviewed database's planner did with a candidate index created as a hypopg hypothetical index. */
public enum HypotheticalStatus {
    /** The plan with the hypothetical index uses it. */
    WOULD_USE("would_use"),
    /** The planner kept a plan without the hypothetical index. */
    WOULD_NOT_USE("would_not_use"),
    /** The planner could not be asked; {@link Hypothetical#reason()} says why. */
    UNTESTED("untested"),
    /** hypopg is not installed, or hypothetical indexes are turned off; {@link Hypothetical#reason()} says which. */
    NOT_RUN("not_run"),
    /** A status this client does not know, written by a newer engine. */
    UNKNOWN("");

    private final String jsonValue;

    HypotheticalStatus(String jsonValue) {
        this.jsonValue = jsonValue;
    }

    /**
     * The value as the engine writes it, for example {@code "would_use"}.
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
    public static HypotheticalStatus fromJson(String value) {
        for (HypotheticalStatus status : values()) {
            if (status != UNKNOWN && status.jsonValue.equals(value)) {
                return status;
            }
        }
        return UNKNOWN;
    }
}
