package io.github.alialhawas.mirqab;

import java.util.List;

/**
 * The valid indexes of the statement's tables on the trial database against production's, compared by definition
 * (for a plain btree: key columns, included columns and condition), not by name.
 *
 * @param tables the statement's tables
 * @param stagingOnly indexes only the trial database has
 * @param productionOnly indexes only production has
 * @param planUses indexes only the trial database has that a staging plan of the statement used
 * @param sentence the sentence the reports show, or {@code null} when the indexes match
 */
public record SchemaDifference(
        List<String> tables,
        List<String> stagingOnly,
        List<String> productionOnly,
        List<String> planUses,
        String sentence) {

    /**
     * Copies the lists so they cannot be changed.
     *
     * @param tables see {@link #tables()}
     * @param stagingOnly see {@link #stagingOnly()}
     * @param productionOnly see {@link #productionOnly()}
     * @param planUses see {@link #planUses()}
     * @param sentence see {@link #sentence()}
     */
    public SchemaDifference {
        tables = Lists.copy(tables);
        stagingOnly = Lists.copy(stagingOnly);
        productionOnly = Lists.copy(productionOnly);
        planUses = Lists.copy(planUses);
    }
}
