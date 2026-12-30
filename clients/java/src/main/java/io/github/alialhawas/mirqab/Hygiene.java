package io.github.alialhawas.mirqab;

import java.time.Instant;
import java.util.List;

/**
 * Index clean-up suggestions. Sizes are in bytes and scan counts come from {@code pg_stat_user_indexes}.
 *
 * @param usageWindow how long the index usage counters cover, or {@code null} (older engines)
 * @param unused indexes that are rarely or never scanned
 * @param duplicates indexes another index already covers
 * @param invalid indexes left invalid, usually by a failed {@code CREATE INDEX CONCURRENTLY}
 * @param fkMissing foreign keys without an index on their columns
 */
public record Hygiene(
        UsageWindow usageWindow,
        List<UnusedIndex> unused,
        List<DuplicateIndex> duplicates,
        List<InvalidIndex> invalid,
        List<UnindexedForeignKey> fkMissing) {

    /**
     * Copies the lists so they cannot be changed.
     *
     * @param usageWindow see {@link #usageWindow()}
     * @param unused see {@link #unused()}
     * @param duplicates see {@link #duplicates()}
     * @param invalid see {@link #invalid()}
     * @param fkMissing see {@link #fkMissing()}
     */
    public Hygiene {
        unused = Lists.copy(unused);
        duplicates = Lists.copy(duplicates);
        invalid = Lists.copy(invalid);
        fkMissing = Lists.copy(fkMissing);
    }

    /**
     * An index that is rarely or never scanned.
     *
     * @param index the index name
     * @param table the table name
     * @param schema the schema name
     * @param bytes the index size
     * @param scans the number of index scans
     * @param lastScan the last scan, or {@code null} when never scanned or not tracked (PostgreSQL before 16)
     * @param tableWrites rows inserted, updated and deleted on the table, each of which maintains the index
     * @param hideCheck what the production planner does with the index hidden, or {@code null} (older engines)
     */
    public record UnusedIndex(
            String index, String table, String schema, long bytes, long scans, Instant lastScan, long tableWrites,
            HideCheck hideCheck) {
    }

    /**
     * An index that another index already covers.
     *
     * @param index the redundant index
     * @param table the table name
     * @param schema the schema name
     * @param bytes the redundant index's size
     * @param scans the number of scans of the redundant index
     * @param coveredBy the index that covers it
     * @param hideCheck what the production planner does with the index hidden, or {@code null} (older engines)
     */
    public record DuplicateIndex(
            String index, String table, String schema, long bytes, long scans, String coveredBy, HideCheck hideCheck) {
    }

    /**
     * An index marked invalid.
     *
     * @param index the index name
     * @param table the table name
     * @param schema the schema name
     * @param bytes the index size
     */
    public record InvalidIndex(String index, String table, String schema, long bytes) {
    }

    /**
     * A foreign key whose columns have no index.
     *
     * @param constraint the constraint name
     * @param table the referencing table
     * @param schema the referencing table's schema
     * @param columns the referencing columns
     * @param referencedTable the referenced table, quoted as PostgreSQL prints it
     * @param tableRows the referencing table's estimated rows
     */
    public record UnindexedForeignKey(
            String constraint, String table, String schema, List<String> columns, String referencedTable,
            long tableRows) {

        /**
         * Copies the list so it cannot be changed.
         *
         * @param constraint see {@link #constraint()}
         * @param table see {@link #table()}
         * @param schema see {@link #schema()}
         * @param columns see {@link #columns()}
         * @param referencedTable see {@link #referencedTable()}
         * @param tableRows see {@link #tableRows()}
         */
        public UnindexedForeignKey {
            columns = Lists.copy(columns);
        }
    }
}
