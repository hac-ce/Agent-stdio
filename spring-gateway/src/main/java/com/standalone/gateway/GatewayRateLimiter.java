package com.standalone.gateway;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.time.Duration;
import java.util.HexFormat;
import java.util.List;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.core.io.ClassPathResource;
import org.springframework.data.redis.core.ReactiveStringRedisTemplate;
import org.springframework.data.redis.core.script.DefaultRedisScript;
import org.springframework.http.HttpStatus;
import org.springframework.stereotype.Component;
import org.springframework.web.server.ResponseStatusException;
import reactor.core.publisher.Mono;

/** Shared rolling admission window. Durable accounting remains in UsageStore. */
@Component
public class GatewayRateLimiter {
    private final ReactiveStringRedisTemplate redis;
    private final boolean enabled;
    private final String namespace;
    private final DefaultRedisScript<Long> script = new DefaultRedisScript<>();

    public GatewayRateLimiter(ReactiveStringRedisTemplate redis,
            @Value("${gateway.rate-limit.mode:local}") String mode,
            @Value("${gateway.rate-limit.namespace:agent-stdio:gateway:rate:}") String namespace) {
        if (!List.of("local", "redis").contains(mode))
            throw new IllegalArgumentException("Gateway rate limiter mode must be local or redis");
        if (namespace.isBlank()) throw new IllegalArgumentException("Rate limiter namespace is required");
        this.redis = redis;
        this.enabled = mode.equals("redis");
        this.namespace = namespace;
        script.setLocation(new ClassPathResource("redis/sliding-window.lua"));
        script.setResultType(Long.class);
    }

    public Mono<Void> acquire(GatewayConfig.Key key) {
        if (!enabled || key.requestsPerMinute() == 0) return Mono.empty();
        return Mono.defer(() -> redis.execute(script, List.of(redisKey(key.id())),
                        List.of(Integer.toString(key.requestsPerMinute()), "60000", java.util.UUID.randomUUID().toString()))
                .single().timeout(Duration.ofSeconds(3))
                .onErrorMap(error -> new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE,
                        "Gateway rate limiter unavailable", error))
                .flatMap(retryMillis -> {
                    if (retryMillis == 0) return Mono.<Void>empty();
                    return Mono.error(new RateLimitExceeded(Math.max(1, (retryMillis + 999) / 1000)));
                }));
    }

    public static class RateLimitExceeded extends ResponseStatusException {
        private final long retryAfter;
        RateLimitExceeded(long retryAfter) { this(retryAfter, "Gateway rate limit exceeded"); }
        RateLimitExceeded(long retryAfter, String reason) { this(HttpStatus.TOO_MANY_REQUESTS, retryAfter, reason); }
        RateLimitExceeded(HttpStatus status, long retryAfter, String reason) {
            super(status, reason);
            this.retryAfter = retryAfter;
        }
        public long retryAfter() { return retryAfter; }
    }

    static String keyHash(String keyId) {
        try {
            byte[] digest = MessageDigest.getInstance("SHA-256").digest(keyId.getBytes(StandardCharsets.UTF_8));
            return HexFormat.of().formatHex(digest);
        } catch (java.security.NoSuchAlgorithmException e) { throw new IllegalStateException(e); }
    }

    private String redisKey(String keyId) {
        try {
            byte[] digest = MessageDigest.getInstance("SHA-256").digest(keyId.getBytes(StandardCharsets.UTF_8));
            return namespace + HexFormat.of().formatHex(digest);
        } catch (java.security.NoSuchAlgorithmException e) { throw new IllegalStateException(e); }
    }
}
