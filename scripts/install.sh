#!/usr/bin/env bash
# skills/* を agent ツールの skill ディレクトリへ symlink する
#   ~/.agents/skills : Codex が読む（他ツールとの共有先）
#   ~/.claude/skills : Claude Code が読む
#   ~/.gemini/config/skills.json : Antigravity が読む（entries へ非破壊追記）
# 既存の実体ディレクトリがある場合は上書きせず報告して exit 1 にする
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET_DIRS="${AGENT_SKILLS_DIRS:-$HOME/.agents/skills:$HOME/.claude/skills}"

status=0
IFS=':' read -r -a targets <<< "$TARGET_DIRS"
for target_dir in "${targets[@]}"; do
  mkdir -p "$target_dir"
  for skill_dir in "$REPO_DIR"/skills/*/; do
    name="$(basename "$skill_dir")"
    link="$target_dir/$name"
    src="${skill_dir%/}"

    if [ -L "$link" ]; then
      current="$(readlink "$link")"
      if [ "$current" = "$src" ]; then
        echo "ok       $link (already linked)"
      else
        ln -sfn "$src" "$link"
        echo "relinked $link ($current -> $src)"
      fi
    elif [ -e "$link" ]; then
      echo "SKIP     $link is a real directory. Compare it with $src and remove it manually." >&2
      status=1
    else
      ln -s "$src" "$link"
      echo "linked   $link"
    fi
  done
done

# Antigravity: register "$REPO_DIR/skills" in ~/.gemini/config/skills.json without clobbering other entries
if [ "${AGENT_SKILLS_SKIP_ANTIGRAVITY:-0}" != "1" ] && command -v python3 >/dev/null 2>&1; then
  AGY_SKILLS_JSON="${ANTIGRAVITY_SKILLS_JSON:-$HOME/.gemini/config/skills.json}"
  if ! python3 - "$AGY_SKILLS_JSON" "$REPO_DIR/skills" <<'PY'
import json, os, sys
from pathlib import Path

skills_json = Path(sys.argv[1])
repo_skills = Path(sys.argv[2]).resolve()
wanted = repo_skills.as_posix()

def same_place(raw_path: str) -> bool:
    if raw_path.startswith("~/"):
        expanded = str(Path.home() / raw_path[2:])
    elif os.path.isabs(raw_path):
        expanded = raw_path
    else:
        return False
    return os.path.normcase(os.path.realpath(expanded)) == os.path.normcase(os.path.realpath(repo_skills))

if skills_json.exists():
    try:
        doc = json.loads(skills_json.read_text(encoding="utf-8"))
    except ValueError:
        print(f"SKIP     {skills_json} is not valid JSON.", file=sys.stderr)
        sys.exit(1)
    if not isinstance(doc, dict) or ("entries" in doc and not isinstance(doc["entries"], list)):
        print(f"SKIP     {skills_json} has unexpected structure.", file=sys.stderr)
        sys.exit(1)
else:
    doc = {}

entries = list(doc.get("entries", []))
for item in entries:
    if isinstance(item, dict) and isinstance(item.get("path"), str) and same_place(item["path"]):
        print(f"ok       {skills_json} (already registered)")
        sys.exit(0)

entries.append({"path": wanted})
doc["entries"] = entries
skills_json.parent.mkdir(parents=True, exist_ok=True)
skills_json.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(f"added    {skills_json} -> {wanted}")
PY
  then
    status=1
  fi
fi

exit $status
