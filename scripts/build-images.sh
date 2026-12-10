#!/usr/bin/env bash
# Builds every image the engine starts: the workspace base, one image per language, "any",
# the scanner and Playwright, and pulls the SonarQube scanner. Run from the repository root. Works with docker or podman:
#   CONTAINER_CLI=podman scripts/build-images.sh
# Later builds reuse the layer cache, so only changed images take time.
set -euo pipefail
cli=${CONTAINER_CLI:-docker}
tag=${AIWS_IMAGE_TAG:-dev}
cd "$(dirname "$0")/.."

build() {  # build IMAGE DOCKERFILE CONTEXT
  echo "==> $1"
  "$cli" build --build-arg "BASE=docker.io/aaptor/aiws-workspace:$tag" --build-arg "TAG=$tag" -t "$1" -f "$2" "$3"
}

build "docker.io/aaptor/aiws-workspace:$tag" workspace/Dockerfile .
# "any" copies the toolchains out of the other language images, so it comes last.
for lang in java go dotnet rust cpp php ruby any; do
  build "docker.io/aaptor/aiws-workspace-$lang:$tag" "workspace/languages/$lang/Dockerfile" .
done
build "docker.io/aaptor/aiws-scanner:$tag" scanner/Dockerfile scanner
build "docker.io/aaptor/aiws-playwright:$tag" playwright/Dockerfile playwright
# The engine creates SonarQube scanner containers without pulling; keep this digest the same
# as sonar_scanner_image in app/config.py.
echo "==> sonar-scanner-cli"
"$cli" pull docker.io/sonarsource/sonar-scanner-cli@sha256:8bb84373f00346f9a579adb7ccb2999f8cd050ab7167fa9ae08a16069de03c84
echo "==> all images ready"
