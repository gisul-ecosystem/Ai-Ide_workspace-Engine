# Rust (stable, with clippy and rustfmt) and cargo-nextest (JUnit reports) on the base workspace image.
#   docker build -f workspace/languages/rust/Dockerfile -t aaptor/aiws-workspace-rust:dev .
ARG BASE=docker.io/aaptor/aiws-workspace:dev
FROM docker.io/rust:1 AS rust
RUN rustup component add clippy rustfmt rust-src \
    && curl -LsSf https://get.nexte.st/latest/linux | tar zxf - -C /usr/local/cargo/bin
FROM ${BASE}
USER root
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev pkg-config && rm -rf /var/lib/apt/lists/*
COPY --from=rust /usr/local/rustup /usr/local/rustup
COPY --from=rust /usr/local/cargo /usr/local/cargo
COPY workspace/languages/rust/nextest.toml /opt/aiws/nextest.toml
USER coder
# Language server for the IDE, installed now because the workspace cannot reach a gallery.
RUN --mount=type=cache,target=/var/cache/aiws-vsix,uid=1000,gid=1000 aiws-add-extensions rust-lang.rust-analyzer
COPY --chown=coder:coder workspace/languages/rust/settings.json /opt/aiws/settings.d/rust.json
ENV RUSTUP_HOME=/usr/local/rustup \
    PATH=/usr/local/cargo/bin:$PATH \
    CARGO_HOME=/home/coder/work/.cache/cargo \
    AIWS_LANGUAGE=rust
