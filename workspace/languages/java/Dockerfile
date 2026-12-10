# Java and Kotlin: Temurin JDK 21 (default) and JDK 17, Maven 3.9 and Gradle 8 on top of the base workspace image.
# Build context is the engine repo root:
#   docker build -f workspace/languages/java/Dockerfile -t aaptor/aiws-workspace-java:dev .
ARG BASE=docker.io/aaptor/aiws-workspace:dev
FROM docker.io/maven:3.9-eclipse-temurin-21 AS maven
FROM docker.io/gradle:8-jdk21 AS gradle
FROM docker.io/eclipse-temurin:17-jdk AS jdk17
FROM ${BASE}
USER root
COPY --from=maven /opt/java/openjdk /opt/java/openjdk
COPY --from=maven /usr/share/maven /usr/share/maven
COPY --from=gradle /opt/gradle /opt/gradle
# JDK 17 for projects that need it. /usr/lib/jvm is where Gradle looks for toolchains on its own, so
# both JDKs are listed there; Maven finds them through toolchains.xml; ". use-java 17" switches a shell.
COPY --from=jdk17 /opt/java/openjdk /usr/lib/jvm/temurin-17
COPY workspace/languages/java/toolchains.xml /usr/share/maven/conf/toolchains.xml
COPY --chmod=644 workspace/languages/java/use-java.sh /usr/local/bin/use-java
COPY workspace/languages/java/settings.xml /usr/share/maven/conf/settings.xml
COPY workspace/languages/java/proxy.init.gradle /opt/gradle/init.d/aiws-proxy.gradle
# Maven ships jansi's native library only for Windows; without the Linux one it unpacks it into
# /tmp, which is mounted noexec in evaluations. Put the Linux builds where mvn already looks.
RUN ln -sf /opt/java/openjdk /usr/lib/jvm/temurin-21 && ln -sf /usr/share/maven/bin/mvn /usr/local/bin/mvn && ln -sf /opt/gradle/bin/gradle /usr/local/bin/gradle  && cd /tmp && /opt/java/openjdk/bin/jar xf /usr/share/maven/lib/jansi-*.jar org/fusesource/jansi/internal/native/Linux  && cp -r org/fusesource/jansi/internal/native/Linux /usr/share/maven/lib/jansi-native/ && rm -rf /tmp/org
USER coder
# Language server for the IDE, installed now because the workspace cannot reach a gallery.
RUN --mount=type=cache,target=/var/cache/aiws-vsix,uid=1000,gid=1000 aiws-add-extensions redhat.java vscjava.vscode-java-debug vscjava.vscode-java-test
COPY --chown=coder:coder workspace/languages/java/settings.json /opt/aiws/settings.d/java.json
# Downloaded dependencies live on the attempt's volume, so the offline build and test steps find them.
ENV JAVA_HOME=/opt/java/openjdk \
    JAVA_21_HOME=/opt/java/openjdk \
    JAVA_17_HOME=/usr/lib/jvm/temurin-17 \
    PATH=/opt/java/openjdk/bin:$PATH \
    GRADLE_USER_HOME=/home/coder/work/.cache/gradle \
    AIWS_LANGUAGE=java
