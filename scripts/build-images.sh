#!/usr/bin/env bash
# Builds every image the engine starts: the workspace base, one image per language, "any",
# the scanner and Playwright. Run from the repository root. Works with docker or podman:
#   CONTAINER_CLI=podman scripts/build-images.sh
# Later builds reuse the layer cache, so only changed images take time.
set -euo pipefail
cli=${CONTAINER_CLI:-docker}
tag=${AIWS_IMAGE_TAG:-dev}
cd "$(dirname "$0")/.."

build() {  # build IMAGE DOCKERFILE CONTEXT
  echo "==> $1"
  "$cli" build --build-arg "BASE=aaptor/aiws-workspace:$tag" --build-arg "TAG=$tag" -t "$1" -f "$2" "$3"
}

build "aaptor/aiws-workspace:$tag" workspace/Dockerfile .
# "any" copies the toolchains out of the other language images, so it comes last.
for lang in java go dotnet rust cpp php ruby any; do
  build "aaptor/aiws-workspace-$lang:$tag" "workspace/languages/$lang/Dockerfile" .
done
build "aaptor/aiws-scanner:$tag" scanner/Dockerfile scanner
build "aaptor/aiws-playwright:$tag" playwright/Dockerfile playwright
echo "==> all images built"
