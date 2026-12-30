package io.github.alialhawas.mirqab;

import com.fasterxml.jackson.annotation.JsonCreator;
import java.util.List;

/**
 * Paired staging measurements and catalog facts for a finding's candidate index. A failed probe can carry only a
 * {@link #reason()}, and can collect catalog facts without completing the comparison: check {@link #pairs()}.
 *
 * @param candidate the proposed index statement, or {@code null}
 * @param table the table, or {@code null}
 * @param role the role that runs the statement, or {@code null}
 * @param queryid the {@code pg_stat_statements} query id, as text, or {@code null}
 * @param reason why the comparison was not completed, or {@code null}
 * @param allVisible the fraction (0 to 1) of the reviewed table's pages that are all-visible, or {@code null}
 * @param writes inserts, non-HOT updates and deletes on the reviewed table, or {@code null}
 * @param runs measured runs per side of each pair, or {@code null}
 * @param overlaps valid indexes that share the candidate's first key
 * @param pairs the measurements per staging key group; empty when the comparison was not completed
 */
public record IndexEvidence(
        String candidate,
        String table,
        String role,
        String queryid,
        String reason,
        Double allVisible,
        Long writes,
        Integer runs,
        List<String> overlaps,
        List<Pair> pairs) {

    /**
     * Copies the lists so they cannot be changed.
     *
     * @param candidate see {@link #candidate()}
     * @param table see {@link #table()}
     * @param role see {@link #role()}
     * @param queryid see {@link #queryid()}
     * @param reason see {@link #reason()}
     * @param allVisible see {@link #allVisible()}
     * @param writes see {@link #writes()}
     * @param runs see {@link #runs()}
     * @param overlaps see {@link #overlaps()}
     * @param pairs see {@link #pairs()}
     */
    public IndexEvidence {
        overlaps = Lists.copy(overlaps);
        pairs = Lists.copy(pairs);
    }

    /**
     * One staging key group measured without and with the candidate index.
     *
     * @param group the key group, by frequency
     * @param before without the index
     * @param after with the index
     */
    public record Pair(Group group, Sample before, Sample after) {
    }

    /**
     * The measurements of one side of a {@link Pair}; medians over the runs.
     *
     * @param rows rows the scan returned
     * @param ms median execution time in milliseconds
     * @param maxMs maximum execution time in milliseconds
     * @param blocks shared blocks hit and read
     * @param reads shared blocks read from outside shared_buffers
     * @param heap heap fetches
     * @param removed rows removed by the filter
     */
    public record Sample(
            double rows, double ms, double maxMs, double blocks, double reads, double heap, double removed) {
    }

    /** A staging key group, by how often its key occurs. */
    public enum Group {
        /** A rare key. */
        SMALL("small"),
        /** The median key. */
        MEDIAN("median"),
        /** The 95th percentile. */
        P95("p95"),
        /** The most frequent key. */
        LARGE("large"),
        /** A group this client does not know, written by a newer engine. */
        UNKNOWN("");

        private final String jsonValue;

        Group(String jsonValue) {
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
        public static Group fromJson(String value) {
            for (Group item : values()) {
                if (item != UNKNOWN && item.jsonValue.equals(value)) {
                    return item;
                }
            }
            return UNKNOWN;
        }
    }
}
