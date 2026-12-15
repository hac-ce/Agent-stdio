package com.standalone.gateway;

import java.nio.file.Files;
import java.nio.file.Path;
import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.SQLException;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.UUID;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.HttpStatus;
import org.springframework.stereotype.Component;
import org.springframework.web.server.ResponseStatusException;

/** Durable request counts, per-request token usage and simple per-key admission limits. */
@Component
public class UsageStore {
    private static final long WINDOW_MILLIS = 60_000;
    private final String jdbcUrl;
    private final boolean localRateLimit;

    public UsageStore(@Value("${gateway.usage-db:}") String location,
            @Value("${gateway.rate-limit.mode:local}") String rateLimitMode) {
        localRateLimit = rateLimitMode.equals("local");
        if (location.isBlank()) { jdbcUrl = null; return; }
        Path file = Path.of(location).toAbsolutePath().normalize();
        try {
            if (file.getParent() != null) Files.createDirectories(file.getParent());
            jdbcUrl = "jdbc:sqlite:" + file;
            try (var db = DriverManager.getConnection(jdbcUrl); var statement = db.createStatement()) {
                statement.execute("PRAGMA busy_timeout=5000");
                statement.execute("PRAGMA journal_mode=WAL");
                statement.execute("CREATE TABLE IF NOT EXISTS gateway_requests (id TEXT PRIMARY KEY, key_id TEXT NOT NULL, model TEXT NOT NULL, provider_id TEXT, status TEXT NOT NULL, created_at INTEGER NOT NULL)");
                statement.execute("CREATE INDEX IF NOT EXISTS gateway_requests_key_time ON gateway_requests(key_id,created_at)");
                migrate(db);
            }
        } catch (Exception e) { throw new IllegalStateException("Cannot open gateway usage database", e); }
    }

    /**
     * Additive, idempotent migration. Runs under BEGIN IMMEDIATE so gateways sharing the file do not race.
     * reserved_tokens = tokens counted toward tokensPerMinute (estimate first, then actual usage).
     */
    private static void migrate(Connection db) throws SQLException {
        String[][] columns = {
                {"estimated_tokens", "INTEGER NOT NULL DEFAULT 0"},
                {"reserved_tokens", "INTEGER NOT NULL DEFAULT 0"},
                {"prompt_tokens", "INTEGER"},
                {"completion_tokens", "INTEGER"},
                {"total_tokens", "INTEGER"},
                {"finished_at", "INTEGER"}};
        try (var statement = db.createStatement()) {
            statement.execute("BEGIN IMMEDIATE");
            try {
                Set<String> existing = new HashSet<>();
                try (var rows = statement.executeQuery("PRAGMA table_info(gateway_requests)")) {
                    while (rows.next()) existing.add(rows.getString("name"));
                }
                for (String[] column : columns) {
                    if (!existing.contains(column[0]))
                        statement.execute("ALTER TABLE gateway_requests ADD COLUMN " + column[0] + " " + column[1]);
                }
                statement.execute("COMMIT");
            } catch (SQLException e) {
                statement.execute("ROLLBACK");
                throw e;
            }
        }
    }

    public String reserve(GatewayConfig.Key key, String model) { return reserve(key, model, 0); }

    /**
     * Checks total quota and, in local mode, the per-minute request and token windows; then records the
     * request with {@code estimatedTokens} reserved. Throws 429 when a limit would be exceeded.
     */
    public synchronized String reserve(GatewayConfig.Key key, String model, long estimatedTokens) {
        if (jdbcUrl == null) throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "Gateway usage database not configured");
        try (var db = DriverManager.getConnection(jdbcUrl)) {
            try (var statement = db.createStatement()) {
                statement.execute("PRAGMA busy_timeout=5000");
                // Lock before checking and reserving, including callers in another process using this file.
                statement.execute("BEGIN IMMEDIATE");
            }
            try {
                long now = System.currentTimeMillis();
                if (key.maxRequestsTotal() > 0 || localRateLimit && key.requestsPerMinute() > 0) {
                    try (var query = db.prepareStatement("SELECT COUNT(*), SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) FROM gateway_requests WHERE key_id=?")) {
                        query.setLong(1, now - WINDOW_MILLIS);
                        query.setString(2, key.id());
                        try (var rows = query.executeQuery()) {
                            rows.next();
                            if (key.maxRequestsTotal() > 0 && rows.getLong(1) >= key.maxRequestsTotal())
                                throw new ResponseStatusException(HttpStatus.TOO_MANY_REQUESTS, "Gateway request quota exhausted");
                            if (localRateLimit && key.requestsPerMinute() > 0 && rows.getLong(2) >= key.requestsPerMinute())
                                throw new ResponseStatusException(HttpStatus.TOO_MANY_REQUESTS, "Gateway rate limit exceeded");
                        }
                    }
                }
                if (localRateLimit && key.tokensPerMinute() > 0) checkLocalTokens(db, key, estimatedTokens, now);
                String id = UUID.randomUUID().toString();
                try (var insert = db.prepareStatement("INSERT INTO gateway_requests(id,key_id,model,status,created_at,estimated_tokens,reserved_tokens) VALUES(?,?,?,'started',?,?,?)")) {
                    insert.setString(1, id); insert.setString(2, key.id()); insert.setString(3, model);
                    insert.setLong(4, now); insert.setLong(5, estimatedTokens); insert.setLong(6, estimatedTokens);
                    insert.executeUpdate();
                }
                try (var statement = db.createStatement()) { statement.execute("COMMIT"); }
                return id;
            } catch (ResponseStatusException | SQLException e) {
                try (var statement = db.createStatement()) { statement.execute("ROLLBACK"); } catch (SQLException ignored) {}
                throw e;
            }
        } catch (ResponseStatusException e) { throw e; }
        catch (SQLException e) { throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "Gateway usage database unavailable", e); }
    }

    /** Same sliding-window semantics as redis/token-window.lua, using SQLite rows of the last 60 seconds. */
    private static void checkLocalTokens(Connection db, GatewayConfig.Key key, long tokens, long now) throws SQLException {
        if (tokens > key.tokensPerMinute()) throw GatewayTokenLimiter.tooLarge();
        List<long[]> window = new ArrayList<>();
        long used = 0;
        try (var query = db.prepareStatement("SELECT created_at, reserved_tokens FROM gateway_requests WHERE key_id=? AND created_at >= ? AND reserved_tokens > 0 ORDER BY created_at")) {
            query.setString(1, key.id());
            query.setLong(2, now - WINDOW_MILLIS);
            try (var rows = query.executeQuery()) {
                while (rows.next()) {
                    window.add(new long[]{rows.getLong(1), rows.getLong(2)});
                    used += rows.getLong(2);
                }
            }
        }
        if (used + tokens <= key.tokensPerMinute()) return;
        long need = used + tokens - key.tokensPerMinute(), freed = 0, retryMillis = WINDOW_MILLIS;
        for (long[] row : window) {
            freed += row[1];
            if (freed >= need) { retryMillis = Math.max(1, row[0] + WINDOW_MILLIS - now); break; }
        }
        throw new GatewayRateLimiter.RateLimitExceeded(Math.max(1, (retryMillis + 999) / 1000),
                "Gateway token rate limit exceeded");
    }

    public void finish(String requestId, String providerId, boolean ok) {
        finish(requestId, providerId, ok, null, null);
    }

    /**
     * Records the outcome. {@code reservedTokens} (when not null) replaces the window reservation: actual
     * usage when reported, otherwise the caller's choice (estimate kept, or 0 when no provider answered).
     */
    public void finish(String requestId, String providerId, boolean ok, UsageTap.Usage usage, Long reservedTokens) {
        if (jdbcUrl == null || requestId == null) return;
        try (var db = DriverManager.getConnection(jdbcUrl);
             var update = db.prepareStatement("UPDATE gateway_requests SET provider_id=?,status=?,finished_at=?,"
                     + "prompt_tokens=?,completion_tokens=?,total_tokens=?,reserved_tokens=COALESCE(?,reserved_tokens) WHERE id=?")) {
            try (var statement = db.createStatement()) { statement.execute("PRAGMA busy_timeout=5000"); }
            update.setString(1, providerId);
            update.setString(2, ok ? "done" : "error");
            update.setLong(3, System.currentTimeMillis());
            update.setObject(4, usage == null ? null : usage.promptTokens());
            update.setObject(5, usage == null ? null : usage.completionTokens());
            update.setObject(6, usage == null ? null : usage.totalTokens());
            update.setObject(7, reservedTokens);
            update.setString(8, requestId);
            update.executeUpdate();
        } catch (SQLException e) { throw new IllegalStateException("Cannot record gateway request outcome", e); }
    }

    /** Usage grouped by key, model and UTC day since {@code sinceMillis}; {@code keyId} null means all keys. */
    public List<UsageRow> usage(String keyId, long sinceMillis) {
        if (jdbcUrl == null) throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "Gateway usage database not configured");
        String sql = "SELECT key_id, model, strftime('%Y-%m-%d', created_at/1000, 'unixepoch') AS day, COUNT(*),"
                + " SUM(CASE WHEN status='done' THEN 1 ELSE 0 END), SUM(CASE WHEN total_tokens IS NOT NULL THEN 1 ELSE 0 END),"
                + " COALESCE(SUM(prompt_tokens),0), COALESCE(SUM(completion_tokens),0), COALESCE(SUM(total_tokens),0),"
                + " COALESCE(SUM(reserved_tokens),0)"
                + " FROM gateway_requests WHERE created_at >= ?" + (keyId == null ? "" : " AND key_id = ?")
                + " GROUP BY key_id, model, day ORDER BY day DESC, key_id, model";
        try (var db = DriverManager.getConnection(jdbcUrl); var query = db.prepareStatement(sql)) {
            try (var statement = db.createStatement()) { statement.execute("PRAGMA busy_timeout=5000"); }
            query.setLong(1, sinceMillis);
            if (keyId != null) query.setString(2, keyId);
            List<UsageRow> result = new ArrayList<>();
            try (var rows = query.executeQuery()) {
                while (rows.next()) result.add(new UsageRow(rows.getString(1), rows.getString(2), rows.getString(3),
                        rows.getLong(4), rows.getLong(5), rows.getLong(6), rows.getLong(7), rows.getLong(8),
                        rows.getLong(9), rows.getLong(10)));
            }
            return result;
        } catch (SQLException e) {
            throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "Gateway usage database unavailable", e);
        }
    }

    public record UsageRow(String keyId, String model, String day, long requests, long succeeded,
                           long requestsWithUsage, long promptTokens, long completionTokens, long totalTokens,
                           long accountedTokens) {}
}
