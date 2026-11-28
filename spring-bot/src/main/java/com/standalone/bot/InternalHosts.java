package com.standalone.bot;

import java.util.List;

final class InternalHosts {
    private InternalHosts() {}

    static boolean allowed(String host, String setting) {
        if (host == null) return false;
        if (List.of("127.0.0.1", "localhost", "::1").contains(host)) return true;
        String configured = System.getenv(setting);
        return configured != null && configured.matches("[a-z][a-z0-9-]{1,62}") && configured.equals(host);
    }
}
