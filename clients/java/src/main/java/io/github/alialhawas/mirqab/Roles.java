package io.github.alialhawas.mirqab;

import java.util.List;

/**
 * The database roles a review looked at.
 *
 * @param reviewed the application roles whose statements were reviewed
 * @param autoSelected {@code true} when Mirqab picked the roles itself because none were configured
 * @param ignored roles left out of the review, with the reason
 */
public record Roles(List<String> reviewed, boolean autoSelected, List<IgnoredRole> ignored) {

    /**
     * Copies the lists so they cannot be changed.
     *
     * @param reviewed see {@link #reviewed()}
     * @param autoSelected see {@link #autoSelected()}
     * @param ignored see {@link #ignored()}
     */
    public Roles {
        reviewed = Lists.copy(reviewed);
        ignored = Lists.copy(ignored);
    }

    /**
     * A role left out of the review.
     *
     * @param role the role name
     * @param reason why it was left out
     */
    public record IgnoredRole(String role, String reason) {
    }
}
