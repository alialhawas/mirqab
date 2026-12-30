package io.github.alialhawas.mirqab;

import com.fasterxml.jackson.annotation.JsonCreator;
import java.time.Instant;
import java.util.List;

/**
 * Since the last review: what happened in production to one finding of the previous stored review.
 *
 * @param label the finding's label in the previous review
 * @param queryid the {@code pg_stat_statements} query id, as a string
 * @param previousRank the finding's rank in the previous review
 * @param previousReviewAt when the previous review was made
 * @param status what happened to the finding
 * @param index the equivalent index that now exists and did not at the previous review, with
 *     {@link FollowupStatus#APPLIED}; otherwise {@code null}
 * @param decision the decision recorded with {@code mirqab decide}, or {@code null}
 * @param result how the per-call numbers moved, or {@code null} when the statement no longer runs
 * @param before the previous review's numbers
 * @param after the numbers since {@link #afterSince()}, or {@code null} when the statement no longer runs
 * @param writesSlower {@code true} when the other writes on the indexed table got slower
 * @param readMsSavedPerDay with {@link FollowupStatus#APPLIED} and the statement running: milliseconds per day the
 *     statement's reads saved (negative when it got slower); otherwise {@code null}
 * @param writeMsAddedPerDay with {@link FollowupStatus#APPLIED}: milliseconds per day the other writes on the table
 *     added, at the earlier call rates; {@code null} when no other write ran in both periods
 * @param revertSql the {@code DROP INDEX CONCURRENTLY} statement suggested when an applied index made the statement
 *     worse, or slowed the writes by more time per day than the reads saved; otherwise {@code null}. Mirqab never runs
 *     it
 * @param notes remarks, for example that an equivalent index already existed at the previous review
 * @param currentRank the statement's rank in this review; {@code null} when it is no longer among the findings, and
 *     in documents of older engines
 * @param afterSince start of the window {@link #after()} covers: the end of the previous review's period when a
 *     snapshot from then counts from the same reset, else the start of this period; {@code null} in documents of
 *     older engines
 */
public record Followup(
        String label,
        String queryid,
        int previousRank,
        Instant previousReviewAt,
        FollowupStatus status,
        String index,
        Decision decision,
        Result result,
        PerCall before,
        PerCall after,
        boolean writesSlower,
        Double readMsSavedPerDay,
        Double writeMsAddedPerDay,
        String revertSql,
        List<String> notes,
        Integer currentRank,
        Instant afterSince) {

    /**
     * Copies the list so it cannot be changed.
     *
     * @param label see {@link #label()}
     * @param queryid see {@link #queryid()}
     * @param previousRank see {@link #previousRank()}
     * @param previousReviewAt see {@link #previousReviewAt()}
     * @param status see {@link #status()}
     * @param index see {@link #index()}
     * @param decision see {@link #decision()}
     * @param result see {@link #result()}
     * @param before see {@link #before()}
     * @param after see {@link #after()}
     * @param writesSlower see {@link #writesSlower()}
     * @param readMsSavedPerDay see {@link #readMsSavedPerDay()}
     * @param writeMsAddedPerDay see {@link #writeMsAddedPerDay()}
     * @param revertSql see {@link #revertSql()}
     * @param notes see {@link #notes()}
     * @param currentRank see {@link #currentRank()}
     * @param afterSince see {@link #afterSince()}
     */
    public Followup {
        notes = Lists.copy(notes);
    }

    /**
     * {@code true} when Mirqab suggests dropping the applied index again.
     *
     * @return whether {@link #revertSql()} is set
     */
    public boolean revertSuggested() {
        return revertSql != null;
    }

    /**
     * A decision recorded with {@code mirqab decide}.
     *
     * @param kind declined, or a pull request in progress
     * @param reason the reason, with {@link DecisionKind#DECLINED}
     * @param prUrl the pull request, with {@link DecisionKind#PR}
     * @param decidedAt when it was recorded, or {@code null} (also in documents of older engines)
     */
    public record Decision(DecisionKind kind, String reason, String prUrl, Instant decidedAt) {

        /**
         * A decision without the time it was recorded.
         *
         * @param kind see {@link #kind()}
         * @param reason see {@link #reason()}
         * @param prUrl see {@link #prUrl()}
         */
        public Decision(DecisionKind kind, String reason, String prUrl) {
            this(kind, reason, prUrl, null);
        }
    }

    /**
     * Per-call numbers of the statement in one period.
     *
     * @param meanMs mean time per call in milliseconds
     * @param blocksPerCall shared blocks read per call
     */
    public record PerCall(double meanMs, double blocksPerCall) {
    }

    /** The kind of a recorded decision. */
    public enum DecisionKind {
        /** It will not be changed. */
        DECLINED("declined"),
        /** A pull request makes the change. */
        PR("pr"),
        /** A kind this client does not know, written by a newer engine. */
        UNKNOWN("");

        private final String jsonValue;

        DecisionKind(String jsonValue) {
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
         * Maps an engine value to a kind.
         *
         * @param value the JSON value
         * @return the matching kind, or {@link #UNKNOWN}
         */
        @JsonCreator
        public static DecisionKind fromJson(String value) {
            for (DecisionKind kind : values()) {
                if (kind != UNKNOWN && kind.jsonValue.equals(value)) {
                    return kind;
                }
            }
            return UNKNOWN;
        }
    }

    /** How the statement's per-call numbers moved between the previous review's period and this one. */
    public enum Result {
        /** Blocks or time per call fell by at least half, and neither rose by a quarter. */
        IMPROVED("improved"),
        /**
         * Blocks or time per call rose by at least a quarter and by a minimum amount, and the other did not fall by a
         * quarter.
         */
        WORSE("worse"),
        /** One of blocks or time per call got worse while the other fell by at least a quarter. */
        MIXED("mixed"),
        /** This period has less than three days of data for the statement, so the numbers are not judged. */
        TOO_EARLY("too_early"),
        /** Neither. */
        NO_CLEAR_CHANGE("no_clear_change"),
        /** A result this client does not know, written by a newer engine. */
        UNKNOWN("");

        private final String jsonValue;

        Result(String jsonValue) {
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
         * Maps an engine value to a result.
         *
         * @param value the JSON value
         * @return the matching result, or {@link #UNKNOWN}
         */
        @JsonCreator
        public static Result fromJson(String value) {
            for (Result result : values()) {
                if (result != UNKNOWN && result.jsonValue.equals(value)) {
                    return result;
                }
            }
            return UNKNOWN;
        }
    }
}
