package io.github.alialhawas.mirqab;

/**
 * The language model that wrote a review's explanations.
 *
 * @param model the model id
 * @param overview the model's overview of the whole review, or {@code null}
 */
public record LlmInfo(String model, String overview) {
}
