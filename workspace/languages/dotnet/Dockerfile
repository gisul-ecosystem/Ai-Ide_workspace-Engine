# C# / F# / .NET: SDK 8 and SDK 10 (both runtimes) on top of the base workspace image.
#   docker build -f workspace/languages/dotnet/Dockerfile -t aaptor/aiws-workspace-dotnet:dev .
ARG BASE=docker.io/aaptor/aiws-workspace:dev
FROM mcr.microsoft.com/dotnet/sdk:8.0 AS sdk8
FROM mcr.microsoft.com/dotnet/sdk:10.0 AS sdk10
FROM ${BASE}
USER root
RUN apt-get update && apt-get install -y --no-install-recommends libicu76 && rm -rf /var/lib/apt/lists/*
COPY --from=sdk8 /usr/share/dotnet /usr/share/dotnet
COPY --from=sdk10 /usr/share/dotnet /usr/share/dotnet
RUN ln -sf /usr/share/dotnet/dotnet /usr/local/bin/dotnet
USER coder
# Language server for the IDE, installed now because the workspace cannot reach a gallery.
RUN --mount=type=cache,target=/var/cache/aiws-vsix,uid=1000,gid=1000 aiws-add-extensions muhammad-sammy.csharp
COPY --chown=coder:coder workspace/languages/dotnet/settings.json /opt/aiws/settings.d/dotnet.json
ENV DOTNET_ROOT=/usr/share/dotnet \
    DOTNET_CLI_TELEMETRY_OPTOUT=1 \
    DOTNET_NOLOGO=1 \
    DOTNET_SKIP_FIRST_TIME_EXPERIENCE=1 \
    DOTNET_GENERATE_ASPNET_CERTIFICATE=false \
    NUGET_PACKAGES=/home/coder/work/.cache/nuget \
    AIWS_LANGUAGE=dotnet
