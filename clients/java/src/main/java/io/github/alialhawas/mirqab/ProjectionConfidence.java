package io.github.alialhawas.mirqab;

import com.fasterxml.jackson.annotation.JsonCreator;

/** How far a {@link Projection} can be trusted. */
public enum ProjectionConfidence {
    /** The evidence is what the method expects. */
    NORMAL("normal"),
    /** The evidence is thin; {@link Projection#reason()} says why. */
    LOW("low"),
    /** A value this client does not know, written by a newer engine. */
    UNKNOWN("");

    private final String jsonValue;

    ProjectionConfidence(String jsonValue) {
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
    public static ProjectionConfidence fromJson(String value) {
        for (ProjectionConfidence item : values()) {
            if (item != UNKNOWN && item.jsonValue.equals(value)) {
                return item;
            }
        }
        return UNKNOWN;
    }
}
