package io.github.alialhawas.mirqab;

import com.fasterxml.jackson.annotation.JsonCreator;

/** Which suggestion a {@link Projection} belongs to. */
public enum ProjectionKind {
    /** The candidate index. */
    INDEX("index"),
    /** The statistics candidate. */
    STATISTICS("statistics"),
    /** A code or schema change Mirqab cannot apply or test. */
    OPTION("option"),
    /** A value this client does not know, written by a newer engine. */
    UNKNOWN("");

    private final String jsonValue;

    ProjectionKind(String jsonValue) {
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
    public static ProjectionKind fromJson(String value) {
        for (ProjectionKind item : values()) {
            if (item != UNKNOWN && item.jsonValue.equals(value)) {
                return item;
            }
        }
        return UNKNOWN;
    }
}
