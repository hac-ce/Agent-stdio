package com.standalone.gateway;

import com.fasterxml.jackson.databind.ObjectMapper;
import java.net.URI;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.MessageDigest;
import java.util.List;
import java.util.HashSet;
import java.util.function.Function;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.http.HttpStatus;
import org.springframework.stereotype.Component;
import org.springframework.web.server.ResponseStatusException;

/** Operator-owned configuration. Secrets are resolved from process environment, never returned by an API. */
@Component
public class GatewayConfig {
    private final ObjectMapper json;
    private final Path path;
    private final Function<String, String> secrets;

    @Autowired
    public GatewayConfig(ObjectMapper json, @Value("${gateway.config-file:}") String path) {
        this(json, path, System::getenv);
    }

    GatewayConfig(ObjectMapper json, String path, Function<String, String> secrets) {
        this.json = json;
        this.path = path.isBlank() ? null : Path.of(path).toAbsolutePath().normalize();
        this.secrets = secrets;
    }

    public String secret(String name) { return name == null ? null : secrets.apply(name); }

    public Snapshot read() {
        if (path == null) throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "Gateway is not configured");
        try {
            if (Files.size(path) > 1_000_000) throw new IllegalArgumentException("Configuration too large");
            Snapshot value = json.readValue(Files.readString(path), Snapshot.class);
            if (value.keys() == null || value.providers() == null || value.routes() == null)
                throw new IllegalArgumentException("Missing configuration sections");
            var keyIds = new HashSet<String>();
            var keySecrets = new HashSet<String>();
            for (Key key : value.keys()) {
                if (key.id() == null || key.id().isBlank() || key.ownerUserId() == null || key.ownerUserId().isBlank()
                        || key.secretEnv() == null || key.models() == null
                        || key.models().isEmpty() || key.requestsPerMinute() < 0 || key.maxRequestsTotal() < 0
                        || !keyIds.add(key.id()) || !keySecrets.add(key.secretEnv()))
                    throw new IllegalArgumentException("Invalid gateway key");
            }
            var providerIds = new HashSet<String>();
            for (Provider provider : value.providers()) {
                if (provider.id() == null || provider.id().isBlank() || provider.apiKeyEnv() == null
                        || !providerIds.add(provider.id())) throw new IllegalArgumentException("Invalid provider");
                providerUri(provider);
            }
            var routeIds = new HashSet<String>();
            for (Route route : value.routes()) {
                if (route.keyId() == null || route.keyId().isBlank() || route.model() == null
                        || route.model().isBlank() || route.candidates() == null
                        || !routeIds.add(route.keyId() + "\u0000" + route.model()) || !keyIds.contains(route.keyId()))
                    throw new IllegalArgumentException("Invalid model route");
                for (Candidate candidate : route.candidates()) {
                    if (candidate.provider() == null || !providerIds.contains(candidate.provider())
                            || candidate.upstreamModel() == null || candidate.upstreamModel().isBlank())
                        throw new IllegalArgumentException("Invalid route candidate");
                }
            }
            return value;
        } catch (Exception e) {
            throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "Gateway configuration unavailable", e);
        }
    }

    public Key authenticate(String secret) {
        if (secret == null || secret.isBlank())
            throw new ResponseStatusException(HttpStatus.UNAUTHORIZED, "Gateway key required");
        Snapshot snapshot = read();
        byte[] actual = sha256(secret);
        for (Key key : snapshot.keys()) {
            String expected = secret(key.secretEnv());
            if (expected != null && MessageDigest.isEqual(actual, sha256(expected))) {
                if (!key.enabled()) throw new ResponseStatusException(HttpStatus.FORBIDDEN, "Gateway key disabled");
                return key;
            }
        }
        throw new ResponseStatusException(HttpStatus.UNAUTHORIZED, "Invalid gateway key");
    }

    public static URI providerUri(Provider provider) {
        try {
            URI uri = URI.create(provider.baseUrl());
            boolean local = List.of("127.0.0.1", "localhost", "::1").contains(uri.getHost());
            if ((!"https".equals(uri.getScheme()) && !(local && "http".equals(uri.getScheme())))
                    || uri.getHost() == null || uri.getUserInfo() != null || uri.getQuery() != null
                    || uri.getFragment() != null || uri.getPath() == null || !uri.getPath().endsWith("/v1"))
                throw new IllegalArgumentException();
            return URI.create(uri.toString().replaceAll("/$", "") + "/chat/completions");
        } catch (RuntimeException e) {
            throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "Invalid provider URL");
        }
    }

    private static byte[] sha256(String value) {
        try { return MessageDigest.getInstance("SHA-256").digest(value.getBytes(java.nio.charset.StandardCharsets.UTF_8)); }
        catch (Exception e) { throw new IllegalStateException(e); }
    }

    public record Snapshot(List<Key> keys, List<Provider> providers, List<Route> routes) {}
    public record Key(String id, String ownerUserId, String secretEnv, boolean enabled, List<String> models,
                      int requestsPerMinute, long maxRequestsTotal) {}
    public record Provider(String id, String baseUrl, String apiKeyEnv, boolean enabled) {}
    public record Route(String keyId, String model, List<Candidate> candidates) {}
    public record Candidate(String provider, String upstreamModel) {}
}
