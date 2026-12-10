# PHP 8 and Composer on the base workspace image.
#   docker build -f workspace/languages/php/Dockerfile -t aaptor/aiws-workspace-php:dev .
ARG BASE=docker.io/aaptor/aiws-workspace:dev
FROM docker.io/composer:2 AS composer
FROM ${BASE}
USER root
RUN apt-get update && apt-get install -y --no-install-recommends \
      php-cli php-xml php-mbstring php-curl php-zip php-sqlite3 php-intl unzip \
    && rm -rf /var/lib/apt/lists/*
COPY --from=composer /usr/bin/composer /usr/local/bin/composer
USER coder
# Language server for the IDE, installed now because the workspace cannot reach a gallery.
RUN --mount=type=cache,target=/var/cache/aiws-vsix,uid=1000,gid=1000 aiws-add-extensions bmewburn.vscode-intelephense-client
COPY --chown=coder:coder workspace/languages/php/settings.json /opt/aiws/settings.d/php.json
ENV COMPOSER_HOME=/home/coder/work/.cache/composer \
    COMPOSER_NO_INTERACTION=1 \
    AIWS_LANGUAGE=php
