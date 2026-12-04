package com.standalone.bot;

import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.core.type.TypeReference;
import com.fasterxml.jackson.databind.ObjectMapper;
import java.sql.Connection;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.UUID;
import org.springframework.http.HttpStatus;
import org.springframework.security.core.Authentication;
import org.springframework.stereotype.Service;
import org.springframework.web.server.ResponseStatusException;

@Service
public class BotDataService {
    private static final List<String> SUPPORTED_TOOLS = List.of(
            "current_time", "calculate", "convert_units", "date_difference", "web_search", "workspace_file", "remember");
    private final BotStore store;
    private final UserService users;
    private final ObjectMapper json;
    private final ChatEventHub events;

    public BotDataService(BotStore store, UserService users, ObjectMapper json, ChatEventHub events) {
        this.store = store;
        this.users = users;
        this.json = json;
        this.events = events;
    }

    private Connection open(Authentication auth) throws SQLException {
        UserService.BotUser user = users.find(auth.getName());
        if (!user.active() || !List.of("admin", "member").contains(user.role()))
            throw new ResponseStatusException(HttpStatus.FORBIDDEN, "Bot access denied");
        return store.open(user.id());
    }

    public List<Bot> bots(Authentication auth) {
        try (Connection db = open(auth); var query = db.prepareStatement(
                "SELECT id,name,system_prompt,default_model,mode,tools_json,created_at,updated_at,model_source,review_bot_id FROM bots ORDER BY created_at DESC")) {
            try (var rows = query.executeQuery()) {
                List<Bot> result = new ArrayList<>();
                while (rows.next()) result.add(bot(rows));
                return result;
            }
        } catch (SQLException e) { throw unavailable(e); }
    }

    public Bot bot(Authentication auth, String id) {
        try (Connection db = open(auth)) { return requireBot(db, id); }
        catch (SQLException e) { throw unavailable(e); }
    }

    public Bot createBot(Authentication auth, BotInput input) {
        validateBot(input);
        String mode = normalizedMode(input);
        List<String> requestedTools = normalizedTools(input);
        String source = normalizedSource(input);
        validateModeAndTools(mode, requestedTools);
        List<String> tools = toolsForMode(mode);
        validateSource(source);
        String id = UUID.randomUUID().toString();
        long now = System.currentTimeMillis();
        try (Connection db = open(auth); var insert = db.prepareStatement(
                "INSERT INTO bots(id,name,system_prompt,default_model,mode,tools_json,created_at,updated_at,model_source,review_bot_id) VALUES(?,?,?,?,?,?,?,?,?,?)")) {
            db.setAutoCommit(false);
            String reviewerId = validateReviewer(db, id, input.reviewBotId());
            insert.setString(1, id);
            insert.setString(2, input.name().trim());
            insert.setString(3, input.systemPrompt() == null ? "" : input.systemPrompt());
            insert.setString(4, input.defaultModel() == null ? "" : input.defaultModel().trim());
            insert.setString(5, mode);
            insert.setString(6, toolsJson(tools));
            insert.setLong(7, now);
            insert.setLong(8, now);
            insert.setString(9, source);
            insert.setString(10, reviewerId);
            insert.executeUpdate();
            db.commit();
            return new Bot(id, input.name().trim(), input.systemPrompt() == null ? "" : input.systemPrompt(),
                    input.defaultModel() == null ? "" : input.defaultModel().trim(), mode, tools, now, now, source, reviewerId);
        } catch (SQLException e) { throw unavailable(e); }
    }

    public Bot updateBot(Authentication auth, String id, BotInput input) {
        validateBot(input);
        try (Connection db = open(auth)) {
            db.setAutoCommit(false);
            Bot existing = requireBot(db, id);
            String mode = input.mode() == null ? existing.mode() : input.mode();
            List<String> requestedTools = input.tools() == null ? List.of() : input.tools();
            String source = input.modelSource() == null ? existing.modelSource() : input.modelSource();
            validateModeAndTools(mode, requestedTools);
            List<String> tools = toolsForMode(mode);
            validateSource(source);
            String reviewerId = input.reviewBotId() == null ? existing.reviewBotId()
                    : validateReviewer(db, id, input.reviewBotId());
            try (var update = db.prepareStatement(
                    "UPDATE bots SET name=?,system_prompt=?,default_model=?,mode=?,tools_json=?,updated_at=?,model_source=?,review_bot_id=? WHERE id=?")) {
                update.setString(1, input.name().trim());
                update.setString(2, input.systemPrompt() == null ? "" : input.systemPrompt());
                update.setString(3, input.defaultModel() == null ? "" : input.defaultModel().trim());
                update.setString(4, mode);
                update.setString(5, toolsJson(tools));
                update.setLong(6, System.currentTimeMillis());
                update.setString(7, source);
                update.setString(8, reviewerId);
                update.setString(9, id);
                update.executeUpdate();
            }
            Bot updated = requireBot(db, id);
            db.commit();
            return updated;
        } catch (SQLException e) { throw unavailable(e); }
    }

    public void deleteBot(Authentication auth, String id) {
        try (Connection db = open(auth)) {
            requireBot(db, id);
            try (var active = db.prepareStatement("SELECT 1 FROM chat_turns WHERE conversation_id IN (SELECT id FROM conversations WHERE bot_id=?) AND status IN ('queued','running') LIMIT 1")) {
                active.setString(1, id);
                try (var rows = active.executeQuery()) {
                    if (rows.next()) throw new ResponseStatusException(HttpStatus.CONFLICT, "Cannot delete a Bot while a reply is running");
                }
            }
            db.setAutoCommit(false);
            try {
                try (var toolCalls = db.prepareStatement("DELETE FROM tool_calls WHERE turn_id IN (SELECT id FROM chat_turns WHERE conversation_id IN (SELECT id FROM conversations WHERE bot_id=?))");
                     var turns = db.prepareStatement("DELETE FROM chat_turns WHERE conversation_id IN (SELECT id FROM conversations WHERE bot_id=?)");
                     var requests = db.prepareStatement("DELETE FROM chat_requests WHERE conversation_id IN (SELECT id FROM conversations WHERE bot_id=?)");
                     var messages = db.prepareStatement("DELETE FROM messages WHERE conversation_id IN (SELECT id FROM conversations WHERE bot_id=?)");
                     var sources = db.prepareStatement("DELETE FROM turn_sources WHERE turn_id IN (SELECT id FROM chat_turns WHERE conversation_id IN (SELECT id FROM conversations WHERE bot_id=?))");
                     var conversations = db.prepareStatement("DELETE FROM conversations WHERE bot_id=?");
                     var summaries = db.prepareStatement("DELETE FROM conversation_summaries WHERE conversation_id IN (SELECT id FROM conversations WHERE bot_id=?)");
                     var memories = db.prepareStatement("DELETE FROM bot_memories WHERE bot_id=?");
                     var reviewerLinks = db.prepareStatement("UPDATE bots SET review_bot_id=NULL WHERE review_bot_id=?");
                     var bot = db.prepareStatement("DELETE FROM bots WHERE id=?")) {
                    sources.setString(1, id); sources.executeUpdate();
                    toolCalls.setString(1, id); toolCalls.executeUpdate();
                    turns.setString(1, id); turns.executeUpdate();
                    requests.setString(1, id); requests.executeUpdate();
                    messages.setString(1, id); messages.executeUpdate();
                    summaries.setString(1,id);summaries.executeUpdate();
                    conversations.setString(1, id); conversations.executeUpdate();
                    memories.setString(1, id); memories.executeUpdate();
                    reviewerLinks.setString(1, id); reviewerLinks.executeUpdate();
                    bot.setString(1, id); bot.executeUpdate();
                }
                db.commit();
            } catch (SQLException e) { db.rollback(); throw e; }
        } catch (SQLException e) { throw unavailable(e); }
    }

    public List<Conversation> conversations(Authentication auth, String botId) {
        try (Connection db = open(auth)) {
            requireBot(db, botId);
            try (var query = db.prepareStatement(
                    "SELECT id,bot_id,title,model,created_at,updated_at FROM conversations WHERE bot_id=? ORDER BY updated_at DESC")) {
                query.setString(1, botId);
                try (var rows = query.executeQuery()) {
                    List<Conversation> result = new ArrayList<>();
                    while (rows.next()) result.add(conversation(rows));
                    return result;
                }
            }
        } catch (SQLException e) { throw unavailable(e); }
    }

    public Conversation createConversation(Authentication auth, String botId, ConversationInput input) {
        try (Connection db = open(auth)) {
            requireBot(db, botId);
            String id = UUID.randomUUID().toString();
            String title = input == null || input.title() == null ? "" : input.title().trim();
            if (title.length() > 200) throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "Conversation title too long");
            long now = System.currentTimeMillis();
            try (var insert = db.prepareStatement(
                    "INSERT INTO conversations(id,bot_id,title,model,created_at,updated_at) VALUES(?,?,?,?,?,?)")) {
                insert.setString(1, id); insert.setString(2, botId); insert.setString(3, title);
                insert.setString(4, ""); insert.setLong(5, now); insert.setLong(6, now);
                insert.executeUpdate();
            }
            return new Conversation(id, botId, title, "", now, now);
        } catch (SQLException e) { throw unavailable(e); }
    }

    public void deleteConversation(Authentication auth, String botId, String conversationId) {
        try (Connection db = open(auth)) {
            requireConversation(db, botId, conversationId);
            try (var active = db.prepareStatement("SELECT 1 FROM chat_turns WHERE conversation_id=? AND status IN ('queued','running') LIMIT 1")) {
                active.setString(1, conversationId);
                try (var rows = active.executeQuery()) {
                    if (rows.next()) throw new ResponseStatusException(HttpStatus.CONFLICT, "Cannot delete a conversation while a reply is running");
                }
            }
            db.setAutoCommit(false);
            try (var toolCalls = db.prepareStatement("DELETE FROM tool_calls WHERE turn_id IN (SELECT id FROM chat_turns WHERE conversation_id=?)");
                 var sources = db.prepareStatement("DELETE FROM turn_sources WHERE turn_id IN (SELECT id FROM chat_turns WHERE conversation_id=?)");
                 var turns = db.prepareStatement("DELETE FROM chat_turns WHERE conversation_id=?");
                 var requests = db.prepareStatement("DELETE FROM chat_requests WHERE conversation_id=?");
                 var messages = db.prepareStatement("DELETE FROM messages WHERE conversation_id=?");
                 var summary = db.prepareStatement("DELETE FROM conversation_summaries WHERE conversation_id=?");
                 var linkedMemories = db.prepareStatement("UPDATE bot_memories SET source_conversation_id=NULL,source_message_id=NULL WHERE source_conversation_id=?");
                 var conversation = db.prepareStatement("DELETE FROM conversations WHERE id=? AND bot_id=?")) {
                toolCalls.setString(1, conversationId); toolCalls.executeUpdate();
                sources.setString(1, conversationId); sources.executeUpdate();
                turns.setString(1, conversationId); turns.executeUpdate();
                requests.setString(1, conversationId); requests.executeUpdate();
                messages.setString(1, conversationId); messages.executeUpdate();
                summary.setString(1,conversationId);summary.executeUpdate();
                linkedMemories.setString(1,conversationId);linkedMemories.executeUpdate();
                conversation.setString(1, conversationId); conversation.setString(2, botId); conversation.executeUpdate();
                db.commit();
            } catch (SQLException e) { db.rollback(); throw e; }
        } catch (SQLException e) { throw unavailable(e); }
    }

    public List<Message> messages(Authentication auth, String botId, String conversationId) {
        try (Connection db = open(auth)) {
            requireConversation(db, botId, conversationId);
            try (var query = db.prepareStatement(
                    "SELECT id,conversation_id,role,content,created_at FROM messages WHERE conversation_id=? ORDER BY id")) {
                query.setString(1, conversationId);
                try (var rows = query.executeQuery()) {
                    List<Message> result = new ArrayList<>();
                    while (rows.next()) result.add(message(rows));
                    return result;
                }
            }
        } catch (SQLException e) { throw unavailable(e); }
    }

    public ChatReceipt submitChat(Authentication auth, String botId, String conversationId,
                                  String text, String requestId) {
        validateUserMessage(new MessageInput("user", text));
        if (requestId == null || !requestId.matches("[A-Za-z0-9_-]{8,80}"))
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "Invalid request ID");
        try (Connection db = open(auth)) {
            db.setAutoCommit(false);
            try {
                Bot bot = requireBot(db, botId);
                Conversation conversation = requireConversation(db, botId, conversationId);
                expireStaleTurns(db, conversationId);
                try (var query = db.prepareStatement("SELECT message_id,content FROM chat_requests WHERE conversation_id=? AND request_id=?")) {
                    query.setString(1, conversationId); query.setString(2, requestId);
                    try (var rows = query.executeQuery()) {
                        if (rows.next()) {
                            if (!text.equals(rows.getString(2)))
                                throw new ResponseStatusException(HttpStatus.CONFLICT, "Request ID used for different message");
                            ChatTurn previous = requireTurnByMessage(db, conversationId, rows.getLong(1));
                            db.commit();
                            return new ChatReceipt(previous, false);
                        }
                    }
                }
                try (var active = db.prepareStatement("SELECT 1 FROM chat_turns WHERE conversation_id=? AND status IN ('queued','running') LIMIT 1")) {
                    active.setString(1, conversationId);
                    try (var rows = active.executeQuery()) {
                        if (rows.next()) throw new ResponseStatusException(HttpStatus.CONFLICT, "A chat turn is already active");
                    }
                }
                Message message = insertUserMessage(db, conversationId, text);
                if (conversation.title().isBlank() || conversation.title().equals("新对话")) {
                    String title = text.replaceAll("\\s+", " ").trim();
                    int count = title.codePointCount(0, title.length());
                    if (count > 48) title = title.substring(0, title.offsetByCodePoints(0, 48)) + "…";
                    try (var update = db.prepareStatement("UPDATE conversations SET title=?,updated_at=? WHERE id=?")) {
                        update.setString(1, title);
                        update.setLong(2, System.currentTimeMillis());
                        update.setString(3, conversationId);
                        update.executeUpdate();
                    }
                }
                String context = contextSnapshot(db, bot, conversation, conversationId);
                String turnId = UUID.randomUUID().toString();
                long now = System.currentTimeMillis();
                try (var insert = db.prepareStatement("INSERT INTO chat_turns(id,conversation_id,user_message_id,status,context_json,created_at) VALUES(?,?,?,'queued',?,?)")) {
                    insert.setString(1, turnId); insert.setString(2, conversationId);
                    insert.setLong(3, message.id()); insert.setString(4, context);
                    insert.setLong(5, now); insert.executeUpdate();
                }
                try (var insert = db.prepareStatement("INSERT INTO chat_requests(conversation_id,request_id,message_id,content) VALUES(?,?,?,?)")) {
                    insert.setString(1, conversationId); insert.setString(2, requestId);
                    insert.setLong(3, message.id()); insert.setString(4, text); insert.executeUpdate();
                }
                db.commit();
                return new ChatReceipt(new ChatTurn(turnId, conversationId, message.id(), "queued", null, "", now, null, null), true);
            } catch (SQLException | RuntimeException e) { db.rollback(); throw e; }
        } catch (SQLException e) { throw unavailable(e); }
    }

    private String contextSnapshot(Connection db, Bot bot, Conversation conversation, String conversationId) throws SQLException {
        List<ContextMessage> recent = new ArrayList<>();
        int tokenEstimate = (bot.systemPrompt().getBytes(java.nio.charset.StandardCharsets.UTF_8).length + 2) / 3;
        long oldestIncluded = Long.MAX_VALUE;
        try (var query = db.prepareStatement("SELECT id,role,content FROM messages WHERE conversation_id=? ORDER BY id DESC LIMIT 20")) {
            query.setString(1, conversationId);
            try (var rows = query.executeQuery()) {
                while (rows.next()) {
                    String role = rows.getString(2), content = rows.getString(3);
                    int cost = (content.getBytes(java.nio.charset.StandardCharsets.UTF_8).length + 2) / 3 + 8;
                    if (tokenEstimate + cost > 10_000 && !recent.isEmpty()) break;
                    recent.add(new ContextMessage(role, content));
                    tokenEstimate += cost;
                    oldestIncluded = rows.getLong(1);
                }
            }
        }
        Collections.reverse(recent);
        String summary = updateExtractiveSummary(db, conversationId, oldestIncluded);
        String model = conversation.model().isBlank() ? bot.defaultModel() : conversation.model();
        ReviewSnapshot review = null;
        if (bot.reviewBotId() != null) {
            Bot reviewer = requireBot(db, bot.reviewBotId());
            review = new ReviewSnapshot(reviewer.defaultModel(), reviewer.systemPrompt(), reviewer.modelSource());
        }
        try {
            return json.writeValueAsString(new ContextSnapshot(bot.id(), conversationId, model, bot.systemPrompt(), recent,
                    bot.mode(), toolsForMode(bot.mode()), bot.modelSource(), summary, review));
        } catch (JsonProcessingException e) { throw new SQLException("Cannot serialize chat context", e); }
    }

    /** Compact older history without inventing facts: each line is a bounded verbatim message excerpt. */
    private static String updateExtractiveSummary(Connection db,String conversationId,long oldestIncluded) throws SQLException {
        long covered=0;String summary="";
        try(var query=db.prepareStatement("SELECT covered_message_id,summary FROM conversation_summaries WHERE conversation_id=?")) {
            query.setString(1,conversationId);
            try(var rows=query.executeQuery()) {
                if(rows.next()) { covered=rows.getLong(1);summary=rows.getString(2); }
            }
        }
        if(oldestIncluded==Long.MAX_VALUE) return summary;
        StringBuilder next=new StringBuilder(summary);
        long last=covered;
        try(var query=db.prepareStatement("SELECT id,role,content FROM messages WHERE conversation_id=? AND id>? AND id<? ORDER BY id LIMIT 200")) {
            query.setString(1,conversationId);query.setLong(2,covered);query.setLong(3,oldestIncluded);
            try(var rows=query.executeQuery()) {
                while(rows.next()) {
                    last=rows.getLong(1);
                    String content=rows.getString(3).replaceAll("\\s+"," ").trim();
                    next.append(rows.getString(2)).append(" #").append(last).append(": ")
                            .append(content,0,Math.min(content.length(),240)).append('\n');
                }
            }
        }
        if(last==covered) return summary;
        String compacted=next.length()>4000?next.substring(next.length()-4000):next.toString();
        try(var upsert=db.prepareStatement("INSERT INTO conversation_summaries(conversation_id,covered_message_id,summary,updated_at) VALUES(?,?,?,?) ON CONFLICT(conversation_id) DO UPDATE SET covered_message_id=excluded.covered_message_id,summary=excluded.summary,updated_at=excluded.updated_at")) {
            upsert.setString(1,conversationId);upsert.setLong(2,last);upsert.setString(3,compacted);
            upsert.setLong(4,System.currentTimeMillis());upsert.executeUpdate();
        }
        return compacted;
    }

    public record ConversationSummary(long coveredMessageId,String content,long updatedAt) {}

    public ConversationSummary summary(Authentication auth,String botId,String conversationId) {
        try(Connection db=open(auth);var query=db.prepareStatement(
                "SELECT covered_message_id,summary,updated_at FROM conversation_summaries WHERE conversation_id=?")) {
            requireConversation(db,botId,conversationId);
            query.setString(1,conversationId);
            try(var rows=query.executeQuery()) {
                return rows.next()?new ConversationSummary(rows.getLong(1),rows.getString(2),rows.getLong(3)):null;
            }
        } catch(SQLException e) { throw unavailable(e); }
    }

    public void clearSummary(Authentication auth,String botId,String conversationId) {
        try(Connection db=open(auth);var delete=db.prepareStatement(
                "DELETE FROM conversation_summaries WHERE conversation_id=?")) {
            requireConversation(db,botId,conversationId);
            delete.setString(1,conversationId);delete.executeUpdate();
        } catch(SQLException e) { throw unavailable(e); }
    }

    public ConversationSummary rebuildSummary(Authentication auth,String botId,String conversationId) {
        try(Connection db=open(auth)) {
            Bot bot=requireBot(db,botId);
            Conversation conversation=requireConversation(db,botId,conversationId);
            db.setAutoCommit(false);
            try(var delete=db.prepareStatement("DELETE FROM conversation_summaries WHERE conversation_id=?")) {
                delete.setString(1,conversationId);delete.executeUpdate();
                contextSnapshot(db,bot,conversation,conversationId);
                db.commit();
            } catch(SQLException | RuntimeException e) { db.rollback();throw e; }
        } catch(SQLException e) { throw unavailable(e); }
        return summary(auth,botId,conversationId);
    }

    public ChatTurn turn(Authentication auth, String botId, String conversationId, String turnId) {
        try (Connection db = open(auth)) {
            requireConversation(db, botId, conversationId);
            expireStaleTurns(db, conversationId);
            try (var query = db.prepareStatement("SELECT id,conversation_id,user_message_id,status,assistant_message_id,error,created_at,started_at,finished_at FROM chat_turns WHERE id=? AND conversation_id=?")) {
                query.setString(1, turnId); query.setString(2, conversationId);
                try (var rows = query.executeQuery()) {
                    if (!rows.next()) throw new ResponseStatusException(HttpStatus.NOT_FOUND, "Chat turn not found");
                    return turn(rows);
                }
            }
        } catch (SQLException e) { throw unavailable(e); }
    }

    public ChatTurn latestTurn(Authentication auth, String botId, String conversationId) {
        try (Connection db = open(auth)) {
            requireConversation(db, botId, conversationId);
            expireStaleTurns(db, conversationId);
            try (var query = db.prepareStatement("SELECT id,conversation_id,user_message_id,status,assistant_message_id,error,created_at,started_at,finished_at FROM chat_turns WHERE conversation_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1")) {
                query.setString(1, conversationId);
                try (var rows = query.executeQuery()) {
                    return rows.next() ? turn(rows) : null;
                }
            }
        } catch (SQLException e) { throw unavailable(e); }
    }

    private static void expireStaleTurns(Connection db, String conversationId) throws SQLException {
        // Read requests also recover a turn abandoned by a process exit.
        try (var stale = db.prepareStatement("UPDATE chat_turns SET status='error',error='Chat execution timed out',finished_at=? WHERE conversation_id=? AND status IN ('queued','running') AND COALESCE(started_at,created_at)<?")) {
            long now = System.currentTimeMillis();
            stale.setLong(1, now);
            stale.setString(2, conversationId);
            stale.setLong(3, now - 300_000);
            stale.executeUpdate();
        }
    }

    public List<ToolCall> toolCalls(Authentication auth, String botId, String conversationId, String turnId) {
        try (Connection db = open(auth)) {
            requireConversation(db, botId, conversationId);
            requireTurn(db, conversationId, turnId);
            try (var query = db.prepareStatement("SELECT id,turn_id,name,ok,created_at FROM tool_calls WHERE turn_id=? ORDER BY id")) {
                query.setString(1, turnId);
                try (var rows = query.executeQuery()) {
                    List<ToolCall> result = new ArrayList<>();
                    while (rows.next()) result.add(new ToolCall(rows.getLong(1), rows.getString(2),
                            rows.getString(3), rows.getInt(4) != 0, rows.getLong(5)));
                    return result;
                }
            }
        } catch (SQLException e) { throw unavailable(e); }
    }

    /** Records only tool name and outcome; model arguments stay out of the audit table. */
    public void recordToolCall(String userId, String botId, String conversationId, String turnId,
                               String name, boolean ok) {
        try (Connection db = store.open(userId)) {
            requireConversation(db, botId, conversationId);
            try (var turn = db.prepareStatement("SELECT status,context_json FROM chat_turns WHERE id=? AND conversation_id=?")) {
                turn.setString(1, turnId); turn.setString(2, conversationId);
                try (var rows = turn.executeQuery()) {
                    if (!rows.next() || !rows.getString(1).equals("running"))
                        throw new ResponseStatusException(HttpStatus.CONFLICT, "Chat turn is not running");
                    ContextSnapshot context = json.readValue(rows.getString(2), ContextSnapshot.class);
                    boolean allowed = name.equals("bot_review") ? context.review() != null
                            : context.mode().equals("agent") && context.tools().contains(name);
                    if (!allowed)
                        throw new ResponseStatusException(HttpStatus.FORBIDDEN, "Tool is not enabled for this Bot");
                }
            }
            try (var insert = db.prepareStatement("INSERT INTO tool_calls(turn_id,name,ok,created_at) VALUES(?,?,?,?)")) {
                insert.setString(1, turnId); insert.setString(2, name);
                insert.setInt(3, ok ? 1 : 0); insert.setLong(4, System.currentTimeMillis());
                insert.executeUpdate();
            }
            events.historyChanged(userId, conversationId);
        } catch (SQLException | JsonProcessingException e) { throw unavailable(new SQLException("Tool audit unavailable", e)); }
    }

    /** Internal executor handoff. A single caller can claim a queued turn. */
    public ContextSnapshot claimTurn(String userId, String botId, String conversationId, String turnId) {
        try (Connection db = store.open(userId)) {
            requireConversation(db, botId, conversationId);
            db.setAutoCommit(false);
            try {
                String context;
                try (var claim = db.prepareStatement("UPDATE chat_turns SET status='running',started_at=? WHERE id=? AND conversation_id=? AND status='queued' RETURNING context_json")) {
                    claim.setLong(1, System.currentTimeMillis());
                    claim.setString(2, turnId); claim.setString(3, conversationId);
                    try (var rows = claim.executeQuery()) {
                        if (!rows.next()) { db.commit(); return null; }
                        context = rows.getString(1);
                    }
                }
                ContextSnapshot snapshot = json.readValue(context, ContextSnapshot.class);
                db.commit();
                events.historyChanged(userId, conversationId);
                return snapshot;
            } catch (SQLException | JsonProcessingException | RuntimeException e) {
                db.rollback();
                if (e instanceof SQLException sql) throw sql;
                throw new SQLException("Cannot claim chat turn", e);
            }
        } catch (SQLException e) { throw unavailable(e); }
    }

    /** Final answer and status commit together, so retries cannot duplicate the assistant message. */
    public ChatTurn completeTurn(String userId, String botId, String conversationId, String turnId, String answer) {
        if (answer == null || answer.isBlank() || answer.length() > 100_000)
            throw new IllegalArgumentException("Invalid assistant answer");
        try (Connection db = store.open(userId)) {
            requireConversation(db, botId, conversationId);
            db.setAutoCommit(false);
            try {
                ChatTurn current = requireTurn(db, conversationId, turnId);
                if (current.status().equals("done")) { db.commit(); return current; }
                if (!current.status().equals("running"))
                    throw new ResponseStatusException(HttpStatus.CONFLICT, "Chat turn is not running");
                long now = System.currentTimeMillis();
                long assistantId;
                try (var insert = db.prepareStatement("INSERT INTO messages(conversation_id,role,content,created_at) VALUES(?,'assistant',?,?)",
                        java.sql.Statement.RETURN_GENERATED_KEYS)) {
                    insert.setString(1, conversationId); insert.setString(2, answer); insert.setLong(3, now);
                    insert.executeUpdate();
                    try (var keys = insert.getGeneratedKeys()) { keys.next(); assistantId = keys.getLong(1); }
                }
                try (var update = db.prepareStatement("UPDATE chat_turns SET status='done',assistant_message_id=?,finished_at=? WHERE id=? AND status='running'");
                     var conversationUpdate = db.prepareStatement("UPDATE conversations SET updated_at=? WHERE id=?")) {
                    update.setLong(1, assistantId); update.setLong(2, now); update.setString(3, turnId);
                    if (update.executeUpdate() != 1) throw new SQLException("Chat turn state changed");
                    conversationUpdate.setLong(1, now); conversationUpdate.setString(2, conversationId);
                    conversationUpdate.executeUpdate();
                }
                ChatTurn completed = requireTurn(db, conversationId, turnId);
                db.commit();
                events.historyChanged(userId, conversationId);
                return completed;
            } catch (SQLException | RuntimeException e) { db.rollback(); throw e; }
        } catch (SQLException e) { throw unavailable(e); }
    }

    public ChatTurn failTurn(String userId, String botId, String conversationId, String turnId) {
        try (Connection db = store.open(userId)) {
            requireConversation(db, botId, conversationId);
            db.setAutoCommit(false);
            try {
                ChatTurn current = requireTurn(db, conversationId, turnId);
                if (current.status().equals("error")) { db.commit(); return current; }
                if (!current.status().equals("running") && !current.status().equals("queued"))
                    throw new ResponseStatusException(HttpStatus.CONFLICT, "Chat turn is not active");
                try (var update = db.prepareStatement("UPDATE chat_turns SET status='error',error='Agent execution failed',finished_at=? WHERE id=? AND conversation_id=? AND status IN ('queued','running')")) {
                    update.setLong(1, System.currentTimeMillis());
                    update.setString(2, turnId); update.setString(3, conversationId);
                    if (update.executeUpdate() != 1) throw new SQLException("Chat turn state changed");
                }
                ChatTurn result = requireTurn(db, conversationId, turnId);
                db.commit();
                events.historyChanged(userId, conversationId);
                return result;
            } catch (SQLException | RuntimeException e) { db.rollback(); throw e; }
        } catch (SQLException e) { throw unavailable(e); }
    }

    private static ChatTurn requireTurn(Connection db, String conversationId, String turnId) throws SQLException {
        try (var query = db.prepareStatement("SELECT id,conversation_id,user_message_id,status,assistant_message_id,error,created_at,started_at,finished_at FROM chat_turns WHERE id=? AND conversation_id=?")) {
            query.setString(1, turnId); query.setString(2, conversationId);
            try (var rows = query.executeQuery()) {
                if (!rows.next()) throw new ResponseStatusException(HttpStatus.NOT_FOUND, "Chat turn not found");
                return turn(rows);
            }
        }
    }

    private static ChatTurn requireTurnByMessage(Connection db, String conversationId, long messageId) throws SQLException {
        try (var query = db.prepareStatement("SELECT id,conversation_id,user_message_id,status,assistant_message_id,error,created_at,started_at,finished_at FROM chat_turns WHERE conversation_id=? AND user_message_id=?")) {
            query.setString(1, conversationId); query.setLong(2, messageId);
            try (var rows = query.executeQuery()) {
                if (!rows.next()) throw new ResponseStatusException(HttpStatus.CONFLICT, "Chat request record is stale");
                return turn(rows);
            }
        }
    }

    private static ChatTurn turn(ResultSet row) throws SQLException {
        long assistantId = row.getLong(5);
        Long assistant = row.wasNull() ? null : assistantId;
        long startedAt = row.getLong(8);
        Long started = row.wasNull() ? null : startedAt;
        long finishedAt = row.getLong(9);
        Long finished = row.wasNull() ? null : finishedAt;
        return new ChatTurn(row.getString(1), row.getString(2), row.getLong(3), row.getString(4), assistant,
                row.getString(6), row.getLong(7), started, finished);
    }

    private static Message insertUserMessage(Connection db, String conversationId, String content) throws SQLException {
        long now = System.currentTimeMillis();
        long messageId;
        try (var insert = db.prepareStatement("INSERT INTO messages(conversation_id,role,content,created_at) VALUES(?,'user',?,?)",
                java.sql.Statement.RETURN_GENERATED_KEYS)) {
            insert.setString(1, conversationId); insert.setString(2, content);
            insert.setLong(3, now); insert.executeUpdate();
            try (var keys = insert.getGeneratedKeys()) { keys.next(); messageId = keys.getLong(1); }
        }
        try (var update = db.prepareStatement("UPDATE conversations SET updated_at=? WHERE id=?")) {
            update.setLong(1, now); update.setString(2, conversationId); update.executeUpdate();
        }
        return new Message(messageId, conversationId, "user", content, now);
    }

    private static void validateUserMessage(MessageInput input) {
        if (input == null || !"user".equals(input.role())
                || input.content() == null || input.content().isBlank() || input.content().length() > 100_000)
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "Invalid message");
    }

    public String ownerId(Authentication auth, String botId, String conversationId) {
        UserService.BotUser user = users.find(auth.getName());
        if (!user.active() || !List.of("admin", "member").contains(user.role()))
            throw new ResponseStatusException(HttpStatus.FORBIDDEN, "Bot access denied");
        try (Connection db = store.open(user.id())) {
            if (conversationId == null) requireBot(db, botId);
            else requireConversation(db, botId, conversationId);
            return user.id();
        } catch (SQLException e) { throw unavailable(e); }
    }

    private Bot requireBot(Connection db, String id) throws SQLException {
        try (var query = db.prepareStatement("SELECT id,name,system_prompt,default_model,mode,tools_json,created_at,updated_at,model_source,review_bot_id FROM bots WHERE id=?")) {
            query.setString(1, id);
            try (var rows = query.executeQuery()) {
                if (!rows.next()) throw new ResponseStatusException(HttpStatus.NOT_FOUND, "Bot not found");
                return bot(rows);
            }
        }
    }

    private String validateReviewer(Connection db, String botId, String reviewerId) throws SQLException {
        if (reviewerId == null || reviewerId.isEmpty()) return null;
        if (botId.equals(reviewerId))
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "A Bot cannot review itself");
        Bot reviewer = requireBot(db, reviewerId);
        if (reviewer.defaultModel().isBlank())
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "The review Bot needs a default model");
        return reviewer.id();
    }

    private static Conversation requireConversation(Connection db, String botId, String id) throws SQLException {
        try (var query = db.prepareStatement("SELECT id,bot_id,title,model,created_at,updated_at FROM conversations WHERE id=? AND bot_id=?")) {
            query.setString(1, id); query.setString(2, botId);
            try (var rows = query.executeQuery()) {
                if (!rows.next()) throw new ResponseStatusException(HttpStatus.NOT_FOUND, "Conversation not found");
                return conversation(rows);
            }
        }
    }

    private static void validateBot(BotInput input) {
        if (input == null || input.name() == null || input.name().isBlank() || input.name().length() > 60
                || input.systemPrompt() != null && input.systemPrompt().length() > 32_000
                || input.defaultModel() != null && input.defaultModel().length() > 200)
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "Invalid Bot configuration");
    }

    private static void validateModeAndTools(String mode, List<String> tools) {
        if (!List.of("chat", "agent").contains(mode) || tools.size() > SUPPORTED_TOOLS.size()
                || tools.stream().anyMatch(tool -> !SUPPORTED_TOOLS.contains(tool))
                || tools.stream().distinct().count() != tools.size()
                || mode.equals("chat") && !tools.isEmpty())
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "Invalid Bot tools or mode");
    }

    private static String normalizedMode(BotInput input) {
        return input.mode() == null ? "chat" : input.mode();
    }

    private static List<String> normalizedTools(BotInput input) {
        return input.tools() == null ? List.of() : input.tools();
    }

    private static List<String> toolsForMode(String mode) {
        return mode.equals("agent") ? SUPPORTED_TOOLS : List.of();
    }

    private static String normalizedSource(BotInput input) {
        return input.modelSource() == null ? "account_pool" : input.modelSource();
    }

    private static void validateSource(String source) {
        if (!(source.equals("account_pool") || source.matches("(?:aggregate|provider):[A-Za-z0-9_-]{1,128}")))
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "Invalid model source");
    }

    private String toolsJson(List<String> tools) {
        try { return json.writeValueAsString(tools); }
        catch (JsonProcessingException e) { throw new IllegalStateException("Cannot serialize Bot tools", e); }
    }

    private static ResponseStatusException unavailable(SQLException e) {
        return new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "Bot database unavailable", e);
    }

    private Bot bot(ResultSet row) throws SQLException {
        try {
            List<String> tools = json.readValue(row.getString(6), new TypeReference<>() {});
            return new Bot(row.getString(1), row.getString(2), row.getString(3), row.getString(4),
                    row.getString(5), List.copyOf(tools), row.getLong(7), row.getLong(8), row.getString(9), row.getString(10));
        } catch (JsonProcessingException e) { throw new SQLException("Cannot decode Bot tools", e); }
    }
    private static Conversation conversation(ResultSet row) throws SQLException {
        return new Conversation(row.getString(1), row.getString(2), row.getString(3), row.getString(4), row.getLong(5), row.getLong(6));
    }
    private static Message message(ResultSet row) throws SQLException {
        return new Message(row.getLong(1), row.getString(2), row.getString(3), row.getString(4), row.getLong(5));
    }

    public record BotInput(String name, String systemPrompt, String defaultModel, String mode, List<String> tools,
                           String modelSource, String reviewBotId) {
        public BotInput(String name, String systemPrompt, String defaultModel) {
            this(name, systemPrompt, defaultModel, "chat", List.of(), "account_pool", null);
        }
        public BotInput(String name, String systemPrompt, String defaultModel, String mode, List<String> tools) {
            this(name, systemPrompt, defaultModel, mode, tools, "account_pool", null);
        }
    }
    public record Bot(String id, String name, String systemPrompt, String defaultModel,
                      String mode, List<String> tools, long createdAt, long updatedAt, String modelSource, String reviewBotId) {}
    public record ConversationInput(String title) {}
    public record Conversation(String id, String botId, String title, String model, long createdAt, long updatedAt) {}
    public record MessageInput(String role, String content) {}
    public record Message(long id, String conversationId, String role, String content, long createdAt) {}
    public record ContextMessage(String role, String content) {}
    public record ReviewSnapshot(String model, String systemPrompt, String modelSource) {}
    public record ContextSnapshot(String botId, String conversationId, String model, String systemPrompt,
                                  List<ContextMessage> messages, String mode, List<String> tools, String modelSource,
                                  String summary, ReviewSnapshot review) {
        public ContextSnapshot {
            mode = mode == null ? "chat" : mode;
            tools = tools == null ? List.of() : List.copyOf(tools);
            modelSource = modelSource == null ? "account_pool" : modelSource;
            summary = summary == null ? "" : summary;
        }
    }
    public record ToolCall(long id, String turnId, String name, boolean ok, long createdAt) {}
    public record ChatTurn(String id, String conversationId, long userMessageId, String status,
                           Long assistantMessageId, String error, long createdAt, Long startedAt, Long finishedAt) {}
    public record ChatReceipt(ChatTurn turn, boolean created) {}
}
