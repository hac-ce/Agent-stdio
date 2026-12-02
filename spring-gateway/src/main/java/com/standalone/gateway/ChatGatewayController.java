package com.standalone.gateway;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.time.Duration;
import java.util.List;
import org.springframework.core.io.buffer.DataBuffer;
import org.springframework.http.HttpHeaders;
import org.springframework.http.HttpStatus;
import org.springframework.http.MediaType;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.reactive.function.client.WebClient;
import org.springframework.web.reactive.function.client.WebClientRequestException;
import org.springframework.web.reactive.function.client.WebClientResponseException;
import org.springframework.web.server.ResponseStatusException;
import org.springframework.web.server.ServerWebExchange;
import reactor.core.publisher.Flux;
import reactor.core.publisher.Mono;
import reactor.core.scheduler.Schedulers;
import reactor.core.publisher.SignalType;

/** OpenAI chat-completions facade with ordered multi-provider failover. */
@RestController
public class ChatGatewayController {
    private final GatewayConfig config;
    private final UsageStore usage;
    private final WebClient http;
    private final GatewayRateLimiter limiter;

    public ChatGatewayController(GatewayConfig config, UsageStore usage, WebClient.Builder builder, GatewayRateLimiter limiter) {
        this.config = config; this.usage = usage; this.http = builder.build(); this.limiter = limiter;
    }

    @PostMapping(path = "/v1/chat/completions", consumes = MediaType.APPLICATION_JSON_VALUE)
    public Mono<ResponseEntity<Flux<DataBuffer>>> chat(@RequestBody Mono<JsonNode> body, ServerWebExchange exchange) {
        GatewayConfig.Key key = exchange.getAttribute(GatewayAuthFilter.KEY_ATTRIBUTE);
        if (key == null) return Mono.error(new ResponseStatusException(HttpStatus.UNAUTHORIZED));
        return body.flatMap(request -> {
            if (!request.isObject() || !request.path("model").isTextual() || request.path("model").asText().isBlank()
                    || !request.path("messages").isArray() || request.path("messages").isEmpty())
                return Mono.error(new ResponseStatusException(HttpStatus.BAD_REQUEST, "Invalid chat request"));
            String model = request.path("model").asText();
            if (key.models() == null || !key.models().contains(model))
                return Mono.error(new ResponseStatusException(HttpStatus.FORBIDDEN, "Model not allowed for gateway key"));
            return Mono.fromCallable(() -> {
                GatewayConfig.Snapshot snapshot = config.read();
                GatewayConfig.Route route = snapshot.routes().stream()
                        .filter(item -> key.id().equals(item.keyId()) && model.equals(item.model()))
                        .findFirst().orElseThrow(() -> new ResponseStatusException(HttpStatus.NOT_FOUND, "Model route not found"));
                if (route.candidates() == null || route.candidates().isEmpty())
                    throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "Model route has no providers");
                return new Prepared(snapshot, route.candidates());
            }).subscribeOn(Schedulers.boundedElastic())
                    .flatMap(prepared -> limiter.acquire(key)
                            .doOnError(GatewayRateLimiter.RateLimitExceeded.class, error ->
                                    exchange.getResponse().getHeaders().set("Retry-After", Long.toString(error.retryAfter())))
                            .then(Mono.fromCallable(() -> usage.reserve(key, model))
                                    .subscribeOn(Schedulers.boundedElastic()))
                            .flatMap(requestId -> attempt(prepared.snapshot(), prepared.candidates(), 0,
                                    (ObjectNode) request, requestId)
                                    .doOnError(error -> record(requestId, null, false))));
        });
    }

    private record Prepared(GatewayConfig.Snapshot snapshot, List<GatewayConfig.Candidate> candidates) {}

    private Mono<ResponseEntity<Flux<DataBuffer>>> attempt(GatewayConfig.Snapshot snapshot,
            List<GatewayConfig.Candidate> candidates, int index, ObjectNode request, String requestId) {
        if (index >= candidates.size())
            return Mono.error(new ResponseStatusException(HttpStatus.BAD_GATEWAY, "All model providers unavailable"));
        GatewayConfig.Candidate candidate = candidates.get(index);
        GatewayConfig.Provider provider = snapshot.providers().stream()
                .filter(item -> item.enabled() && item.id().equals(candidate.provider()))
                .findFirst().orElse(null);
        if (provider == null) return attempt(snapshot, candidates, index + 1, request, requestId);
        String secret = config.secret(provider.apiKeyEnv());
        if (secret == null || secret.isBlank()) return attempt(snapshot, candidates, index + 1, request, requestId);
        ObjectNode upstreamRequest = request.deepCopy();
        upstreamRequest.put("model", candidate.upstreamModel());
        return http.post().uri(GatewayConfig.providerUri(provider))
                .header(HttpHeaders.AUTHORIZATION, "Bearer " + secret)
                .contentType(MediaType.APPLICATION_JSON)
                .bodyValue(upstreamRequest)
                .retrieve()
                .toEntityFlux(DataBuffer.class)
                .timeout(Duration.ofSeconds(120))
                .map(response -> {
                    Flux<DataBuffer> stream = response.getBody()
                            .doFinally(signal -> record(requestId, provider.id(), signal == SignalType.ON_COMPLETE));
                    MediaType type = response.getHeaders().getContentType();
                    return ResponseEntity.ok()
                            .contentType(type == null ? MediaType.APPLICATION_JSON : type)
                            .header("X-Gateway-Provider", provider.id())
                            .header(HttpHeaders.CACHE_CONTROL, "no-store")
                            .body(stream);
                })
                .onErrorResume(error -> {
                    boolean retry = error instanceof WebClientRequestException
                            || error instanceof WebClientResponseException response
                                && (response.getStatusCode().value() == 429 || response.getStatusCode().is5xxServerError())
                            || error instanceof java.util.concurrent.TimeoutException;
                    if (retry) return attempt(snapshot, candidates, index + 1, request, requestId);
                    return Mono.error(new ResponseStatusException(HttpStatus.BAD_GATEWAY, "Model provider rejected request"));
                });
    }

    private void record(String requestId, String providerId, boolean ok) {
        Schedulers.boundedElastic().schedule(() -> usage.finish(requestId, providerId, ok));
    }
}
