package com.standalone.gateway;

import com.fasterxml.jackson.databind.JsonNode;
import java.math.BigDecimal;
import java.util.ArrayList;
import java.util.List;
import org.springframework.http.HttpStatus;
import org.springframework.http.CacheControl;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.reactive.function.client.WebClient;
import org.springframework.web.server.ResponseStatusException;
import org.springframework.web.server.ServerWebExchange;
import reactor.core.publisher.Mono;

/** Exposes the provider's account balance through an authenticated gateway key. */
@RestController
public class BalanceGatewayController {
    private final GatewayConfig config;
    private final WebClient http;

    public BalanceGatewayController(GatewayConfig config, WebClient.Builder builder) {
        this.config = config;
        this.http = builder.build();
    }

    @GetMapping("/v1/balance")
    public Mono<ResponseEntity<Balance>> balance(@RequestParam String model, ServerWebExchange exchange) {
        GatewayConfig.Key key = exchange.getAttribute(GatewayAuthFilter.KEY_ATTRIBUTE);
        if (key == null) return Mono.error(new ResponseStatusException(HttpStatus.UNAUTHORIZED));
        if (model == null || model.isBlank() || key.models() == null || !key.models().contains(model))
            return Mono.error(new ResponseStatusException(HttpStatus.FORBIDDEN, "Model not allowed for gateway key"));
        return Mono.fromCallable(() -> {
            GatewayConfig.Snapshot snapshot = config.read();
            GatewayConfig.Route route = snapshot.routes().stream()
                    .filter(item -> key.id().equals(item.keyId()) && model.equals(item.model()))
                    .findFirst().orElseThrow(() -> new ResponseStatusException(HttpStatus.NOT_FOUND, "Model route not found"));
            for (GatewayConfig.Candidate candidate : route.candidates()) {
                GatewayConfig.Provider provider = snapshot.providers().stream()
                        .filter(item -> item.enabled() && item.id().equals(candidate.provider()))
                        .findFirst().orElse(null);
                if (provider != null && "deepseek".equalsIgnoreCase(provider.id())) {
                    String secret = config.secret(provider.apiKeyEnv());
                    if (secret == null || secret.isBlank())
                        throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "Provider credentials unavailable");
                    return new ProviderSecret(secret);
                }
            }
            return new ProviderSecret(null);
        }).flatMap(secret -> {
            if (secret.value() == null) return Mono.just(response(new Balance(false, List.of(), "该模型来源不支持额度查询")));
            return http.get().uri("https://api.deepseek.com/user/balance")
                    .headers(headers -> headers.setBearerAuth(secret.value()))
                    .retrieve().bodyToMono(JsonNode.class)
                    .map(BalanceGatewayController::parse)
                    .map(BalanceGatewayController::response)
                    .onErrorMap(error -> error instanceof ResponseStatusException ? error
                            : new ResponseStatusException(HttpStatus.BAD_GATEWAY, "供应商额度查询失败"));
        });
    }

    private static ResponseEntity<Balance> response(Balance balance) {
        return ResponseEntity.ok().cacheControl(CacheControl.noStore()).body(balance);
    }

    private static Balance parse(JsonNode json) {
        if (json == null || !json.path("is_available").isBoolean() || !json.path("balance_infos").isArray())
            throw new ResponseStatusException(HttpStatus.BAD_GATEWAY, "供应商返回了无法识别的额度数据");
        List<BalanceInfo> balances = new ArrayList<>();
        for (JsonNode info : json.path("balance_infos")) {
            String currency = info.path("currency").asText("");
            String total = decimalString(info.path("total_balance"));
            String granted = decimalString(info.path("granted_balance"));
            String toppedUp = decimalString(info.path("topped_up_balance"));
            if (currency.isBlank() || total == null || granted == null || toppedUp == null)
                throw new ResponseStatusException(HttpStatus.BAD_GATEWAY, "供应商返回了无法识别的额度数据");
            balances.add(new BalanceInfo(currency, total, granted, toppedUp));
        }
        return new Balance(json.path("is_available").asBoolean(), List.copyOf(balances), null);
    }

    private static String decimalString(JsonNode value) {
        try {
            if (!(value.isNumber() || value.isTextual())) return null;
            BigDecimal amount = new BigDecimal(value.asText());
            return amount.toPlainString();
        } catch (NumberFormatException e) { return null; }
    }

    public record Balance(boolean isAvailable, List<BalanceInfo> balances, String message) {}
    public record BalanceInfo(String currency, String totalBalance, String grantedBalance, String toppedUpBalance) {}
    private record ProviderSecret(String value) {}
}
