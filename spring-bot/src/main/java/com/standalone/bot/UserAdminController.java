package com.standalone.bot;

import java.util.Locale;
import java.util.UUID;
import org.springframework.dao.DuplicateKeyException;
import org.springframework.http.HttpStatus;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.security.core.Authentication;
import org.springframework.security.crypto.password.PasswordEncoder;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.ResponseStatus;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.server.ResponseStatusException;

/** Minimal standalone member provisioning; login sessions still use Spring Security. */
@RestController
@RequestMapping("/api/admin/users")
public class UserAdminController {
    private final UserService users;
    private final JdbcTemplate jdbc;
    private final PasswordEncoder passwords;

    public UserAdminController(UserService users, JdbcTemplate jdbc, PasswordEncoder passwords) {
        this.users = users; this.jdbc = jdbc; this.passwords = passwords;
    }

    @PostMapping
    @ResponseStatus(HttpStatus.CREATED)
    public CreatedUser create(Authentication auth, @RequestBody NewUser input) {
        UserService.BotUser actor = users.find(auth.getName());
        if (!actor.active() || !"admin".equals(actor.role()))
            throw new ResponseStatusException(HttpStatus.FORBIDDEN, "Admin access required");
        if (input == null || input.username() == null || !input.username().trim().matches("[A-Za-z0-9_.-]{3,64}")
                || input.password() == null || input.password().length() < 12)
            throw new ResponseStatusException(HttpStatus.BAD_REQUEST, "Invalid username or password");
        String id = UUID.randomUUID().toString();
        String username = input.username().trim().toLowerCase(Locale.ROOT);
        try {
            jdbc.update("INSERT INTO app_users(id,username,password_hash,role,status) VALUES(?,?,?,?,?)",
                    id, username, passwords.encode(input.password()), "member", "active");
        } catch (org.springframework.dao.DataIntegrityViolationException e) {
            throw new ResponseStatusException(HttpStatus.CONFLICT, "Username already exists", e);
        }
        return new CreatedUser(id, username, "member");
    }

    public record NewUser(String username, String password) {}
    public record CreatedUser(String id, String username, String role) {}
}
