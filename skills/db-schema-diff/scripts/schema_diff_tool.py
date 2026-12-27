"""Non-invasive DB schema diff HTML/PNG generator powered by GitHub Next Projections.

Runs `projections` (`database/v0` extractors + `database` renderer) without creating
any tracked or untracked files inside the target repository.

Usage:
    python schema_diff_tool.py run --repo <DIR> --out-dir <EXTERNAL_DIR>
        [--pr <NUMBER|URL> | --base <REF> [--head <REF>]]
        [--png] [--force]
"""
from __future__ import annotations

import argparse
import copy
import fnmatch
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Callable

DATABASE_EXTRACTORS = frozenset(
    {
        "efcore-schema",
        "prisma-schema",
        "drizzle-schema",
        "jpa-schema",
        "rails-schema",
        "ecto-schema",
        "laravel-schema",
        "go-orm-schema",
        "sql-schema",
        "django-schema",
        "django-migrations",
    }
)
DATABASE_RENDERERS = frozenset({"database", "schema"})

DEFAULT_RELEVANCE_GLOBS = (
    "**/migrations/**",
    "**/*migration*.cs",
    "**/*dbcontext*.cs",
    "**/*context.cs",
    "**/*configuration.cs",
    "**/*configurations/**",
    "**/entities/**",
    "**/models/**",
    "**/domain/**",
    "**/data/**",
    "**/*.prisma",
    "**/*.sql",
    "**/schema.rb",
    "**/structure.sql",
    "**/models.py",
    "**/drizzle/**",
    "**/*schema*.ts",
    "**/*schema*.js",
    "**/*.csproj",
    "**/directory.packages.props",
    "**/directory.build.props",
    ".github/projections/**",
    ".projections/**",
)

MOCK_TOP_PREFIXES = ("mock/", "screenmockup/", "samples/", "examples/")

DEFAULT_EFCORE_BASE_ENV = ("HOME", "USERPROFILE", "DOTNET_ROOT", "NUGET_PACKAGES")
# Safe local dummy connection strings used only when host env lacks them; EF Core model building never connects
DEFAULT_EFCORE_DUMMY_CONNECTIONS = {
    "ConnectionStrings__DefaultConnection": "Server=localhost;Database=ProjectionsSchemaDiffDummy;TrustServerCertificate=True",
    "ConnectionStrings__TenantStoreConnection": "Server=localhost;Database=ProjectionsSchemaDiffTenantDummy;TrustServerCertificate=True",
    "ConnectionStrings__ApplicationDbContextConnection": "Server=localhost;Database=ProjectionsSchemaDiffAppDummy;TrustServerCertificate=True",
    "SqlConnectionString": "Server=localhost;Database=ProjectionsSchemaDiffSqlDummy;TrustServerCertificate=True",
}

_SEVERAL_CONTEXTS_RE = re.compile(r"several contexts \(([^)]+)\):\s*set inputs\.context", re.IGNORECASE)
_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_TABLE_ID_RE = re.compile(r'^table:\[(?:null|"([^"]+)"),"([^"]+)"\]')


class ProjectionPlan:
    def __init__(self, *, mode: str, definitions: list[dict], env: dict[str, str]) -> None:
        self.mode = mode  # "ephemeral_worktree" | "existing_repo_definitions" | "none"
        self.definitions = definitions
        self.env = env


class ToolError(Exception):
    def __init__(self, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def _resolve_executable(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    home_bin_candidates = [
        Path.home() / "bin" / (f"{name}.exe" if os.name == "nt" else name),
        Path.home() / ".local" / "bin" / (f"{name}.exe" if os.name == "nt" else name),
        Path.home() / ".projections" / "bin" / (f"{name}.exe" if os.name == "nt" else name),
    ]
    for candidate in home_bin_candidates:
        if candidate.is_file():
            return str(candidate)
    raise ToolError(
        f"Executable '{name}' was not found on PATH. Install GitHub Next Projections CLI first.",
        exit_code=1,
    )


def _run_cmd(
    argv: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        argv,
        cwd=str(cwd) if cwd is not None else None,
        env=merged_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise ToolError(f"Command failed ({' '.join(argv)}): {detail}", exit_code=1)
    return proc


def _git_try(repo: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return _run_cmd(["git", "-C", str(repo), *args], env=env, check=False)


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    proc = _run_cmd(["git", "-C", str(repo), *args], env=env, check=True)
    return proc.stdout.strip()


def _is_inside_or_equal(target: Path, parent: Path) -> bool:
    target_norm = os.path.normcase(os.path.realpath(target))
    parent_norm = os.path.normcase(os.path.realpath(parent))
    if target_norm == parent_norm:
        return True
    prefix = parent_norm.rstrip("\\/") + os.sep
    return target_norm.startswith(prefix)


def validate_out_dir(repo: Path, out_dir: Path) -> Path:
    """Verify out_dir is strictly outside repo (and its git toplevel if inside a git repo)."""
    repo_real = Path(os.path.realpath(repo))
    out_real = Path(os.path.realpath(out_dir))
    if _is_inside_or_equal(out_real, repo_real):
        raise ToolError(
            f"out-dir must be outside the repository (repo={repo_real}, out-dir={out_real})",
            exit_code=2,
        )
    if repo_real.is_dir():
        top_proc = _git_try(repo_real, "rev-parse", "--show-toplevel")
        if top_proc.returncode == 0 and top_proc.stdout.strip():
            top_real = Path(os.path.realpath(top_proc.stdout.strip()))
            if _is_inside_or_equal(out_real, top_real):
                raise ToolError(
                    f"out-dir must be outside the repository (toplevel={top_real}, out-dir={out_real})",
                    exit_code=2,
                )
    return out_real


def _commit_exists(repo: Path, rev: str) -> bool:
    proc = _git_try(repo, "cat-file", "-e", f"{rev}^{{commit}}")
    return proc.returncode == 0


def _default_base_ref(repo: Path) -> str:
    origin_head = _git_try(repo, "symbolic-ref", "-q", "refs/remotes/origin/HEAD")
    candidates: list[str] = []
    if origin_head.returncode == 0 and origin_head.stdout.strip():
        candidates.append(origin_head.stdout.strip())
    candidates.extend(
        [
            "refs/remotes/origin/main",
            "refs/remotes/origin/master",
            "main",
            "master",
        ]
    )
    for ref in candidates:
        if _commit_exists(repo, ref):
            return ref
    raise ToolError("Could not determine default base branch (origin/main or main).", exit_code=1)


def _create_ephemeral_dirty_commit(repo: Path) -> str:
    """Create a commit object including staged, unstaged, and untracked files without altering index or worktree."""
    git_index_rel = _git(repo, "rev-parse", "--git-path", "index")
    orig_index = Path(git_index_rel)
    if not orig_index.is_absolute():
        orig_index = repo / orig_index

    head_sha = _git(repo, "rev-parse", "HEAD")
    with tempfile.TemporaryDirectory(prefix="proj-schema-idx-") as tmp_idx_dir:
        temp_index = Path(tmp_idx_dir) / "index"
        if orig_index.is_file():
            shutil.copy2(orig_index, temp_index)
        idx_env = {"GIT_INDEX_FILE": str(temp_index)}
        _git(repo, "add", "-A", env=idx_env)
        tree_sha = _git(repo, "write-tree", env=idx_env)
        commit_sha = _git(
            repo,
            "commit-tree",
            tree_sha,
            "-p",
            head_sha,
            "-m",
            "ephemeral schema diff working-tree snapshot",
            env=idx_env,
        )
        return commit_sha


def resolve_revision_range(
    repo: Path,
    *,
    base: str | None,
    head: str | None,
    pr: str | None,
) -> tuple[str, str]:
    """Resolve (before_sha, after_sha) without altering the current checkout or index."""
    if pr is not None:
        gh_exe = _resolve_executable("gh")
        proc = _run_cmd(
            [gh_exe, "pr", "view", pr, "--json", "number,title,baseRefName,headRefOid"],
            cwd=repo,
            check=True,
        )
        try:
            pr_info = json.loads(proc.stdout)
        except ValueError as exc:
            raise ToolError(f"Failed to parse gh pr view JSON: {exc}", exit_code=1) from exc

        pr_number = pr_info.get("number")
        base_ref_name = pr_info.get("baseRefName")
        head_oid = pr_info.get("headRefOid")
        if not pr_number or not base_ref_name or not head_oid:
            raise ToolError("gh pr view returned incomplete PR metadata.", exit_code=1)

        remote_base_ref = f"refs/remotes/origin/{base_ref_name}"
        _git_try(repo, "fetch", "--quiet", "origin", f"+refs/heads/{base_ref_name}:{remote_base_ref}")
        if not _commit_exists(repo, head_oid):
            _git(repo, "fetch", "--quiet", "origin", f"pull/{pr_number}/head")

        base_target = remote_base_ref if _commit_exists(repo, remote_base_ref) else base_ref_name
        before_sha = _git(repo, "merge-base", base_target, head_oid)
        after_sha = _git(repo, "rev-parse", f"{head_oid}^{{commit}}")
        return before_sha, after_sha

    if head is not None:
        after_sha = _git(repo, "rev-parse", "--verify", f"{head}^{{commit}}")
    else:
        status = _git(repo, "status", "--porcelain")
        if status:
            after_sha = _create_ephemeral_dirty_commit(repo)
        else:
            after_sha = _git(repo, "rev-parse", "HEAD")

    if base is not None:
        before_sha = _git(repo, "rev-parse", "--verify", f"{base}^{{commit}}")
    else:
        default_ref = _default_base_ref(repo)
        before_sha = _git(repo, "merge-base", default_ref, after_sha)

    return before_sha, after_sha


def _matches_any_glob(posix_path: str, globs: tuple[str, ...] | list[str]) -> bool:
    lowered = posix_path.lower()
    name = PurePosixPath(lowered).name
    for pattern in globs:
        pat = pattern.lower()
        if pat.startswith("**/"):
            tail = pat[3:]
            if fnmatch.fnmatchcase(lowered, pat) or fnmatch.fnmatchcase(lowered, tail) or fnmatch.fnmatchcase(name, tail):
                return True
        elif fnmatch.fnmatchcase(lowered, pat):
            return True
    return False


def check_prefilter(
    changed_files: list[str],
    *,
    force: bool,
    extra_globs: list[str] | None = None,
) -> tuple[bool, str | None]:
    """Return (should_proceed, skip_reason)."""
    if not changed_files:
        return False, "no_changed_files"
    if force:
        return True, None
    patterns = list(DEFAULT_RELEVANCE_GLOBS)
    if extra_globs:
        patterns.extend(extra_globs)
    for raw_path in changed_files:
        normalized = raw_path.replace("\\", "/").lstrip("./")
        if _matches_any_glob(normalized, patterns):
            return True, None
    return False, "no_relevant_files"


def _repo_name(repo: Path) -> str:
    origin_proc = _git_try(repo, "remote", "get-url", "origin")
    if origin_proc.returncode == 0 and origin_proc.stdout.strip():
        origin = origin_proc.stdout.strip().rstrip("/\\")
        name = re.split(r"[/:\\]", origin)[-1]
        if name.endswith(".git"):
            name = name[: -len(".git")]
        if name:
            return name
    top_proc = _git_try(repo, "rev-parse", "--show-toplevel")
    if top_proc.returncode == 0 and top_proc.stdout.strip():
        return Path(top_proc.stdout.strip()).name
    return repo.resolve().name


def _config_home(override: Path | None = None) -> Path:
    if override is not None:
        return override
    env_val = os.environ.get("FINISH_GATE_CONFIG_HOME")
    if env_val:
        return Path(env_val)
    return Path.home() / ".claude" / "review"


def _slugify(text: str) -> str:
    slug = _SLUG_NON_ALNUM_RE.sub("-", text.strip().lower()).strip("-")
    return slug or "context"


def _augment_efcore_env(definitions: list[dict], base_env: dict[str, str]) -> dict[str, str]:
    merged_env = dict(base_env)
    has_efcore = any(d.get("extractor") == "efcore-schema" for d in definitions)
    if not has_efcore:
        return merged_env

    for key, dummy_val in DEFAULT_EFCORE_DUMMY_CONNECTIONS.items():
        if key not in merged_env and not os.environ.get(key):
            merged_env[key] = dummy_val

    allowed_keys = list(DEFAULT_EFCORE_BASE_ENV)
    for key in set(DEFAULT_EFCORE_DUMMY_CONNECTIONS.keys()) | set(merged_env.keys()):
        if key not in allowed_keys:
            allowed_keys.append(key)

    for defn in definitions:
        if defn.get("extractor") != "efcore-schema":
            continue
        execution = defn.setdefault("execution", {})
        env_list = list(execution.get("environment", []))
        for key in allowed_keys:
            if key not in env_list:
                env_list.append(key)
        execution["environment"] = env_list

    return merged_env


def _is_safe_projection_id(value: object) -> bool:
    return isinstance(value, str) and bool(_SAFE_ID_RE.match(value)) and ".." not in value


def _sanitize_projection_id(raw_id: object, fallback: str = "db-schema") -> str:
    if _is_safe_projection_id(raw_id):
        return str(raw_id)
    if isinstance(raw_id, str):
        slug = _slugify(raw_id)
        if _is_safe_projection_id(slug):
            return slug
    return fallback


def _load_config_schema_diff(repo: Path, config_home: Path) -> tuple[list[dict], dict[str, str]] | None:
    cfg_path = config_home / _repo_name(repo) / "config.json"
    if not cfg_path.is_file():
        return None
    try:
        raw = json.loads(cfg_path.read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or "schema_diff" not in raw:
        return None
    section = raw["schema_diff"]
    if not isinstance(section, dict):
        return None
    projs = section.get("projections")
    if not isinstance(projs, list) or not projs:
        return None
    definitions: list[dict] = []
    for p in projs:
        if not isinstance(p, dict) or not isinstance(p.get("id"), str):
            continue
        if not _is_safe_projection_id(p["id"]):
            raise ToolError(f"Unsafe projection id in config.json: {p['id']!r}", exit_code=2)
        definitions.append(copy.deepcopy(p))
    if not definitions:
        return None
    raw_env = section.get("env")
    env_map: dict[str, str] = {}
    if isinstance(raw_env, dict):
        for k, v in raw_env.items():
            if isinstance(k, str) and isinstance(v, str):
                env_map[k] = v
    env_map = _augment_efcore_env(definitions, env_map)
    return definitions, env_map


def _is_builtin_database_definition(defn: dict) -> bool:
    """Only accept built-in database extractors from repository files; never run custom command extractors."""
    extractor = defn.get("extractor")
    if not isinstance(extractor, str) or extractor not in DATABASE_EXTRACTORS:
        return False
    renderer = defn.get("renderer")
    if renderer is not None and (not isinstance(renderer, str) or renderer not in DATABASE_RENDERERS):
        return False
    return True


def _find_existing_repo_database_definitions(repo: Path, after_sha: str) -> list[dict]:
    found: list[dict] = []
    for prefix in (".github/projections", ".projections"):
        ls_proc = _git_try(repo, "ls-tree", "-r", "--name-only", after_sha, prefix)
        if ls_proc.returncode != 0 or not ls_proc.stdout.strip():
            continue
        for rel_path in ls_proc.stdout.splitlines():
            clean = rel_path.strip()
            parts = PurePosixPath(clean).parts
            # Match (<.github/projections|.projections>/<folder>/projection.json)
            expected_len = 4 if prefix == ".github/projections" else 3
            if len(parts) != expected_len or parts[-1] != "projection.json":
                continue
            folder_id = parts[-2]
            if not _is_safe_projection_id(folder_id):
                continue
            blob_proc = _git_try(repo, "show", f"{after_sha}:{clean}")
            if blob_proc.returncode != 0:
                continue
            try:
                defn = json.loads(blob_proc.stdout)
            except ValueError:
                continue
            if not isinstance(defn, dict):
                continue
            raw_id = defn.get("id", folder_id)
            if not _is_safe_projection_id(raw_id) or str(raw_id) != folder_id:
                continue
            defn["id"] = folder_id
            if _is_builtin_database_definition(defn):
                found.append(defn)
    return found


def _candidate_subject_paths(candidate: dict) -> list[str]:
    paths: list[str] = []
    basis = candidate.get("basis")
    if isinstance(basis, dict):
        for key in ("file", "project"):
            val = basis.get(key)
            if isinstance(val, str):
                paths.append(val)
    defn = candidate.get("definition")
    if isinstance(defn, dict):
        inputs = defn.get("inputs")
        if isinstance(inputs, dict):
            for val in inputs.values():
                if isinstance(val, str):
                    paths.append(val)
    return [p.replace("\\", "/").lstrip("./") for p in paths]


def _should_exclude_mock_candidate(candidate: dict, changed_files: list[str]) -> bool:
    cand_paths = _candidate_subject_paths(candidate)
    matched_mock_prefixes: set[str] = set()
    for path in cand_paths:
        lower = path.lower()
        for prefix in MOCK_TOP_PREFIXES:
            if lower.startswith(prefix):
                matched_mock_prefixes.add(prefix)
    if not matched_mock_prefixes:
        return False

    normalized_changed = [f.replace("\\", "/").lstrip("./").lower() for f in changed_files]
    for prefix in matched_mock_prefixes:
        if any(cf.startswith(prefix) for cf in normalized_changed):
            return False
    return True


def _expand_candidate_definitions(candidate: dict) -> list[dict]:
    base_def = copy.deepcopy(candidate.get("definition") or {})
    if not isinstance(base_def, dict):
        return []
    base_id = _sanitize_projection_id(base_def.get("id") or candidate.get("id"), "db-schema")
    base_title = str(base_def.get("title") or candidate.get("title") or base_id)
    base_def["id"] = base_id
    base_def["title"] = base_title

    needs = candidate.get("needs")
    contexts: list[str] = []
    if isinstance(needs, list):
        for item in needs:
            if not isinstance(item, dict):
                continue
            msg = item.get("message")
            if not isinstance(msg, str):
                continue
            match = _SEVERAL_CONTEXTS_RE.search(msg)
            if match:
                contexts = [c.strip() for c in match.group(1).split(",") if c.strip()]
                break

    if not contexts:
        return [base_def]

    expanded: list[dict] = []
    for ctx in contexts:
        d_copy = copy.deepcopy(base_def)
        d_copy["id"] = _sanitize_projection_id(f"{base_id}-{_slugify(ctx)}", "db-schema")
        d_copy["title"] = f"{base_title} ({ctx})"
        inputs = d_copy.setdefault("inputs", {})
        inputs["context"] = ctx
        expanded.append(d_copy)
    return expanded


def _is_checked_out_clean_head(repo: Path, target_sha: str) -> bool:
    head_proc = _git_try(repo, "rev-parse", "HEAD")
    if head_proc.returncode != 0 or head_proc.stdout.strip() != target_sha:
        return False
    status_proc = _git_try(repo, "status", "--porcelain")
    return status_proc.returncode == 0 and not status_proc.stdout.strip()


def _default_explore(repo: Path, after_sha: str) -> list[dict]:
    proj_exe = _resolve_executable("projections")
    _ensure_windows_longpaths(repo)

    if _is_checked_out_clean_head(repo, after_sha):
        proc = _run_cmd([proj_exe, "explore", "-C", str(repo), "--list", "--json"], check=True)
    else:
        with tempfile.TemporaryDirectory(prefix="proj-schema-explore-") as tmp_root:
            explore_wt = Path(tmp_root) / "wt"
            _git(repo, "worktree", "add", "--detach", str(explore_wt), after_sha)
            try:
                proc = _run_cmd([proj_exe, "explore", "-C", str(explore_wt), "--list", "--json"], check=True)
            finally:
                _git_try(repo, "worktree", "remove", "--force", str(explore_wt))
                _git_try(repo, "worktree", "prune")

    try:
        doc = json.loads(proc.stdout)
    except ValueError as exc:
        raise ToolError(f"Failed to parse projections explore JSON: {exc}", exit_code=1) from exc
    candidates = doc.get("candidates")
    if not isinstance(candidates, list):
        return []
    return [c for c in candidates if isinstance(c, dict)]


def resolve_projection_plan(
    *,
    repo: Path,
    after_sha: str,
    changed_files: list[str],
    config_home: Path | None = None,
    explore_fn: Callable[..., list[dict]] | None = None,
) -> ProjectionPlan:
    cfg_dir = _config_home(config_home)
    configured = _load_config_schema_diff(repo, cfg_dir)
    if configured is not None:
        defs, env_map = configured
        return ProjectionPlan(mode="ephemeral_worktree", definitions=defs, env=env_map)

    existing = _find_existing_repo_database_definitions(repo, after_sha)
    if existing:
        env_map = _augment_efcore_env(existing, {})
        return ProjectionPlan(mode="existing_repo_definitions", definitions=existing, env=env_map)

    if explore_fn is not None:
        try:
            candidates = explore_fn(repo, after_sha)
        except TypeError:
            candidates = explore_fn(repo)
    else:
        candidates = _default_explore(repo, after_sha)

    db_candidates = [
        c
        for c in candidates
        if (c.get("schema") == "database/v0" or c.get("renderer") in DATABASE_RENDERERS)
        and c.get("extractor") in DATABASE_EXTRACTORS
    ]
    filtered = [c for c in db_candidates if not _should_exclude_mock_candidate(c, changed_files)]

    definitions: list[dict] = []
    seen_ids: set[str] = set()
    for cand in filtered:
        for defn in _expand_candidate_definitions(cand):
            base_id = defn["id"]
            unique_id = base_id
            suffix = 2
            while unique_id in seen_ids:
                unique_id = f"{base_id}-{suffix}"
                suffix += 1
            defn["id"] = unique_id
            seen_ids.add(unique_id)
            definitions.append(defn)

    if not definitions:
        return ProjectionPlan(mode="none", definitions=[], env={})

    env_map = _augment_efcore_env(definitions, {})
    return ProjectionPlan(mode="ephemeral_worktree", definitions=definitions, env=env_map)


def _summarize_changes(changes: list[dict]) -> dict:
    counts = {"added": 0, "removed": 0, "modified": 0, "renamed": 0, "other": 0}
    tables_touched: set[str] = set()
    for change in changes:
        if not isinstance(change, dict):
            continue
        status = str(change.get("status") or "other")
        if status in counts:
            counts[status] += 1
        else:
            counts["other"] += 1
        cid = change.get("id")
        if isinstance(cid, str):
            match = _TABLE_ID_RE.match(cid)
            if match:
                schema_name, table_name = match.group(1), match.group(2)
                qualified = f"{schema_name}.{table_name}" if schema_name else table_name
                tables_touched.add(qualified)
    return {
        "total_changes": len(changes),
        "counts": counts,
        "tables": sorted(tables_touched),
    }


def _ensure_windows_longpaths(repo: Path) -> None:
    if os.name != "nt":
        return
    cur = _git_try(repo, "config", "--get", "core.longpaths")
    if cur.returncode != 0 or not cur.stdout.strip():
        _git_try(repo, "config", "--local", "core.longpaths", "true")


def _write_report(out_dir: Path, payload: dict) -> str:
    out_dir.mkdir(parents=True, exist_ok=True)
    report_path = out_dir / "schema-diff-report.json"
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    report_path.write_text(text, encoding="utf-8")
    return text


def _execute_plan(
    *,
    repo: Path,
    before_sha: str,
    after_sha: str,
    plan: ProjectionPlan,
    out_dir: Path,
    render_png: bool,
) -> list[dict]:
    proj_exe = _resolve_executable("projections")
    _ensure_windows_longpaths(repo)
    out_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="proj-schema-work-") as work_root_str:
        work_root = Path(work_root_str)
        comp_dir = work_root / "comparisons"
        comp_dir.mkdir(parents=True, exist_ok=True)

        wt_dir: Path | None = None
        if plan.mode == "ephemeral_worktree":
            wt_dir = work_root / "wt"
            _git(repo, "worktree", "add", "--no-checkout", "--detach", str(wt_dir), after_sha)

        try:
            if wt_dir is not None:
                for defn in plan.definitions:
                    p_dir = wt_dir / ".projections" / defn["id"]
                    p_dir.mkdir(parents=True, exist_ok=True)
                    (p_dir / "projection.json").write_text(
                        json.dumps(defn, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8",
                    )

            results: list[dict] = []
            for defn in plan.definitions:
                pid = str(defn["id"])
                if not _is_safe_projection_id(pid):
                    raise ToolError(f"Unsafe projection id: {pid!r}", exit_code=2)
                title = str(defn.get("title") or pid)
                comp_json = comp_dir / f"{pid}.comparison.json"

                target_dir = wt_dir if wt_dir is not None else repo
                compare_cmd = [
                    proj_exe,
                    "compare",
                    "-C",
                    str(target_dir),
                    f"{before_sha}..{after_sha}",
                    "-p",
                    pid,
                    "--trust",
                    "--workspace",
                    "worktree",
                ]
                if wt_dir is not None:
                    compare_cmd.extend(["--definition-revision", "working-tree"])
                else:
                    compare_cmd.extend(["--definition", "head"])
                compare_cmd.extend(["--output", str(comp_json)])

                _run_cmd(compare_cmd, env=plan.env, check=True)

                try:
                    comp_doc = json.loads(comp_json.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    raise ToolError(f"Failed to read comparison output for '{pid}': {exc}", exit_code=1) from exc

                changes = comp_doc.get("comparison", {}).get("changes", [])
                if not isinstance(changes, list):
                    changes = []
                summary = _summarize_changes(changes)
                has_changes = len(changes) > 0

                html_path: Path | None = None
                png_path: Path | None = None
                if has_changes:
                    html_target = (out_dir / f"{pid}.html").resolve()
                    if not _is_inside_or_equal(html_target, out_dir):
                        raise ToolError(f"Output path escaped out-dir: {html_target}", exit_code=2)
                    if html_target.exists():
                        html_target.unlink()
                    show_cmd = [proj_exe, "show", "--from", str(comp_json), "--html", str(html_target)]
                    if render_png:
                        png_target = (out_dir / f"{pid}.png").resolve()
                        if not _is_inside_or_equal(png_target, out_dir):
                            raise ToolError(f"Output path escaped out-dir: {png_target}", exit_code=2)
                        if png_target.exists():
                            png_target.unlink()
                        show_cmd.extend(["--png", str(png_target)])
                        png_path = png_target
                    _run_cmd(show_cmd, env=plan.env, check=True)
                    html_path = html_target

                results.append(
                    {
                        "id": pid,
                        "title": title,
                        "changed": has_changes,
                        "summary": summary,
                        "html_path": str(html_path) if html_path is not None else None,
                        "png_path": str(png_path) if png_path is not None else None,
                    }
                )
            return results
        finally:
            if wt_dir is not None:
                shutil.rmtree(wt_dir / ".projections", ignore_errors=True)
                _git_try(repo, "worktree", "remove", "--force", str(wt_dir))
                _git_try(repo, "worktree", "prune")


def _cmd_run(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        raise ToolError(f"Repository path does not exist: {repo}", exit_code=2)

    out_dir = validate_out_dir(repo, Path(args.out_dir))
    before_sha, after_sha = resolve_revision_range(
        repo,
        base=args.base,
        head=args.head,
        pr=args.pr,
    )

    diff_out = _git(repo, "-c", "core.quotepath=false", "diff", "--name-only", before_sha, after_sha)
    changed_files = [line.strip() for line in diff_out.splitlines() if line.strip()]

    proceed, skip_reason = check_prefilter(changed_files, force=args.force)
    if not proceed:
        report = {
            "status": "skipped",
            "reason": skip_reason,
            "before": before_sha,
            "after": after_sha,
            "changed_files_count": len(changed_files),
            "projections": [],
        }
        sys.stdout.write(_write_report(out_dir, report))
        return 0

    plan = resolve_projection_plan(
        repo=repo,
        after_sha=after_sha,
        changed_files=changed_files,
    )
    if plan.mode == "none":
        report = {
            "status": "skipped",
            "reason": "no_database_projections",
            "before": before_sha,
            "after": after_sha,
            "changed_files_count": len(changed_files),
            "projections": [],
        }
        sys.stdout.write(_write_report(out_dir, report))
        return 0

    results = _execute_plan(
        repo=repo,
        before_sha=before_sha,
        after_sha=after_sha,
        plan=plan,
        out_dir=out_dir,
        render_png=args.png,
    )
    overall_status = "changed" if any(item["changed"] for item in results) else "unchanged"
    report = {
        "status": overall_status,
        "reason": None,
        "before": before_sha,
        "after": after_sha,
        "changed_files_count": len(changed_files),
        "projections": results,
    }
    sys.stdout.write(_write_report(out_dir, report))
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="schema_diff_tool.py",
        description="Generate DB schema diff HTML/PNG pages non-invasively via GitHub Next Projections.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    run_p = sub.add_parser("run", help="Compare DB schemas across a branch, commit range, or PR")
    run_p.add_argument("--repo", default=".", help="Path to the target Git repository (default: current directory)")
    run_p.add_argument("--out-dir", required=True, help="Output directory outside the target repository")
    run_p.add_argument("--pr", default=None, help="GitHub PR number or URL (for reviewing others' PRs)")
    run_p.add_argument("--base", default=None, help="Explicit base ref/SHA")
    run_p.add_argument("--head", default=None, help="Explicit head ref/SHA")
    run_p.add_argument("--png", action="store_true", help="Also render a static PNG image alongside HTML")
    run_p.add_argument("--force", action="store_true", help="Bypass the changed-file relevance pre-filter")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.subcommand == "run":
            return _cmd_run(args)
        raise ToolError(f"Unknown subcommand: {args.subcommand}", exit_code=2)
    except ToolError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return exc.exit_code


if __name__ == "__main__":
    sys.exit(main())
