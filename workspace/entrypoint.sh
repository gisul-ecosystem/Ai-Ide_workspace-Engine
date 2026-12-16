#!/usr/bin/env bash
# Prepares the attempt's project, timeline and Cline settings, then starts code-server.
# Inputs (set by the session API when it starts the container):
#   AIWS_AI_MODE          off | plan | approve | agent
#   AIWS_LLM_BASE_URL     LiteLLM URL as seen from this container, e.g. http://aiws-litellm:4000
#   AIWS_LLM_KEY          this attempt's LiteLLM key (expires with the attempt); empty when AI is off
#   AIWS_LLM_MODEL        model name the key is allowed to use
#   AIWS_API_URL          session API through the gateway, for the Aaptor extension
#   AIWS_WORKSPACE_TOKEN  lets the Aaptor extension report events and submit for this attempt only
set -euo pipefail

ws=/home/coder/work/project
mkdir -p "$ws" "$HOME/.local/share/code-server/User" "$HOME/.local/share/code-server/Machine"
# Base settings, then the language image's (deep merge, later files win).
jq -s 'reduce .[] as $s ({}; . * $s)' /opt/aiws/settings.json /opt/aiws/settings.d/*.json 2>/dev/null   > "$HOME/.local/share/code-server/User/settings.json"   || cp /opt/aiws/settings.json "$HOME/.local/share/code-server/User/settings.json"
# code-server ignores machine-scoped settings (java.jdt.ls.vmargs, java.jdt.ls.java.home, ...) in the
# User file, like a remote VS Code does; they only take effect from the Machine file.
cp "$HOME/.local/share/code-server/User/settings.json" "$HOME/.local/share/code-server/Machine/settings.json"
git config --global user.name "candidate"
git config --global user.email "candidate@aaptor.local"
git config --global init.defaultBranch main

# First start: use the image's starter if the task gave no files, and commit the starting point.
if [ ! -d "$ws/.git" ]; then
  if [ -z "$(ls -A "$ws" 2>/dev/null)" ]; then
    cp -a /opt/aiws/starter/. "$ws/"
  fi
  git -C "$ws" init -q
  git -C "$ws" add -A
  git -C "$ws" commit -q -m "Starter"
fi

aiws-timeline init start
aiws-timeline loop &

extensions=/opt/aiws/extensions
if [ "${AIWS_AI_MODE:-agent}" = "off" ]; then
  # Same extensions without Cline.
  extensions=/opt/aiws/extensions-noai
elif [ -n "${AIWS_LLM_KEY:-}" ]; then
  aiws-cline-config
fi

# Keep the key out of the terminal's environment. It is still readable in Cline's settings and
# /proc/1/environ, which is fine: it only reaches the one model, within this attempt's budget.
unset AIWS_LLM_KEY

# code-server runs on Node, so a command such as `pkill -f node` (which the AI agent has run to stop
# the candidate's dev server) kills it too. As the container's main process that ended the attempt
# early. This shell stays as the main process instead and starts code-server again; the browser
# reconnects on its own and the project, terminals' files and Cline's history are kept.
# On a container stop dumb-init sends SIGTERM to the whole group, so the loop ends with code-server.
stopping=""
trap 'stopping=1' TERM INT
while :; do
  code-server \
    --extensions-dir "$extensions" \
    --bind-addr 0.0.0.0:8080 \
    --auth none \
    --disable-telemetry \
    --disable-update-check \
    --disable-workspace-trust \
    --disable-getting-started-override \
    "$ws" || true
  [ -n "$stopping" ] && exit 0
  echo "code-server stopped; starting it again" >&2
  sleep 1
done
