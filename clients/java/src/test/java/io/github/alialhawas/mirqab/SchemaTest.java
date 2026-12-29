package io.github.alialhawas.mirqab;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertTrue;

import com.fasterxml.jackson.annotation.JsonProperty;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.PropertyNamingStrategies;
import java.lang.reflect.ParameterizedType;
import java.lang.reflect.RecordComponent;
import java.lang.reflect.Type;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.HashSet;
import java.util.Iterator;
import java.util.List;
import java.util.Map;
import java.util.Set;
import org.junit.jupiter.api.Test;

class SchemaTest {

    private final JsonNode definitions = Fixtures.tree("../../docs/review.schema.json").get("$defs");
    private final List<String> problems = new ArrayList<>();
    private final Set<Type> compared = new HashSet<>();

    @Test
    void everySchemaPropertyHasACounterpart() {
        compare(definitions.get("review"), Review.class, "review");

        assertEquals(List.of(), problems);
        assertTrue(compared.contains(MeasuredRun.Node.class));
        assertTrue(compared.contains(IndexEvidence.Sample.class));
    }

    private void compare(JsonNode unresolved, Type type, String path) {
        JsonNode node = resolve(unresolved);
        if (node.has("items")) {
            if (type instanceof ParameterizedType list) {
                compare(node.get("items"), list.getActualTypeArguments()[0], path + "[]");
            } else {
                problems.add(path + " is an array, but " + type + " is not a list");
            }
            return;
        }
        if (!node.has("properties")) {
            return;
        }
        if (!(type instanceof Class<?> record) || !record.isRecord()) {
            problems.add(path + " is an object, but " + type + " is not a record");
            return;
        }
        compared.add(record);
        Map<String, Type> components = new HashMap<>();
        for (RecordComponent component : record.getRecordComponents()) {
            components.put(jsonName(component), component.getGenericType());
        }
        Iterator<Map.Entry<String, JsonNode>> properties = node.get("properties").fields();
        while (properties.hasNext()) {
            Map.Entry<String, JsonNode> property = properties.next();
            String propertyPath = path + "." + property.getKey();
            if (components.containsKey(property.getKey())) {
                compare(property.getValue(), components.get(property.getKey()), propertyPath);
            } else {
                problems.add(propertyPath + " is missing in " + record.getSimpleName());
            }
        }
    }

    private JsonNode resolve(JsonNode node) {
        if (node.has("$ref")) {
            return resolve(definitions.get(node.get("$ref").textValue().substring("#/$defs/".length())));
        }
        for (JsonNode choice : node.path("oneOf")) {
            if (!"null".equals(choice.path("type").asText())) {
                return resolve(choice);
            }
        }
        return node;
    }

    private static String jsonName(RecordComponent component) {
        JsonProperty renamed = component.getAccessor().getAnnotation(JsonProperty.class);
        return renamed != null
                ? renamed.value()
                : new PropertyNamingStrategies.SnakeCaseStrategy().translate(component.getName());
    }
}
