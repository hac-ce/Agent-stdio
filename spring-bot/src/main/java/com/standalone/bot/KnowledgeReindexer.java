package com.standalone.bot;

import java.time.Duration;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.context.event.ApplicationReadyEvent;
import org.springframework.context.event.EventListener;
import org.springframework.stereotype.Component;

/**
 * After an embedding-model or tokenizer change, re-indexes existing documents in the background.
 * The Python agent may start after Spring, so failures are retried with a bounded backoff.
 */
@Component
public class KnowledgeReindexer {
    private static final Logger log = LoggerFactory.getLogger(KnowledgeReindexer.class);
    private final KnowledgeService knowledge;
    private final boolean enabled;

    public KnowledgeReindexer(KnowledgeService knowledge, @Value("${bot.rag.reindex-on-start:true}") boolean enabled) {
        this.knowledge = knowledge; this.enabled = enabled;
    }

    @EventListener(ApplicationReadyEvent.class)
    public void start() {
        if (!enabled) return;
        Thread.ofVirtual().name("rag-reindex").start(() -> {
            Duration wait = Duration.ofSeconds(5);
            for (int attempt = 1; attempt <= 8; attempt++) {
                try {
                    int done = knowledge.reindexStale();
                    if (done > 0) log.info("RAG re-index finished: {} documents", done);
                    return;
                } catch (IllegalStateException e) {
                    log.error("RAG re-index stopped: {}", e.getMessage());
                    return;
                } catch (RuntimeException e) {
                    log.warn("RAG re-index attempt {} failed: {}", attempt, e.getMessage());
                    try { Thread.sleep(wait); } catch (InterruptedException interrupted) { return; }
                    wait = wait.multipliedBy(2);
                }
            }
        });
    }
}
