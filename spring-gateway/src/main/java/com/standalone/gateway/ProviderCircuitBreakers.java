package com.standalone.gateway;

import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.function.LongSupplier;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;

/**
 * One in-process circuit breaker per provider ID. Only the retryable failures that also trigger failover
 * (connect error, 429, 5xx, timeout before the response starts) are counted.
 *
 * CLOSED --N consecutive failures--> OPEN --cooldown--> HALF_OPEN (at most M concurrent trial calls)
 * HALF_OPEN --trial success--> CLOSED, HALF_OPEN --trial failure--> OPEN (cooldown restarts).
 */
@Component
public class ProviderCircuitBreakers {
    public enum State { CLOSED, OPEN, HALF_OPEN }

    private final int failureThreshold;
    private final long openMillis;
    private final int halfOpenMaxCalls;
    private final LongSupplier clock;
    private final ConcurrentHashMap<String, Breaker> breakers = new ConcurrentHashMap<>();

    @Autowired
    public ProviderCircuitBreakers(@Value("${gateway.breaker.failure-threshold:5}") int failureThreshold,
            @Value("${gateway.breaker.open-seconds:30}") double openSeconds,
            @Value("${gateway.breaker.half-open-max-calls:1}") int halfOpenMaxCalls) {
        this(failureThreshold, (long) (openSeconds * 1000), halfOpenMaxCalls, System::currentTimeMillis);
    }

    ProviderCircuitBreakers(int failureThreshold, long openMillis, int halfOpenMaxCalls, LongSupplier clock) {
        if (failureThreshold < 0 || openMillis < 0 || halfOpenMaxCalls < 1)
            throw new IllegalArgumentException("Invalid circuit breaker settings");
        this.failureThreshold = failureThreshold;
        this.openMillis = openMillis;
        this.halfOpenMaxCalls = halfOpenMaxCalls;
        this.clock = clock;
    }

    /** failure-threshold=0 disables breaking; every call is permitted. */
    public boolean enabled() { return failureThreshold > 0; }

    /** Returns a permit, or null when the provider is open (caller must skip it without sending a request). */
    public Permit tryAcquire(String providerId) {
        if (!enabled()) return new Permit(null, false, 0);
        return breakers.computeIfAbsent(providerId, Breaker::new).tryAcquire();
    }

    /** Milliseconds until an open provider may receive a trial call (0 if not open). */
    public long retryAfterMillis(String providerId) {
        Breaker breaker = breakers.get(providerId);
        return breaker == null ? 0 : breaker.retryAfterMillis();
    }

    public Settings settings() { return new Settings(failureThreshold, openMillis, halfOpenMaxCalls); }

    public List<Status> status() {
        List<Status> result = new ArrayList<>();
        breakers.values().forEach(breaker -> result.add(breaker.status()));
        result.sort((a, b) -> a.provider().compareTo(b.provider()));
        return result;
    }

    public final class Permit {
        private final Breaker breaker;
        private final boolean trial;
        private final long generation;
        private final AtomicBoolean done = new AtomicBoolean();

        private Permit(Breaker breaker, boolean trial, long generation) {
            this.breaker = breaker; this.trial = trial; this.generation = generation;
        }
        public void onSuccess() { if (breaker != null && done.compareAndSet(false, true)) breaker.success(this); }
        public void onFailure() { if (breaker != null && done.compareAndSet(false, true)) breaker.failure(this); }
        /** Call ended without a verdict (e.g. client cancelled); frees a half-open slot. */
        public void release() { if (breaker != null && done.compareAndSet(false, true)) breaker.release(this); }
    }

    private final class Breaker {
        private final String provider;
        private State state = State.CLOSED;
        private int consecutiveFailures;
        private long openedAt;
        private long generation;
        private int trialsInFlight;
        private long failures, successes, shortCircuited, opened;
        private long lastTransitionAt = clock.getAsLong();

        Breaker(String provider) { this.provider = provider; }

        synchronized Permit tryAcquire() {
            if (state == State.OPEN && clock.getAsLong() - openedAt >= openMillis) transition(State.HALF_OPEN);
            if (state == State.CLOSED) return new Permit(this, false, generation);
            if (state == State.HALF_OPEN && trialsInFlight < halfOpenMaxCalls) {
                trialsInFlight++;
                return new Permit(this, true, generation);
            }
            shortCircuited++;
            return null;
        }

        synchronized void success(Permit permit) {
            successes++;
            if (permit.trial && permit.generation == generation) trialsInFlight = Math.max(0, trialsInFlight - 1);
            if (permit.generation != generation) return;
            if (state == State.HALF_OPEN && permit.trial || state == State.CLOSED) {
                consecutiveFailures = 0;
                if (state == State.HALF_OPEN) transition(State.CLOSED);
            }
        }

        synchronized void failure(Permit permit) {
            failures++;
            if (permit.trial && permit.generation == generation) trialsInFlight = Math.max(0, trialsInFlight - 1);
            if (permit.generation != generation) return; // verdict from an older state; ignore
            if (state == State.HALF_OPEN && permit.trial) { open(); return; }
            if (state == State.CLOSED && ++consecutiveFailures >= failureThreshold) open();
        }

        synchronized void release(Permit permit) {
            if (permit.trial && permit.generation == generation) trialsInFlight = Math.max(0, trialsInFlight - 1);
        }

        synchronized long retryAfterMillis() {
            if (state != State.OPEN) return 0;
            return Math.max(0, openedAt + openMillis - clock.getAsLong());
        }

        private void open() {
            openedAt = clock.getAsLong();
            opened++;
            transition(State.OPEN);
        }

        private void transition(State next) {
            state = next;
            generation++;
            consecutiveFailures = 0;
            trialsInFlight = 0;
            lastTransitionAt = clock.getAsLong();
        }

        synchronized Status status() {
            if (state == State.OPEN && clock.getAsLong() - openedAt >= openMillis) {
                // Report the effective state; the actual transition happens on the next call.
                return new Status(provider, State.HALF_OPEN, consecutiveFailures, 0, failures, successes,
                        shortCircuited, opened, Instant.ofEpochMilli(lastTransitionAt).toString());
            }
            return new Status(provider, state, consecutiveFailures, retryAfterMillis(), failures, successes,
                    shortCircuited, opened, Instant.ofEpochMilli(lastTransitionAt).toString());
        }
    }

    public record Settings(int failureThreshold, long openMillis, int halfOpenMaxCalls) {}
    public record Status(String provider, State state, int consecutiveFailures, long retryAfterMillis,
                         long failures, long successes, long shortCircuited, long timesOpened,
                         String lastTransitionAt) {}
}
