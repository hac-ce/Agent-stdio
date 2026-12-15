package com.standalone.bot;

import jakarta.annotation.PostConstruct;
import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.SQLException;
import java.net.URI;
import java.util.ArrayList;
import java.util.List;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;

/** RAG data lives in PostgreSQL; the existing account and conversation stores remain SQLite. */
@Component
public class PgVectorStore {
    private final String url;
    private final String username;
    private final String password;
    private final int dimensions;

    public PgVectorStore(@Value("${bot.rag.jdbc-url:}") String url,
            @Value("${bot.rag.username:}") String username,
            @Value("${bot.rag.password:}") String password,
            @Value("${bot.rag.dimensions:0}") int dimensions) {
        this.url = url; this.username = username; this.password = password; this.dimensions = dimensions;
    }

    public boolean configured() { return !url.isBlank() && dimensions > 0; }
    public int dimensions() { return dimensions; }

    public Connection open() throws SQLException {
        if (!configured()) throw new SQLException("RAG PostgreSQL is not configured");
        return DriverManager.getConnection(url, username, password);
    }

    @PostConstruct
    public void initialize() {
        if (!configured()) throw new IllegalStateException("Set RAG_PG_JDBC_URL and RAG_VECTOR_DIMENSIONS");
        URI endpoint;
        try { endpoint = URI.create(url.startsWith("jdbc:") ? url.substring(5) : ""); }
        catch (RuntimeException e) { throw new IllegalStateException("Invalid RAG PostgreSQL configuration", e); }
        if (!"postgresql".equals(endpoint.getScheme()) || !InternalHosts.allowed(endpoint.getHost(), "RAG_PG_HOST")
                || endpoint.getPort() < 1 || endpoint.getPort() > 65535
                || endpoint.getPath() == null || !endpoint.getPath().matches("/[A-Za-z0-9_-]+")
                || endpoint.getUserInfo() != null || endpoint.getQuery() != null || endpoint.getFragment() != null
                || username.isBlank() || password.isBlank() || dimensions < 1 || dimensions > 2000)
            throw new IllegalStateException("Invalid local RAG PostgreSQL configuration");
        try (Connection db = open(); var sql = db.createStatement()) {
            sql.execute("CREATE EXTENSION IF NOT EXISTS vector");
            sql.execute("CREATE TABLE IF NOT EXISTS rag_documents (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, bot_id TEXT NOT NULL, name TEXT NOT NULL, sha256 TEXT NOT NULL, embedding_model TEXT NOT NULL, dimensions INTEGER NOT NULL, chunks INTEGER NOT NULL, created_at BIGINT NOT NULL, UNIQUE(user_id,bot_id,sha256,embedding_model))");
            sql.execute("CREATE INDEX IF NOT EXISTS rag_documents_owner ON rag_documents(user_id,bot_id,created_at DESC)");
            // The embedding column has no fixed dimension so documents indexed by an older model stay readable
            // while KnowledgeService re-indexes them. Every query still filters by embedding_model and dimensions.
            sql.execute("CREATE TABLE IF NOT EXISTS rag_chunks (document_id TEXT NOT NULL REFERENCES rag_documents(id) ON DELETE CASCADE, ordinal INTEGER NOT NULL, content TEXT NOT NULL, embedding vector NOT NULL, lexical tsvector NOT NULL DEFAULT ''::tsvector, PRIMARY KEY(document_id,ordinal))");
            try(var type=sql.executeQuery("SELECT format_type(atttypid,atttypmod) FROM pg_attribute WHERE attrelid='rag_chunks'::regclass AND attname='embedding'")) {
                if(!type.next()) throw new IllegalStateException("rag_chunks.embedding is missing");
                if(!type.getString(1).equals("vector")) sql.execute("ALTER TABLE rag_chunks ALTER COLUMN embedding TYPE vector");
            }
            sql.execute("ALTER TABLE rag_chunks ADD COLUMN IF NOT EXISTS lexical tsvector NOT NULL DEFAULT ''::tsvector");
            sql.execute("CREATE INDEX IF NOT EXISTS rag_chunks_lexical ON rag_chunks USING gin(lexical)");
            // Exact cosine search applies the user/Bot filter before ranking. An ANN index can be added after partitioning by tenant.
        } catch (SQLException e) { throw new IllegalStateException("RAG PostgreSQL initialization failed", e); }
    }

    public static String vector(com.fasterxml.jackson.databind.JsonNode values, int dimensions) {
        if (!values.isArray() || values.size() != dimensions) throw new IllegalArgumentException("Embedding dimensions mismatch");
        List<String> numbers = new ArrayList<>(dimensions);
        double norm = 0;
        for (var value : values) {
            if (!value.isNumber() || !Double.isFinite(value.asDouble())) throw new IllegalArgumentException("Invalid embedding");
            double number = value.asDouble();
            norm += number * number;
            numbers.add(Double.toString(number));
        }
        if (norm < 0.9 || norm > 1.1) throw new IllegalArgumentException("Embedding is not normalized");
        return "[" + String.join(",", numbers) + "]";
    }
}
