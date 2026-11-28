package com.standalone.bot;

import java.util.UUID;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.CommandLineRunner;
import org.springframework.core.annotation.Order;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.security.crypto.password.PasswordEncoder;
import org.springframework.stereotype.Component;

/** Initializes the standalone account store exactly once. */
@Component
@Order(10)
public class AccountBootstrap implements CommandLineRunner {
    private final JdbcTemplate jdbc;
    private final PasswordEncoder passwords;
    private final String username;
    private final String password;

    public AccountBootstrap(JdbcTemplate jdbc, PasswordEncoder passwords,
            @Value("${bot.bootstrap.username:}") String username,
            @Value("${bot.bootstrap.password:}") String password) {
        this.jdbc = jdbc;
        this.passwords = passwords;
        this.username = username;
        this.password = password;
    }

    @Override public void run(String... args) {
        Integer count = jdbc.queryForObject("SELECT COUNT(*) FROM app_users", Integer.class);
        if (count != null && count > 0) return;
        if (username.isBlank() || !username.trim().matches("[A-Za-z0-9_.-]{3,64}") || password.length() < 12)
            throw new IllegalStateException("Set BOT_ADMIN_USERNAME and BOT_ADMIN_PASSWORD (at least 12 characters) for first startup");
        jdbc.update("INSERT INTO app_users(id,username,password_hash,role,status) VALUES(?,?,?,?,?)",
                UUID.randomUUID().toString(), username.trim().toLowerCase(java.util.Locale.ROOT),
                passwords.encode(password), "admin", "active");
    }
}
