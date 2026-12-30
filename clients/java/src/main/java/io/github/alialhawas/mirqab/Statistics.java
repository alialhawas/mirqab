package io.github.alialhawas.mirqab;

import java.util.List;

/**
 * Extended statistics (dependencies) for two or more columns the driving scan compares with {@code =}. No write
 * cost; {@code ANALYZE} of the table takes a little longer; other plans on the table may change.
 *
 * @param sql the proposed {@code CREATE STATISTICS} statement
 * @param schema the table's schema
 * @param table the table name
 * @param columns the columns, in the order of the statement's conditions
 * @param estimatedRows the production planner's estimated rows (per loop) for the driving scan, or {@code null}
 * @param otherStatements other reviewed statements on the table whose plans may change
 * @param trial the staging trial result, or {@code null} when not tried
 * @param projection what the statistics are expected to save on production, or {@code null} (also in documents of
 *     older engines)
 */
public record Statistics(
        String sql,
        String schema,
        String table,
        List<String> columns,
        Double estimatedRows,
        int otherStatements,
        StatisticsTrial trial,
        Projection projection) {

    /**
     * Copies the list so it cannot be changed.
     *
     * @param sql see {@link #sql()}
     * @param schema see {@link #schema()}
     * @param table see {@link #table()}
     * @param columns see {@link #columns()}
     * @param estimatedRows see {@link #estimatedRows()}
     * @param otherStatements see {@link #otherStatements()}
     * @param trial see {@link #trial()}
     * @param projection see {@link #projection()}
     */
    public Statistics {
        columns = Lists.copy(columns);
    }
}
