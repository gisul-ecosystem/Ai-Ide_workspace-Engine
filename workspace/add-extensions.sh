#!/usr/bin/env bash
# Installs Open VSX extensions into both extension sets (with Cline and without), at image build.
# Usage: aiws-add-extensions publisher.name[@version] ...
# Each .vsix is downloaded directly from the Open VSX API (the linux-x64 build when the extension
# has platform builds, which carry their language server) and installed from the file; code-server's
# own gallery download can hang on large packages.
set -euo pipefail
api=https://open-vsx.org/api
cache=${AIWS_VSIX_CACHE:-/var/cache/aiws-vsix}
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
for spec in "$@"; do
  id=${spec%@*}; version=latest
  [ "$spec" != "$id" ] && version=${spec#*@}
  pub=${id%%.*}; name=${id#*.}
  meta=$(curl -fsSL --retry 5 --retry-all-errors "$api/$pub/$name/linux-x64/$version" 2>/dev/null \
      || curl -fsSL --retry 5 --retry-all-errors "$api/$pub/$name/$version")
  url=$(jq -r '.files.download' <<<"$meta")
  label=$(jq -r '.version + "@" + (.targetPlatform // "universal")' <<<"$meta")
  # With a build cache mounted (RUN --mount=type=cache,target=/var/cache/aiws-vsix), a version that
  # was downloaded before is reused, so a rebuild does not fetch large packages from Open VSX again.
  file="$tmp/$id.vsix"
  [ -w "$cache" ] && file="$cache/$id-$label.vsix"
  if [ -s "$file" ]; then
    echo "cached $id $label"
  else
    echo "downloading $id $label"
    curl -fsSL --retry 5 --retry-all-errors --connect-timeout 30 -o "$file.part" "$url"
    mv "$file.part" "$file"
  fi
  for dir in /opt/aiws/extensions /opt/aiws/extensions-noai; do
    code-server --extensions-dir "$dir" --install-extension "$file" >/dev/null
  done
done
rm -rf "$HOME/.local/share/code-server/CachedExtensionVSIXs"
