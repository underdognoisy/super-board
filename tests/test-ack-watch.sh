#!/usr/bin/env bash
# Tests scripts/super-board-ack-watch.sh — explicit token comments from trusted
# humans get one 👍 reaction; role reports, free text, untrusted authors and
# already-thumbed comments do not. `gh` is a stub on PATH.
#
#   bash tests/test-ack-watch.sh
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SCRIPT="$REPO_ROOT/scripts/super-board-ack-watch.sh"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

PASS=0; FAIL=0
ok()  { PASS=$((PASS + 1)); printf '  ✅ %s\n' "$1"; }
bad() { FAIL=$((FAIL + 1)); printf '  ❌ %s\n     expected: %s\n     actual:   %s\n' "$1" "$2" "$3"; }
is()  { [ "$2" = "$3" ] && ok "$1" || bad "$1" "$2" "$3"; }
has() { case "$2" in *"$3"*) ok "$1" ;; *) bad "$1" "contains: $3" "$2" ;; esac; }
hasnt() { case "$2" in *"$3"*) bad "$1" "no '$3'" "found it" ;; *) ok "$1" ;; esac; }

printf '{"repo": {"remote": "https://github.com/o/r.git"}}\n' > "$WORK/cfg.json"

# gh stub: one open issue list (#7 issue, #8 is a PR and must be dropped),
# comments for #7, per-login permission, and logged reaction/label writes.
cat > "$WORK/gh" <<'STUB'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$GH_LOG"
case "$*" in
  "api repos/o/r/issues?state=open&per_page=100 --jq"*)
    printf '7\n' ;;
  "api repos/o/r/issues/7/comments?per_page=100 --jq"*)
    # jq output of the real filter: one row per non-"[" comment.
    printf '%s\n' \
      '"{\"id\":1,\"login\":\"owner\",\"type\":\"User\",\"thumbs\":0,\"body\":\"done\"}"' \
      '"{\"id\":2,\"login\":\"owner\",\"type\":\"User\",\"thumbs\":0,\"body\":\"changes: wrong label\"}"' \
      '"{\"id\":3,\"login\":\"owner\",\"type\":\"User\",\"thumbs\":1,\"body\":\"done\"}"' \
      '"{\"id\":4,\"login\":\"rando\",\"type\":\"User\",\"thumbs\":0,\"body\":\"merge\"}"' \
      '"{\"id\":5,\"login\":\"owner\",\"type\":\"User\",\"thumbs\":0,\"body\":\"looks good to me\"}"' \
      | while IFS= read -r r; do printf '%s\n' "$r" | sed 's/^"//; s/"$//; s/\\"/"/g'; done ;;
  "api repos/o/r/collaborators/owner/permission --jq .permission")
    printf 'admin\n' ;;
  "api repos/o/r/collaborators/rando/permission --jq .permission")
    printf 'read\n' ;;
  "api -X POST repos/o/r/issues/comments/"*"/reactions -f content=+1")
    : ;;
  "issue edit 7 --repo o/r --remove-label needs-you")
    : ;;
  *) echo "unexpected gh call: $*" >&2; exit 1 ;;
esac
STUB
chmod +x "$WORK/gh"
export PATH="$WORK:$PATH" GH_LOG="$WORK/gh.log"

echo "── one cycle over a mixed thread"
: > "$GH_LOG"
OUT=$(bash "$SCRIPT" --config "$WORK/cfg.json" --once 2>"$WORK/err"); RC=$?
is   "exits clean"                       0 "$RC"
has  "thumbs the fresh done"             "$(cat "$GH_LOG")" "comments/1/reactions"
has  "thumbs the changes: line"          "$(cat "$GH_LOG")" "comments/2/reactions"
hasnt "skips the already-thumbed done"   "$(cat "$GH_LOG")" "comments/3/reactions"
hasnt "skips the untrusted merge"        "$(cat "$GH_LOG")" "comments/4/reactions"
hasnt "free text is classify's, not ours" "$(cat "$GH_LOG")" "comments/5/reactions"
is   "needs-you dropped once (approval only, not changes:)" \
     1 "$(grep -c -- '--remove-label needs-you' "$GH_LOG")"
is   "permission asked once per login"   1 "$(grep -c 'collaborators/owner/permission' "$GH_LOG")"
has  "reports what it acked"             "$OUT" "acked #7 comment 1 (approval)"
has  "window ends"                       "$OUT" "ack-watch window ended"

echo "── usage"
RC=0; bash "$SCRIPT" --once >/dev/null 2>&1 || RC=$?; is "config required" 64 "$RC"
RC=0; bash "$SCRIPT" --config "$WORK/nope.json" --once >/dev/null 2>&1 || RC=$?; is "unreadable config" 66 "$RC"

echo
[ "$FAIL" -eq 0 ] && { echo "PASS: $PASS checks"; exit 0; } || { echo "FAIL: $FAIL of $((PASS + FAIL)) checks"; exit 1; }
