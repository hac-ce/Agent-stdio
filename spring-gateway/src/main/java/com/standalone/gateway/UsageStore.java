package com.standalone.gateway;

import java.nio.file.Files;
import java.nio.file.Path;
import java.sql.DriverManager;
import java.sql.SQLException;
import java.util.UUID;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.HttpStatus;
import org.springframework.stereotype.Component;
import org.springframework.web.server.ResponseStatusException;

/** Durable request counts and simple per-key admission limits. */
@Component
public class UsageStore {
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
            }
        } catch (Exception e) { throw new IllegalStateException("Cannot open gateway usage database", e); }
    }

    public synchronized String reserve(GatewayConfig.Key key, String model) {
        if (jdbcUrl == null) throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "Gateway usage database not configured");
        try (var db = DriverManager.getConnection(jdbcUrl)) {
            try (var statement = db.createStatement()) {
                statement.execute("PRAGMA busy_timeout=5000");
                // Lock before checking and reserving, including callers in another process using this file.
                statement.execute("BEGIN IMMEDIATE");
            }
            long now = System.currentTimeMillis();
            if (key.maxRequestsTotal() > 0 || localRateLimit && key.requestsPerMinute() > 0) {
                try (var query = db.prepareStatement("SELECT COUNT(*), SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) FROM gateway_requests WHERE key_id=?")) {
                    query.setLong(1, now - 60_000);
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
            String id = UUID.randomUUID().toString();
            try (var insert = db.prepareStatement("INSERT INTO gateway_requests(id,key_id,model,status,created_at) VALUES(?,?,?,'started',?)")) {
                insert.setString(1, id); insert.setString(2, key.id()); insert.setString(3, model);
                insert.setLong(4, now); insert.executeUpdate();
            }
            try (var statement = db.createStatement()) { statement.execute("COMMIT"); }
            return id;
        } catch (ResponseStatusException e) { throw e; }
        catch (SQLException e) { throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "Gateway usage database unavailable", e); }
    }

    public void finish(String requestId, String providerId, boolean ok) {
        if (jdbcUrl == null) return;
        try (var db = DriverManager.getConnection(jdbcUrl);
             var update = db.prepareStatement("UPDATE gateway_requests SET provider_id=?,status=? WHERE id=?")) {
            try (var statement = db.createStatement()) { statement.execute("PRAGMA busy_timeout=5000"); }
            update.setString(1, providerId);
            update.setString(2, ok ? "done" : "error");
            update.setString(3, requestId);
            update.executeUpdate();
        } catch (SQLException e) { throw new IllegalStateException("Cannot record gateway request outcome", e); }
    }
}
