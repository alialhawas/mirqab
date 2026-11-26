package io.github.alialhawas.mirqab;

import com.fasterxml.jackson.annotation.JsonCreator;

/** Where the start of the index usage window comes from. */
public enum UsageWindowKind {
    /** Since {@code pg_stat_database.stats_reset}. */
    SINCE_RESET("reset"),
    /** Never reset: at least since the oldest recorded index scan (PostgreSQL 16+). */
    LOWER_BOUND("lower_bound"),
    /** Neither the reset nor a last index scan is known. */
    NOT_KNOWN("unknown"),
    /** A kind this client does not know, written by a newer engine. */
    UNKNOWN("");

    private final String jsonValue;

    UsageWindowKind(String jsonValue) {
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
    public static UsageWindowKind fromJson(String value) {
        for (UsageWindowKind item : values()) {
            if (item != UNKNOWN && item.jsonValue.equals(value)) {
                return item;
            }
        }
        return UNKNOWN;
    }
}
