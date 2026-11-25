package io.github.alialhawas.mirqab;

import com.fasterxml.jackson.annotation.JsonCreator;

/** What happened to a finding of the previous review. */
public enum FollowupStatus {
    /**
     * An index equivalent to the candidate exists now and did not at the previous review; {@link Followup#index()}
     * names it.
     */
    APPLIED("applied"),
    /** A decision recorded with {@code mirqab decide --declined} says it will not be changed. */
    DECLINED("declined"),
    /** A decision recorded with {@code mirqab decide --pr} names a pull request, and the index is not there yet. */
    IN_PROGRESS("in_progress"),
    /** The statement no longer runs; its replacement cannot be matched automatically. */
    STOPPED("stopped"),
    /** None of the above. */
    OPEN("open"),
    /** A status this client does not know, written by a newer engine. */
    UNKNOWN("");

    private final String jsonValue;

    FollowupStatus(String jsonValue) {
        this.jsonValue = jsonValue;
    }

    /**
     * The value as the engine writes it, for example {@code "in_progress"}.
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
    public static FollowupStatus fromJson(String value) {
        for (FollowupStatus status : values()) {
            if (status != UNKNOWN && status.jsonValue.equals(value)) {
                return status;
            }
        }
        return UNKNOWN;
    }
}
