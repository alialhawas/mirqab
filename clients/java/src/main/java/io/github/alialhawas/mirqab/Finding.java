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
 * @param rewrite set when the fix is rewriting the statement rather than adding an index, or {@code null} (also in
 *     documents of older engines)
 * @param measured one measured run of the statement on the reviewed database, or {@code null} when measuring is off
 *     or did not select the finding (also in documents of older engines); check
 *     {@link MeasuredRun#candidateSupported()} before proposing {@link #candidateIndex()}
 * @param decision the decision recorded for the statement with {@code mirqab decide}, or {@code null} (also in
 *     documents of older engines)
 * @param attempts automatic attempts recorded with {@code mirqab attempt} that opened no pull request, oldest first
 *     (empty in documents of older engines)
 * @param indexEvidence paired staging measurements for {@link #candidateIndex()}, or {@code null} when the extra
 *     probe is off or was skipped (also in documents of older engines)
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
        @JsonProperty("new") Boolean isNew,
        Rewrite rewrite,
        MeasuredRun measured,
        Followup.Decision decision,
        List<Attempt> attempts,
        IndexEvidence indexEvidence) {

    /**
     * Copies the lists so they cannot be changed.
     *
     * @param rank see {@link #rank()}
     * @param label see {@link #label()}
     * @param kind see {@link #kind()}
     * @param tables see {@link #tables()}
     * @param role see {@link #role()}
     * @param queryid see {@link #queryid()}
     * @param rule see {@link #rule()}
     * @param headline see {@link #headline()}
     * @param reason see {@link #reason()}
     * @param explanation see {@link #explanation()}
     * @param sharePct see {@link #sharePct()}
     * @param calls see {@link #calls()}
     * @param callsPerDay see {@link #callsPerDay()}
     * @param meanMs see {@link #meanMs()}
     * @param blocksPerCall see {@link #blocksPerCall()}
     * @param rowsPerCall see {@link #rowsPerCall()}
     * @param diskShare see {@link #diskShare()}
     * @param flags see {@link #flags()}
     * @param candidateIndex see {@link #candidateIndex()}
     * @param planNote see {@link #planNote()}
     * @param statement see {@link #statement()}
     * @param explained see {@link #explained()}
     * @param hypothetical see {@link #hypothetical()}
     * @param trial see {@link #trial()}
     * @param statistics see {@link #statistics()}
     * @param indexProjection see {@link #indexProjection()}
     * @param option see {@link #option()}
     * @param isNew see {@link #isNew()}
     * @param rewrite see {@link #rewrite()}
     * @param measured see {@link #measured()}
     * @param decision see {@link #decision()}
     * @param attempts see {@link #attempts()}
     * @param indexEvidence see {@link #indexEvidence()}
     */
    public Finding {
        tables = Lists.copy(tables);
        flags = Lists.copy(flags);
        attempts = Lists.copy(attempts);
    }

    /**
     * A finding without a rewrite, a measured run, a decision, attempts or index evidence.
     *
     * @param rank see {@link #rank()}
     * @param label see {@link #label()}
     * @param kind see {@link #kind()}
     * @param tables see {@link #tables()}
     * @param role see {@link #role()}
     * @param queryid see {@link #queryid()}
     * @param rule see {@link #rule()}
     * @param headline see {@link #headline()}
     * @param reason see {@link #reason()}
     * @param explanation see {@link #explanation()}
     * @param sharePct see {@link #sharePct()}
     * @param calls see {@link #calls()}
     * @param callsPerDay see {@link #callsPerDay()}
     * @param meanMs see {@link #meanMs()}
     * @param blocksPerCall see {@link #blocksPerCall()}
     * @param rowsPerCall see {@link #rowsPerCall()}
     * @param diskShare see {@link #diskShare()}
     * @param flags see {@link #flags()}
     * @param candidateIndex see {@link #candidateIndex()}
     * @param planNote see {@link #planNote()}
     * @param statement see {@link #statement()}
     * @param explained see {@link #explained()}
     * @param hypothetical see {@link #hypothetical()}
     * @param trial see {@link #trial()}
     * @param statistics see {@link #statistics()}
     * @param indexProjection see {@link #indexProjection()}
     * @param option see {@link #option()}
     * @param isNew see {@link #isNew()}
     */
    public Finding(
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
            Boolean isNew) {
        this(rank, label, kind, tables, role, queryid, rule, headline, reason, explanation, sharePct, calls,
                callsPerDay, meanMs, blocksPerCall, rowsPerCall, diskShare, flags, candidateIndex, planNote,
                statement, explained, hypothetical, trial, statistics, indexProjection, option, isNew, null, null,
                null, List.of(), null);
    }
}
