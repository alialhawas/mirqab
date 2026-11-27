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

    /** Copies the list so it cannot be changed. */
    public Statistics {
        columns = Lists.copy(columns);
    }
}
