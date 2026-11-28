package com.standalone.bot;

import org.springframework.security.core.Authentication;
import org.springframework.security.web.csrf.CsrfToken;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RestController;

@RestController
public class SessionController {
    private final UserService users;

    public SessionController(UserService users) {
        this.users = users;
    }

    @GetMapping("/api/csrf")
    public CsrfResponse csrf(CsrfToken csrf) {
        return new CsrfResponse(csrf.getHeaderName(), csrf.getParameterName(), csrf.getToken());
    }

    @GetMapping("/api/me")
    public UserResponse me(Authentication authentication) {
        UserService.BotUser user = users.find(authentication.getName());
        if (!user.active()) throw new org.springframework.web.server.ResponseStatusException(
                org.springframework.http.HttpStatus.FORBIDDEN);
        return new UserResponse(user.id(), user.username(), user.role());
    }

    public record CsrfResponse(String headerName, String parameterName, String token) {}
    public record UserResponse(String id, String username, String role) {}
}
