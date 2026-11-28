package com.standalone.bot;

import java.io.IOException;
import java.util.List;
import org.springframework.http.HttpStatus;
import org.springframework.security.core.Authentication;
import org.springframework.web.bind.annotation.DeleteMapping;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.ResponseStatus;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.multipart.MultipartFile;
import org.springframework.web.server.ResponseStatusException;

@RestController
@RequestMapping("/api/bot-data/bots/{botId}/knowledge")
public class KnowledgeController {
    private final KnowledgeService knowledge;
    public KnowledgeController(KnowledgeService knowledge) { this.knowledge = knowledge; }

    @GetMapping
    public List<KnowledgeService.Document> list(Authentication auth,@PathVariable String botId) {
        return knowledge.list(auth,botId);
    }

    @PostMapping
    @ResponseStatus(HttpStatus.CREATED)
    public KnowledgeService.Document upload(Authentication auth,@PathVariable String botId,@RequestParam("file") MultipartFile file) {
        if(file.getSize()==0 || file.getSize()>12*1024*1024) throw new ResponseStatusException(HttpStatus.BAD_REQUEST,"Invalid document size");
        try { return knowledge.importDocument(auth,botId,file.getOriginalFilename(),file.getBytes()); }
        catch(IOException e) { throw new ResponseStatusException(HttpStatus.BAD_REQUEST,"Cannot read document"); }
    }

    @PostMapping("/{documentId}/replace")
    public KnowledgeService.Document replace(Authentication auth,@PathVariable String botId,
            @PathVariable String documentId,@RequestParam("file") MultipartFile file) {
        if(file.getSize()==0 || file.getSize()>12*1024*1024) throw new ResponseStatusException(HttpStatus.BAD_REQUEST,"Invalid document size");
        try { return knowledge.replaceDocument(auth,botId,documentId,file.getOriginalFilename(),file.getBytes()); }
        catch(IOException e) { throw new ResponseStatusException(HttpStatus.BAD_REQUEST,"Cannot read document"); }
    }

    @DeleteMapping("/{documentId}")
    @ResponseStatus(HttpStatus.NO_CONTENT)
    public void remove(Authentication auth,@PathVariable String botId,@PathVariable String documentId) {
        knowledge.remove(auth,botId,documentId);
    }

    @GetMapping("/{documentId}/chunks/{ordinal}")
    public Chunk chunk(Authentication auth,@PathVariable String botId,@PathVariable String documentId,@PathVariable int ordinal) {
        return new Chunk(knowledge.chunk(auth,botId,documentId,ordinal));
    }

    public record Chunk(String text) {}
}
