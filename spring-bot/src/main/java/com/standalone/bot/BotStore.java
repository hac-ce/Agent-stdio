package com.standalone.bot;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.LinkOption;
import java.nio.file.Path;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.SQLException;
import java.util.HexFormat;
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import org.sqlite.mc.SQLiteMCChacha20Config;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Service;

@Service
public class BotStore {
    private static final byte[] DOMAIN = "Spring.LangGraph.Bot.SQLite.v1\0".getBytes(java.nio.charset.StandardCharsets.UTF_8);
    private final Path root;
    private final byte[] masterKey;

    public BotStore(@Value("${bot.database.path}") String mainDatabase,
                    @Value("${bot.storage.master-key-file}") String keyFile) throws IOException {
        if (mainDatabase.isBlank()) throw new IllegalStateException("BOT_DB_PATH is required");
        if (keyFile.isBlank()) throw new IllegalStateException("Set BOT_MASTER_KEY_FILE to a private 32-byte key file");
        Path main = Path.of(mainDatabase).toAbsolutePath().normalize();
        this.root = main.getParent().resolve("bot-data");
        Path secretFile = Path.of(keyFile).toAbsolutePath().normalize();
        if (!Files.isRegularFile(secretFile, LinkOption.NOFOLLOW_LINKS)) throw new IllegalStateException("Bot key file is unavailable");
        byte[] material = Files.readAllBytes(secretFile);
        if (material.length != 32) {
            String hex = new String(material, java.nio.charset.StandardCharsets.US_ASCII).trim();
            if (hex.length() == 64 && hex.matches("[0-9a-fA-F]{64}")) material = HexFormat.of().parseHex(hex);
        }
        this.masterKey = material;
        if (masterKey.length != 32) throw new IllegalStateException("Bot key file must contain exactly 32 bytes");
    }

    public Connection open(String userId) throws SQLException {
        if (userId == null || userId.isBlank()) throw new IllegalArgumentException("Missing user ID");
        Path file = databasePath(userId);
        String scope = file.getParent().getFileName().toString();
        Path directory = file.getParent();
        try {
            Files.createDirectories(directory);
            if (Files.isSymbolicLink(root) || Files.isSymbolicLink(directory) || Files.isSymbolicLink(file))
                throw new IOException("Bot storage symlinks are unsupported");
            if (Files.isRegularFile(file) && isPlaintext(file)) throw new IOException("Refusing to open plaintext Bot database");
            if (Files.exists(file) && !Files.isRegularFile(file)) throw new IOException("Invalid Bot database path");
        } catch (IOException e) {
            throw new SQLException("Bot storage unavailable", e);
        }
        byte[] key = derive(scope);
        try {
            var config = SQLiteMCChacha20Config.getDefault().withHexKey(key).build();
            config.setTransactionMode(org.sqlite.SQLiteConfig.TransactionMode.IMMEDIATE);
            Connection connection = DriverManager.getConnection("jdbc:sqlite:" + file, config.toProperties());
            try (var statement = connection.createStatement()) {
                statement.execute("PRAGMA busy_timeout = 5000");
                statement.execute("PRAGMA foreign_keys = ON");
                statement.execute("SELECT COUNT(*) FROM sqlite_master");
                statement.execute("CREATE TABLE IF NOT EXISTS bots (id TEXT PRIMARY KEY, name TEXT NOT NULL, system_prompt TEXT NOT NULL DEFAULT '', default_model TEXT NOT NULL DEFAULT '', model_source TEXT NOT NULL DEFAULT 'account_pool', mode TEXT NOT NULL DEFAULT 'chat', tools_json TEXT NOT NULL DEFAULT '[]', created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)");
                boolean hasMode = false, hasTools = false, hasSource = false, hasReviewer = false;
                try (var columns = statement.executeQuery("PRAGMA table_info(bots)")) {
                    while (columns.next()) {
                        if (columns.getString("name").equals("mode")) hasMode = true;
                        if (columns.getString("name").equals("tools_json")) hasTools = true;
                        if (columns.getString("name").equals("model_source")) hasSource = true;
                        if (columns.getString("name").equals("review_bot_id")) hasReviewer = true;
                    }
                }
                if (!hasMode) statement.execute("ALTER TABLE bots ADD COLUMN mode TEXT NOT NULL DEFAULT 'chat'");
                if (!hasTools) statement.execute("ALTER TABLE bots ADD COLUMN tools_json TEXT NOT NULL DEFAULT '[]'");
                if (!hasSource) statement.execute("ALTER TABLE bots ADD COLUMN model_source TEXT NOT NULL DEFAULT 'account_pool'");
                if (!hasReviewer) statement.execute("ALTER TABLE bots ADD COLUMN review_bot_id TEXT");
                statement.execute("CREATE TABLE IF NOT EXISTS conversations (id TEXT PRIMARY KEY, bot_id TEXT NOT NULL, title TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)");
                statement.execute("CREATE INDEX IF NOT EXISTS conversations_bot ON conversations(bot_id, updated_at)");
                statement.execute("CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, created_at INTEGER NOT NULL)");
                statement.execute("CREATE INDEX IF NOT EXISTS messages_conversation ON messages(conversation_id, id)");
                statement.execute("CREATE TABLE IF NOT EXISTS chat_requests (conversation_id TEXT NOT NULL, request_id TEXT NOT NULL, message_id INTEGER NOT NULL, content TEXT NOT NULL, PRIMARY KEY(conversation_id, request_id))");
                statement.execute("CREATE TABLE IF NOT EXISTS chat_turns (id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, user_message_id INTEGER NOT NULL, status TEXT NOT NULL, context_json TEXT NOT NULL, assistant_message_id INTEGER, error TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL, started_at INTEGER, finished_at INTEGER, UNIQUE(conversation_id, user_message_id))");
                statement.execute("CREATE INDEX IF NOT EXISTS chat_turns_conversation ON chat_turns(conversation_id, created_at)");
                statement.execute("CREATE INDEX IF NOT EXISTS chat_turns_queue ON chat_turns(status, created_at)");
                statement.execute("CREATE UNIQUE INDEX IF NOT EXISTS chat_turns_one_unfinished ON chat_turns(conversation_id) WHERE status IN ('queued','running','awaiting_approval','interrupted')");
                statement.execute("CREATE TABLE IF NOT EXISTS turn_execution (turn_id TEXT PRIMARY KEY, input_json TEXT NOT NULL, approval_json TEXT, decision_json TEXT, FOREIGN KEY(turn_id) REFERENCES chat_turns(id) ON DELETE CASCADE)");
                statement.execute("CREATE TABLE IF NOT EXISTS turn_tool_events (turn_id TEXT NOT NULL, call_id TEXT NOT NULL, PRIMARY KEY(turn_id,call_id), FOREIGN KEY(turn_id) REFERENCES chat_turns(id) ON DELETE CASCADE)");
                statement.execute("CREATE TABLE IF NOT EXISTS tool_calls (id INTEGER PRIMARY KEY AUTOINCREMENT, turn_id TEXT NOT NULL, name TEXT NOT NULL, ok INTEGER NOT NULL, created_at INTEGER NOT NULL)");
                statement.execute("CREATE INDEX IF NOT EXISTS tool_calls_turn ON tool_calls(turn_id, id)");
                statement.execute("CREATE TABLE IF NOT EXISTS turn_sources (turn_id TEXT NOT NULL, label TEXT NOT NULL, document_id TEXT NOT NULL, name TEXT NOT NULL, ordinal INTEGER NOT NULL, score REAL NOT NULL, PRIMARY KEY(turn_id,label))");
                statement.execute("CREATE TABLE IF NOT EXISTS bot_memories (id TEXT PRIMARY KEY, bot_id TEXT NOT NULL, content TEXT NOT NULL, source_conversation_id TEXT, source_message_id INTEGER, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)");
                statement.execute("CREATE INDEX IF NOT EXISTS bot_memories_bot ON bot_memories(bot_id,updated_at DESC)");
                statement.execute("CREATE TABLE IF NOT EXISTS conversation_summaries (conversation_id TEXT PRIMARY KEY, covered_message_id INTEGER NOT NULL, summary TEXT NOT NULL, updated_at INTEGER NOT NULL)");
            } catch (SQLException e) {
                connection.close();
                throw e;
            }
            return connection;
        } finally {
            java.util.Arrays.fill(key, (byte) 0);
        }
    }

    public Path databasePath(String userId) {
        if (userId == null || userId.isBlank())
            throw new IllegalArgumentException("Invalid Bot scope");
        String scope = HexFormat.of().formatHex(sha256(userId.getBytes(java.nio.charset.StandardCharsets.UTF_8)));
        return root.resolve(scope).resolve("bot.db");
    }

    private byte[] derive(String scope) {
        try {
            Mac mac = Mac.getInstance("HmacSHA256");
            mac.init(new SecretKeySpec(masterKey, "HmacSHA256"));
            mac.update(DOMAIN);
            return mac.doFinal(scope.getBytes(java.nio.charset.StandardCharsets.US_ASCII));
        } catch (GeneralSecurityException e) {
            throw new IllegalStateException("Bot key derivation unavailable", e);
        }
    }

    private static byte[] sha256(byte[] input) {
        try { return MessageDigest.getInstance("SHA-256").digest(input); }
        catch (GeneralSecurityException e) { throw new IllegalStateException(e); }
    }

    private static boolean isPlaintext(Path file) throws IOException {
        byte[] header = new byte[16];
        try (var stream = Files.newInputStream(file)) {
            if (stream.readNBytes(header, 0, header.length) != header.length) return false;
        }
        return java.util.Arrays.equals(header, "SQLite format 3\0".getBytes(java.nio.charset.StandardCharsets.US_ASCII));
    }
}
