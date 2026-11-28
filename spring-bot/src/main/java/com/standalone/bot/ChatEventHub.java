package com.standalone.bot;

import jakarta.annotation.PreDestroy;
import java.io.IOException;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;
import org.springframework.http.HttpStatus;
import org.springframework.stereotype.Service;
import org.springframework.web.server.ResponseStatusException;
import org.springframework.web.servlet.mvc.method.annotation.SseEmitter;

@Service
public class ChatEventHub {
    private static final int MAX_CONNECTIONS = 256;
    private static final int MAX_PER_CONVERSATION = 32;
    private final ConcurrentHashMap<Key, CopyOnWriteArrayList<Subscriber>> listeners = new ConcurrentHashMap<>();
    private final AtomicInteger active = new AtomicInteger();
    private final ScheduledExecutorService heartbeats = Executors.newSingleThreadScheduledExecutor(task -> {
        Thread thread = new Thread(task, "spring-bot-sse-heartbeat");
        thread.setDaemon(true);
        return thread;
    });

    public ChatEventHub() {
        heartbeats.scheduleAtFixedRate(this::keepAlive, 15, 15, TimeUnit.SECONDS);
    }

    public SseEmitter subscribe(String userId, String conversationId) {
        Key key = new Key(userId, conversationId);
        if (active.incrementAndGet() > MAX_CONNECTIONS) {
            active.decrementAndGet();
            throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "Too many event connections");
        }
        SseEmitter emitter = new SseEmitter(0L);
        Subscriber subscriber = new Subscriber(emitter, key);
        CopyOnWriteArrayList<Subscriber> bucket = listeners.computeIfAbsent(key, ignored -> new CopyOnWriteArrayList<>());
        if (bucket.size() >= MAX_PER_CONVERSATION) {
            active.decrementAndGet();
            throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "Too many conversation connections");
        }
        bucket.add(subscriber);
        emitter.onCompletion(() -> remove(subscriber));
        emitter.onTimeout(() -> remove(subscriber));
        emitter.onError(error -> remove(subscriber));
        send(subscriber, SseEmitter.event().name("ready").data("{}"));
        return emitter;
    }

    public void historyChanged(String userId, String conversationId) {
        var bucket = listeners.get(new Key(userId, conversationId));
        if (bucket == null) return;
        for (Subscriber subscriber : bucket)
            send(subscriber, SseEmitter.event().name("history").data("{}"));
    }

    private void keepAlive() {
        for (var bucket : listeners.values())
            for (Subscriber subscriber : bucket)
                send(subscriber, SseEmitter.event().comment("keep-alive"));
    }

    private void send(Subscriber subscriber, SseEmitter.SseEventBuilder event) {
        synchronized (subscriber) {
            if (subscriber.closed.get()) return;
            try { subscriber.emitter.send(event); }
            catch (IOException | IllegalStateException e) { remove(subscriber); }
        }
    }

    private void remove(Subscriber subscriber) {
        if (!subscriber.closed.compareAndSet(false, true)) return;
        var bucket = listeners.get(subscriber.key);
        if (bucket != null) {
            bucket.remove(subscriber);
            if (bucket.isEmpty()) listeners.remove(subscriber.key, bucket);
        }
        active.decrementAndGet();
    }

    @PreDestroy
    void shutdown() {
        heartbeats.shutdownNow();
        for (var bucket : listeners.values())
            for (Subscriber subscriber : bucket) {
                remove(subscriber);
                subscriber.emitter.complete();
            }
    }

    private record Key(String userId, String conversationId) {}
    private static final class Subscriber {
        final SseEmitter emitter;
        final Key key;
        final AtomicBoolean closed = new AtomicBoolean();
        Subscriber(SseEmitter emitter, Key key) { this.emitter = emitter; this.key = key; }
    }
}
