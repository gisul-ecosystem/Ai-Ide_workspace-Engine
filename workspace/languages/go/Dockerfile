# Go 1.25 with gotestsum (JUnit reports) on top of the base workspace image.
#   docker build -f workspace/languages/go/Dockerfile -t aaptor/aiws-workspace-go:dev .
ARG BASE=docker.io/aaptor/aiws-workspace:dev
FROM docker.io/golang:1.25 AS go
# Pinned: newer gopls needs a newer Go than this image ships (v0.22+ needs Go 1.26).
ARG GOPLS_VERSION=v0.21.1
ARG DLV_VERSION=v1.27.2
# Retried: the module proxy sometimes drops a download ("unexpected EOF").
RUN for i in 1 2 3; do \
      GOBIN=/out go install gotest.tools/gotestsum@v1.12.3 \
      && GOBIN=/out go install golang.org/x/tools/gopls@${GOPLS_VERSION} \
      && GOBIN=/out CGO_ENABLED=0 go install github.com/go-delve/delve/cmd/dlv@${DLV_VERSION} \
      && break; \
      [ $i = 3 ] && exit 1; sleep 10; \
    done
FROM ${BASE}
USER root
COPY --from=go /usr/local/go /usr/local/go
COPY --from=go /out/ /usr/local/bin/
USER coder
# Language server for the IDE, installed now because the workspace cannot reach a gallery.
RUN --mount=type=cache,target=/var/cache/aiws-vsix,uid=1000,gid=1000 aiws-add-extensions golang.go
COPY --chown=coder:coder workspace/languages/go/settings.json /opt/aiws/settings.d/go.json
ENV PATH=/usr/local/go/bin:$PATH \
    GOPATH=/home/coder/work/.cache/go \
    GOCACHE=/home/coder/work/.cache/go-build \
    GOPROXY=https://proxy.golang.org \
    GOTOOLCHAIN=local \
    GOFLAGS=-modcacherw \
    CGO_ENABLED=0 \
    AIWS_LANGUAGE=go
