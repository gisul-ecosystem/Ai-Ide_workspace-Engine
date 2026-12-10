#!/usr/bin/env bash
# Points Cline at this attempt's LiteLLM key and sets how much it may do on its own (AIWS_AI_MODE):
#   plan     starts in Plan mode, nothing auto-approved
#   approve  starts in Act mode, every read, edit and command needs a click
#   agent    reads, edits in the project and safe commands run on their own; other commands need a click
# Browser, MCP and edits outside the project are never auto-approved. The candidate can change these
# in Cline's UI; the hard limits (model, budget, rate) are on the LiteLLM key.
# Cline 4 reads its settings from ~/.cline/data.
set -euo pipefail
dir="${CLINE_DIR:-$HOME/.cline}/data"
mkdir -p "$dir"
mode="${AIWS_AI_MODE:-agent}"

auto=false; reads=false; edits=false; safe=false; cline_mode=act
case "$mode" in
  plan) cline_mode=plan ;;
  approve) ;;
  agent) auto=true; reads=true; edits=true; safe=true ;;
  *) echo "unknown AIWS_AI_MODE: $mode" >&2; exit 1 ;;
esac

jq -n \
  --arg base "$AIWS_LLM_BASE_URL" \
  --arg model "$AIWS_LLM_MODEL" \
  --arg mode "$cline_mode" \
  --argjson auto "$auto" --argjson reads "$reads" --argjson edits "$edits" --argjson safe "$safe" \
  '{
    actModeApiProvider: "litellm",
    planModeApiProvider: "litellm",
    liteLlmBaseUrl: $base,
    actModeLiteLlmModelId: $model,
    planModeLiteLlmModelId: $model,
    planActSeparateModelsSetting: false,
    mode: $mode,
    welcomeViewCompleted: true,
    isNewUser: false,
    telemetrySetting: "disabled",
    mcpMarketplaceEnabled: false,
    yoloModeToggled: false,
    subagentsEnabled: false,
    worktreesEnabled: false,
    cloudSessionsEnabled: false,
    autoApprovalSettings: {
      version: 1,
      enabled: $auto,
      favorites: [],
      maxRequests: 20,
      actions: {
        readFiles: $reads,
        readFilesExternally: false,
        editFiles: $edits,
        editFilesExternally: false,
        executeSafeCommands: $safe,
        executeAllCommands: false,
        useBrowser: false,
        useMcp: false
      },
      enableNotifications: false
    }
  }' > "$dir/globalState.json"

jq -n --arg key "$AIWS_LLM_KEY" '{liteLlmApiKey: $key}' > "$dir/secrets.json"
chmod 600 "$dir/secrets.json"
