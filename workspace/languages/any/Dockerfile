# "Any language": every toolchain and language server in one image, for tests where the candidate
# picks the stack. Built from the language images (build those first), so the toolchains match the
# single-language images exactly. Language servers start only when their files are opened, so a
# candidate pays the memory of the language they use, not all of them.
#   docker build -f workspace/languages/any/Dockerfile -t aaptor/aiws-workspace-any:dev .
ARG BASE=docker.io/aaptor/aiws-workspace:dev
ARG TAG=dev
FROM docker.io/aaptor/aiws-workspace-java:${TAG} AS java
FROM docker.io/aaptor/aiws-workspace-go:${TAG} AS go
FROM docker.io/aaptor/aiws-workspace-dotnet:${TAG} AS dotnet
FROM docker.io/aaptor/aiws-workspace-rust:${TAG} AS rust
FROM docker.io/aaptor/aiws-workspace-cpp:${TAG} AS cpp
FROM docker.io/aaptor/aiws-workspace-php:${TAG} AS php
FROM docker.io/aaptor/aiws-workspace-ruby:${TAG} AS ruby
FROM docker.io/composer:2 AS composer

# The language images already hold their extensions: copy them instead of downloading again (Open VSX
# is slow for the big ones), and merge each image's extensions.json registry.
FROM ${BASE} AS extensions
USER root
COPY --from=java /opt/aiws /tmp/ext/java
COPY --from=go /opt/aiws /tmp/ext/go
COPY --from=dotnet /opt/aiws /tmp/ext/dotnet
COPY --from=rust /opt/aiws /tmp/ext/rust
COPY --from=cpp /opt/aiws /tmp/ext/cpp
COPY --from=php /opt/aiws /tmp/ext/php
COPY --from=ruby /opt/aiws /tmp/ext/ruby
RUN set -e; for set in extensions extensions-noai; do       for src in /tmp/ext/*/$set; do         for e in "$src"/*/; do n=$(basename "$e"); [ -e "/opt/aiws/$set/$n" ] || cp -a "$e" "/opt/aiws/$set/"; done;       done;       jq -s 'add | unique_by(.identifier.id | ascii_downcase)' /opt/aiws/$set/extensions.json /tmp/ext/*/$set/extensions.json         > /tmp/merged.json && mv /tmp/merged.json /opt/aiws/$set/extensions.json;     done;     mkdir -p /opt/aiws/settings.d && cp /tmp/ext/*/settings.d/*.json /opt/aiws/settings.d/;     chown -R coder:coder /opt/aiws/extensions /opt/aiws/extensions-noai /opt/aiws/settings.d

FROM ${BASE}
USER root
RUN apt-get update && apt-get install -y --no-install-recommends \
      build-essential cmake ninja-build gdb clang-format clangd libgtest-dev libgmock-dev cppcheck pkg-config \
      php-cli php-xml php-mbstring php-curl php-zip php-sqlite3 php-intl unzip \
      ruby-full libyaml-dev libicu76 \
    && rm -rf /var/lib/apt/lists/* \
    && gem install --no-document bundler rspec rspec_junit_formatter minitest minitest-reporters rake rubocop ruby-lsp
COPY --from=java /opt/java/openjdk /opt/java/openjdk
COPY --from=java /usr/share/maven /usr/share/maven
COPY --from=java /opt/gradle /opt/gradle
COPY --from=java /usr/lib/jvm /usr/lib/jvm
COPY --from=java /usr/local/bin/use-java /usr/local/bin/use-java
COPY --from=go /usr/local/go /usr/local/go
COPY --from=go /usr/local/bin/gotestsum /usr/local/bin/gopls /usr/local/bin/dlv /usr/local/bin/
COPY --from=dotnet /usr/share/dotnet /usr/share/dotnet
COPY --from=rust /usr/local/rustup /usr/local/rustup
COPY --from=rust /usr/local/cargo /usr/local/cargo
COPY --from=composer /usr/bin/composer /usr/local/bin/composer
COPY workspace/languages/rust/nextest.toml /opt/aiws/nextest.toml
COPY workspace/languages/ruby/rubocop.yml /opt/aiws/rubocop.yml
RUN ln -sf /usr/share/maven/bin/mvn /usr/local/bin/mvn && ln -sf /opt/gradle/bin/gradle /usr/local/bin/gradle \
 && ln -sf /usr/share/dotnet/dotnet /usr/local/bin/dotnet
USER coder
COPY --from=extensions /opt/aiws/extensions /opt/aiws/extensions
COPY --from=extensions /opt/aiws/extensions-noai /opt/aiws/extensions-noai
COPY --from=extensions /opt/aiws/settings.d /opt/aiws/settings.d
ENV JAVA_HOME=/opt/java/openjdk \
    JAVA_21_HOME=/opt/java/openjdk \
    JAVA_17_HOME=/usr/lib/jvm/temurin-17 \
    RUSTUP_HOME=/usr/local/rustup \
    PATH=/opt/java/openjdk/bin:/usr/local/go/bin:/usr/local/cargo/bin:$PATH:/home/coder/work/.cache/gems/bin \
    GRADLE_USER_HOME=/home/coder/work/.cache/gradle \
    GOPATH=/home/coder/work/.cache/go \
    GOCACHE=/home/coder/work/.cache/go-build \
    GOPROXY=https://proxy.golang.org \
    GOTOOLCHAIN=local \
    GOFLAGS=-modcacherw \
    CGO_ENABLED=0 \
    DOTNET_ROOT=/usr/share/dotnet \
    DOTNET_CLI_TELEMETRY_OPTOUT=1 \
    DOTNET_NOLOGO=1 \
    DOTNET_SKIP_FIRST_TIME_EXPERIENCE=1 \
    DOTNET_GENERATE_ASPNET_CERTIFICATE=false \
    NUGET_PACKAGES=/home/coder/work/.cache/nuget \
    CARGO_HOME=/home/coder/work/.cache/cargo \
    CMAKE_EXPORT_COMPILE_COMMANDS=ON \
    COMPOSER_HOME=/home/coder/work/.cache/composer \
    COMPOSER_NO_INTERACTION=1 \
    GEM_HOME=/home/coder/work/.cache/gems \
    GEM_PATH=/home/coder/work/.cache/gems:/var/lib/gems/3.3.0:/usr/lib/ruby/gems/3.3.0 \
    AIWS_LANGUAGE=any
