package com.standalone.gateway;

import org.springframework.core.Ordered;
import org.springframework.http.HttpStatus;
import org.springframework.stereotype.Component;
import org.springframework.web.server.ResponseStatusException;
import org.springframework.web.server.ServerWebExchange;
import org.springframework.web.server.WebFilter;
import org.springframework.web.server.WebFilterChain;
import reactor.core.publisher.Mono;
import reactor.core.scheduler.Schedulers;

/** All model calls require a separate gateway capability, never a browser session. */
@Component
public class GatewayAuthFilter implements WebFilter, Ordered {
    public static final String KEY_ATTRIBUTE = "gateway.key";
    private final GatewayConfig config;

    public GatewayAuthFilter(GatewayConfig config) { this.config = config; }

    @Override public int getOrder() { return -200; }

    @Override
    public Mono<Void> filter(ServerWebExchange exchange, WebFilterChain chain) {
        if (!exchange.getRequest().getPath().value().startsWith("/v1/")) return chain.filter(exchange);
        String bearer = exchange.getRequest().getHeaders().getFirst("Authorization");
        String xKey = exchange.getRequest().getHeaders().getFirst("x-api-key");
        String secret = bearer != null && bearer.startsWith("Bearer ") ? bearer.substring(7) : xKey;
        return Mono.fromCallable(() -> {
            if (bearer != null && !bearer.startsWith("Bearer "))
                throw new ResponseStatusException(HttpStatus.UNAUTHORIZED, "Invalid authorization header");
            return config.authenticate(secret);
        }).subscribeOn(Schedulers.boundedElastic())
                .flatMap(key -> {
                    exchange.getAttributes().put(KEY_ATTRIBUTE, key);
                    return chain.filter(exchange);
                });
    }
}
