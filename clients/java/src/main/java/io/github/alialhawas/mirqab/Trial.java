package io.github.alialhawas.mirqab;

import java.util.List;

/**
 * The result of testing a finding's candidate index on the staging trial database.
 *
 * <p>With {@link TrialStatus#ALREADY_PRESENT} only the {@code *After} numbers are set: they describe the
 * trial database as it is, with its existing index. Numbers that were not measured are {@code null}.
 *
 * @param status the outcome
 * @param sentence the result sentence the reports show
 * @param reason why the trial could not test the index, or {@code null}
 * @param trialRows the table's estimated rows on the trial database
 * @param productionRows the table's estimated rows on the reviewed database
 * @param buildMs the time it took to build the trial index, in milliseconds
 * @param indexBytes the size of the trial index
 * @param blocksBefore blocks read per call without the index
 * @param blocksAfter blocks read per call with the index
 * @param msBefore time per call without the index, in milliseconds
 * @param msAfter time per call with the index, in milliseconds
 * @param costBefore the planner's estimated cost without the index
 * @param costAfter the planner's estimated cost with the index
 * @param timedOutBefore {@code true} when the measurement without the index hit the statement timeout
 * @param timedOutAfter {@code true} when the measurement with the index hit the statement timeout
 * @param existingIndex the equivalent index the trial database already has; set with
 *     {@link TrialStatus#ALREADY_PRESENT}
 * @param existingIndexUsed whether the planner uses {@link #existingIndex()}, or {@code null}
 * @param missingSamples the placeholder numbers ({@code $n}) for which no sample value was found
 * @param unanalyzedTables tables on the trial database that have no planner statistics
 * @param buildWaitS seconds of the build spent waiting for other transactions on the trial database to finish, or
 *     {@code null} when it could not be polled (also in documents of older engines)
 * @param schemaDifference how the trial tables' indexes differ from production's, or {@code null}
 */
public record Trial(
        TrialStatus status,
        String sentence,
        String reason,
        Long trialRows,
        Long productionRows,
        Double buildMs,
        Long indexBytes,
        Double blocksBefore,
        Double blocksAfter,
        Double msBefore,
        Double msAfter,
        Double costBefore,
        Double costAfter,
        boolean timedOutBefore,
        boolean timedOutAfter,
        String existingIndex,
        Boolean existingIndexUsed,
        List<Integer> missingSamples,
        List<String> unanalyzedTables,
        Double buildWaitS,
        SchemaDifference schemaDifference) {

    /**
     * Copies the lists so they cannot be changed.
     *
     * @param status see {@link #status()}
     * @param sentence see {@link #sentence()}
     * @param reason see {@link #reason()}
     * @param trialRows see {@link #trialRows()}
     * @param productionRows see {@link #productionRows()}
     * @param buildMs see {@link #buildMs()}
     * @param indexBytes see {@link #indexBytes()}
     * @param blocksBefore see {@link #blocksBefore()}
     * @param blocksAfter see {@link #blocksAfter()}
     * @param msBefore see {@link #msBefore()}
     * @param msAfter see {@link #msAfter()}
     * @param costBefore see {@link #costBefore()}
     * @param costAfter see {@link #costAfter()}
     * @param timedOutBefore see {@link #timedOutBefore()}
     * @param timedOutAfter see {@link #timedOutAfter()}
     * @param existingIndex see {@link #existingIndex()}
     * @param existingIndexUsed see {@link #existingIndexUsed()}
     * @param missingSamples see {@link #missingSamples()}
     * @param unanalyzedTables see {@link #unanalyzedTables()}
     * @param buildWaitS see {@link #buildWaitS()}
     * @param schemaDifference see {@link #schemaDifference()}
     */
    public Trial {
        missingSamples = Lists.copy(missingSamples);
        unanalyzedTables = Lists.copy(unanalyzedTables);
    }
}
