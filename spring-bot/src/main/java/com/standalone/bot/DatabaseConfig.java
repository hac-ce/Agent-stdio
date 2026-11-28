package com.standalone.bot;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import javax.sql.DataSource;
import org.sqlite.SQLiteDataSource;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;

@Configuration
public class DatabaseConfig {
    @Bean
    DataSource dataSource(@Value("${bot.database.path}") String location) throws IOException {
        if (location.isBlank()) throw new IllegalStateException("Set BOT_DB_PATH to an account database path");
        Path file = Path.of(location).toAbsolutePath().normalize();
        Files.createDirectories(file.getParent());
        SQLiteDataSource source = new SQLiteDataSource();
        source.setUrl("jdbc:sqlite:" + file);
        try (var connection = source.getConnection(); var statement = connection.createStatement()) {
            statement.execute("PRAGMA busy_timeout=5000");
            statement.execute("CREATE TABLE IF NOT EXISTS app_users (id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL, role TEXT NOT NULL, status TEXT NOT NULL)");
        } catch (java.sql.SQLException e) {
            throw new IllegalStateException("Cannot initialize account database", e);
        }
        return source;
    }

}
