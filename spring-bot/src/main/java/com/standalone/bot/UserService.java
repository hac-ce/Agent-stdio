package com.standalone.bot;

import java.util.List;
import java.util.Locale;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.security.core.userdetails.UsernameNotFoundException;
import org.springframework.stereotype.Service;

@Service
public class UserService {
    private final JdbcTemplate jdbc;

    public UserService(JdbcTemplate jdbc) {
        this.jdbc = jdbc;
    }

    public BotUser find(String username) {
        List<BotUser> users = jdbc.query(
                "SELECT id, username, password_hash, role, status FROM app_users WHERE username = ?",
                (rs, row) -> new BotUser(rs.getString("id"), rs.getString("username"),
                        rs.getString("password_hash"), rs.getString("role"), rs.getString("status")),
                username.trim().toLowerCase(Locale.ROOT));
        if (users.isEmpty()) throw new UsernameNotFoundException(username);
        return users.getFirst();
    }

    public record BotUser(String id, String username, String passwordHash, String role, String status) {
        public boolean active() { return "active".equals(status); }
    }
}
