package io.github.alialhawas.mirqab;

import java.util.List;

/**
 * A statistics candidate measured on the staging trial database: the driving scan's estimated and actual rows per
 * loop, and the statement's blocks and time per call, before and after the trial statistics object and
 * {@code ANALYZE}. Numbers that were not measured are {@code null}.
 *
 * @param status the outcome
 * @param sentence the result sentence the reports show
 * @param reason why the candidate could not be tested, or {@code null}
 * @param estimateBefore the planner's estimated rows without the statistics
 * @param estimateAfter the planner's estimated rows with the statistics
 * @param actualBefore actual rows per loop without the statistics
 * @param actualAfter actual rows per loop with the statistics
 * @param planChanged whether the plan changed, or {@code null} when not measured
 * @param blocksBefore blocks read per call without the statistics
 * @param blocksAfter blocks read per call with the statistics
 * @param msBefore time per call without the statistics, in milliseconds
 * @param msAfter time per call with the statistics, in milliseconds
 * @param timedOutBefore {@code true} when the measurement without the statistics hit the statement timeout
 * @param timedOutAfter {@code true} when the measurement with the statistics hit the statement timeout
 * @param trialRows the table's estimated rows on the trial database
 * @param productionRows the table's estimated rows on the reviewed database
 * @param missingSamples the placeholder numbers ({@code $n}) for which no sample value was found
 * @param dependencies the functional dependencies {@code ANALYZE} measured on the trial database (empty in documents
 *     of older engines)
 * @param unanalyzedTables tables on the trial database that have no planner statistics (empty in documents of older
 *     engines)
 * @param schemaDifference how the trial tables' indexes differ from production's, or {@code null}
 */
public record StatisticsTrial(
        StatisticsTrialStatus status,
        String sentence,
        String reason,
        Double estimateBefore,
        Double estimateAfter,
        Double actualBefore,
        Double actualAfter,
        Boolean planChanged,
        Double blocksBefore,
        Double blocksAfter,
        Double msBefore,
        Double msAfter,
        boolean timedOutBefore,
        boolean timedOutAfter,
        Long trialRows,
        Long productionRows,
        List<Integer> missingSamples,
        List<Dependency> dependencies,
        List<String> unanalyzedTables,
        SchemaDifference schemaDifference) {

    /**
     * Copies the lists so they cannot be changed.
     *
     * @param status see {@link #status()}
     * @param sentence see {@link #sentence()}
     * @param reason see {@link #reason()}
     * @param estimateBefore see {@link #estimateBefore()}
     * @param estimateAfter see {@link #estimateAfter()}
     * @param actualBefore see {@link #actualBefore()}
     * @param actualAfter see {@link #actualAfter()}
     * @param planChanged see {@link #planChanged()}
     * @param blocksBefore see {@link #blocksBefore()}
     * @param blocksAfter see {@link #blocksAfter()}
     * @param msBefore see {@link #msBefore()}
     * @param msAfter see {@link #msAfter()}
     * @param timedOutBefore see {@link #timedOutBefore()}
     * @param timedOutAfter see {@link #timedOutAfter()}
     * @param trialRows see {@link #trialRows()}
     * @param productionRows see {@link #productionRows()}
     * @param missingSamples see {@link #missingSamples()}
     * @param dependencies see {@link #dependencies()}
     * @param unanalyzedTables see {@link #unanalyzedTables()}
     * @param schemaDifference see {@link #schemaDifference()}
     */
    public StatisticsTrial {
        missingSamples = Lists.copy(missingSamples);
        unanalyzedTables = Lists.copy(unanalyzedTables);
        dependencies = Lists.copy(dependencies);
    }
}
