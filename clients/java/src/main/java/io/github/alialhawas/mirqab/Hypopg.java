package io.github.alialhawas.mirqab;

/**
 * Whether the reviewed database has the hypopg extension, and whether the review used it.
 *
 * @param installedVersion the installed version, or {@code null} when hypopg is not installed
 * @param availableVersion the version the server could install, or {@code null} when the package is missing
 * @param used {@code true} when at least one candidate index was created as a hypothetical index
 * @param note why hypopg was not used (not installed, not available, turned off, or the check failed), or
 *     {@code null}
 */
public record Hypopg(String installedVersion, String availableVersion, boolean used, String note) {
}
