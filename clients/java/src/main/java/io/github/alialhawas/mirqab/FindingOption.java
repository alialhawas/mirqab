package io.github.alialhawas.mirqab;

/**
 * A suggestion that needs a code or schema change, which Mirqab cannot apply or test.
 *
 * @param text the suggestion
 * @param projection its ceiling: the statement's whole share of database time, or {@code null}
 */
public record FindingOption(String text, Projection projection) {
}
