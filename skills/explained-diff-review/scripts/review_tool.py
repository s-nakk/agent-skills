#!/usr/bin/env python3
"""Support tool for the explained-diff-review skill.

Subcommands:
  snapshot  Capture the deterministic review manifest and the contextual diff of a git repository.
  build     Validate the authored review JSON, bind it to the snapshot, and emit the standalone
            review page (two-pane diff review with each group's API contracts, plus the data-flow tab when
            the review declares flows).
  verify    Validate a follow-up payload against the current repository state.

Standard library only. Requires git on PATH.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import fnmatch
import json
import os
import re
import stat
import subprocess
import sys
import urllib.parse
from datetime import datetime
from html import escape as html_escape
from pathlib import Path

SCHEMA_VERSION = 1
# Payload semantics are versioned independently so existing snapshot identities remain valid.
PAYLOAD_VERSION = 2
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
ACTIONS = ("request_changes", "submit_review", "approve_snapshot")
CHECK_STATUSES = ("passed", "failed", "not_run", "out_of_scope")
NODE_STATUSES = ("modified", "added", "deleted", "renamed", "unchanged")
FLOW_DIRECTIONS = ("read", "write")
STAGE_KINDS = ("table", "entity", "dto", "response", "request", "command", "client_type", "view_model", "screen", "other")
FIELD_STATUSES = ("modified", "added", "deleted", "unchanged")
MAPPING_KINDS = ("copy", "rename", "convert", "compute")
HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
PARAM_LOCATIONS = ("path", "query", "header", "body", "form")
# captured: taken from a real response or a test's recorded response; composed: written from the definition.
SAMPLE_SOURCES = ("captured", "composed")
EXCERPT_MAX_LINES = 120
DATA_PLACEHOLDER = "__REVIEW_DATA_JSON__"
PAGE_TITLE_PLACEHOLDER = "__REVIEW_TITLE__"
PAGE_LANG_PLACEHOLDER = "__REVIEW_LANG__"

# key, rank, Japanese label, English label. Rank orders layers from the entry point toward storage.
LAYERS = [
    ("presentation", 10, "画面", "UI"),
    ("client_data", 15, "画面のデータ取得", "Client data access"),
    ("api", 20, "API 境界", "API boundary"),
    ("application", 30, "アプリケーション", "Application"),
    ("domain", 40, "ドメイン", "Domain"),
    ("persistence", 50, "永続化", "Persistence"),
    ("infrastructure", 60, "基盤・外部連携", "Infrastructure"),
    ("config", 70, "設定・ビルド", "Configuration and build"),
    ("tests", 80, "テスト", "Tests"),
    ("docs", 90, "ドキュメント", "Documentation"),
    ("other", 100, "その他", "Other"),
]
LAYER_INDEX = {key: (rank, ja, en) for key, rank, ja, en in LAYERS}

# Documentation and test files are left out of the review page unless snapshot --include-docs-and-tests is given.
# They still feed the manifest, so a change to one of them after the snapshot makes an approval stale.
DOC_DIRS = {"doc", "docs", "documentation"}
DOC_SUFFIXES = {".md", ".mdx", ".markdown", ".rst", ".adoc", ".mmd"}
TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs", "e2e", "testdata"}
# A directory named like a .NET test project: Foo.Tests, Foo.UnitTests, Foo.IntegrationTests.
TEST_PROJECT_RE = re.compile(r"\.[A-Za-z0-9]*Tests?$")
# Test file names by language convention. "Spec.cs" is not one: Ardalis specifications use that suffix in production code.
TEST_FILE_RE = re.compile(
    r"^test_.+\.py$|_test\.(?:py|go|rb|exs?)$|^conftest\.py$"
    r"|\.(?:test|spec)\.[cm]?[jt]sx?$"
    r"|Tests?\.(?:cs|fs|vb|java|kt|scala|swift)$")
# Generated files are long and carry nothing to review: EF migration designers and model snapshots, source-generator
# output. They are left out unless snapshot --include-generated is given; --leave-out adds project-specific globs.
GENERATED_FILE_RE = re.compile(r"\.Designer\.cs$|ModelSnapshot\.cs$|\.g\.(?:i\.)?cs$|\.generated\.[A-Za-z0-9]+$")


class ToolError(Exception):
    pass


def fail(message: str) -> None:
    raise ToolError(message)


# ---------------------------------------------------------------------------
# git helpers


def run_git(repo: str, args: list[str], check: bool = True) -> bytes:
    proc = subprocess.run(["git", "-C", repo, *args], capture_output=True)
    if check and proc.returncode != 0:
        fail("git " + " ".join(args) + " failed: " + proc.stderr.decode("utf-8", "replace").strip())
    return proc.stdout


def git_text(repo: str, args: list[str]) -> str:
    return run_git(repo, args).decode("utf-8", "replace").strip()


def canonical_root(repo: str) -> str:
    return git_text(repo, ["rev-parse", "--show-toplevel"])


def unquote_c(path: str) -> str:
    if not (len(path) >= 2 and path[0] == '"' and path[-1] == '"'):
        return path
    body = path[1:-1]
    out = bytearray()
    i = 0
    while i < len(body):
        ch = body[i]
        if ch != "\\":
            out += ch.encode("utf-8")
            i += 1
            continue
        i += 1
        esc = body[i]
        simple = {"n": 10, "t": 9, "r": 13, "\\": 92, '"': 34, "a": 7, "b": 8, "f": 12, "v": 11}
        if esc in simple:
            out.append(simple[esc])
            i += 1
        elif esc.isdigit():
            out.append(int(body[i : i + 3], 8))
            i += 3
        else:
            out += esc.encode("utf-8")
            i += 1
    return out.decode("utf-8", "replace")


def strip_prefix(path: str, prefix: str) -> str:
    path = unquote_c(path)
    return path[len(prefix) :] if path.startswith(prefix) else path


def working_tree_summary(repo: str, reviewed_untracked: list[str]) -> str:
    raw = run_git(repo, ["status", "--porcelain=v1", "-z", "--untracked-files=all"])
    entries = raw.split(b"\0")
    staged = unstaged = untracked = 0
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 3:
            continue
        x, y = chr(entry[0]), chr(entry[1])
        if x == "?" and y == "?":
            untracked += 1
            continue
        if x in "RC":
            i += 1
        if x != " ":
            staged += 1
        if y != " ":
            unstaged += 1
    parts = [f"staged {staged}", f"unstaged {unstaged}", f"untracked {untracked}"]
    if reviewed_untracked:
        parts.append(f"reviewed untracked {len(reviewed_untracked)}")
    if staged == 0 and unstaged == 0 and untracked == 0:
        return "clean"
    return ", ".join(parts)


# ---------------------------------------------------------------------------
# manifest


def manifest_digest(repo: str, base: str, untracked: list[str], groups: list[str], blockers: list[str]) -> tuple[str, dict]:
    """Hash the byte-level manifest that identifies the reviewed snapshot.

    Every field is serialized as (key length, key bytes, value length, value bytes) so that
    the digest changes whenever any input changes, including rebases that keep the visible patch.
    """
    root = canonical_root(repo)
    common_dir = git_text(repo, ["rev-parse", "--path-format=absolute", "--git-common-dir"])
    object_format = git_text(repo, ["rev-parse", "--show-object-format"])
    base_oid = git_text(repo, ["rev-parse", "--verify", f"{base}^{{commit}}"])
    head_oid = git_text(repo, ["rev-parse", "--verify", "HEAD^{commit}"])
    common = ["-c", "core.quotepath=off", "diff", "--full-index", "--binary", "--find-renames", "--no-color", "--no-ext-diff", "--no-textconv", "--submodule=short"]
    index_patch = run_git(repo, [*common, "--cached", base_oid, "--"])
    worktree_patch = run_git(repo, [*common, "--"])
    fields: list[tuple[str, bytes]] = [
        ("schema_version", str(SCHEMA_VERSION).encode()),
        ("repository_root", root.encode("utf-8")),
        ("git_common_dir", common_dir.encode("utf-8")),
        ("object_format", object_format.encode()),
        ("base_oid", base_oid.encode()),
        ("head_oid", head_oid.encode()),
        ("index_patch", index_patch),
        ("worktree_patch", worktree_patch),
    ]
    records = []
    for rel in untracked:
        full = Path(root) / rel
        if not full.is_file():
            fail(f"untracked path is not a file: {rel}")
        mode = "100755" if os.name != "nt" and full.stat().st_mode & stat.S_IXUSR else "100644"
        records.append((rel.encode("utf-8"), mode.encode(), full.read_bytes()))
    records.sort(key=lambda r: r[0])
    for path_bytes, mode_bytes, content in records:
        fields.append(("untracked_path", path_bytes))
        fields.append(("untracked_mode", mode_bytes))
        fields.append(("untracked_bytes", content))
    fields.append(("expected_groups", "\n".join(sorted(groups)).encode("utf-8")))
    fields.append(("blockers", "\n".join(sorted(blockers)).encode("utf-8")))
    blob = bytearray()
    for key, value in fields:
        kb = key.encode("utf-8")
        blob += len(kb).to_bytes(4, "big") + kb + len(value).to_bytes(8, "big") + value
    digest = hashlib.sha256(bytes(blob)).hexdigest()
    header = {
        "repository": root,
        "git_common_dir": common_dir,
        "object_format": object_format,
        "base_ref": base,
        "base_oid": base_oid,
        "head_oid": head_oid,
    }
    return digest, header


# ---------------------------------------------------------------------------
# diff parsing

HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)$")


def split_diff_git_line(line: str) -> tuple[str, str]:
    body = line[len("diff --git ") :]
    if body.startswith('"'):
        m = re.match(r'^("(?:[^"\\]|\\.)*") ("(?:[^"\\]|\\.)*")$', body)
        if m:
            return strip_prefix(m.group(1), "a/"), strip_prefix(m.group(2), "b/")
    if body.startswith("a/"):
        rest = body[2:]
        n = (len(rest) - 3) // 2
        if rest == rest[:n] + " b/" + rest[:n]:
            return rest[:n], rest[:n]
        idx = rest.find(" b/")
        if idx >= 0:
            return rest[:idx], rest[idx + 3 :]
    return body, body


def parse_unified_diff(text: str) -> list[dict]:
    lines = text.split("\n")
    files: list[dict] = []
    cur: dict | None = None
    hunk: dict | None = None
    old_left = new_left = 0
    for line in lines:
        if hunk is not None and (old_left > 0 or new_left > 0):
            if line.startswith("\\"):
                hunk["rows"].append(["\\", None, None, line[1:].strip()])
                continue
            tag = line[:1] if line else " "
            body = line[1:] if line else ""
            if tag == " ":
                hunk["rows"].append([" ", hunk["_old"], hunk["_new"], body])
                hunk["_old"] += 1
                hunk["_new"] += 1
                old_left -= 1
                new_left -= 1
            elif tag == "-":
                hunk["rows"].append(["-", hunk["_old"], None, body])
                hunk["_old"] += 1
                old_left -= 1
            elif tag == "+":
                hunk["rows"].append(["+", None, hunk["_new"], body])
                hunk["_new"] += 1
                new_left -= 1
            else:
                fail(f"unexpected line inside hunk: {line[:80]}")
            continue
        if line.startswith("\\") and hunk is not None:
            hunk["rows"].append(["\\", None, None, line[1:].strip()])
            continue
        if line.startswith("diff --git "):
            old_p, new_p = split_diff_git_line(line)
            cur = {"path": new_p, "old_path": old_p, "status": "modified", "binary": False, "old_mode": None, "new_mode": None, "submodule": None, "hunks": []}
            files.append(cur)
            hunk = None
            continue
        if cur is None:
            continue
        if line.startswith("old mode "):
            cur["old_mode"] = line[9:].strip()
        elif line.startswith("new mode "):
            cur["new_mode"] = line[9:].strip()
        elif line.startswith("deleted file mode "):
            cur["status"] = "deleted"
            cur["old_mode"] = line[18:].strip()
        elif line.startswith("new file mode "):
            cur["status"] = "added"
            cur["new_mode"] = line[14:].strip()
        elif line.startswith("rename from "):
            cur["status"] = "renamed"
            cur["old_path"] = unquote_c(line[12:])
        elif line.startswith("rename to "):
            cur["path"] = unquote_c(line[10:])
        elif line.startswith("Binary files "):
            cur["binary"] = True
        elif line.startswith("--- "):
            p = line[4:]
            cur["old_path"] = None if p == "/dev/null" else strip_prefix(p, "a/")
        elif line.startswith("+++ "):
            p = line[4:]
            if p != "/dev/null":
                cur["path"] = strip_prefix(p, "b/")
        elif line.startswith("@@ "):
            m = HUNK_RE.match(line)
            if not m:
                fail(f"unparseable hunk header: {line}")
            old_start, old_count = int(m.group(1)), int(m.group(2) or 1)
            new_start, new_count = int(m.group(3)), int(m.group(4) or 1)
            hunk = {"old_start": old_start, "old_count": old_count, "new_start": new_start, "new_count": new_count, "header": m.group(5).strip(), "rows": [], "_old": old_start, "_new": new_start}
            cur["hunks"].append(hunk)
            old_left, new_left = old_count, new_count
    for f in files:
        if f["status"] == "deleted":
            f["path"] = f["old_path"] or f["path"]
        elif f["old_path"] is None and f["status"] == "modified":
            f["status"] = "added"
        elif f["status"] == "modified" and f["old_mode"] and f["new_mode"] and not f["hunks"]:
            f["status"] = "mode"
        for hk in f["hunks"]:
            hk.pop("_old", None)
            hk.pop("_new", None)
            sub_old = [r[3] for r in hk["rows"] if r[0] == "-" and r[3].startswith("Subproject commit ")]
            sub_new = [r[3] for r in hk["rows"] if r[0] == "+" and r[3].startswith("Subproject commit ")]
            if sub_old or sub_new:
                f["submodule"] = {"old": sub_old[0][len("Subproject commit ") :] if sub_old else None, "new": sub_new[0][len("Subproject commit ") :] if sub_new else None}
                f["status"] = "submodule"
                hk["rows"] = []
        if f["binary"] and f["status"] == "modified":
            f["status"] = "binary"
        if not f["hunks"]:
            f["hunks"].append({"old_start": None, "old_count": 0, "new_start": None, "new_count": 0, "header": "", "rows": []})
        for n, hk in enumerate(f["hunks"], 1):
            hk["id"] = f"{f['path']}#{n}"
    return files


def untracked_file_record(root: str, rel: str) -> dict:
    data = (Path(root) / rel).read_bytes()
    rec = {"path": rel, "old_path": None, "status": "added", "binary": False, "old_mode": None, "new_mode": "100644", "submodule": None, "hunks": []}
    if b"\0" in data[:8000]:
        rec["binary"] = True
        rec["hunks"].append({"id": f"{rel}#1", "old_start": None, "old_count": 0, "new_start": None, "new_count": 0, "header": "", "rows": []})
        return rec
    text = data.decode("utf-8", "replace")
    lines = text.split("\n")
    trailing_newline = text.endswith("\n")
    if trailing_newline:
        lines = lines[:-1]
    rows = [["+", None, i + 1, line] for i, line in enumerate(lines)]
    if lines and not trailing_newline:
        rows.append(["\\", None, None, "No newline at end of file"])
    rec["hunks"].append({"id": f"{rel}#1", "old_start": 0, "old_count": 0, "new_start": 1, "new_count": len(lines), "header": "", "rows": rows})
    return rec


def extract_display_diff(repo: str, base_oid: str, context: int, function_context: bool) -> list[dict]:
    args = ["-c", "core.quotepath=off", "-c", "diff.mnemonicPrefix=false", "-c", "diff.noprefix=false", "diff", "--find-renames", "--no-color", "--no-ext-diff", "--no-textconv", "--submodule=short", f"-U{context}"]
    if function_context:
        args.append("--function-context")
    args += [base_oid, "--"]
    raw = run_git(repo, args)
    return parse_unified_diff(raw.decode("utf-8", "replace"))


def left_out_kind(path: str, include_docs_and_tests: bool = False, include_generated: bool = False, leave_out: list[str] | None = None) -> str | None:
    """'docs', 'tests' or 'generated' when the repository-relative path is left out of the page, else None."""
    parts = path.split("/")
    dirs, name = parts[:-1], parts[-1]
    if not include_docs_and_tests:
        if any(d.lower() in DOC_DIRS for d in dirs) or Path(name).suffix.lower() in DOC_SUFFIXES:
            return "docs"
        if any(d.lower() in TEST_DIRS or TEST_PROJECT_RE.search(d) for d in dirs) or TEST_FILE_RE.search(name):
            return "tests"
    if not include_generated:
        if GENERATED_FILE_RE.search(name) or any(fnmatch.fnmatch(path, g) for g in leave_out or []):
            return "generated"
    return None


def count_changes(files: list[dict]) -> dict:
    additions = deletions = hunks = 0
    for f in files:
        for hk in f["hunks"]:
            if hk["old_start"] is not None or hk["rows"]:
                hunks += 1
            for r in hk["rows"]:
                if r[0] == "+":
                    additions += 1
                elif r[0] == "-":
                    deletions += 1
    return {"files": len(files), "hunks": hunks, "additions": additions, "deletions": deletions}


# ---------------------------------------------------------------------------
# snapshot subcommand


def cmd_snapshot(args: argparse.Namespace) -> int:
    repo = canonical_root(args.repo)
    untracked = sorted(set(args.untracked or []))
    core_digest, header = manifest_digest(repo, args.base, untracked, [], [])
    files = extract_display_diff(repo, header["base_oid"], args.context, args.function_context)
    tracked_paths = {f["path"] for f in files}
    for rel in untracked:
        if rel in tracked_paths:
            fail(f"path is tracked, not untracked: {rel}")
        files.append(untracked_file_record(repo, rel))
    left_out: list[dict] = []
    leave_out = list(getattr(args, "leave_out", None) or [])
    kept = []
    for f in files:
        kind = left_out_kind(f["path"], bool(args.include_docs_and_tests), bool(getattr(args, "include_generated", False)), leave_out)
        if kind:
            left_out.append({"path": f["path"], "kind": kind})
        else:
            kept.append(f)
    files = kept
    files.sort(key=lambda f: f["path"])
    left_out.sort(key=lambda e: e["path"])
    header["working_tree"] = working_tree_summary(repo, untracked)
    header["counts"] = count_changes(files)
    header["left_out_counts"] = {kind: sum(1 for e in left_out if e["kind"] == kind) for kind in ("docs", "tests", "generated")}
    header["generated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    snapshot = {
        "schema_version": SCHEMA_VERSION,
        "params": {"repo": repo, "base": args.base, "untracked": untracked, "context": args.context, "function_context": bool(args.function_context), "include_docs_and_tests": bool(args.include_docs_and_tests), "include_generated": bool(getattr(args, "include_generated", False)), "leave_out": leave_out},
        "core_digest": core_digest,
        "header": header,
        "files": files,
        "left_out": left_out,
    }
    Path(args.out).write_text(json.dumps(snapshot, ensure_ascii=False, indent=1), encoding="utf-8")
    summary = {"out": args.out, "repository": repo, "base": header["base_oid"][:10], "head": header["head_oid"][:10], "working_tree": header["working_tree"], "counts": header["counts"], "left_out_counts": header["left_out_counts"], "hunk_ids": [hk["id"] for f in files for hk in f["hunks"]]}
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 0


# ---------------------------------------------------------------------------
# build subcommand


def load_json(path: str) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        fail(f"cannot read JSON {path}: {exc}")
        return {}


def check_text(value, where: str, errors: list[str], allow_list: bool = True) -> None:
    """Validate a prose field: a plain string, or (where allowed) a list of strings.

    Prose is written once, in the language selected by `locale`; the screen does not translate.
    """
    if value is None:
        return
    if isinstance(value, list):
        if not allow_list:
            errors.append(f"{where}: a list is not allowed here")
            return
        for i, item in enumerate(value):
            check_text(item, f"{where}[{i}]", errors, allow_list=False)
        return
    if not isinstance(value, str):
        errors.append(f"{where}: must be a string")


def validate_texts(review: dict, errors: list[str]) -> None:
    check_text(review.get("title"), "title", errors, allow_list=False)
    check_text(review.get("summary"), "summary", errors)
    check_text(review.get("identity_note"), "identity_note", errors, allow_list=False)
    for i, c in enumerate(review.get("checks", []) or []):
        check_text(c.get("name"), f"checks[{i}].name", errors, allow_list=False)
        check_text(c.get("detail"), f"checks[{i}].detail", errors, allow_list=False)
    for i, b in enumerate(review.get("blockers", []) or []):
        check_text(b.get("title"), f"blockers[{i}].title", errors, allow_list=False)
        check_text(b.get("detail"), f"blockers[{i}].detail", errors, allow_list=False)
    for en in review.get("entries", []) or []:
        if isinstance(en, dict):
            check_text(en.get("title"), f"entries[{en.get('slug')}].title", errors, allow_list=False)
            check_text(en.get("trigger"), f"entries[{en.get('slug')}].trigger", errors, allow_list=False)
    for g in review.get("groups", []) or []:
        slug = g.get("slug")
        for key in ("title", "trigger", "outcome", "why", "contract", "before", "after", "scope", "risk", "impact"):
            check_text(g.get(key), f"groups[{slug}].{key}", errors, allow_list=key not in ("title", "trigger"))
        for i, ev in enumerate(g.get("evidence", []) or []):
            check_text(ev.get("name"), f"groups[{slug}].evidence[{i}].name", errors, allow_list=False)
            check_text(ev.get("detail"), f"groups[{slug}].evidence[{i}].detail", errors, allow_list=False)
        for i, fd in enumerate(g.get("findings", []) or []):
            check_text(fd.get("title"), f"groups[{slug}].findings[{i}].title", errors, allow_list=False)
            check_text(fd.get("detail"), f"groups[{slug}].findings[{i}].detail", errors, allow_list=False)
        check_text(g.get("limitations"), f"groups[{slug}].limitations", errors)
        notes = g.get("hunk_notes")
        if notes is not None and not isinstance(notes, dict):
            errors.append(f"groups[{slug}].hunk_notes: must be an object keyed by hunk id")
        elif notes:
            for hid, value in notes.items():
                where = f"groups[{slug}].hunk_notes[{hid}]"
                items = value if isinstance(value, list) else [value]
                if items and all(isinstance(it, dict) for it in items):
                    for k, it in enumerate(items):
                        check_text(it.get("text"), f"{where}[{k}].text", errors)
                elif all(isinstance(it, str) for it in items):
                    check_text(value, where, errors)
                else:
                    errors.append(f"{where}: use a string, a list of paragraphs, or a list of {{side, line, text}} anchors; do not mix")
    for i, f in enumerate(review.get("files", []) or []):
        check_text(f.get("note"), f"files[{i}].note", errors)
    for fl in review.get("data_flows", []) or []:
        where = f"data_flows[{fl.get('slug')}]"
        check_text(fl.get("title"), f"{where}.title", errors, allow_list=False)
        check_text(fl.get("summary"), f"{where}.summary", errors)
        for st in fl.get("stages", []) or []:
            sw = f"{where}.stages[{st.get('id')}]"
            check_text(st.get("label"), f"{sw}.label", errors, allow_list=False)
            check_text(st.get("note"), f"{sw}.note", errors)

            def walk(fields, prefix):
                for f in fields or []:
                    fw = f"{sw}.fields[{prefix}{f.get('name')}]"
                    check_text(f.get("type"), f"{fw}.type", errors, allow_list=False)
                    check_text(f.get("note"), f"{fw}.note", errors, allow_list=False)
                    walk(f.get("fields"), f"{prefix}{f.get('name')}.")

            walk(st.get("fields"), "")
        for i, m in enumerate(fl.get("mappings", []) or []):
            check_text(m.get("note"), f"{where}.mappings[{i}].note", errors, allow_list=False)
    for api in review.get("apis", []) or []:
        if not isinstance(api, dict):
            continue
        where = f"apis[{api.get('slug')}]"
        check_text(api.get("title"), f"{where}.title", errors, allow_list=False)
        check_text(api.get("summary"), f"{where}.summary", errors)
        responses = api.get("responses")
        parts = [("request", api.get("request"))] + [(f"responses[{i}]", r) for i, r in enumerate(responses if isinstance(responses, list) else [])]
        for name, part in parts:
            if not isinstance(part, dict):
                continue
            pw = f"{where}.{name}"
            check_text(part.get("description"), f"{pw}.description", errors, allow_list=False)
            check_text(part.get("note"), f"{pw}.note", errors)

            def walk_api(fields, prefix):
                for f in fields if isinstance(fields, list) else []:
                    if not isinstance(f, dict):
                        continue
                    fw = f"{pw}.fields[{prefix}{f.get('name')}]"
                    check_text(f.get("type"), f"{fw}.type", errors, allow_list=False)
                    check_text(f.get("note"), f"{fw}.note", errors, allow_list=False)
                    walk_api(f.get("fields"), f"{prefix}{f.get('name')}.")

            walk_api(part.get("fields"), "")


def validate_data_flows(review: dict, snapshot: dict, group_slugs: set[str], errors: list[str], warnings: list[str]) -> None:
    """A flow is one operation's path through the typed shapes between screen and storage.

    Stages are authored in the order the data moves; every mapping joins a field of one stage to a
    field of the next stage, so the screen can draw a continuous line per field. The identity of the
    snapshot does not cover flows: they explain, they are not approved.
    """
    flows = review.get("data_flows")
    if flows is None:
        return
    if not isinstance(flows, list):
        errors.append("data_flows must be a list")
        return
    repo_root = Path(snapshot["params"]["repo"])
    seen_flows: set[str] = set()
    for fl in flows:
        slug = fl.get("slug")
        if not isinstance(slug, str) or not SLUG_RE.match(slug):
            errors.append(f"invalid data flow slug: {slug!r}")
            continue
        where = f"data_flows[{slug}]"
        if slug in seen_flows:
            errors.append(f"duplicate data flow slug: {slug}")
        seen_flows.add(slug)
        if not fl.get("title"):
            errors.append(f"{where} needs a title")
        if fl.get("direction") not in FLOW_DIRECTIONS:
            errors.append(f"{where}.direction must be one of {', '.join(FLOW_DIRECTIONS)}: {fl.get('direction')!r}")
        stages = fl.get("stages")
        if not isinstance(stages, list) or len(stages) < 2:
            errors.append(f"{where} needs at least two stages")
            continue
        stage_index: dict[str, int] = {}
        field_keys: set[str] = set()
        ranks: list[int] = []
        for i, st in enumerate(stages):
            sid = st.get("id")
            if not isinstance(sid, str) or not SLUG_RE.match(sid):
                errors.append(f"{where}.stages[{i}] needs an id matching {SLUG_RE.pattern}")
                continue
            if sid in stage_index:
                errors.append(f"{where} has duplicate stage id: {sid}")
            stage_index[sid] = i
            sw = f"{where}.stages[{sid}]"
            if not st.get("label"):
                errors.append(f"{sw} needs a label")
            if st.get("kind") not in STAGE_KINDS:
                errors.append(f"{sw}.kind must be one of {', '.join(STAGE_KINDS)}: {st.get('kind')!r}")
            if st.get("layer") not in LAYER_INDEX:
                errors.append(f"{sw} has unknown layer: {st.get('layer')}")
            else:
                ranks.append(LAYER_INDEX[st["layer"]][0])
            if st.get("status", "unchanged") not in NODE_STATUSES:
                errors.append(f"{sw} has invalid status: {st.get('status')}")
            if st.get("group") and st["group"] not in group_slugs:
                errors.append(f"{sw} refers to unknown group: {st.get('group')}")
            path = st.get("path")
            if path is not None and (not isinstance(path, str) or not path):
                errors.append(f"{sw}.path must be a non-empty string")
            ex = st.get("excerpt")
            if ex is not None:
                if not path:
                    errors.append(f"{sw}.excerpt needs the stage path")
                elif not isinstance(ex, dict) or not isinstance(ex.get("start"), int) or not isinstance(ex.get("end"), int) or ex["start"] < 1 or ex["end"] < ex["start"]:
                    errors.append(f"{sw}.excerpt must be {{start, end}} with 1 <= start <= end")
                elif not (repo_root / path).is_file():
                    errors.append(f"{sw}.path not found in the working tree: {path}")
                elif ex["end"] - ex["start"] + 1 > EXCERPT_MAX_LINES:
                    warnings.append(f"{sw}.excerpt spans {ex['end'] - ex['start'] + 1} lines; keep excerpts within {EXCERPT_MAX_LINES}")
            if not isinstance(st.get("fields"), list) or not st["fields"]:
                errors.append(f"{sw} needs a non-empty fields list")
                continue

            def walk(fields, prefix: str) -> None:
                names: set[str] = set()
                for f in fields:
                    name = f.get("name") if isinstance(f, dict) else None
                    if not isinstance(name, str) or not name or "." in name:
                        errors.append(f"{sw}.fields[{prefix}{name!r}] needs a name without dots")
                        continue
                    if name in names:
                        errors.append(f"{sw}.fields has duplicate field: {prefix}{name}")
                    names.add(name)
                    if f.get("status", "unchanged") not in FIELD_STATUSES:
                        errors.append(f"{sw}.fields[{prefix}{name}] has invalid status: {f.get('status')}")
                    field_keys.add(f"{sid}.{prefix}{name}")
                    nested = f.get("fields")
                    if nested is not None:
                        if not isinstance(nested, list):
                            errors.append(f"{sw}.fields[{prefix}{name}].fields must be a list")
                        else:
                            walk(nested, f"{prefix}{name}.")

            walk(st["fields"], "")
        if len(ranks) == len(stages):
            steps = [b - a for a, b in zip(ranks, ranks[1:])]
            if fl.get("direction") == "read" and any(s > 0 for s in steps):
                warnings.append(f"{where} is a read flow but a stage moves toward storage; a read flow lists stages from storage to the screen")
            if fl.get("direction") == "write" and any(s < 0 for s in steps):
                warnings.append(f"{where} is a write flow but a stage moves toward the screen; a write flow lists stages from the screen to storage")
        for i, m in enumerate(fl.get("mappings", []) or []):
            mw = f"{where}.mappings[{i}]"
            if not isinstance(m, dict):
                errors.append(f"{mw} must be an object")
                continue
            if m.get("kind") not in MAPPING_KINDS:
                errors.append(f"{mw}.kind must be one of {', '.join(MAPPING_KINDS)}: {m.get('kind')!r}")
            ok = True
            for end in ("from", "to"):
                ref = m.get(end)
                if not isinstance(ref, str) or ref not in field_keys:
                    errors.append(f"{mw}.{end} does not name a stage field (stageId.field[.subfield]): {ref!r}")
                    ok = False
            if not ok:
                continue
            a, b = stage_index[m["from"].split(".", 1)[0]], stage_index[m["to"].split(".", 1)[0]]
            if b != a + 1:
                errors.append(f"{mw} must join a field to a field of the next stage ({m['from']} -> {m['to']})")


def validate_entries(review: dict, seen: set[str], errors: list[str], warnings: list[str]) -> None:
    """Entries split the diff tab by entry point (a job, an API): each lists the groups it runs through."""
    entries = review.get("entries")
    if entries is None:
        return
    if not isinstance(entries, list) or not entries:
        errors.append("entries must be a non-empty list when present")
        return
    slugs: set[str] = set()
    covered: set[str] = set()
    for en in entries:
        if not isinstance(en, dict):
            errors.append("each entry must be an object")
            continue
        slug = en.get("slug")
        if not isinstance(slug, str) or not SLUG_RE.match(slug) or slug in slugs:
            errors.append(f"entry slug invalid or duplicate: {slug!r}")
        slugs.add(slug)
        if not en.get("title"):
            errors.append(f"entry {slug} needs a title")
        if "map" in en:
            errors.append(f"entry {slug} has a map; the page no longer draws an impact map, so delete it")
        gs = en.get("groups")
        if not isinstance(gs, list) or not gs:
            errors.append(f"entry {slug} must list its groups")
            gs = []
        for g in gs:
            if g not in seen:
                errors.append(f"entry {slug} refers to unknown group: {g}")
            covered.add(g)
    for g in sorted(seen - covered):
        warnings.append(f"group {g} is in no entry; a reader who picks an entry never sees it")


def check_definition(ex, where: str, repo_root: Path, errors: list[str], warnings: list[str]) -> None:
    """A definition is {path, start, end}: the lines of the working tree that declare the type."""
    lines = [ex.get(k) for k in ("start", "end")] if isinstance(ex, dict) else []
    if not isinstance(ex, dict) or not isinstance(ex.get("path"), str) or not ex["path"] or any(isinstance(v, bool) or not isinstance(v, int) for v in lines) or lines[0] < 1 or lines[1] < lines[0]:
        errors.append(f"{where} must be {{path, start, end}} with 1 <= start <= end")
    elif not (repo_root / ex["path"]).resolve().is_relative_to(repo_root.resolve()):
        errors.append(f"{where}.path must be inside the repository: {ex['path']}")
    elif not (repo_root / ex["path"]).is_file():
        errors.append(f"{where}.path not found in the working tree: {ex['path']}")
    elif ex["end"] - ex["start"] + 1 > EXCERPT_MAX_LINES:
        warnings.append(f"{where} spans {ex['end'] - ex['start'] + 1} lines; keep definitions within {EXCERPT_MAX_LINES}")


def validate_api_fields(fields, where: str, top_level: bool, errors: list[str]) -> None:
    if not isinstance(fields, list):
        errors.append(f"{where} must be a list")
        return
    names: set[str] = set()
    for f in fields:
        name = f.get("name") if isinstance(f, dict) else None
        if not isinstance(name, str) or not name:
            errors.append(f"{where} has a field without a name")
            continue
        fw = f"{where}[{name}]"
        if name in names:
            errors.append(f"{where} has duplicate field: {name}")
        names.add(name)
        if not isinstance(f.get("type"), str) or not f["type"]:
            errors.append(f"{fw} needs a type")
        if "required" in f and not isinstance(f["required"], bool):
            errors.append(f"{fw}.required must be true or false")
        if f.get("status", "unchanged") not in FIELD_STATUSES:
            errors.append(f"{fw} has invalid status: {f.get('status')}")
        if "in" in f and (not top_level or f["in"] not in PARAM_LOCATIONS):
            errors.append(f"{fw}.in must be one of {', '.join(PARAM_LOCATIONS)} and only on a top-level request field")
        if f.get("fields") is not None:
            validate_api_fields(f["fields"], f"{fw}.fields", False, errors)


def validate_api_part(part, where: str, is_request: bool, repo_root: Path, errors: list[str], warnings: list[str]) -> None:
    if not isinstance(part, dict):
        errors.append(f"{where} must be an object")
        return
    if is_request and "description" in part:
        errors.append(f"{where} has no description; put the text in note")
    if part.get("fields") is not None:
        validate_api_fields(part["fields"], f"{where}.fields", is_request, errors)
    defs = part.get("definitions")
    if defs is not None:
        if not isinstance(defs, list):
            errors.append(f"{where}.definitions must be a list of {{path, start, end}}")
        else:
            for k, ex in enumerate(defs):
                check_definition(ex, f"{where}.definitions[{k}]", repo_root, errors, warnings)
    if "sample" in part:
        if part.get("sample_source") not in SAMPLE_SOURCES:
            errors.append(f"{where}.sample_source must be one of {', '.join(SAMPLE_SOURCES)} when a sample is given")
    elif "sample_source" in part:
        errors.append(f"{where}.sample_source is given without a sample")


def validate_apis(review: dict, snapshot: dict, seen: set[str], errors: list[str], warnings: list[str]) -> None:
    """Each API the change adds or changes, shown under its group: the request and response contracts and a JSON sample.

    Like data flows, APIs explain and are not approved, so the snapshot id does not cover them.
    """
    apis = review.get("apis")
    if apis is None:
        return
    if not isinstance(apis, list):
        errors.append("apis must be a list")
        return
    repo_root = Path(snapshot["params"]["repo"])
    slugs: set[str] = set()
    for i, api in enumerate(apis):
        if not isinstance(api, dict):
            errors.append(f"apis[{i}] must be an object")
            continue
        slug = api.get("slug")
        if not isinstance(slug, str) or not SLUG_RE.match(slug) or slug in slugs:
            errors.append(f"apis[{i}] slug invalid or duplicate: {slug!r}")
            continue
        slugs.add(slug)
        where = f"apis[{slug}]"
        if not isinstance(api.get("group"), str) or api["group"] not in seen:
            errors.append(f"{where}.group must name a group: {api.get('group')!r}")
        if api.get("method") not in HTTP_METHODS:
            errors.append(f"{where}.method must be one of {', '.join(HTTP_METHODS)}: {api.get('method')!r}")
        if not isinstance(api.get("path"), str) or not api["path"].startswith("/"):
            errors.append(f"{where}.path must be the route, starting with /")
        if api.get("status", "unchanged") not in FIELD_STATUSES:
            errors.append(f"{where} has invalid status: {api.get('status')}")
        if api.get("request") is not None:
            validate_api_part(api["request"], f"{where}.request", True, repo_root, errors, warnings)
        responses = api.get("responses")
        if not isinstance(responses, list) or not responses:
            errors.append(f"{where} needs a non-empty responses list")
            continue
        for k, r in enumerate(responses):
            rw = f"{where}.responses[{k}]"
            code = r.get("status") if isinstance(r, dict) else None
            if isinstance(code, bool) or not isinstance(code, int) or not 100 <= code <= 599:
                errors.append(f"{rw}.status must be an HTTP status code")
            validate_api_part(r, rw, False, repo_root, errors, warnings)
            if isinstance(r, dict) and isinstance(code, int) and 200 <= code < 300 and r.get("fields") and "sample" not in r:
                warnings.append(f"{rw} ({code}) has a body but no sample; add a JSON sample so the reader sees the payload")


def validate_review(review: dict, snapshot: dict, errors: list[str], warnings: list[str]) -> None:
    validate_texts(review, errors)
    locale = review.get("locale", "ja")
    if locale not in ("ja", "en"):
        errors.append(f"locale must be ja or en: {locale}")
    groups = review.get("groups")
    if not isinstance(groups, list) or not groups:
        errors.append("groups must be a non-empty list")
        return
    seen: set[str] = set()
    for g in groups:
        slug = g.get("slug")
        if not isinstance(slug, str) or not SLUG_RE.match(slug):
            errors.append(f"invalid group slug: {slug!r}")
            continue
        if slug in seen:
            errors.append(f"duplicate group slug: {slug}")
        seen.add(slug)
        if not g.get("title"):
            errors.append(f"group {slug} needs a title")
        if not g.get("outcome"):
            errors.append(f"group {slug} needs an outcome sentence")
        for ev in g.get("evidence", []) or []:
            if ev.get("status") not in CHECK_STATUSES:
                errors.append(f"group {slug} evidence status invalid: {ev.get('status')}")
    for c in review.get("checks", []) or []:
        if c.get("status") not in CHECK_STATUSES:
            errors.append(f"check status invalid: {c.get('status')}")
    for b in review.get("blockers", []) or []:
        if not b.get("id") or not b.get("title"):
            errors.append("each blocker needs id and title")
        if b.get("group") and b["group"] not in seen:
            errors.append(f"blocker refers to unknown group: {b.get('group')}")
    snapshot_paths = {f["path"] for f in snapshot["files"]}
    file_layers = {}
    for f in review.get("files", []) or []:
        p = f.get("path")
        if p not in snapshot_paths:
            errors.append(f"files entry does not match any changed file: {p}")
            continue
        if f.get("layer") not in LAYER_INDEX:
            errors.append(f"unknown layer for {p}: {f.get('layer')}")
        file_layers[p] = f
    for p in sorted(snapshot_paths - set(file_layers)):
        errors.append(f"changed file has no layer assignment in files: {p}")
    hunk_ids = {hk["id"] for f in snapshot["files"] for hk in f["hunks"]}
    hunk_rows = {hk["id"]: hk["rows"] for f in snapshot["files"] for hk in f["hunks"]}
    assigned: dict[str, str] = {}
    for g in groups:
        slug = g.get("slug")
        for hid in g.get("hunks", []) or []:
            if hid not in hunk_ids:
                errors.append(f"group {slug} refers to unknown hunk id: {hid}")
            elif hid in assigned:
                errors.append(f"hunk {hid} is assigned to both {assigned[hid]} and {slug}")
            else:
                assigned[hid] = slug
    for hid in sorted(hunk_ids - set(assigned)):
        errors.append(f"hunk is not assigned to any group: {hid}")
    path_of_hunk = {hk["id"]: f["path"] for f in snapshot["files"] for hk in f["hunks"]}
    for g in groups:
        slug = g.get("slug")
        group_paths = {path_of_hunk[hid] for hid in g.get("hunks", []) or [] if hid in path_of_hunk}
        order = g.get("reading_order")
        if order is None:
            if len(group_paths) > 2:
                warnings.append(f"group {slug} spans {len(group_paths)} files and has no reading_order; list its files in call order so each callee follows its caller")
            continue
        if not isinstance(order, list) or not all(isinstance(p, str) for p in order):
            errors.append(f"group {slug} reading_order must be a list of file paths")
            continue
        for p in order:
            if p not in group_paths:
                errors.append(f"group {slug} reading_order names a file with no hunk in the group: {p}")
        if len(set(order)) != len(order):
            errors.append(f"group {slug} reading_order lists a file twice")
        missing_paths = sorted(group_paths - set(order))
        if missing_paths:
            warnings.append(f"group {slug} reading_order leaves out {len(missing_paths)} file(s); they follow the listed files in layer order: {', '.join(missing_paths)}")
    for g in groups:
        slug = g.get("slug")
        notes = g.get("hunk_notes")
        if not isinstance(notes, dict):
            continue
        for hid, value in notes.items():
            if hid not in hunk_ids:
                errors.append(f"group {slug} hunk_notes refers to unknown hunk id: {hid}")
                continue
            if assigned.get(hid) != slug:
                errors.append(f"group {slug} hunk_notes refers to hunk {hid}, which belongs to group {assigned.get(hid)}")
                continue
            items = value if isinstance(value, list) else [value]
            for k, it in enumerate(items):
                if not isinstance(it, dict):
                    continue
                side, line = it.get("side"), it.get("line")
                if side not in ("old", "new") or not isinstance(line, int) or line < 1:
                    errors.append(f"group {slug} hunk_notes[{hid}][{k}]: anchor needs side (old|new) and a line number >= 1")
                    continue
                col = 1 if side == "old" else 2
                if not any(r[col] == line for r in hunk_rows[hid]):
                    errors.append(f"group {slug} hunk_notes[{hid}][{k}]: {side} line {line} is not shown in that hunk")
    if "map" in review:
        errors.append("map: the page no longer draws an impact map; delete it")
    validate_entries(review, seen, errors, warnings)
    validate_data_flows(review, snapshot, seen, errors, warnings)
    validate_apis(review, snapshot, seen, errors, warnings)


def load_excerpt(repo_root: Path, ex: dict) -> dict:
    """Read a code excerpt (a flow stage's or an API type's definition) from the working tree."""
    text = (repo_root / ex["path"]).read_bytes().decode("utf-8", "replace")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if ex["start"] > len(lines):
        fail(f"excerpt {ex['path']} starts at line {ex['start']} but the file has {len(lines)} lines")
    end = min(ex["end"], len(lines))
    rows = [[" ", i, i, lines[i - 1]] for i in range(ex["start"], end + 1)]
    return {"path": ex["path"], "start": ex["start"], "end": end, "rows": rows}


def normalize_hunk_notes(value) -> list[dict]:
    """One string or a list of strings is one note without an anchor (placed after the hunk's last changed line);
    a list of {side, line, text} is one anchored note per entry, shown under that line."""
    if value is None:
        return []
    items = value if isinstance(value, list) else [value]
    if items and all(isinstance(it, dict) for it in items):
        out = []
        for it in items:
            text = it.get("text")
            out.append({"side": it["side"], "line": it["line"], "paragraphs": text if isinstance(text, list) else [text]})
        return out
    return [{"side": None, "line": None, "paragraphs": [str(it) for it in items]}]


def compose_api_part(part: dict, repo_root: Path) -> dict:
    """The sample is pretty-printed here, in authored key order, because the page data is serialized with sorted keys."""
    out = {"description": part.get("description"), "note": part.get("note"), "fields": part.get("fields") or []}
    if "status" in part:
        out["status"] = part["status"]
    out["definitions"] = [load_excerpt(repo_root, ex) for ex in part.get("definitions") or []]
    if "sample" in part:
        out["sample"] = json.dumps(part["sample"], ensure_ascii=False, indent=2)
        out["sample_source"] = part["sample_source"]
    return out


def compose_apis(review: dict, snapshot: dict) -> dict[str, list[dict]]:
    """APIs keyed by the group they render under, in authored order."""
    repo_root = Path(snapshot["params"]["repo"])
    by_group: dict[str, list[dict]] = {}
    for api in review.get("apis", []) or []:
        by_group.setdefault(api["group"], []).append({
            "slug": api["slug"],
            "method": api["method"],
            "path": api["path"],
            "title": api.get("title"),
            "summary": api.get("summary"),
            "status": api.get("status", "unchanged"),
            "request": compose_api_part(api["request"], repo_root) if api.get("request") is not None else None,
            "responses": [compose_api_part(r, repo_root) for r in api["responses"]],
        })
    return by_group


def compose_flows(review: dict, snapshot: dict) -> list[dict]:
    """Stages keep their authored order; an excerpt is read from the working tree."""
    repo_root = Path(snapshot["params"]["repo"])
    out = []
    for fl in review.get("data_flows", []) or []:
        stages = []
        for st in fl.get("stages", []) or []:
            stage = dict(st)
            if st.get("excerpt"):
                stage["excerpt"] = load_excerpt(repo_root, {"path": st["path"], "start": st["excerpt"]["start"], "end": st["excerpt"]["end"]})
            stages.append(stage)
        out.append({"slug": fl["slug"], "title": fl["title"], "direction": fl["direction"], "summary": fl.get("summary"), "stages": stages, "mappings": fl.get("mappings", []) or []})
    return out


def left_out_note(counts: dict | None, locale: str) -> str | None:
    docs, tests, generated = ((counts or {}).get(k, 0) for k in ("docs", "tests", "generated"))
    if not docs and not tests and not generated:
        return None
    if locale == "en":
        parts = [f"{docs} documentation files", f"{tests} test files"] + ([f"{generated} generated files"] if generated else [])
        return ", ".join(parts[:-1]) + " and " + parts[-1] + " are not shown on this page"
    parts = [f"ドキュメント {docs} ファイル", f"テスト {tests} ファイル"] + ([f"生成されたファイル {generated} ファイル"] if generated else [])
    return ("、".join(parts[:-1]) + "と" + parts[-1] if len(parts) > 1 else parts[0]) + "は、この画面に含めていません"


def compose_page_data(review: dict, snapshot: dict, snapshot_id: str, approved: list[str], editors: list[dict] | None = None, editor_default: str | None = None, approved_files: list[str] | None = None, exclude_approved: bool = False) -> dict:
    locale = review.get("locale", "ja")
    header = snapshot["header"]
    file_info = {f["path"]: f for f in review.get("files", [])}
    snap_files = {f["path"]: f for f in snapshot["files"]}
    hunk_lookup: dict[str, tuple[dict, dict, int]] = {}
    for f in snapshot["files"]:
        for n, hk in enumerate(f["hunks"]):
            hunk_lookup[hk["id"]] = (f, hk, n)

    def file_rank(path: str) -> tuple:
        info = file_info[path]
        return (LAYER_INDEX[info["layer"]][0], info.get("order", 10**6), path)

    all_slugs = [g["slug"] for g in review["groups"]]
    approved_set = set(approved_files or [])
    for g in review["groups"]:
        if g["slug"] in approved:
            approved_set.update(hunk_lookup[hid][0]["path"] for hid in (g.get("hunks", []) or []))
    apis_by_group = compose_apis(review, snapshot)
    groups_out = []
    for authored_index, g in enumerate(review["groups"]):
        reading_index = {p: i for i, p in enumerate(g.get("reading_order") or [])}

        def reading_rank(path: str) -> tuple:
            return (0, reading_index[path], ()) if path in reading_index else (1, 0, file_rank(path))

        hunk_refs = sorted(g.get("hunks", []) or [], key=lambda hid: (reading_rank(hunk_lookup[hid][0]["path"]), hunk_lookup[hid][2]))
        hunk_notes = g.get("hunk_notes") or {}
        hunks_out = []
        files_out = []
        seen_files: set[str] = set()
        excluded: set[str] = set()
        min_rank = 10**9
        for hid in hunk_refs:
            f, hk, n = hunk_lookup[hid]
            if exclude_approved and f["path"] in approved_set:
                excluded.add(f["path"])
                continue
            info = file_info[f["path"]]
            rank = LAYER_INDEX[info["layer"]][0]
            min_rank = min(min_rank, rank)
            meta = {"status": f["status"]}
            if n == 0:
                meta.update({"old_path": f["old_path"], "old_mode": f["old_mode"], "new_mode": f["new_mode"], "binary": f["binary"], "submodule": f["submodule"]})
            hunks_out.append({"id": hid, "path": f["path"], "layer": info["layer"], "header": hk["header"], "old_start": hk["old_start"], "new_start": hk["new_start"], "rows": hk["rows"], "meta": meta, "notes": normalize_hunk_notes(hunk_notes.get(hid))})
            if f["path"] not in seen_files:
                seen_files.add(f["path"])
                files_out.append({"path": f["path"], "layer": info["layer"], "status": f["status"], "symbols": info.get("symbols", []), "note": info.get("note")})
        entry = {
            "slug": g["slug"],
            "title": g["title"],
            "trigger": g.get("trigger"),
            "outcome": g.get("outcome"),
            "why": g.get("why"),
            "contract": g.get("contract"),
            "before": g.get("before"),
            "after": g.get("after"),
            "scope": g.get("scope"),
            "risk": g.get("risk"),
            "impact": g.get("impact"),
            "apis": apis_by_group.get(g["slug"], []),
            "layer": next(k for k, r, _, _ in LAYERS if r == min_rank) if min_rank < 10**9 else None,
            "files": files_out,
            "hunks": hunks_out,
            "evidence": g.get("evidence", []) or [],
            "findings": g.get("findings", []) or [],
            "limitations": g.get("limitations", []) or [],
            "approved": g["slug"] in approved,
            "excluded_files": sorted(excluded, key=file_rank),
            "_rank": (min_rank, authored_index),
        }
        groups_out.append(entry)
    groups_out.sort(key=lambda e: e["_rank"])
    for e in groups_out:
        e.pop("_rank")
    present_layers = {info["layer"] for info in file_info.values()}
    present_layers |= {st["layer"] for fl in review.get("data_flows", []) or [] for st in fl.get("stages", []) or []}
    layers_out = [{"key": key, "rank": rank, "ja": ja, "en": en} for key, rank, ja, en in LAYERS if key in present_layers]
    return {
        "schema_version": SCHEMA_VERSION,
        "locale": locale,
        "snapshot": {
            "id": snapshot_id,
            "short_id": snapshot_id[:12],
            "repository": header["repository"],
            "task_title": review.get("title", ""),
            "base": {"ref": header["base_ref"], "oid": header["base_oid"], "short": header["base_oid"][:10]},
            "head": {"oid": header["head_oid"], "short": header["head_oid"][:10]},
            "working_tree": header["working_tree"],
            "counts": header["counts"],
            "generated_at": header["generated_at"],
            "identity_note": review.get("identity_note"),
            "left_out_note": left_out_note(header.get("left_out_counts"), locale),
        },
        "summary": review.get("summary"),
        "checks": review.get("checks", []) or [],
        "blockers": review.get("blockers", []) or [],
        "layers": layers_out,
        "entries": [{"slug": en["slug"], "title": en["title"], "trigger": en.get("trigger"), "groups": list(en.get("groups") or [])} for en in review.get("entries", []) or []],
        "data_flows": compose_flows(review, snapshot),
        "expected_groups": all_slugs,
        "expected_files": sorted(snap_files, key=file_rank),
        "approved_files": sorted(approved_set, key=file_rank),
        "groups": groups_out,
        "editors": editors or [],
        "editor_default": editor_default,
    }


# Placeholders the page fills per link: {path} (absolute, forward slashes), {relpath} (repository-relative),
# {relpath_url} (repository-relative, URL-encoded), {line} (1-based), {line0} (0-based). {project} is filled at build time.
# Rider goes through the jetbrains:// scheme that JetBrains Toolbox registers; like JetBrains' own browser extension
# (src/content/services/Toolbox.js), it takes a project-relative path with 0-based line and column indexes.
EDITOR_URL_TEMPLATES = {
    "vscode": "vscode://file/{path}:{line}",
    "vscode-insiders": "vscode-insiders://file/{path}:{line}",
    "cursor": "cursor://file/{path}:{line}",
    "rider": "jetbrains://rider/navigate/reference?project={project}&path={relpath_url}:{line0}:0",
    "none": None,
}
# A file link opens in the window whose folder holds the file, else in the last active window as a loose file with no
# project loaded (VS Code windowsFinder.ts findWindowOnFile), so the language server cannot follow references. Opening
# the repository folder first ({root}: absolute, forward slashes) makes the file links land in a window with the project.
# Rider has no documented Toolbox URL that opens a folder, so it gets no project link.
EDITOR_PROJECT_URL_TEMPLATES = {
    "vscode": "vscode://file/{root}/",
    "vscode-insiders": "vscode-insiders://file/{root}/",
    "cursor": "cursor://file/{root}/",
}
EDITOR_LABELS = {"vscode": "VS Code", "vscode-insiders": "VS Code Insiders", "cursor": "Cursor", "rider": "Rider", "custom": "Custom"}
EDITOR_PLACEHOLDERS = ("{path}", "{relpath}", "{relpath_url}")
# A claude.ai Artifact page may be at most 16 MB rendered; editor links are local custom schemes that do nothing there.
ARTIFACT_MAX_BYTES = 16_000_000


def default_jetbrains_project(repo_root: str) -> str:
    """The name JetBrains Toolbox matches against a recent project: the single solution in the repository root, else the folder name."""
    root = Path(repo_root)
    solutions = sorted(p.stem for p in root.iterdir() if p.is_file() and p.suffix in (".sln", ".slnx"))
    return solutions[0] if len(solutions) == 1 else root.name


def resolve_editors(default: str, offered: str, jetbrains_project: str) -> tuple[list[dict], str | None]:
    """The editors the page lets the reader choose from, and the one selected until the reader picks another."""
    def entry(key: str, template: str) -> dict:
        editor = {"id": key, "label": EDITOR_LABELS[key], "url": template.replace("{project}", urllib.parse.quote(jetbrains_project, safe=""))}
        if key in EDITOR_PROJECT_URL_TEMPLATES:
            editor["project_url"] = EDITOR_PROJECT_URL_TEMPLATES[key]
        return editor

    if default == "none":
        return [], None
    names = [n.strip() for n in offered.split(",") if n.strip()]
    for n in names:
        if n not in EDITOR_URL_TEMPLATES or n == "none":
            fail(f"--editors takes names from {', '.join(k for k in EDITOR_URL_TEMPLATES if k != 'none')}: {n}")
    editors = [entry(n, EDITOR_URL_TEMPLATES[n]) for n in names]
    if default in EDITOR_URL_TEMPLATES:
        if default not in names:
            editors.insert(0, entry(default, EDITOR_URL_TEMPLATES[default]))
        return editors, default
    if not any(p in default for p in EDITOR_PLACEHOLDERS):
        fail(f"--editor must be one of {', '.join(EDITOR_URL_TEMPLATES)} or a URL template containing {{path}}, {{relpath}} or {{relpath_url}}")
    editors.insert(0, entry("custom", default))
    return editors, "custom"


def serialize_for_script(data: dict) -> str:
    text = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return text.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


PAGE_PLACEHOLDER_RE = re.compile("|".join(re.escape(p) for p in (PAGE_TITLE_PLACEHOLDER, PAGE_LANG_PLACEHOLDER, DATA_PLACEHOLDER)))


def render_page(data: dict, review: dict, template_path: str) -> str:
    """Bind the review data to the fixed page template.

    The template is the only executable code the screen contains; every review element is created
    by its script from the JSON placed in the data element. All placeholders are substituted in one
    pass so that inserted text (the title, or review data) is never rescanned for another placeholder.
    """
    template = Path(template_path).read_text(encoding="utf-8")
    for placeholder in (PAGE_TITLE_PLACEHOLDER, PAGE_LANG_PLACEHOLDER, DATA_PLACEHOLDER):
        if template.count(placeholder) != 1:
            fail(f"page template must contain {placeholder} exactly once")
    values = {
        PAGE_TITLE_PLACEHOLDER: html_escape(str(review.get("title", "")), quote=True),
        PAGE_LANG_PLACEHOLDER: html_escape(review.get("locale", "ja"), quote=True),
        DATA_PLACEHOLDER: serialize_for_script(data),
    }
    return PAGE_PLACEHOLDER_RE.sub(lambda m: values[m.group(0)], template)


def compute_snapshot_id(snapshot: dict, review: dict) -> str:
    params = snapshot["params"]
    groups = [g["slug"] for g in review.get("groups", [])]
    blockers = [b["id"] for b in review.get("blockers", []) or []]
    core_now, _ = manifest_digest(params["repo"], params["base"], params["untracked"], [], [])
    if core_now != snapshot["core_digest"]:
        fail("the repository state changed after the snapshot was captured; rerun snapshot and re-read the diff")
    digest, _ = manifest_digest(params["repo"], params["base"], params["untracked"], groups, blockers)
    return digest


DIAGRAM_MAX_BYTES = 2_000_000
DIAGRAM_BANNED = re.compile(r"<\s*(script|foreignObject)\b|\son[a-z]+\s*=|javascript:", re.IGNORECASE)


def load_diagrams(review: dict, base_dir: Path, errors: list[str]) -> list[dict]:
    """Read each diagram's SVG file (path relative to review.json) so the page can show it as an image."""
    diagrams = review.get("diagrams", []) or []
    if not isinstance(diagrams, list):
        errors.append("diagrams must be a list")
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for i, d in enumerate(diagrams):
        where = f"diagrams[{i}]"
        if not isinstance(d, dict):
            errors.append(f"{where} must be an object")
            continue
        slug = d.get("slug")
        if not isinstance(slug, str) or not SLUG_RE.match(slug) or slug in seen:
            errors.append(f"{where} slug missing, malformed, or duplicate: {slug!r}")
            continue
        seen.add(slug)
        if not isinstance(d.get("title"), str) or not d["title"].strip():
            errors.append(f"{where} needs a title")
            continue
        svg_path = d.get("svg")
        if not isinstance(svg_path, str) or not svg_path:
            errors.append(f"{where} needs an svg file path")
            continue
        path = (base_dir / svg_path).resolve()
        if not path.is_file():
            errors.append(f"{where} svg file not found: {path}")
            continue
        raw = path.read_bytes()
        if len(raw) > DIAGRAM_MAX_BYTES:
            errors.append(f"{where} svg exceeds {DIAGRAM_MAX_BYTES} bytes")
            continue
        text = raw.decode("utf-8-sig")
        if not re.search(r"<svg[\s>]", text):
            errors.append(f"{where} file is not an SVG document: {path}")
            continue
        if DIAGRAM_BANNED.search(text):
            errors.append(f"{where} svg carries script, event handlers, or foreignObject: {path}")
            continue
        out.append({"slug": slug, "title": d["title"], "summary": d.get("summary"), "notes": d.get("notes", []) or [], "svg": with_intrinsic_size(text)})
    return out


def with_intrinsic_size(text: str) -> str:
    """An SVG shown through <img> needs absolute width and height; a relative one (width="100%", as mermaid emits) collapses to a thumbnail."""
    root = re.search(r"<svg\b[^>]*>", text)
    view_box = re.search(r'viewBox="\s*[-\d.]+[\s,]+[-\d.]+[\s,]+([\d.]+)[\s,]+([\d.]+)\s*"', root.group(0)) if root else None
    if not root or not view_box:
        return text
    tag = root.group(0)
    width = re.search(r'\swidth="([^"]*)"', tag)
    if width and width.group(1).strip().replace(".", "", 1).isdigit():
        return text
    fixed = re.sub(r'\s(width|height)="[^"]*"', "", tag)
    fixed = fixed.replace("<svg", f'<svg width="{view_box.group(1)}" height="{view_box.group(2)}"', 1)
    fixed = re.sub(r'max-width:\s*[\d.]+px;?', "", fixed)
    return text.replace(tag, fixed, 1)


def cmd_build(args: argparse.Namespace) -> int:
    snapshot = load_json(args.snapshot)
    review = load_json(args.review)
    errors: list[str] = []
    warnings: list[str] = []
    validate_review(review, snapshot, errors, warnings)
    diagrams = load_diagrams(review, Path(args.review).resolve().parent, errors)
    if errors:
        for e in errors:
            print("error: " + e, file=sys.stderr)
        return 2
    for w in warnings:
        print("warning: " + w, file=sys.stderr)
    snapshot_id = compute_snapshot_id(snapshot, review)
    approved = [s.strip() for s in args.approved.split(",")] if args.approved else []
    known = {g["slug"] for g in review["groups"]}
    for s in approved:
        if s not in known:
            fail(f"unknown group slug in --approved: {s}")
    approved_files = [s.strip() for s in args.approved_files.split(",")] if args.approved_files else []
    snap_paths = {f["path"] for f in snapshot["files"]}
    for p in approved_files:
        if p not in snap_paths:
            fail(f"unknown file in --approved-files: {p}")
    if args.target == "artifact":
        if args.editor not in ("vscode", "none"):
            fail("--target artifact shows no editor links; drop --editor")
        editors, editor_default = [], None
    else:
        editors, editor_default = resolve_editors(args.editor, args.editors, args.jetbrains_project or default_jetbrains_project(snapshot["header"]["repository"]))
    data = compose_page_data(review, snapshot, snapshot_id, approved, editors, editor_default, approved_files, args.exclude_approved)
    data["diagrams"] = diagrams
    template_path = args.template or str(Path(__file__).resolve().parent.parent / "assets" / "review-page.html")
    html = render_page(data, review, template_path)
    size = len(html.encode("utf-8"))
    if args.target == "artifact" and size > ARTIFACT_MAX_BYTES:
        fail(f"the page is {size} bytes, over the {ARTIFACT_MAX_BYTES}-byte Artifact limit; build it with --target local and open it in the browser")
    out_path = Path(args.out)
    out_path.write_text(html, encoding="utf-8", newline="\n")
    print(json.dumps({"out": args.out, "absolute": str(out_path.resolve()), "target": args.target, "snapshot_id": snapshot_id, "short_id": snapshot_id[:12], "group_order": [g["slug"] for g in data["groups"]], "data_flows": [fl["slug"] for fl in data["data_flows"]], "apis": [a["slug"] for g in data["groups"] for a in g["apis"]], "diagrams": [d["slug"] for d in data["diagrams"]], "bytes": size, "warnings": warnings}, ensure_ascii=False, indent=1))
    return 0


# ---------------------------------------------------------------------------
# verify subcommand

PAYLOAD_RE = re.compile(r"review_payload_base64:\s*([A-Za-z0-9+/=]+)")


def decode_payload(text: str) -> dict:
    m = PAYLOAD_RE.search(text)
    b64 = m.group(1) if m else text.strip()
    try:
        raw = base64.b64decode(b64, validate=True)
        return json.loads(raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - any decode failure means a malformed payload
        fail(f"payload is not valid Base64 JSON: {exc}")
        return {}


ANCHOR_KEYS = ("path", "hunk", "side", "line")
SIDES = ("old", "new")


def validate_line_anchor(c: dict, errors: list[str]) -> None:
    """Accept a file path alone, or require every field of a line anchor."""
    present = [k for k in ANCHOR_KEYS if k in c]
    if not present:
        return
    if present == ["path"]:
        if not isinstance(c["path"], str) or not c["path"]:
            errors.append("file comment path must be a non-empty string")
        return
    if len(present) != len(ANCHOR_KEYS):
        errors.append("a line comment needs path, hunk, side, and line together")
        return
    if not isinstance(c["path"], str) or not c["path"]:
        errors.append("line comment path must be a non-empty string")
    if not isinstance(c["hunk"], str) or not isinstance(c["path"], str) or not c["hunk"].startswith(c["path"] + "#"):
        errors.append("line comment hunk must be a hunk id of the same path")
    if c["side"] not in SIDES:
        errors.append(f"line comment side must be old or new: {c['side']!r}")
    if isinstance(c["line"], bool) or not isinstance(c["line"], int) or c["line"] < 1:
        errors.append("line comment line must be a positive integer")


def anchored_lines(snapshot: dict) -> set[tuple[str, str, int]]:
    """Every (hunk id, side, line) a reader can comment on: the lines shown in the snapshot diff."""
    lines: set[tuple[str, str, int]] = set()
    for f in snapshot["files"]:
        for hk in f["hunks"]:
            for row in hk["rows"]:
                if row[1] is not None:
                    lines.add((hk["id"], "old", row[1]))
                if row[2] is not None:
                    lines.add((hk["id"], "new", row[2]))
    return lines


def validate_payload(p: dict, errors: list[str]) -> None:
    if type(p.get("schema_version")) is not int or p["schema_version"] not in (1, PAYLOAD_VERSION):
        errors.append(f"unsupported schema_version: {p.get('schema_version')}")
    if p.get("review_action") not in ACTIONS:
        errors.append(f"invalid review_action: {p.get('review_action')}")
    if not isinstance(p.get("snapshot_id"), str) or not HEX64_RE.match(p["snapshot_id"]):
        errors.append("snapshot_id must be 64 lowercase hex characters")
    if not isinstance(p.get("repository"), str) or not p["repository"]:
        errors.append("repository must be a non-empty string")
    for key in ("expected_groups", "approved_groups"):
        v = p.get(key)
        if not isinstance(v, list) or any(not isinstance(s, str) or not SLUG_RE.match(s) for s in v):
            errors.append(f"{key} must be a list of valid slugs")
        elif len(set(v)) != len(v):
            errors.append(f"{key} contains duplicates")
    if isinstance(p.get("expected_groups"), list) and isinstance(p.get("approved_groups"), list):
        unknown = set(p["approved_groups"]) - set(p["expected_groups"])
        if unknown:
            errors.append(f"approved_groups contains groups outside expected_groups: {sorted(unknown)}")
    for key in ("expected_files", "approved_files"):
        if key in p:
            v = p.get(key)
            if not isinstance(v, list) or any(not isinstance(x, str) or not x for x in v):
                errors.append(f"{key} must be a list of file paths")
            elif len(set(v)) != len(v):
                errors.append(f"{key} contains duplicates")
    if ("expected_files" in p) != ("approved_files" in p):
        errors.append("expected_files and approved_files must be sent together")
    if isinstance(p.get("expected_files"), list) and isinstance(p.get("approved_files"), list):
        unknown_files = set(p["approved_files"]) - set(p["expected_files"])
        if unknown_files:
            errors.append(f"approved_files contains files outside expected_files: {sorted(unknown_files)}")
    comments = p.get("comments")
    if not isinstance(comments, list):
        errors.append("comments must be a list")
    else:
        for c in comments:
            if not isinstance(c, dict) or not isinstance(c.get("group"), str) or not isinstance(c.get("body"), str) or not c["body"].strip():
                errors.append("each comment needs a group slug and a non-empty body")
                continue
            if isinstance(p.get("expected_groups"), list) and c["group"] not in p["expected_groups"]:
                errors.append(f"comment refers to a group outside expected_groups: {c['group']}")
            validate_line_anchor(c, errors)
    if p.get("review_action") == "request_changes" and isinstance(comments, list) and not comments:
        errors.append("request_changes requires at least one comment")


def cmd_verify(args: argparse.Namespace) -> int:
    text = Path(args.payload_file).read_text(encoding="utf-8") if args.payload_file else args.payload
    if not text:
        fail("--payload or --payload-file is required")
    result: dict = {"valid": False, "errors": [], "decision": "reject"}
    try:
        payload = decode_payload(text)
    except ToolError as exc:
        result["errors"].append(str(exc))
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 1
    errors: list[str] = []
    validate_payload(payload, errors)
    result["review_action"] = payload.get("review_action")
    result["snapshot_id_payload"] = payload.get("snapshot_id")
    if errors:
        result["errors"] = errors
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 1
    snapshot = load_json(args.snapshot)
    review = load_json(args.review)
    expected = [g["slug"] for g in review.get("groups", [])]
    blockers = [b["id"] for b in review.get("blockers", []) or []]
    params = snapshot["params"]
    current_id, header = manifest_digest(params["repo"], params["base"], params["untracked"], expected, blockers)
    result["snapshot_id_current"] = current_id
    result["fresh"] = current_id == payload["snapshot_id"]
    result["repository_match"] = header["repository"] == payload["repository"]
    result["expected_groups_match"] = sorted(payload["expected_groups"]) == sorted(expected)
    result["approved_groups"] = payload["approved_groups"]
    result["missing_groups"] = sorted(set(expected) - set(payload["approved_groups"]))
    snap_paths = sorted(f["path"] for f in snapshot["files"])
    if "expected_files" in payload:
        result["expected_files_match"] = sorted(payload["expected_files"]) == snap_paths
        result["approved_files"] = payload["approved_files"]
        result["missing_files"] = sorted(set(snap_paths) - set(payload["approved_files"]))
    else:
        result["expected_files_match"] = True
        result["approved_files"] = None
        result["missing_files"] = []
    result["unresolved_blockers"] = blockers
    result["comments"] = payload["comments"]
    known_lines = anchored_lines(snapshot)
    path_by_hunk = {hk["id"]: f["path"] for f in snapshot["files"] for hk in f["hunks"]}
    group_paths = {g["slug"]: {path_by_hunk[hid] for hid in g.get("hunks", [])} for g in review["groups"]}
    for c in payload["comments"]:
        if "path" in c and c["path"] not in group_paths.get(c["group"], set()):
            result["errors"].append(f"comment file does not belong to its group: {c['path']} / {c['group']}")
        if "hunk" in c and (c["hunk"], c["side"], c["line"]) not in known_lines:
            result["errors"].append(f"line comment refers to a line outside the snapshot diff: {c['hunk']} {c['side']} {c['line']}")
    if not result["repository_match"]:
        result["errors"].append("payload repository does not match the snapshot repository")
    if not result["expected_groups_match"]:
        result["errors"].append("payload expected_groups differ from the reconstructed group set")
    if not result["expected_files_match"]:
        result["errors"].append("payload expected_files differ from the snapshot file set")
    if result["errors"]:
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 1
    result["valid"] = True
    action = payload["review_action"]
    if not result["fresh"]:
        result["decision"] = "stale"
    elif action == "request_changes":
        result["decision"] = "apply_request_changes"
    elif action == "submit_review":
        if payload["schema_version"] == 1:
            result["decision"] = "answer_submit_review"
        else:
            result["decision"] = "process_review_feedback" if payload["comments"] else "record_partial_review"
    elif result["missing_groups"] or result["missing_files"] or blockers:
        result["decision"] = "reject_approval"
    else:
        result["decision"] = "accept_approval"
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0 if result["decision"] not in ("stale", "reject_approval") else 1


# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    s = sub.add_parser("snapshot", help="capture manifest digest and contextual diff")
    s.add_argument("--repo", default=".", help="path inside the repository")
    s.add_argument("--base", required=True, help="comparison base revision, e.g. origin/main or a commit")
    s.add_argument("--untracked", action="append", help="reviewed untracked file (repository-relative); repeatable")
    s.add_argument("--context", type=int, default=6, help="context lines around each change (default 6)")
    s.add_argument("--function-context", action="store_true", help="expand each hunk to the enclosing function")
    s.add_argument("--include-docs-and-tests", action="store_true", help="keep documentation and test files on the page (by default they are left out; they always feed the snapshot id)")
    s.add_argument("--include-generated", action="store_true", help="keep generated files (EF *.Designer.cs, *ModelSnapshot.cs, *.g.cs, *.generated.*) on the page")
    s.add_argument("--leave-out", action="append", metavar="GLOB", help="also leave out repository-relative paths matching this glob as generated files (repeatable), e.g. **/idempotent.sql")
    s.add_argument("--out", required=True, help="output snapshot JSON path")
    s.set_defaults(func=cmd_snapshot)

    b = sub.add_parser("build", help="validate review JSON and emit the standalone review page")
    b.add_argument("--snapshot", required=True)
    b.add_argument("--review", required=True)
    b.add_argument("--template", help="page template (default: assets/review-page.html next to this script)")
    b.add_argument("--approved", help="comma-separated group slugs whose files are pre-checked from earlier valid partial approvals")
    b.add_argument("--approved-files", help="comma-separated file paths to pre-check from earlier valid partial approvals")
    b.add_argument("--exclude-approved", action="store_true", help="leave the diff of pre-approved files out of the screen; they still count as approved in the payload")
    b.add_argument("--editor", default="vscode", help="editor selected until the reader picks another: vscode (default), vscode-insiders, cursor, rider, none, or a URL template with {path}, {relpath} or {relpath_url} and {line} or {line0}")
    b.add_argument("--editors", default="vscode,rider", help="comma-separated editors the page offers in its editor selector (default: vscode,rider)")
    b.add_argument("--jetbrains-project", help="project name for rider links (default: the single .sln/.slnx in the repository root, else the folder name)")
    b.add_argument("--target", choices=("local", "artifact"), default="local", help="where the page opens: local (a file or localhost URL in the reader's browser, default) or artifact (published as a claude.ai Artifact: no editor links, size checked against the Artifact limit)")
    b.add_argument("--out", required=True, help="output HTML path")
    b.set_defaults(func=cmd_build)

    v = sub.add_parser("verify", help="validate a follow-up payload against the current repository")
    v.add_argument("--payload", help="message text or bare Base64 payload")
    v.add_argument("--payload-file", help="file containing the message text")
    v.add_argument("--snapshot", required=True)
    v.add_argument("--review", required=True)
    v.set_defaults(func=cmd_verify)

    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        return args.func(args)
    except ToolError as exc:
        print("error: " + str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
