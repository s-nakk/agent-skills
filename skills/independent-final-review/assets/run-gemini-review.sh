#!/usr/bin/env bash
# Gemini（Antigravity CLI の agy）で独立 reviewer を起動・再開する
#
# 初回:   run-gemini-review.sh <model> <repo-dir> '<prompt>'
# 再開:   run-gemini-review.sh resume <conversation-id> <model> <repo-dir> '<prompt>'
#
# 標準出力は agy の JSON（conversation_id、status、response、denied_actions）
# --dangerously-skip-permissions はユーザーの決定による。read-only は prompt と、
# 同じフォルダの gemini-review.settings.json の deny rule（明示の deny はこのフラグの下でも効く）で守る
# --mode は付けない（auto はこの account で使えない。plan は計画の承認待ちで止まる）
set -euo pipefail

usage() {
  echo "usage: run-gemini-review.sh <model> <repo-dir> '<prompt>'" >&2
  echo "       run-gemini-review.sh resume <conversation-id> <model> <repo-dir> '<prompt>'" >&2
  exit 2
}

here="$(cd "$(dirname "$0")" && pwd)"
settings="$here/gemini-review.settings.json"

resume=()
if [ "${1:-}" = resume ]; then
  [ $# -eq 5 ] || usage
  resume=(--conversation "$2")
  shift 2
fi
[ $# -eq 3 ] || usage

model=$1
repo=$2
prompt=$3

command -v agy > /dev/null || { echo "run-gemini-review: agy not found" >&2; exit 127; }
[ -d "$repo" ] || { echo "run-gemini-review: repo-dir not found: $repo" >&2; exit 2; }

cd "$repo"
exec agy "${resume[@]}" --print "$prompt" --model "$model" \
  --dangerously-skip-permissions --sandbox --add-dir "$repo" --settings "$settings" \
  --output-format json --print-timeout 40m < /dev/null
