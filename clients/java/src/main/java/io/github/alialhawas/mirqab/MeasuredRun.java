package io.github.alialhawas.mirqab;

import com.fasterxml.jackson.annotation.JsonCreator;
import com.fasterxml.jackson.annotation.JsonProperty;
import java.util.List;

/**
 * One {@code EXPLAIN (ANALYZE, BUFFERS)} of a finding's statement on the reviewed database, with parameter values
 * sampled from its statistics. One run, not the statement's average.
 *
 * @param status the outcome
 * @param reason why the run was skipped or failed, or {@code null}
 * @param sampleValues where the parameter values came from, or {@code null}; the values themselves are never exported
 * @param ms execution time in milliseconds, or {@code null}
 * @param blocks shared blocks hit and read, or {@code null} when the plan carries no buffer counts
 * @param blocksRead shared blocks read from outside shared_buffers, or {@code null}
 * @param ioMs milliseconds spent reading, or {@code null} when {@code track_io_timing} is off
 * @param rows rows the statement returned, or {@code null}
 * @param tempBlocks temporary blocks read and written, or {@code null}
 * @param topNode the top node of the plan, or {@code null}
 * @param nodes the plan nodes that read the most blocks
 * @param observations what stood out in the measured plan
 * @param disagreements where the measured plan reads a table differently from the plan the finding was diagnosed from
 * @param ruleSupported {@code false} when the finding's {@link Finding#rule()} reads an access path and the measured
 *     plan reads the diagnosed table another way; {@code null} for rules that do not depend on the access path
 * @param candidateSupported {@code false} when {@link Finding#candidateIndex()} rests on an access path the measured
 *     plan does not use; {@code null} without a candidate or for a rule that does not depend on the access path
 * @param summary the result in one line, or {@code null}
 * @param caveat what limits the result, for example values that are not typical, or {@code null}
 */
public record MeasuredRun(
        Status status,
        String reason,
        String sampleValues,
        Double ms,
        Double blocks,
        Double blocksRead,
        Double ioMs,
        Double rows,
        Double tempBlocks,
        String topNode,
        List<Node> nodes,
        List<Observation> observations,
        List<Disagreement> disagreements,
        Boolean ruleSupported,
        Boolean candidateSupported,
        String summary,
        String caveat) {

    /**
     * Copies the lists so they cannot be changed.
     *
     * @param status see {@link #status()}
     * @param reason see {@link #reason()}
     * @param sampleValues see {@link #sampleValues()}
     * @param ms see {@link #ms()}
     * @param blocks see {@link #blocks()}
     * @param blocksRead see {@link #blocksRead()}
     * @param ioMs see {@link #ioMs()}
     * @param rows see {@link #rows()}
     * @param tempBlocks see {@link #tempBlocks()}
     * @param topNode see {@link #topNode()}
     * @param nodes see {@link #nodes()}
     * @param observations see {@link #observations()}
     * @param disagreements see {@link #disagreements()}
     * @param ruleSupported see {@link #ruleSupported()}
     * @param candidateSupported see {@link #candidateSupported()}
     * @param summary see {@link #summary()}
     * @param caveat see {@link #caveat()}
     */
    public MeasuredRun {
        nodes = Lists.copy(nodes);
        observations = Lists.copy(observations);
        disagreements = Lists.copy(disagreements);
    }

    /**
     * One node of the measured plan.
     *
     * @param node the node type, for example {@code Seq Scan}
     * @param relation the table it reads, or {@code null}
     * @param index the index it uses, or {@code null}
     * @param relationship {@code InitPlan} or {@code SubPlan} when the node heads one, or {@code null}
     * @param loops how often the node ran
     * @param rowsPerLoop rows returned per loop
     * @param rows rows returned over all loops
     * @param rowsRemovedByFilter rows its filter removed, or {@code null}
     * @param heapFetches heap fetches of an index-only scan, or {@code null}
     * @param blocks the node's own blocks over all loops, without its children's
     * @param blocksPerLoop the node's own blocks per loop
     * @param sharePct the node's share (0 to 100) of the run's blocks
     */
    public record Node(
            String node,
            String relation,
            String index,
            String relationship,
            double loops,
            double rowsPerLoop,
            double rows,
            Double rowsRemovedByFilter,
            Double heapFetches,
            double blocks,
            double blocksPerLoop,
            double sharePct) {
    }

    /**
     * Something that stood out in the measured plan.
     *
     * @param kind {@code repeated_probe}, {@code filter_after_read}, {@code spill}, {@code heap_fetches} or
     *     {@code disk_bound}; a newer engine may add kinds
     * @param sentence the observation as a sentence
     * @param shortSentence the short form of {@link #sentence()} (JSON {@code short})
     */
    public record Observation(String kind, String sentence, @JsonProperty("short") String shortSentence) {
    }

    /**
     * A table the measured plan reads differently from the plan the finding was diagnosed from.
     *
     * @param table the table, or {@code null}
     * @param planned how the diagnosed plan reads it
     * @param measured how the measured plan reads it
     * @param sentence the sentence the reports show
     */
    public record Disagreement(String table, String planned, String measured, String sentence) {
    }

    /** The outcome of a measured run. */
    public enum Status {
        /** The statement ran. */
        MEASURED("measured"),
        /** The statement was not run; {@link MeasuredRun#reason()} says why. */
        SKIPPED("skipped"),
        /** The run failed; {@link MeasuredRun#reason()} says why. */
        FAILED("failed"),
        /** A status this client does not know, written by a newer engine. */
        UNKNOWN("");

        private final String jsonValue;

        Status(String jsonValue) {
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
        public static Status fromJson(String value) {
            for (Status item : values()) {
                if (item != UNKNOWN && item.jsonValue.equals(value)) {
                    return item;
                }
            }
            return UNKNOWN;
        }
    }
}
