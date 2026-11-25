package io.github.alialhawas.mirqab;

/**
 * A finding explained in plain words by the configured language model.
 *
 * @param whatItDoes what the statement does
 * @param whySlow why it is slow
 * @param whatToTry what to try
 * @param watchOut what to watch out for
 */
public record Explanation(String whatItDoes, String whySlow, String whatToTry, String watchOut) {
}
