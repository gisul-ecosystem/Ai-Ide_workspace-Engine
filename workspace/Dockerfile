# Candidate workspace: VS Code in the browser (code-server) with the Cline agent and Aaptor's extension.
# One container of this image runs for each attempt, with a read-only root, /home/coder on tmpfs and
# /home/coder/work on its own volume (project/ plus the .timeline.git history). It has no internet of
# its own: package registries go through the Squid allowlist and the agent talks only to the LiteLLM
# proxy. This is the base image (JavaScript, TypeScript and Python); workspace/languages/* add other
# toolchains on top of it, so all of them share these layers. Build context is the engine repo root.

FROM docker.io/node:22-alpine AS extension
WORKDIR /ext
COPY workspace/extension/ .
RUN npx --yes @vscode/vsce@3 package --allow-missing-repository --skip-license -o /aiws-workspace.vsix

FROM docker.io/codercom/code-server:4.146.0

USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl gnupg git python3 python3-pip python3-venv sqlite3 jq \
    && curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && npm install -g pnpm@9 \
    && rm -rf /var/lib/apt/lists/* /root/.npm \
    # The base image lets coder use sudo without a password. Candidates get no root.
    && rm -f /etc/sudoers.d/nopasswd \
    && mkdir -p /opt/aiws/extensions /opt/aiws/settings.d /home/coder/work \
    && chown -R coder:coder /opt/aiws /home/coder/work

USER coder
# Extensions live outside the home folder (which is tmpfs at run time) and are installed at build
# time. At run time the container cannot reach any gallery, so no others can be added.
ARG CLINE_VERSION=4.1.28
COPY --from=extension /aiws-workspace.vsix /tmp/aiws-workspace.vsix
# Two sets: with Cline, and without it for tasks done with AI off (code-server can't disable one).
RUN code-server --extensions-dir /opt/aiws/extensions --install-extension saoudrizwan.claude-dev@${CLINE_VERSION} \
    && code-server --extensions-dir /opt/aiws/extensions --install-extension /tmp/aiws-workspace.vsix \
    && code-server --extensions-dir /opt/aiws/extensions-noai --install-extension /tmp/aiws-workspace.vsix \
    && rm -rf /home/coder/.local/share/code-server/CachedExtensionVSIXs

COPY --chown=coder:coder workspace/settings.json /opt/aiws/settings.json
COPY --chown=coder:coder --chmod=755 workspace/entrypoint.sh /usr/local/bin/aiws-entrypoint
COPY --chown=coder:coder --chmod=755 workspace/cline-config.sh /usr/local/bin/aiws-cline-config
COPY --chown=coder:coder --chmod=755 workspace/timeline.sh /usr/local/bin/aiws-timeline
COPY --chown=coder:coder --chmod=755 workspace/aiws-lint.py /usr/local/bin/aiws-lint
# Language images install their language server extensions with this and add editor settings
# under /opt/aiws/settings.d, which the entrypoint merges over settings.json.
COPY --chown=coder:coder --chmod=755 workspace/add-extensions.sh /usr/local/bin/aiws-add-extensions
COPY --chown=coder:coder --chmod=755 workspace/aiws-io-test.py /usr/local/bin/aiws-io-test
# Test kit for the admin's black-box tests (HTTP API tests in Python), in its own venv so it never
# mixes with the candidate's packages: aiws-pytest with requests and httpx.
RUN python3 -m venv /opt/aiws/testkit \
 && /opt/aiws/testkit/bin/pip install --no-cache-dir -q pytest==8.4.2 pytest-timeout==2.4.0 requests==2.32.5 httpx==0.28.1 \
 && mkdir -p /opt/aiws/bin && ln -s /opt/aiws/testkit/bin/pytest /opt/aiws/bin/aiws-pytest
ENV PATH=$PATH:/opt/aiws/bin
# Python language server for every image (JavaScript and TypeScript support is built into VS Code).
RUN --mount=type=cache,target=/var/cache/aiws-vsix,uid=1000,gid=1000 aiws-add-extensions detachhead.basedpyright
COPY --chown=coder:coder workspace/starter /opt/aiws/starter

ENV npm_config_cache=/tmp/.npm \
    PIP_CACHE_DIR=/tmp/.pip \
    AIWS_LANGUAGE=general
EXPOSE 8080
ENTRYPOINT ["/usr/bin/dumb-init", "--", "/usr/local/bin/aiws-entrypoint"]
