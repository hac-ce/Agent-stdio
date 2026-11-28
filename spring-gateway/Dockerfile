FROM maven:3.9-eclipse-temurin-21 AS build
WORKDIR /build
COPY spring-gateway/pom.xml ./pom.xml
COPY spring-gateway/src ./src
COPY deploy/maven-settings.xml ./settings.xml
RUN mvn -q -s settings.xml -DskipTests package

FROM eclipse-temurin:21-jre
WORKDIR /app
RUN groupadd --system --gid 10001 app && useradd --system --uid 10001 --gid app --home-dir /app app && mkdir /data && chown app:app /data
COPY --from=build /build/target/spring-gateway-0.1.0-SNAPSHOT.jar /app/app.jar
USER app
ENTRYPOINT ["java", "-jar", "/app/app.jar"]
