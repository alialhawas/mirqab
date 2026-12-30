package io.github.alialhawas.mirqab;

import java.util.List;

/**
 * A functional dependency {@code ANALYZE} measured on the trial database.
 *
 * @param columns the columns that fix {@link #column()}
 * @param column the column they fix
 * @param degree the share of rows (0 to 1) where they fix it
 */
public record Dependency(List<String> columns, String column, double degree) {

    /**
     * Copies the list so it cannot be changed.
     *
     * @param columns see {@link #columns()}
     * @param column see {@link #column()}
     * @param degree see {@link #degree()}
     */
    public Dependency {
        columns = Lists.copy(columns);
    }
}
