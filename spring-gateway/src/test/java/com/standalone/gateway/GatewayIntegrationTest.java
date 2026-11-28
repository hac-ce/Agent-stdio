package com.standalone.gateway;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.sun.net.httpserver.HttpServer;
import java.net.InetSocketAddress;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Map;
import java.util.concurrent.CopyOnWriteArrayList;
import org.junit.jupiter.api.AfterAll;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.test.context.TestConfiguration;
import org.springframework.boot.test.web.server.LocalServerPort;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Primary;
import org.springframework.test.context.DynamicPropertyRegistry;
import org.springframework.test.context.DynamicPropertySource;
import static org.junit.jupiter.api.Assertions.*;

@SpringBootTest(webEnvironment = SpringBootTest.WebEnvironment.RANDOM_PORT)
class GatewayIntegrationTest {
    private static final Path CONFIG = createTemp("spring-gateway-config-", ".json");
    private static final Path USAGE = createTemp("spring-gateway-usage-", ".db");
    private static final CopyOnWriteArrayList<String> FIRST = new CopyOnWriteArrayList<>();
    private static final CopyOnWriteArrayList<String> SECOND = new CopyOnWriteArrayList<>();
    private static final HttpServer P1 = upstream(FIRST, true);
    private static final HttpServer P2 = upstream(SECOND, false);
    private static final HttpClient HTTP = HttpClient.newHttpClient();

    static {
        try {
            String config = """
                {"keys":[
                  {"id":"normal","ownerUserId":"usr-alice","secretEnv":"TEST_GATEWAY_KEY","enabled":true,"models":["primary-model","fallback-model"],"requestsPerMinute":100,"maxRequestsTotal":0},
                  {"id":"limited","ownerUserId":"usr-bob","secretEnv":"TEST_LIMITED_KEY","enabled":true,"models":["primary-model"],"requestsPerMinute":100,"maxRequestsTotal":1},
                  {"id":"disabled","ownerUserId":"usr-disabled","secretEnv":"TEST_DISABLED_KEY","enabled":false,"models":["primary-model"],"requestsPerMinute":100,"maxRequestsTotal":0}
                 ],"providers":[
                  {"id":"first","baseUrl":"http://127.0.0.1:%d/v1","apiKeyEnv":"TEST_FIRST_UPSTREAM_KEY","enabled":true},
                  {"id":"second","baseUrl":"http://127.0.0.1:%d/v1","apiKeyEnv":"TEST_SECOND_UPSTREAM_KEY","enabled":true}
                 ],"routes":[
                  {"keyId":"normal","model":"primary-model","candidates":[{"provider":"first","upstreamModel":"first-native"}]},
                  {"keyId":"normal","model":"fallback-model","candidates":[{"provider":"first","upstreamModel":"fail-native"},{"provider":"second","upstreamModel":"second-native"}]},
                  {"keyId":"limited","model":"primary-model","candidates":[{"provider":"second","upstreamModel":"second-native"}]}
                 ]}
                """.formatted(P1.getAddress().getPort(), P2.getAddress().getPort());
            Files.writeString(CONFIG, config);
        } catch (Exception e) { throw new ExceptionInInitializerError(e); }
    }

    @DynamicPropertySource
    static void properties(DynamicPropertyRegistry registry) {
        registry.add("gateway.config-file", CONFIG::toString);
        registry.add("gateway.usage-db", USAGE::toString);
    }

    @TestConfiguration
    static class TestConfig {
        @Bean @Primary
        GatewayConfig testGatewayConfig(ObjectMapper json) {
            Map<String,String> secrets = Map.of(
                    "TEST_GATEWAY_KEY", "gateway-key-test", "TEST_LIMITED_KEY", "limited-key-test",
                    "TEST_DISABLED_KEY", "disabled-key-test",
                    "TEST_FIRST_UPSTREAM_KEY", "first-provider-key", "TEST_SECOND_UPSTREAM_KEY", "second-provider-key");
            return new GatewayConfig(json, CONFIG.toString(), secrets::get);
        }
    }

    @LocalServerPort int port;

    @Test
    void forwardsStreamingToolsAndMappedModel() throws Exception {
        int before = FIRST.size();
        HttpResponse<String> reply = chat("gateway-key-test", "primary-model", true);
        assertEquals(200, reply.statusCode());
        assertEquals("first", reply.headers().firstValue("X-Gateway-Provider").orElse(""));
        assertTrue(reply.headers().firstValue("Content-Type").orElse("").startsWith("text/event-stream"));
        assertTrue(reply.body().contains("tool_calls"));
        assertTrue(FIRST.size() > before);
        String sent = FIRST.getLast();
        assertTrue(sent.contains("\"model\":\"first-native\""));
        assertTrue(sent.contains("\"tools\""));
        assertTrue(sent.contains("Bearer first-provider-key"));
    }

    @Test
    void failsOverToSecondProviderOnRetryableStatus() throws Exception {
        int beforeFirst = FIRST.size(), beforeSecond = SECOND.size();
        HttpResponse<String> reply = chat("gateway-key-test", "fallback-model", false);
        assertEquals(200, reply.statusCode());
        assertEquals("second", reply.headers().firstValue("X-Gateway-Provider").orElse(""));
        assertTrue(FIRST.size() > beforeFirst);
        assertTrue(SECOND.size() > beforeSecond);
        assertTrue(SECOND.getLast().contains("\"model\":\"second-native\""));
    }

    @Test
    void rejectsMissingDisabledAndDisallowedKeys() throws Exception {
        assertEquals(401, chat("wrong-key", "primary-model", false).statusCode());
        assertEquals(403, chat("disabled-key-test", "primary-model", false).statusCode());
        assertEquals(403, chat("limited-key-test", "fallback-model", false).statusCode());
        assertEquals(200, chat("limited-key-test", "primary-model", false).statusCode());
        assertTrue(SECOND.getLast().contains("\"model\":\"second-native\""));
        assertEquals(429, chat("limited-key-test", "primary-model", false).statusCode());
    }

    private HttpResponse<String> chat(String key, String model, boolean stream) throws Exception {
        String body = "{\"model\":\"" + model + "\",\"messages\":[{\"role\":\"user\",\"content\":\"hello\"}],"
                + "\"stream\":" + stream + ",\"tools\":[{\"type\":\"function\",\"function\":{\"name\":\"calculate\"}}]}";
        return HTTP.send(HttpRequest.newBuilder(URI.create("http://127.0.0.1:" + port + "/v1/chat/completions"))
                .header("Authorization", "Bearer " + key).header("Content-Type", "application/json")
                .POST(HttpRequest.BodyPublishers.ofString(body)).build(), HttpResponse.BodyHandlers.ofString());
    }

    private static HttpServer upstream(CopyOnWriteArrayList<String> calls, boolean first) {
        try {
            HttpServer server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
            server.createContext("/v1/chat/completions", exchange -> {
                String body = new String(exchange.getRequestBody().readAllBytes(), StandardCharsets.UTF_8);
                calls.add(exchange.getRequestHeaders().getFirst("Authorization") + "|" + body);
                boolean fail = first && body.contains("fail-native");
                boolean stream = body.contains("\"stream\":true");
                byte[] reply = (fail ? "{\"error\":\"busy\"}" : stream
                        ? "data: {\"choices\":[{\"delta\":{\"tool_calls\":[]}}]}\n\ndata: [DONE]\n\n"
                        : "{\"choices\":[{\"message\":{\"role\":\"assistant\",\"content\":\"ok\"}}]}")
                        .getBytes(StandardCharsets.UTF_8);
                exchange.getResponseHeaders().set("Content-Type", stream && !fail ? "text/event-stream" : "application/json");
                exchange.sendResponseHeaders(fail ? 429 : 200, reply.length);
                exchange.getResponseBody().write(reply);
                exchange.close();
            });
            server.start();
            return server;
        } catch (Exception e) { throw new ExceptionInInitializerError(e); }
    }

    private static Path createTemp(String prefix, String suffix) {
        try { return Files.createTempFile(prefix, suffix); }
        catch (Exception e) { throw new ExceptionInInitializerError(e); }
    }

    @AfterAll
    static void stop() {
        P1.stop(0); P2.stop(0);
    }
}
