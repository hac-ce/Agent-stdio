package com.standalone.bot;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import java.net.URI;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;
import java.util.function.Function;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.HttpStatus;
import org.springframework.web.client.RestClient;
import org.springframework.web.client.RestClientException;
import org.springframework.stereotype.Service;
import org.springframework.web.server.ResponseStatusException;

/** Spring-owned per-user source registry. Gateway credentials never enter browser responses. */
@Service
public class ModelSourceService {
    private final ObjectMapper json;
    private final Path registry;
    private final Function<String, String> secrets;
    private final RestClient http;

    @Autowired
    public ModelSourceService(ObjectMapper json,
            @Value("${bot.sources.registry-file:}") String registryFile, RestClient.Builder builder) {
        this(json, registryFile, System::getenv, builder.build());
    }

    ModelSourceService(ObjectMapper json, String registryFile, Function<String, String> secrets, RestClient http) {
        this.json = json;
        this.registry = registryFile.isBlank() ? null : Path.of(registryFile).toAbsolutePath().normalize();
        this.secrets = secrets;
        this.http = http;
    }

    public boolean enabled() { return registry != null; }

    public List<Source> catalog(String userId) {
        List<Source> result = new ArrayList<>();
        for (JsonNode source : entries(userId)) {
            String id = source.path("id").asText("");
            List<String> models = models(source);
            validateId(id);
            result.add(new Source(id, models));
        }
        return result;
    }

    public Route resolve(String userId, String sourceId, String model) {
        validateId(sourceId);
        if (model == null || model.isBlank())
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "Model is required");
        for (JsonNode source : entries(userId)) {
            if (!sourceId.equals(source.path("id").asText())) continue;
            if (!models(source).contains(model))
                throw new ResponseStatusException(HttpStatus.FORBIDDEN, "Model unavailable for user");
            String baseUrl = source.path("baseUrl").asText("");
            String secretEnv = source.path("apiKeyEnv").asText("");
            String apiKey = secretEnv.matches("[A-Z][A-Z0-9_]{1,127}") ? secrets.apply(secretEnv) : null;
            gatewayUrl(baseUrl);
            if (apiKey == null || apiKey.isBlank()) throw unavailable();
            return new Route(baseUrl, apiKey);
        }
        throw new ResponseStatusException(HttpStatus.FORBIDDEN, "Model source unavailable for user");
    }

    public ModelBalance balance(String userId, String sourceId, String model) {
        Route route = resolve(userId, sourceId, model);
        try {
            return http.get().uri(route.baseUrl() + "/balance?model={model}", model)
                    .headers(headers -> headers.setBearerAuth(route.apiKey()))
                    .retrieve().body(ModelBalance.class);
        } catch (RestClientException e) {
            throw new ResponseStatusException(HttpStatus.BAD_GATEWAY, "Model provider balance query failed");
        }
    }

    private JsonNode entries(String userId) {
        if (!enabled()) throw unavailable();
        if (userId == null || !userId.matches("[A-Za-z0-9_-]{1,128}")) throw unavailable();
        try {
            if (Files.size(registry) > 1_000_000) throw unavailable();
            JsonNode root = json.readTree(Files.readString(registry));
            if (root == null || !root.isObject()) throw unavailable();
            JsonNode entries = root.path(userId);
            if (entries.isMissingNode()) return json.createArrayNode();
            if (!entries.isArray()) throw unavailable();
            return entries;
        } catch (ResponseStatusException e) { throw e; }
        catch (Exception e) { throw unavailable(); }
    }

    private static List<String> models(JsonNode source) {
        JsonNode models = source.path("models");
        if (!models.isArray()) throw unavailable();
        List<String> result = new ArrayList<>();
        for (JsonNode model : models) {
            if (!model.isTextual() || model.asText().isBlank()) throw unavailable();
            result.add(model.asText());
        }
        return List.copyOf(result);
    }

    private static void validateId(String source) {
        if (source == null || !(source.equals("account_pool")
                || source.matches("(?:aggregate|provider):[A-Za-z0-9_-]{1,128}")))
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "Invalid model source");
    }

    private static URI gatewayUrl(String value) {
        try {
            URI uri = URI.create(value);
            if (!"http".equals(uri.getScheme())
                    || !InternalHosts.allowed(uri.getHost(), "BOT_GATEWAY_HOST")
                    || uri.getPort() < 1 || !"/v1".equals(uri.getPath())
                    || uri.getUserInfo() != null || uri.getQuery() != null || uri.getFragment() != null)
                throw new IllegalArgumentException();
            return uri;
        } catch (RuntimeException e) { throw unavailable(); }
    }

    private static ResponseStatusException unavailable() {
        return new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "Model source registry unavailable");
    }

    public record Source(String id, List<String> models) {}
    public record Route(String baseUrl, String apiKey) {}
    public record ModelBalance(boolean isAvailable, List<BalanceInfo> balances, String message) {}
    public record BalanceInfo(String currency, String totalBalance, String grantedBalance, String toppedUpBalance) {}
}
