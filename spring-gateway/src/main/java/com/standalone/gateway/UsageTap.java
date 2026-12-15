package com.standalone.gateway;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import java.io.ByteArrayOutputStream;
import java.nio.charset.StandardCharsets;
import org.springframework.core.io.buffer.DataBuffer;

/**
 * Observes response bytes as they pass to the client and extracts OpenAI-style {@code usage}.
 * It only reads buffers (read position untouched), so the client receives exactly the upstream bytes.
 * SSE: inspects each complete {@code data:} line, keeping the last object-valued usage.
 * JSON: copies at most {@link #MAX_JSON_BYTES} and parses once at the end.
 */
final class UsageTap {
    static final int MAX_LINE_BYTES = 256 * 1024;
    static final int MAX_JSON_BYTES = 4 * 1024 * 1024;

    record Usage(long promptTokens, long completionTokens, long totalTokens) {}

    private final ObjectMapper json;
    private final boolean sse;
    private final ByteArrayOutputStream pending = new ByteArrayOutputStream();
    private boolean overflow;
    private volatile Usage usage;

    UsageTap(ObjectMapper json, boolean sse) { this.json = json; this.sse = sse; }

    void feed(DataBuffer buffer) {
        try {
            int end = buffer.writePosition();
            for (int i = buffer.readPosition(); i < end; i++) {
                byte b = buffer.getByte(i);
                if (sse) {
                    if (b == '\n') { if (!overflow) line(pending.toByteArray()); pending.reset(); overflow = false; }
                    else if (!overflow) {
                        if (pending.size() >= MAX_LINE_BYTES) { overflow = true; pending.reset(); }
                        else pending.write(b);
                    }
                } else if (!overflow) {
                    if (pending.size() >= MAX_JSON_BYTES) { overflow = true; pending.reset(); }
                    else pending.write(b);
                }
            }
        } catch (RuntimeException ignored) {
            // Accounting must never break proxying; missing usage falls back to the estimate.
        }
    }

    /** Provider-reported usage, or null when none was seen. */
    Usage result() {
        if (!sse && usage == null && !overflow && pending.size() > 0) {
            try { usage = parse(json.readTree(pending.toByteArray()).path("usage")); }
            catch (Exception ignored) { /* non-JSON body */ }
            pending.reset();
        }
        return usage;
    }

    private void line(byte[] raw) {
        String text = new String(raw, StandardCharsets.UTF_8).strip();
        if (!text.startsWith("data:")) return;
        String data = text.substring(5).strip();
        if (data.isEmpty() || data.equals("[DONE]") || !data.contains("\"usage\"")) return;
        try {
            Usage parsed = parse(json.readTree(data).path("usage"));
            if (parsed != null) usage = parsed;
        } catch (Exception ignored) { /* malformed event: keep scanning */ }
    }

    static Usage parse(JsonNode node) {
        if (node == null || !node.isObject()) return null;
        JsonNode prompt = node.path("prompt_tokens"), completion = node.path("completion_tokens"),
                total = node.path("total_tokens");
        if (!prompt.canConvertToLong() && !completion.canConvertToLong() && !total.canConvertToLong()) return null;
        long p = Math.max(0, prompt.asLong(0)), c = Math.max(0, completion.asLong(0));
        long t = total.canConvertToLong() && total.isNumber() ? Math.max(0, total.asLong()) : p + c;
        return new Usage(p, c, t);
    }
}
