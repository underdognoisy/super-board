#!/usr/bin/env bash
# super-board-ack-watch.sh — thumb a human's explicit word the moment it lands.
#
# Between engine passes nothing acknowledges an approval until the pass that
# consumes it (run.md → wave-start sweep), and during an attended run that gap
# reads as "nothing heard me" (2026-10-15, owner live: "when I enter something
# there is no notification on the card"). This sidecar polls the repo's open
# issues and, for every NEW explicit token comment from a trusted collaborator —
# `done` / `approve` / `merge` (whole comment) or a `changes: …` line — adds a
# 👍 reaction: received, queued for the next pass. An approval token also drops
# the `needs-you` label, so the mini card stops asking.
#
# It never merges, never moves a card, and never answers free text (classify
# owns that). The 👍 is a receipt marker only: approval verification stays in
# super-board-approval.py, and while this runs under the same account as the
# owner the thumb is not an authenticated bot signal.
#
#   super-board-ack-watch.sh --config <cfg.json> [--minutes 45] [--interval 90] [--once]
#
# Dedup is the reaction itself (a comment that already has a 👍 is skipped), so
# restarts are stateless. Run it beside an attended wave; the engine's own
# sweep ack is the durable receipt.
#
# Exits: 0 window ended · 64 usage · 66 config unreadable · 70 gh failure
set -uo pipefail

CONFIG=""; MINUTES=45; INTERVAL=90; ONCE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --config)   CONFIG="$2"; shift 2 ;;
    --minutes)  MINUTES="$2"; shift 2 ;;
    --interval) INTERVAL="$2"; shift 2 ;;
    --once)     ONCE=1; shift ;;
    *) echo "ack-watch: unknown argument: $1" >&2; exit 64 ;;
  esac
done
[ -n "$CONFIG" ] || { echo "usage: super-board-ack-watch.sh --config <cfg.json> [--minutes N] [--interval S] [--once]" >&2; exit 64; }
[ -r "$CONFIG" ] || { echo "ack-watch: config not found: $CONFIG" >&2; exit 66; }

REPO=$(jq -r '.repo.remote // ""' "$CONFIG" | sed -E 's#^(https?://github\.com/|git@github\.com:)##; s#\.git$##')
[ -n "$REPO" ] || { echo "ack-watch: config has no repo.remote" >&2; exit 66; }

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[ -r "$HERE/super-board-gh-guard.sh" ] && . "$HERE/super-board-gh-guard.sh"

# Permission lookups are cached per login for the window (a file, so the cache
# survives the pipe subshells below; macOS bash 3.2 has no associative arrays).
PERM_CACHE=$(mktemp); trap 'rm -f "$PERM_CACHE"' EXIT
trusted() {
  local login="$1" perm
  perm=$(awk -v l="$login" '$1 == l { print $2 }' "$PERM_CACHE")
  if [ -z "$perm" ]; then
    perm=$(gh api "repos/$REPO/collaborators/$login/permission" --jq .permission 2>/dev/null || echo none)
    printf '%s %s\n' "$login" "$perm" >> "$PERM_CACHE"
  fi
  case "$perm" in write|maintain|admin) return 0 ;; *) return 1 ;; esac
}

CYCLES=$(( (MINUTES * 60 + INTERVAL - 1) / INTERVAL )); [ "$ONCE" = 1 ] && CYCLES=1
for _ in $(seq 1 "$CYCLES"); do
  type sb_gh_guard_check >/dev/null 2>&1 && sb_gh_guard_check 50
  # The issues list endpoint includes PRs; drop them (.pull_request).
  for n in $(gh api "repos/$REPO/issues?state=open&per_page=100" \
               --jq '[.[] | select(.pull_request | not) | .number] | .[]' 2>/dev/null); do
    # Newest-first; a role report (leading "[") is the engine talking, not a human.
    gh api "repos/$REPO/issues/$n/comments?per_page=100" --jq '
      [ .[] | select((.body // "" | startswith("[")) | not)
            | {id, login: .user.login, type: .user.type, thumbs: (.reactions["+1"] // 0),
               body: (.body // "")} ] | .[] | @json' 2>/dev/null |
    while IFS= read -r row; do
      body=$(jq -r .body <<<"$row")
      token=""
      if printf '%s' "$body" | grep -qiE '^[[:space:]]*(done|approved?|merge( it)?)[.!]*[[:space:]]*$'; then
        token=approval
      elif printf '%s' "$body" | grep -qiE '^[[:space:]]*changes[[:space:]]*:'; then
        token=changes
      fi
      [ -n "$token" ] || continue
      [ "$(jq -r .type <<<"$row")" = "User" ] || continue
      [ "$(jq -r .thumbs <<<"$row")" = "0" ] || continue
      trusted "$(jq -r .login <<<"$row")" || continue
      cid=$(jq -r .id <<<"$row")
      gh api -X POST "repos/$REPO/issues/comments/$cid/reactions" -f content='+1' >/dev/null || continue
      [ "$token" = approval ] && gh issue edit "$n" --repo "$REPO" --remove-label needs-you >/dev/null 2>&1
      echo "$(date -u +%H:%M:%SZ) acked #$n comment $cid ($token)"
    done
  done
  [ "$ONCE" = 1 ] || sleep "$INTERVAL"
done
echo "ack-watch window ended $(date -u +%H:%M:%SZ)"
