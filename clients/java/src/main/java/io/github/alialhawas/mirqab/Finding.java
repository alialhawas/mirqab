package io.github.alialhawas.mirqab;

import com.fasterxml.jackson.annotation.JsonProperty;
import java.util.List;

/**
 * A slow statement and Mirqab's diagnosis of it.
 *
 * @param rank the position in the review, starting at 1
 * @param label a short name for the statement: its endpoint tag, its leading comment or "KIND on table"
 * @param kind the statement kind: {@code SELECT}, {@code UPDATE}, {@code DELETE}, {@code INSERT}, …
 * @param tables the tables the statement reads or writes
 * @param role the database role that runs the statement
 * @param queryid the {@code pg_stat_statements} query id, as text
 * @param rule the diagnosis code: {@code lock_wait}, {@code repeated_subquery}, {@code seq_scan_big_table},
 *     {@code index_then_filter}, {@code join_then_filter}, {@code sort_before_limit}, {@code high_frequency},
 *     {@code heavy_read} or {@code review_manually}
 * @param headline the diagnosis in a few words
 * @param reason the measured numbers that triggered the diagnosis, in one sentence
 * @param explanation Mirqab's built-in explanation and suggested fix
 * @param sharePct the statement's share (0 to 100) of the reviewed roles' database time
 * @param calls the number of calls in the period
 * @param callsPerDay calls per day
 * @param meanMs mean time per call, in milliseconds
 * @param blocksPerCall shared blocks read per call
 * @param rowsPerCall rows returned or changed per call
 * @param diskShare the fraction (0 to 1) of the time spent reading from disk, or {@code null} when
 *     {@code track_io_timing} is off
 * @param flags extra observations, as sentences
 * @param candidateIndex a {@code CREATE INDEX CONCURRENTLY} statement worth testing, or {@code null}
 * @param planNote how the plan was obtained, or why there is none
 * @param statement the statement text as {@code pg_stat_statements} stores it
 * @param explained the language model's explanation, or {@code null} when none was written
 * @param hypothetical what the reviewed database's planner did with {@link #candidateIndex()} as a hypothetical
 *     index, or {@code null} when the finding has no candidate
 * @param trial the staging trial result for {@link #candidateIndex()}, or {@code null} when not tried
 * @param statistics a {@code CREATE STATISTICS} candidate for the driving scan's columns, or {@code null} (also in
 *     documents of older engines)
 * @param indexProjection what {@link #candidateIndex()} is expected to save on production, or {@code null} (also in
 *     documents of older engines)
 * @param option a suggestion that needs a code or schema change, with its ceiling, or {@code null} (also in
 *     documents of older engines)
 * @param isNew {@code true} when the statement was not among the previous review's findings; {@code null} without a
 *     previous review and in documents of older engines (JSON {@code new})
 */
public record Finding(
        int rank,
        String label,
        String kind,
        List<String> tables,
        String role,
        String queryid,
        String rule,
        String headline,
        String reason,
        String explanation,
        double sharePct,
        long calls,
        double callsPerDay,
        double meanMs,
        double blocksPerCall,
        double rowsPerCall,
        Double diskShare,
        List<String> flags,
        String candidateIndex,
        String planNote,
        String statement,
        Explanation explained,
        Hypothetical hypothetical,
        Trial trial,
        Statistics statistics,
        Projection indexProjection,
        FindingOption option,
        @JsonProperty("new") Boolean isNew) {

    /** Copies the lists so they cannot be changed. */
    public Finding {
        tables = Lists.copy(tables);
        flags = Lists.copy(flags);
    }
}
