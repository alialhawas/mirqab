package io.github.alialhawas.mirqab;

/**
 * Set on a finding whose fix is rewriting the statement; check a rewrite with {@code mirqab compare}.
 *
 * @param reason {@code repeated_lookup} or {@code start_from_filtered_table}; a newer engine may add codes
 * @param detail what to rewrite, as a sentence
 */
public record Rewrite(String reason, String detail) {
}
