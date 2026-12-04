package com.standalone.bot;

import com.fasterxml.jackson.databind.ObjectMapper;
import jakarta.annotation.PreDestroy;
import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.List;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.ThreadPoolExecutor;
import java.util.concurrent.TimeUnit;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Service;
import org.springframework.web.server.ResponseStatusException;

/** Executes Spring-owned chat turns through the loopback LangGraph service. */
@Service
public class LangGraphChatExecutor {
    private static final Logger log = LoggerFactory.getLogger(LangGraphChatExecutor.class);
    private final BotDataService data;
    private final ObjectMapper json;
    private final HttpClient http = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(5)).build();
    private final ThreadPoolExecutor workers = new ThreadPoolExecutor(4, 4, 0, TimeUnit.SECONDS,
            new ArrayBlockingQueue<>(64), Thread.ofPlatform().daemon(true).name("spring-chat-", 0).factory());
    private final URI agentEndpoint;
    private final String agentToken;
    private final ModelSourceService sources;
    private final KnowledgeService knowledge;
    private final BotMemoryService memories;

    public LangGraphChatExecutor(BotDataService data, ObjectMapper json, ModelSourceService sources, KnowledgeService knowledge, BotMemoryService memories,
            @Value("${bot.langgraph.url:}") String agentUrl,
            @Value("${bot.langgraph.token:}") String agentToken) {
        this.data = data;
        this.json = json;
        this.sources = sources;
        this.knowledge = knowledge;
        this.memories = memories;
        if (agentUrl.isBlank()) {
            this.agentEndpoint = null;
        } else {
            URI base = validateLoopback(agentUrl, "");
            if (agentToken.isBlank() || !sources.enabled())
                throw new IllegalStateException("Spring LangGraph token and Spring source registry are required");
            this.agentEndpoint = base.resolve("/spring/turns");
        }
        this.agentToken = agentToken;
    }

    public boolean enabled() { return agentEndpoint != null; }

    public void dispatch(String userId, String botId, String conversationId, String turnId) {
        if (!enabled()) return;
        try {
            workers.execute(() -> execute(userId, botId, conversationId, turnId));
        } catch (RuntimeException e) {
            log.warn("Chat executor queue rejected turn {}", turnId);
            data.failTurn(userId, botId, conversationId, turnId);
        }
    }

    private void execute(String userId, String botId, String conversationId, String turnId) {
        try {
            BotDataService.ContextSnapshot context = data.claimTurn(userId, botId, conversationId, turnId);
            if (context == null) return;
            String model = context.model();
            ModelSourceService.Route route = sources.resolve(userId, context.modelSource(), model);
            String question = context.messages().getLast().content();
            KnowledgeService.Context retrieved = knowledge.retrieve(userId, botId, question, turnId);
            String externalContext = retrieved.prompt() + "\n" + memories.context(userId, botId);
            ReviewRequest review = null;
            if (context.review() != null) {
                var reviewer = context.review();
                try {
                    var reviewerRoute = sources.resolve(userId, reviewer.modelSource(), reviewer.model());
                    review = new ReviewRequest(reviewer.model(), reviewer.systemPrompt(),
                            new Gateway(reviewerRoute.baseUrl(), reviewerRoute.apiKey()), retrieved.prompt(),
                            retrieved.sources().stream().map(KnowledgeService.Source::label).toList());
                } catch (ResponseStatusException e) {
                    data.recordToolCall(userId, botId, conversationId, turnId, "bot_review", false);
                }
            }
            var body = new SpringRequest(userId, context.botId(), context.conversationId(), model,
                    context.systemPrompt(), externalContext, context.summary(), context.messages(),
                    context.mode().equals("agent") ? context.tools() : List.of(),
                    new Gateway(route.baseUrl(), route.apiKey()), review);
            HttpRequest request = HttpRequest.newBuilder(agentEndpoint)
                    .timeout(Duration.ofSeconds(150))
                    .header("Authorization", "Bearer " + agentToken)
                    .header("Content-Type", "application/json")
                    .POST(HttpRequest.BodyPublishers.ofString(json.writeValueAsString(body), StandardCharsets.UTF_8))
                    .build();
            HttpResponse<java.io.InputStream> response = http.send(request, HttpResponse.BodyHandlers.ofInputStream());
            String answer = null;
            boolean saveMemory = false;
            try (var reader = new BufferedReader(new InputStreamReader(response.body(), StandardCharsets.UTF_8))) {
                if (response.statusCode() != 200) throw new IllegalStateException("LangGraph HTTP status " + response.statusCode());
                int bytes = 0;
                String line;
                while ((line = reader.readLine()) != null) {
                    bytes += line.length();
                    if (bytes > 1_000_000) throw new IllegalStateException("LangGraph response too large");
                    var event = json.readTree(line);
                    String type = event.path("type").asText();
                    if (type.equals("error")) throw new IllegalStateException("LangGraph reported an error");
                    if (type.equals("tool")) {
                        if (!event.path("ok").isBoolean()) throw new IllegalStateException("Invalid tool event");
                        data.recordToolCall(userId, botId, conversationId, turnId,
                                event.path("name").asText(), event.path("ok").asBoolean());
                        if (event.path("name").asText().equals("remember")) {
                            if (!event.path("ok").asBoolean()) throw new IllegalStateException("Memory tool failed");
                            saveMemory = true;
                        }
                    }
                    if (type.equals("done")) {
                        answer = event.path("text").asText("");
                        break;
                    }
                }
            }
            if (answer == null || answer.isBlank()) throw new IllegalStateException("LangGraph returned no answer");
            KnowledgeService.validateCitations(answer, retrieved.sources());
            if (saveMemory) memories.saveFromTurn(userId, botId, conversationId, turnId);
            data.completeTurn(userId, botId, conversationId, turnId, answer);
        } catch (Exception e) {
            log.warn("Chat turn {} failed: {}", turnId, e.getClass().getSimpleName());
            try { data.failTurn(userId, botId, conversationId, turnId); }
            catch (RuntimeException failure) { log.warn("Could not mark chat turn {} failed", turnId); }
        }
    }

    private static URI validateLoopback(String value, String expectedPath) {
        try {
            URI uri = URI.create(value);
            String path = uri.getPath();
            if (!"http".equals(uri.getScheme()) || !InternalHosts.allowed(uri.getHost(), "BOT_AGENT_HOST")
                    || uri.getPort() < 1 || uri.getUserInfo() != null || uri.getQuery() != null
                    || uri.getFragment() != null || !(expectedPath.equals(path) || expectedPath.isEmpty() && "/".equals(path)))
                throw new IllegalArgumentException();
            return uri;
        } catch (RuntimeException e) {
            throw new IllegalStateException("Spring LangGraph and gateway URLs must be loopback HTTP endpoints", e);
        }
    }

    @PreDestroy
    public void shutdown() { workers.shutdownNow(); }

    private record Gateway(String baseUrl, String apiKey) {}
    private record ReviewRequest(String model, String system, Gateway gateway, String evidence, List<String> sourceLabels) {}
    private record SpringRequest(String userId, String botId, String conversationId, String model, String system, String ragContext, String summary,
            List<BotDataService.ContextMessage> messages, List<String> tools, Gateway gateway, ReviewRequest review) {}
}
