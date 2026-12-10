# C and C++: GCC, Clang tools, CMake, Ninja, GoogleTest and cppcheck on the base workspace image.
#   docker build -f workspace/languages/cpp/Dockerfile -t aaptor/aiws-workspace-cpp:dev .
ARG BASE=docker.io/aaptor/aiws-workspace:dev
FROM ${BASE}
USER root
RUN apt-get update && apt-get install -y --no-install-recommends \
      build-essential cmake ninja-build gdb clang-format clangd libgtest-dev libgmock-dev cppcheck \
    && rm -rf /var/lib/apt/lists/*
USER coder
# Language server for the IDE, installed now because the workspace cannot reach a gallery.
RUN --mount=type=cache,target=/var/cache/aiws-vsix,uid=1000,gid=1000 aiws-add-extensions llvm-vs-code-extensions.vscode-clangd webfreak.debug
COPY --chown=coder:coder workspace/languages/cpp/settings.json /opt/aiws/settings.d/cpp.json
# CMake writes compile_commands.json, which clangd reads from build/.
ENV CMAKE_EXPORT_COMPILE_COMMANDS=ON \
    AIWS_LANGUAGE=cpp
