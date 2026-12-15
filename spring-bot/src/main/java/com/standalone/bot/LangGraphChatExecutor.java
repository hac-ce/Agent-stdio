package com.standalone.bot;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import jakarta.annotation.PreDestroy;
import java.io.BufferedReader;
import java.io.IOException;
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
    private final HttpClient http = HttpClient.newBuilder()
            .version(HttpClient.Version.HTTP_1_1).connectTimeout(Duration.ofSeconds(5)).build();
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
            var execution = data.execution(userId, turnId);
            ObjectNode body;
            if (execution == null) {
                String question = context.messages().getLast().content();
                var retrieved = knowledge.retrieve(userId, botId, question);
                String reference = retrieved.prompt() + "\n" + memories.context(userId, botId);
                // Fit history with the model's real tokenizer first, so everything older is summarized, not dropped.
                context = fitHistory(context, reference);
                String summary = compactHistory(userId, botId, conversationId, turnId, context, route);
                body = json.valueToTree(new SpringRequest(userId, context.botId(), context.conversationId(), turnId, model,
                        context.systemPrompt(), reference, summary,
                        context.messages(), context.mode().equals("agent") ? context.tools() : List.of(),
                        context.review() == null ? null : new ReviewRequest(context.review().model(),
                                context.review().systemPrompt(), retrieved.prompt(),
                                retrieved.sources().stream().map(KnowledgeService.Source::label).toList())));
                data.saveExecution(userId, turnId, body.toString(), retrieved.sources());
            } else {
                body = (ObjectNode) json.readTree(execution.input());
                if (execution.decision() != null) {
                    body.put("approvalId", execution.decision().path("id").asText());
                    body.put("approved", execution.decision().path("approved").asBoolean());
                }
            }
            body.set("gateway", json.valueToTree(new Gateway(route.baseUrl(), route.apiKey())));
            if (body.get("review") instanceof ObjectNode review) {
                try {
                    var reviewer = context.review();
                    var reviewerRoute = sources.resolve(userId, reviewer.modelSource(), reviewer.model());
                    review.set("gateway", json.valueToTree(new Gateway(reviewerRoute.baseUrl(), reviewerRoute.apiKey())));
                } catch (ResponseStatusException e) {
                    body.remove("review");
                    data.recordToolCall(userId, botId, conversationId, turnId, "bot_review", false, "bot-review");
                }
            }
            HttpRequest request = HttpRequest.newBuilder(agentEndpoint)
                    .timeout(Duration.ofSeconds(150))
                    .header("Authorization", "Bearer " + agentToken)
                    .header("Content-Type", "application/json")
                    .POST(HttpRequest.BodyPublishers.ofString(json.writeValueAsString(body), StandardCharsets.UTF_8))
                    .build();
            // A resumed turn may be the first request after the Agent process was replaced.
            String answer = null;
            JsonNode pendingApproval = null;
            boolean saveMemory = false;
            try (var reconnect = execution == null ? null : HttpClient.newBuilder().version(HttpClient.Version.HTTP_1_1)
                    .connectTimeout(Duration.ofSeconds(5)).build()) {
                var response = (reconnect == null ? http : reconnect).send(request, HttpResponse.BodyHandlers.ofInputStream());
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
                    if (type.equals("approval")) {
                        if (!event.path("id").isTextual() || !event.path("actions").isArray())
                            throw new IllegalStateException("Invalid approval event");
                        pendingApproval = event;
                    }
                    if (type.equals("tool")) {
                        if (!event.path("ok").isBoolean()) throw new IllegalStateException("Invalid tool event");
                        data.recordToolCall(userId, botId, conversationId, turnId,
                                event.path("name").asText(), event.path("ok").asBoolean(), event.path("callId").asText(""));
                        if (event.path("name").asText().equals("remember")) {
                            if (!event.path("ok").asBoolean()) throw new IllegalStateException("Memory tool failed");
                            saveMemory = true;
                        }
                    }
                    if (type.equals("done")) {
                        answer = event.path("text").asText("");
                        saveMemory |= event.path("saveMemory").asBoolean();
                        break;
                    }
                }
                }
            }
            if (pendingApproval != null) {
                data.pauseTurn(userId, conversationId, turnId, pendingApproval);
                return;
            }
            if (answer == null) {
                data.interruptTurn(userId, conversationId, turnId);
                return;
            }
            if (answer.isBlank()) throw new IllegalStateException("LangGraph returned no answer");
            KnowledgeService.validateCitations(answer, knowledge.savedSources(userId, turnId));
            if (saveMemory) memories.saveFromTurn(userId, botId, conversationId, turnId);
            data.completeTurn(userId, botId, conversationId, turnId, answer);
        } catch (InterruptedException | IOException e) {
            log.warn("Chat turn {} connection interrupted: {}", turnId, e.getClass().getSimpleName());
            if (e instanceof InterruptedException) Thread.currentThread().interrupt();
            data.interruptTurn(userId, conversationId, turnId);
        } catch (Exception e) {
            log.warn("Chat turn {} failed: {}", turnId, e.getClass().getSimpleName());
            try { data.failTurn(userId, botId, conversationId, turnId); }
            catch (RuntimeException failure) { log.warn("Could not mark chat turn {} failed", turnId); }
        }
    }

    /** Byte estimate used only when the agent's token counter is unreachable (the previous behaviour). */
    static int fallbackKept(List<BotDataService.ContextMessage> messages, int fixedEstimate) {
        int used = fixedEstimate, kept = 0;
        for (int i = messages.size() - 1; i >= 0; i--) {
            int cost = (messages.get(i).content().getBytes(StandardCharsets.UTF_8).length + 2) / 3 + 8;
            if (kept > 0 && used + cost > 10_000) break;
            used += cost; kept++;
        }
        return kept;
    }

    private BotDataService.ContextSnapshot fitHistory(BotDataService.ContextSnapshot context, String reference) {
        var messages = context.messages();
        int kept;
        try {
            var input = json.createObjectNode().put("model", context.model());
            input.putArray("fixed").add(context.systemPrompt()).add(reference);
            input.put("summary", context.summary() == null ? "" : context.summary());
            var array = input.putArray("messages");
            for (var message : messages) array.addObject().put("role", message.role()).put("content", message.content());
            var request = HttpRequest.newBuilder(agentEndpoint.resolve("/internal/context/fit"))
                    .timeout(Duration.ofSeconds(10))
                    .header("Authorization", "Bearer " + agentToken).header("Content-Type", "application/json")
                    .POST(HttpRequest.BodyPublishers.ofString(input.toString())).build();
            var response = http.send(request, HttpResponse.BodyHandlers.ofString(StandardCharsets.UTF_8));
            kept = response.statusCode() == 200 ? json.readTree(response.body()).path("kept").asInt(-1) : -1;
            if (kept < 1 || kept > messages.size()) throw new IllegalStateException("Invalid fit response");
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw new IllegalStateException("Chat executor interrupted", e);
        } catch (Exception e) {
            log.warn("Token counter unavailable, using byte estimate: {}", e.getClass().getSimpleName());
            kept = fallbackKept(messages, (context.systemPrompt().length() + reference.length()) / 2);
        }
        if (kept == messages.size()) return context;
        var recent = messages.subList(messages.size() - kept, messages.size());
        long oldest = recent.getFirst().id() > 0 ? recent.getFirst().id() : context.oldestMessageId();
        return new BotDataService.ContextSnapshot(context.botId(), context.conversationId(), context.model(),
                context.systemPrompt(), List.copyOf(recent), context.mode(), context.tools(), context.modelSource(),
                context.summary(), context.review(), oldest);
    }

    private String compactHistory(String userId, String botId, String conversationId, String turnId,
            BotDataService.ContextSnapshot context, ModelSourceService.Route route) {
        String fallback = context.summary();
        try {
            var batch = data.compactionBatch(userId, botId, conversationId, turnId, context.oldestMessageId());
            if (batch == null) return fallback;
            fallback = batch.excerpts();
            if (!batch.shouldCompact()) return fallback;
            var input = new CompactRequest(context.model(), new Gateway(route.baseUrl(), route.apiKey()),
                    batch.previous().content(), batch.messages());
            var request = HttpRequest.newBuilder(agentEndpoint.resolve("/internal/context/compact"))
                    .timeout(Duration.ofSeconds(25))
                    .header("Authorization", "Bearer " + agentToken)
                    .header("Content-Type", "application/json")
                    .POST(HttpRequest.BodyPublishers.ofString(json.writeValueAsString(input)))
                    .build();
            var response = http.send(request, HttpResponse.BodyHandlers.ofString(StandardCharsets.UTF_8));
            if (response.statusCode() != 200) return fallback;
            String summary = json.readTree(response.body()).path("summary").asText("");
            if (summary.isBlank() || summary.length() > 4000) return fallback;
            return data.saveCompaction(userId, conversationId, turnId, batch, summary) ? summary : context.summary();
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw new IllegalStateException("Chat executor interrupted", e);
        } catch (Exception e) {
            log.warn("Context compaction unavailable for turn {}: {}", turnId, e.getClass().getSimpleName());
            return fallback;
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
    private record CompactRequest(String model, Gateway gateway, String previous, List<BotDataService.ContextMessage> messages) {}
    private record ReviewRequest(String model, String system, String evidence, List<String> sourceLabels) {}
    private record SpringRequest(String userId, String botId, String conversationId, String turnId, String model, String system, String ragContext, String summary,
            List<BotDataService.ContextMessage> messages, List<String> tools, ReviewRequest review) {}
}
