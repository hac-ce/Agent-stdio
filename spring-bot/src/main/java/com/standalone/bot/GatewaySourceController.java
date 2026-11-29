package com.standalone.bot;

import org.springframework.http.CacheControl;
import org.springframework.http.ResponseEntity;
import org.springframework.security.core.Authentication;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.server.ResponseStatusException;
import org.springframework.http.HttpStatus;

@RestController
@RequestMapping("/api/bot-data/model-sources")
public class GatewaySourceController {
    private final UserService users;
    private final ModelSourceService sources;

    public GatewaySourceController(UserService users, ModelSourceService sources) {
        this.users = users;
        this.sources = sources;
    }

    @GetMapping
    public ResponseEntity<java.util.List<ModelSourceService.Source>> catalog(Authentication auth) {
        UserService.BotUser user = users.find(auth.getName());
        if (!user.active() || !java.util.List.of("admin", "member").contains(user.role()))
            throw new ResponseStatusException(HttpStatus.FORBIDDEN, "Bot access denied");
        return ResponseEntity.ok().cacheControl(CacheControl.noStore()).body(sources.catalog(user.id()));
    }

    @GetMapping("/{sourceId}/balance")
    public ResponseEntity<ModelSourceService.ModelBalance> balance(Authentication auth, @PathVariable String sourceId,
                                                                   @RequestParam String model) {
        UserService.BotUser user = users.find(auth.getName());
        if (!user.active() || !java.util.List.of("admin", "member").contains(user.role()))
            throw new ResponseStatusException(HttpStatus.FORBIDDEN, "Bot access denied");
        return ResponseEntity.ok().cacheControl(CacheControl.noStore())
                .body(sources.balance(user.id(), sourceId, model));
    }
}
