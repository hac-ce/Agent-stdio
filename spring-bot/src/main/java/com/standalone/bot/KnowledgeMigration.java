package com.standalone.bot;

import java.sql.Connection;
import java.sql.SQLException;
import java.util.ArrayList;
import java.util.List;
import org.springframework.boot.CommandLineRunner;
import org.springframework.core.annotation.Order;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Component;

/** Copies pre-pgvector knowledge once; the old SQLite rows remain as a recovery copy. */
@Component
@Order(20)
public class KnowledgeMigration implements CommandLineRunner {
    private final JdbcTemplate accounts;
    private final BotStore botStore;
    private final PgVectorStore vectors;
    private final com.fasterxml.jackson.databind.ObjectMapper json;

    public KnowledgeMigration(JdbcTemplate accounts, BotStore botStore, PgVectorStore vectors,
            com.fasterxml.jackson.databind.ObjectMapper json) {
        this.accounts=accounts;this.botStore=botStore;this.vectors=vectors;this.json=json;
    }

    @Override public void run(String... args) throws Exception {
        for(String user:accounts.queryForList("SELECT id FROM app_users",String.class)) {
            try(Connection old=botStore.open(user)) {
                try(var table=old.prepareStatement("SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_documents'");
                    var rows=table.executeQuery()) {
                    if(!rows.next()) continue;
                }
                try(var statement=old.createStatement()) {
                    statement.execute("CREATE TABLE IF NOT EXISTS rag_migrated_documents (document_id TEXT PRIMARY KEY)");
                }
                try(var select=old.prepareStatement("SELECT id,bot_id,name,sha256,embedding_model,dimensions,chunks,created_at FROM knowledge_documents WHERE id NOT IN (SELECT document_id FROM rag_migrated_documents)");
                    var rows=select.executeQuery()) {
                    while(rows.next()) {
                        String id=rows.getString(1),botId=rows.getString(2);
                        if(!botExists(old,botId)) { mark(old,id);continue; }
                        if(rows.getInt(6)!=vectors.dimensions())
                            throw new IllegalStateException("Old RAG document " + id + " uses a different embedding dimension");
                        copy(old,user,id,botId,rows.getString(3),rows.getString(4),rows.getString(5),
                                rows.getInt(7),rows.getLong(8));
                        mark(old,id);
                    }
                }
            }
        }
    }

    private static boolean botExists(Connection old,String botId) throws SQLException {
        try(var query=old.prepareStatement("SELECT 1 FROM bots WHERE id=?")) {
            query.setString(1,botId);
            try(var rows=query.executeQuery()) { return rows.next(); }
        }
    }

    private static void mark(Connection old,String id) throws SQLException {
        try(var insert=old.prepareStatement("INSERT OR IGNORE INTO rag_migrated_documents(document_id) VALUES(?)")) {
            insert.setString(1,id);insert.executeUpdate();
        }
    }

    private void copy(Connection old,String user,String id,String botId,String name,String hash,String model,int chunks,long created)
            throws Exception {
        List<Chunk> legacy=new ArrayList<>();
        try(var query=old.prepareStatement("SELECT ordinal,content,embedding FROM knowledge_chunks WHERE document_id=? ORDER BY ordinal")) {
            query.setString(1,id);
            try(var rows=query.executeQuery()) {
                while(rows.next()) legacy.add(new Chunk(rows.getInt(1),rows.getString(2),
                        PgVectorStore.vector(json.readTree(rows.getString(3)),vectors.dimensions())));
            }
        }
        if(legacy.size()!=chunks) throw new IllegalStateException("Old RAG document has missing chunks: " + id);
        try(Connection pg=vectors.open()) {
            pg.setAutoCommit(false);
            try {
                try(var insert=pg.prepareStatement("INSERT INTO rag_documents(id,user_id,bot_id,name,sha256,embedding_model,dimensions,chunks,created_at) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING")) {
                    insert.setString(1,id);insert.setString(2,user);insert.setString(3,botId);insert.setString(4,name);
                    insert.setString(5,hash);insert.setString(6,model);insert.setInt(7,vectors.dimensions());
                    insert.setInt(8,chunks);insert.setLong(9,created);insert.executeUpdate();
                }
                try(var insert=pg.prepareStatement("INSERT INTO rag_chunks(document_id,ordinal,content,embedding) VALUES(?,?,?,?::vector) ON CONFLICT DO NOTHING")) {
                    for(Chunk chunk:legacy) {
                        insert.setString(1,id);insert.setInt(2,chunk.ordinal());insert.setString(3,chunk.text());
                        insert.setString(4,chunk.vector());insert.addBatch();
                    }
                    insert.executeBatch();
                }
                pg.commit();
            } catch(Exception e) { pg.rollback();throw e; }
        }
    }

    private record Chunk(int ordinal,String text,String vector) {}
}
