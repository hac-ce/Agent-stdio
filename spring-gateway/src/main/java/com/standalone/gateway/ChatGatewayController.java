package com.standalone.gateway;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.time.Duration;
import java.util.List;
import java.util.concurrent.atomic.AtomicBoolean;
import org.springframework.beans.factory.annotation.Value;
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

/** OpenAI chat-completions facade with ordered multi-provider failover, circuit breakers and token accounting. */
@RestController
public class ChatGatewayController {
    private final GatewayConfig config;
    private final UsageStore usage;
    private final WebClient http;
    private final GatewayRateLimiter limiter;
    private final GatewayTokenLimiter tokenLimiter;
    private final ProviderCircuitBreakers breakers;
    private final ObjectMapper json;
    private final long defaultCompletionTokens;
    private final boolean injectStreamUsage;

    public ChatGatewayController(GatewayConfig config, UsageStore usage, WebClient.Builder builder,
            GatewayRateLimiter limiter, GatewayTokenLimiter tokenLimiter, ProviderCircuitBreakers breakers,
            ObjectMapper json,
            @Value("${gateway.tpm.default-completion-tokens:1024}") long defaultCompletionTokens,
            @Value("${gateway.usage.inject-stream-usage:true}") boolean injectStreamUsage) {
        this.config = config; this.usage = usage; this.http = builder.build(); this.limiter = limiter;
        this.tokenLimiter = tokenLimiter; this.breakers = breakers; this.json = json;
        this.defaultCompletionTokens = Math.max(0, defaultCompletionTokens);
        this.injectStreamUsage = injectStreamUsage;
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
            ObjectNode forwarded = ((ObjectNode) request).deepCopy();
            if (injectStreamUsage && forwarded.path("stream").asBoolean(false)) requestStreamUsage(forwarded);
            Accounting accounting = new Accounting(key.id(), estimateTokens(forwarded));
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
                            .then(tokenLimiter.reserve(key, accounting.estimate))
                            .flatMap(reservation -> {
                                accounting.reservation = reservation.orElse(null);
                                return Mono.fromCallable(() -> usage.reserve(key, model, accounting.estimate))
                                        .subscribeOn(Schedulers.boundedElastic())
                                        // Quota rejection after a Redis token reservation: refund it.
                                        .doOnError(error -> accounting.finish(null, false, null));
                            })
                            .flatMap(requestId -> {
                                accounting.requestId = requestId;
                                return attempt(prepared.snapshot(), prepared.candidates(), 0, forwarded,
                                        accounting, false, -1)
                                        .doOnError(error -> accounting.finish(null, false, null))
                                        .doOnCancel(() -> { if (!accounting.responded) accounting.finish(null, false, null); });
                            }))
                    .doOnError(GatewayRateLimiter.RateLimitExceeded.class, error ->
                            exchange.getResponse().getHeaders().set("Retry-After", Long.toString(error.retryAfter())));
        });
    }

    /** Ask OpenAI-compatible providers for a final usage chunk unless the client chose explicitly. */
    private static void requestStreamUsage(ObjectNode request) {
        JsonNode options = request.get("stream_options");
        if (options == null || options.isNull()) request.putObject("stream_options").put("include_usage", true);
        else if (options.isObject() && !options.has("include_usage")) ((ObjectNode) options).put("include_usage", true);
    }

    /** Conservative estimate: UTF-8 request bytes / 3 for the prompt, plus the completion budget. */
    private long estimateTokens(ObjectNode request) {
        long promptBytes;
        try { promptBytes = json.writeValueAsBytes(request).length; }
        catch (Exception e) { promptBytes = request.toString().getBytes(java.nio.charset.StandardCharsets.UTF_8).length; }
        long completion = defaultCompletionTokens;
        for (String field : List.of("max_completion_tokens", "max_tokens")) {
            JsonNode value = request.get(field);
            if (value != null && value.canConvertToLong() && value.asLong() > 0) { completion = value.asLong(); break; }
        }
        return (promptBytes + 2) / 3 + completion;
    }

    private record Prepared(GatewayConfig.Snapshot snapshot, List<GatewayConfig.Candidate> candidates) {}

    /**
     * Per-request accounting. finish() runs once: it stores actual usage (or the estimate when a provider
     * answered without usage, or 0 when none answered) and adjusts the token-window reservation to match.
     */
    private final class Accounting {
        final String keyId;
        final long estimate;
        volatile String reservation;
        volatile String requestId;
        volatile boolean responded;
        final AtomicBoolean finished = new AtomicBoolean();

        Accounting(String keyId, long estimate) { this.keyId = keyId; this.estimate = estimate; }

        void finish(String providerId, boolean ok, UsageTap.Usage actual) {
            if (!finished.compareAndSet(false, true)) return;
            long charged = actual != null ? actual.totalTokens() : responded ? estimate : 0;
            String id = requestId, held = reservation;
            Schedulers.boundedElastic().schedule(() -> {
                try { usage.finish(id, providerId, ok, actual, charged); }
                finally { tokenLimiter.adjust(keyId, held, charged).subscribe(); }
            });
        }
    }

    private Mono<ResponseEntity<Flux<DataBuffer>>> attempt(GatewayConfig.Snapshot snapshot,
            List<GatewayConfig.Candidate> candidates, int index, ObjectNode request, Accounting accounting,
            boolean attempted, long openRetryMillis) {
        if (index >= candidates.size()) {
            if (!attempted && openRetryMillis >= 0)
                return Mono.error(new GatewayRateLimiter.RateLimitExceeded(HttpStatus.SERVICE_UNAVAILABLE,
                        Math.max(1, (openRetryMillis + 999) / 1000), "All model providers circuit-open"));
            return Mono.error(new ResponseStatusException(HttpStatus.BAD_GATEWAY, "All model providers unavailable"));
        }
        GatewayConfig.Candidate candidate = candidates.get(index);
        GatewayConfig.Provider provider = snapshot.providers().stream()
                .filter(item -> item.enabled() && item.id().equals(candidate.provider()))
                .findFirst().orElse(null);
        if (provider == null) return attempt(snapshot, candidates, index + 1, request, accounting, attempted, openRetryMillis);
        String secret = config.secret(provider.apiKeyEnv());
        if (secret == null || secret.isBlank())
            return attempt(snapshot, candidates, index + 1, request, accounting, attempted, openRetryMillis);
        ProviderCircuitBreakers.Permit permit = breakers.tryAcquire(provider.id());
        if (permit == null) {
            long wait = breakers.retryAfterMillis(provider.id());
            long nextOpen = openRetryMillis < 0 ? wait : Math.min(openRetryMillis, wait);
            return attempt(snapshot, candidates, index + 1, request, accounting, attempted, nextOpen);
        }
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
                    permit.onSuccess();
                    accounting.responded = true;
                    MediaType type = response.getHeaders().getContentType();
                    boolean sse = type != null && type.isCompatibleWith(MediaType.TEXT_EVENT_STREAM);
                    UsageTap tap = new UsageTap(json, sse);
                    Flux<DataBuffer> stream = response.getBody()
                            .doOnNext(tap::feed)
                            .doFinally(signal -> accounting.finish(provider.id(), signal == SignalType.ON_COMPLETE,
                                    tap.result()));
                    return ResponseEntity.ok()
                            .contentType(type == null ? MediaType.APPLICATION_JSON : type)
                            .header("X-Gateway-Provider", provider.id())
                            .header(HttpHeaders.CACHE_CONTROL, "no-store")
                            .body(stream);
                })
                .doOnCancel(permit::release)
                .onErrorResume(error -> {
                    boolean retry = error instanceof WebClientRequestException
                            || error instanceof WebClientResponseException response
                                && (response.getStatusCode().value() == 429 || response.getStatusCode().is5xxServerError())
                            || error instanceof java.util.concurrent.TimeoutException;
                    if (retry) {
                        permit.onFailure();
                        return attempt(snapshot, candidates, index + 1, request, accounting, true, openRetryMillis);
                    }
                    permit.onSuccess(); // provider answered (e.g. 400); not a health failure
                    return Mono.error(new ResponseStatusException(HttpStatus.BAD_GATEWAY, "Model provider rejected request"));
                });
    }
}
