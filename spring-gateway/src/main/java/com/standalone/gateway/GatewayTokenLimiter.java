package com.standalone.gateway;

import java.time.Duration;
import java.util.List;
import java.util.Optional;
import java.util.UUID;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.core.io.ClassPathResource;
import org.springframework.data.redis.core.ReactiveStringRedisTemplate;
import org.springframework.data.redis.core.script.DefaultRedisScript;
import org.springframework.http.HttpStatus;
import org.springframework.stereotype.Component;
import org.springframework.web.server.ResponseStatusException;
import reactor.core.publisher.Mono;

/**
 * Shared tokens-per-minute window in Redis. Reserves an estimate before forwarding and later replaces it
 * with provider-reported usage. In {@code local} mode the same check runs inside UsageStore (SQLite).
 */
@Component
public class GatewayTokenLimiter {
    static final long WINDOW_MILLIS = 60_000;
    private final ReactiveStringRedisTemplate redis;
    private final boolean enabled;
    private final String namespace;
    private final DefaultRedisScript<Long> reserveScript = new DefaultRedisScript<>();
    private final DefaultRedisScript<Long> adjustScript = new DefaultRedisScript<>();

    public GatewayTokenLimiter(ReactiveStringRedisTemplate redis,
            @Value("${gateway.rate-limit.mode:local}") String mode,
            @Value("${gateway.rate-limit.namespace:agent-stdio:gateway:rate:}") String namespace) {
        this.redis = redis;
        this.enabled = mode.equals("redis");
        this.namespace = namespace;
        reserveScript.setLocation(new ClassPathResource("redis/token-window.lua"));
        reserveScript.setResultType(Long.class);
        adjustScript.setLocation(new ClassPathResource("redis/token-adjust.lua"));
        adjustScript.setResultType(Long.class);
    }

    /** True when this component (not SQLite) enforces tokensPerMinute. */
    public boolean redisMode() { return enabled; }

    /** Empty Optional when token limiting is not done in Redis for this key. */
    public Mono<Optional<String>> reserve(GatewayConfig.Key key, long tokens) {
        if (!enabled || key.tokensPerMinute() <= 0) return Mono.just(Optional.empty());
        String reservation = UUID.randomUUID().toString();
        return Mono.defer(() -> redis.execute(reserveScript, keys(key.id()),
                        List.of(Long.toString(key.tokensPerMinute()), Long.toString(WINDOW_MILLIS), reservation,
                                Long.toString(tokens)))
                .single().timeout(Duration.ofSeconds(3))
                .onErrorMap(error -> new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE,
                        "Gateway token limiter unavailable", error))
                .flatMap(result -> {
                    if (result == 0) return Mono.just(Optional.of(reservation));
                    if (result < 0) return Mono.error(tooLarge());
                    return Mono.error(new GatewayRateLimiter.RateLimitExceeded(Math.max(1, (result + 999) / 1000),
                            "Gateway token rate limit exceeded"));
                }));
    }

    /** Best effort: a failed adjustment leaves the conservative estimate in the window until it expires. */
    public Mono<Void> adjust(String keyId, String reservation, long tokens) {
        if (!enabled || reservation == null) return Mono.empty();
        return redis.execute(adjustScript, keys(keyId), List.of(reservation, Long.toString(Math.max(0, tokens))))
                .timeout(Duration.ofSeconds(3)).onErrorResume(error -> Mono.empty()).then();
    }

    static ResponseStatusException tooLarge() {
        return new ResponseStatusException(HttpStatus.TOO_MANY_REQUESTS,
                "Request token estimate exceeds the key's tokensPerMinute");
    }

    private List<String> keys(String keyId) {
        // Hash tag keeps both keys in one Redis Cluster slot.
        String base = namespace + "tpm:{" + GatewayRateLimiter.keyHash(keyId) + "}";
        return List.of(base, base + ":amounts");
    }
}
