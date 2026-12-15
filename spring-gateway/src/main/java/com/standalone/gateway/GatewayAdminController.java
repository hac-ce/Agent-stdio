package com.standalone.gateway;

import java.math.BigDecimal;
import java.math.RoundingMode;
import java.util.List;
import java.util.Map;
import org.springframework.http.CacheControl;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.server.ResponseStatusException;
import org.springframework.web.server.ServerWebExchange;
import reactor.core.publisher.Mono;
import reactor.core.scheduler.Schedulers;

/**
 * Usage and breaker state. Under /v1/, so GatewayAuthFilter requires a valid gateway key.
 * A normal key sees only its own usage; a key with {@code "admin": true} may query any key and the breakers.
 */
@RestController
public class GatewayAdminController {
    private static final BigDecimal MILLION = BigDecimal.valueOf(1_000_000);
    private final GatewayConfig config;
    private final UsageStore usage;
    private final ProviderCircuitBreakers breakers;

    public GatewayAdminController(GatewayConfig config, UsageStore usage, ProviderCircuitBreakers breakers) {
        this.config = config; this.usage = usage; this.breakers = breakers;
    }

    @GetMapping("/v1/usage")
    public Mono<ResponseEntity<UsageReport>> usage(@RequestParam(required = false) String keyId,
            @RequestParam(defaultValue = "7") int days, ServerWebExchange exchange) {
        GatewayConfig.Key key = exchange.getAttribute(GatewayAuthFilter.KEY_ATTRIBUTE);
        if (key == null) return Mono.error(new ResponseStatusException(HttpStatus.UNAUTHORIZED));
        if (days < 1 || days > 366) return Mono.error(new ResponseStatusException(HttpStatus.BAD_REQUEST, "days must be 1..366"));
        String scope;
        if (key.admin()) scope = keyId == null || keyId.isBlank() ? null : keyId;
        else if (keyId == null || keyId.isBlank() || keyId.equals(key.id())) scope = key.id();
        else return Mono.error(new ResponseStatusException(HttpStatus.FORBIDDEN, "Admin gateway key required"));
        long since = startOfUtcDay(days);
        return Mono.fromCallable(() -> {
            Map<String, GatewayConfig.Price> prices = config.read().prices();
            List<UsageItem> items = usage.usage(scope, since).stream().map(row -> {
                GatewayConfig.Price price = prices == null ? null : prices.get(row.model());
                return new UsageItem(row.day(), row.keyId(), row.model(), row.requests(), row.succeeded(),
                        row.requestsWithUsage(), row.promptTokens(), row.completionTokens(), row.totalTokens(),
                        row.accountedTokens(), cost(price, row), price == null ? null : price.currency());
            }).toList();
            return ResponseEntity.ok().cacheControl(CacheControl.noStore())
                    .body(new UsageReport(scope, days, items));
        }).subscribeOn(Schedulers.boundedElastic());
    }

    @GetMapping("/v1/admin/breakers")
    public Mono<ResponseEntity<BreakerReport>> breakers(ServerWebExchange exchange) {
        GatewayConfig.Key key = exchange.getAttribute(GatewayAuthFilter.KEY_ATTRIBUTE);
        if (key == null) return Mono.error(new ResponseStatusException(HttpStatus.UNAUTHORIZED));
        if (!key.admin()) return Mono.error(new ResponseStatusException(HttpStatus.FORBIDDEN, "Admin gateway key required"));
        return Mono.just(ResponseEntity.ok().cacheControl(CacheControl.noStore())
                .body(new BreakerReport(breakers.enabled(), breakers.settings(), breakers.status())));
    }

    /** Cost of requests that reported usage; null when the model has no configured price. */
    private static BigDecimal cost(GatewayConfig.Price price, UsageStore.UsageRow row) {
        if (price == null) return null;
        BigDecimal prompt = price.promptPer1M() == null ? BigDecimal.ZERO : price.promptPer1M();
        BigDecimal completion = price.completionPer1M() == null ? BigDecimal.ZERO : price.completionPer1M();
        return prompt.multiply(BigDecimal.valueOf(row.promptTokens()))
                .add(completion.multiply(BigDecimal.valueOf(row.completionTokens())))
                .divide(MILLION, 6, RoundingMode.HALF_UP);
    }

    private static long startOfUtcDay(int days) {
        return java.time.LocalDate.now(java.time.ZoneOffset.UTC).minusDays(days - 1L)
                .atStartOfDay(java.time.ZoneOffset.UTC).toInstant().toEpochMilli();
    }

    public record UsageReport(String keyId, int days, List<UsageItem> usage) {}
    public record UsageItem(String day, String keyId, String model, long requests, long succeeded,
                            long requestsWithUsage, long promptTokens, long completionTokens, long totalTokens,
                            long accountedTokens, BigDecimal cost, String currency) {}
    public record BreakerReport(boolean enabled, ProviderCircuitBreakers.Settings settings,
                                List<ProviderCircuitBreakers.Status> providers) {}
}
