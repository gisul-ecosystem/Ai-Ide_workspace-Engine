#!/usr/bin/env bash
# Keeps a timeline of the project in its own git history at ~/work/.timeline.git, separate from any
# git the candidate uses in the project. Scoring reads it to see what changed and when.
#   aiws-timeline init [message]    create the history (once) and record the starting state
#   aiws-timeline commit [message]  record the project now, if anything changed
#   aiws-timeline loop              commit every AIWS_TIMELINE_SECONDS (default 60)
set -u
work=/home/coder/work
ws="$work/project"
gd="$work/.timeline.git"

g() { git --git-dir="$gd" --work-tree="$ws" -c user.name=aaptor-timeline -c user.email=timeline@aaptor.local "$@"; }
stamp() { date -u +%Y-%m-%dT%H:%M:%SZ; }

case "${1:-}" in
  init)
    if [ ! -d "$gd" ]; then
      git --git-dir="$gd" init -q
      printf '%s\n' node_modules/ .venv/ venv/ __pycache__/ .next/ dist/ build/ .cache/ target/ obj/ .gradle/ vendor/ .ruby-lsp/ '**/bin/Debug/' '**/bin/Release/' '*.class' '*.o' '*.log' > "$gd/info/exclude"
    fi
    g add -A && g commit -q --allow-empty -m "${2:-start} $(stamp)"
    ;;
  commit)
    g add -A && { g diff --cached --quiet || g commit -q -m "${2:-auto} $(stamp)"; }
    ;;
  loop)
    while sleep "${AIWS_TIMELINE_SECONDS:-60}"; do "$0" commit auto >/dev/null 2>&1; done
    ;;
  *)
    echo "usage: aiws-timeline init|commit|loop [message]" >&2
    exit 2
    ;;
esac
