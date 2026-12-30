package io.github.alialhawas.mirqab;

import java.time.Instant;
import java.util.List;

/**
 * One Mirqab review: the document {@code mirqab run --json} prints (schema version 1).
 *
 * <p>Percentages are 0 to 100, times are milliseconds and timestamps are UTC. A review that stopped
 * early (for example because {@code pg_stat_statements} is missing) has a non-null {@link #stopped()},
 * a null {@link #period()} and empty lists.
 *
 * @param schema the document schema version; always {@link MirqabClient#SCHEMA_VERSION}
 * @param mirqabVersion the engine version that produced the document
 * @param database the reviewed database
 * @param source the reviewed source, without credentials
 * @param serverVersion the PostgreSQL server version
 * @param generatedAt when the review was made
 * @param stopped why the review stopped early, or {@code null} when it ran to the end
 * @param period the reviewed time window, or {@code null} when the review stopped early
 * @param coveredSharePct the findings' combined share of the reviewed roles' database time
 * @param notes remarks about the data, for example missing privileges
 * @param roles the roles whose statements were reviewed and the roles that were ignored
 * @param thresholds the limits a statement had to pass to become a finding
 * @param findings the slow statements, ranked
 * @param inactive statements that were significant in the previous reading and have stopped running
 * @param previousReading the reading {@link #inactive()} was compared with, or {@code null}
 * @param followups since the last review: what happened to the previous stored review's findings; empty on the
 *     first review
 * @param hygiene index clean-up suggestions
 * @param otherUsers database time used by roles that were not reviewed
 * @param hypopg whether the reviewed database has hypopg and whether the review used it, or {@code null} when the
 *     review stopped early
 * @param llm the language model that wrote the explanations, or {@code null} when none was used
 * @param trial the staging trial summary, or {@code null} when no trial was configured
 * @param slack what happened when the review was posted to Slack
 * @param reportPath the Markdown report the run wrote, relative to the engine's working directory
 *     unless an absolute path was requested; {@code null} when none was written
 * @param projection the expected saving if every suggestion is applied, or {@code null} (a stopped review, or a
 *     document of an older engine)
 */
public record Review(
        int schema,
        String mirqabVersion,
        String database,
        String source,
        String serverVersion,
        Instant generatedAt,
        String stopped,
        Period period,
        double coveredSharePct,
        List<String> notes,
        Roles roles,
        Thresholds thresholds,
        List<Finding> findings,
        List<InactiveStatement> inactive,
        Instant previousReading,
        List<Followup> followups,
        Hygiene hygiene,
        List<OtherUser> otherUsers,
        Hypopg hypopg,
        LlmInfo llm,
        TrialSummary trial,
        SlackDelivery slack,
        String reportPath,
        ProjectionTotal projection) {

    /**
     * Copies the lists so the review cannot be changed.
     *
     * @param schema see {@link #schema()}
     * @param mirqabVersion see {@link #mirqabVersion()}
     * @param database see {@link #database()}
     * @param source see {@link #source()}
     * @param serverVersion see {@link #serverVersion()}
     * @param generatedAt see {@link #generatedAt()}
     * @param stopped see {@link #stopped()}
     * @param period see {@link #period()}
     * @param coveredSharePct see {@link #coveredSharePct()}
     * @param notes see {@link #notes()}
     * @param roles see {@link #roles()}
     * @param thresholds see {@link #thresholds()}
     * @param findings see {@link #findings()}
     * @param inactive see {@link #inactive()}
     * @param previousReading see {@link #previousReading()}
     * @param followups see {@link #followups()}
     * @param hygiene see {@link #hygiene()}
     * @param otherUsers see {@link #otherUsers()}
     * @param hypopg see {@link #hypopg()}
     * @param llm see {@link #llm()}
     * @param trial see {@link #trial()}
     * @param slack see {@link #slack()}
     * @param reportPath see {@link #reportPath()}
     * @param projection see {@link #projection()}
     */
    public Review {
        notes = Lists.copy(notes);
        findings = Lists.copy(findings);
        inactive = Lists.copy(inactive);
        followups = Lists.copy(followups);
        otherUsers = Lists.copy(otherUsers);
    }
}
