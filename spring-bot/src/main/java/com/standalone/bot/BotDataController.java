package com.standalone.bot;

import java.util.List;
import org.springframework.http.HttpStatus;
import org.springframework.http.CacheControl;
import org.springframework.http.HttpHeaders;
import org.springframework.http.MediaType;
import org.springframework.http.ResponseEntity;
import org.springframework.security.core.Authentication;
import org.springframework.web.bind.annotation.DeleteMapping;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.PutMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.ResponseStatus;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.servlet.mvc.method.annotation.SseEmitter;

@RestController
@RequestMapping("/api/bot-data")
public class BotDataController {
    private final BotDataService data;
    private final ChatEventHub events;
    private final LangGraphChatExecutor executor;
    private final KnowledgeService knowledge;
    private final BotMemoryService memories;

    public BotDataController(BotDataService data, ChatEventHub events, LangGraphChatExecutor executor, KnowledgeService knowledge, BotMemoryService memories) {
        this.data = data;
        this.events = events;
        this.executor = executor;
        this.knowledge = knowledge;
        this.memories = memories;
    }

    @GetMapping("/mcp-tools")
    public com.fasterxml.jackson.databind.JsonNode mcpTools() { return knowledge.mcpTools(); }

    @GetMapping("/bots")
    public List<BotDataService.Bot> bots(Authentication auth) { return data.bots(auth); }

    @PostMapping("/bots")
    @ResponseStatus(HttpStatus.CREATED)
    public BotDataService.Bot createBot(Authentication auth, @RequestBody BotDataService.BotInput input) {
        return data.createBot(auth, input);
    }

    @GetMapping("/bots/{botId}")
    public BotDataService.Bot bot(Authentication auth, @PathVariable String botId) { return data.bot(auth, botId); }

    @PutMapping("/bots/{botId}")
    public BotDataService.Bot updateBot(Authentication auth, @PathVariable String botId,
                                        @RequestBody BotDataService.BotInput input) {
        return data.updateBot(auth, botId, input);
    }

    @DeleteMapping("/bots/{botId}")
    @ResponseStatus(HttpStatus.NO_CONTENT)
    public void deleteBot(Authentication auth, @PathVariable String botId) {
        String user = data.ownerId(auth, botId, null);
        data.deleteBot(auth, botId);
        knowledge.removeBot(user, botId);
    }

    @GetMapping("/bots/{botId}/conversations")
    public List<BotDataService.Conversation> conversations(Authentication auth, @PathVariable String botId) {
        return data.conversations(auth, botId);
    }

    @GetMapping("/bots/{botId}/memories")
    public List<BotMemoryService.Memory> memories(Authentication auth, @PathVariable String botId) {
        return memories.list(auth, botId);
    }

    @PostMapping("/bots/{botId}/memories")
    @ResponseStatus(HttpStatus.CREATED)
    public BotMemoryService.Memory createMemory(Authentication auth, @PathVariable String botId,
                                                @RequestBody BotMemoryService.MemoryInput input) {
        return memories.create(auth, botId, input);
    }

    @PutMapping("/bots/{botId}/memories/{memoryId}")
    public BotMemoryService.Memory updateMemory(Authentication auth, @PathVariable String botId,
            @PathVariable String memoryId, @RequestBody BotMemoryService.MemoryInput input) {
        return memories.update(auth, botId, memoryId, input);
    }

    @DeleteMapping("/bots/{botId}/memories/{memoryId}")
    @ResponseStatus(HttpStatus.NO_CONTENT)
    public void deleteMemory(Authentication auth, @PathVariable String botId, @PathVariable String memoryId) {
        memories.delete(auth, botId, memoryId);
    }

    @PostMapping("/bots/{botId}/conversations")
    @ResponseStatus(HttpStatus.CREATED)
    public BotDataService.Conversation createConversation(Authentication auth, @PathVariable String botId,
            @RequestBody(required = false) BotDataService.ConversationInput input) {
        return data.createConversation(auth, botId, input);
    }

    @DeleteMapping("/bots/{botId}/conversations/{conversationId}")
    @ResponseStatus(HttpStatus.NO_CONTENT)
    public void deleteConversation(Authentication auth, @PathVariable String botId,
                                   @PathVariable String conversationId) {
        data.deleteConversation(auth, botId, conversationId);
    }

    @GetMapping("/bots/{botId}/conversations/{conversationId}/messages")
    public List<BotDataService.Message> messages(Authentication auth, @PathVariable String botId,
                                                  @PathVariable String conversationId) {
        return data.messages(auth, botId, conversationId);
    }

    @GetMapping("/bots/{botId}/conversations/{conversationId}/summary")
    public ResponseEntity<BotDataService.ConversationSummary> summary(Authentication auth,@PathVariable String botId,
            @PathVariable String conversationId) {
        var summary=data.summary(auth,botId,conversationId);
        return summary==null?ResponseEntity.noContent().build():ResponseEntity.ok(summary);
    }

    @PostMapping("/bots/{botId}/conversations/{conversationId}/summary/rebuild")
    public ResponseEntity<BotDataService.ConversationSummary> rebuildSummary(Authentication auth,@PathVariable String botId,
            @PathVariable String conversationId) {
        var summary=data.rebuildSummary(auth,botId,conversationId);
        return summary==null?ResponseEntity.noContent().build():ResponseEntity.ok(summary);
    }

    @DeleteMapping("/bots/{botId}/conversations/{conversationId}/summary")
    @ResponseStatus(HttpStatus.NO_CONTENT)
    public void clearSummary(Authentication auth,@PathVariable String botId,@PathVariable String conversationId) {
        data.clearSummary(auth,botId,conversationId);
    }

    @PostMapping("/bots/{botId}/conversations/{conversationId}/chat")
    public ResponseEntity<BotDataService.ChatTurn> chat(Authentication auth, @PathVariable String botId,
            @PathVariable String conversationId, @RequestBody ChatInput input) {
        if (!executor.enabled())
            throw new org.springframework.web.server.ResponseStatusException(
                    HttpStatus.SERVICE_UNAVAILABLE, "Agent service is not configured");
        String owner = data.ownerId(auth, botId, conversationId);
        BotDataService.ChatReceipt receipt = data.submitChat(auth, botId, conversationId,
                input == null ? null : input.text(), input == null ? null : input.requestId());
        if (receipt.created()) {
            events.historyChanged(owner, conversationId);
        }
        if (receipt.turn().status().equals("queued"))
            executor.dispatch(owner, botId, conversationId, receipt.turn().id());
        return new ResponseEntity<>(receipt.turn(),
                receipt.created() ? HttpStatus.CREATED : HttpStatus.OK);
    }

    @GetMapping("/bots/{botId}/conversations/{conversationId}/turns/{turnId}")
    public BotDataService.ChatTurn turn(Authentication auth, @PathVariable String botId,
            @PathVariable String conversationId, @PathVariable String turnId) {
        return data.turn(auth, botId, conversationId, turnId);
    }

    @GetMapping("/bots/{botId}/conversations/{conversationId}/turns/latest")
    public ResponseEntity<BotDataService.ChatTurn> latestTurn(Authentication auth, @PathVariable String botId,
            @PathVariable String conversationId) {
        BotDataService.ChatTurn turn = data.latestTurn(auth, botId, conversationId);
        return turn == null ? ResponseEntity.noContent().build() : ResponseEntity.ok(turn);
    }

    @GetMapping("/bots/{botId}/conversations/{conversationId}/turns/{turnId}/tools")
    public List<BotDataService.ToolCall> toolCalls(Authentication auth, @PathVariable String botId,
            @PathVariable String conversationId, @PathVariable String turnId) {
        return data.toolCalls(auth, botId, conversationId, turnId);
    }

    @GetMapping("/bots/{botId}/conversations/{conversationId}/turns/{turnId}/approval")
    public ResponseEntity<com.fasterxml.jackson.databind.JsonNode> approval(Authentication auth, @PathVariable String botId,
            @PathVariable String conversationId, @PathVariable String turnId) {
        var value = data.approval(auth, botId, conversationId, turnId);
        return value == null ? ResponseEntity.noContent().build() : ResponseEntity.ok(value);
    }

    @PostMapping("/bots/{botId}/conversations/{conversationId}/turns/{turnId}/continue")
    public BotDataService.ChatTurn continueTurn(Authentication auth, @PathVariable String botId,
            @PathVariable String conversationId, @PathVariable String turnId, @RequestBody TurnDecision decision) {
        if (decision == null || (decision.approvalId() == null) != (decision.approved() == null)
                || (decision.approvalId() != null && (decision.approvalId().length() > 128 || decision.abandon())))
            throw new org.springframework.web.server.ResponseStatusException(HttpStatus.BAD_REQUEST, "Invalid turn decision");
        String user = data.ownerId(auth, botId, conversationId);
        if (data.continueTurn(user, botId, conversationId, turnId, decision.approvalId(), decision.approved(), decision.abandon())
                && !decision.abandon())
            executor.dispatch(user, botId, conversationId, turnId);
        return data.turn(auth, botId, conversationId, turnId);
    }

    public record TurnDecision(String approvalId, Boolean approved, boolean abandon) {}

    @GetMapping("/bots/{botId}/conversations/{conversationId}/turns/{turnId}/sources")
    public List<KnowledgeService.Source> sources(Authentication auth, @PathVariable String botId,
            @PathVariable String conversationId, @PathVariable String turnId) {
        return knowledge.sources(auth,botId,conversationId,turnId);
    }

    @GetMapping(value = "/bots/{botId}/conversations/{conversationId}/events", produces = MediaType.TEXT_EVENT_STREAM_VALUE)
    public ResponseEntity<SseEmitter> chatEvents(Authentication auth, @PathVariable String botId,
            @PathVariable String conversationId) {
        String owner = data.ownerId(auth, botId, conversationId);
        HttpHeaders headers = new HttpHeaders();
        headers.setContentType(MediaType.TEXT_EVENT_STREAM);
        headers.setCacheControl(CacheControl.noStore().cachePrivate());
        headers.set("X-Accel-Buffering", "no");
        return new ResponseEntity<>(events.subscribe(owner, conversationId), headers, HttpStatus.OK);
    }

    public record ChatInput(String text, String requestId) {}
}
