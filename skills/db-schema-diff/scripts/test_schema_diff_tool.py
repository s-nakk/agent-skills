from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

SKILL_DIR = Path(__file__).resolve().parent.parent
SCRIPT_PATH = SKILL_DIR / "scripts" / "schema_diff_tool.py"

spec = importlib.util.spec_from_file_location("schema_diff_tool", SCRIPT_PATH)
assert spec is not None and spec.loader is not None
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=merged_env,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo_with_origin(root: Path) -> tuple[Path, Path]:
    """Create a bare origin repo with `main` and a working clone."""
    origin = root / "origin.git"
    origin.mkdir(parents=True)
    _git(origin, "init", "--bare", "-b", "main")

    repo = root / "repo"
    _git(root, "clone", str(origin), str(repo))
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "checkout", "-b", "main")

    (repo / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    (repo / "src" / "Entities").mkdir(parents=True)
    (repo / "src" / "Entities" / "User.cs").write_text("public class User { public int Id { get; set; } }\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")
    _git(repo, "push", "-u", "origin", "main")
    return repo, origin


def _make_executable_stub(bin_dir: Path, name: str, py_script_body: str) -> Path:
    """Create a cross-platform CLI stub (`name` and `name.cmd` on Windows) running Python."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    py_file = bin_dir / f"{name}_stub.py"
    py_file.write_text(py_script_body, encoding="utf-8")

    if os.name == "nt":
        cmd_file = bin_dir / f"{name}.cmd"
        cmd_file.write_text(
            f'@echo off\r\n"{sys.executable}" "{py_file}" %*\r\n',
            encoding="utf-8",
        )
        return cmd_file
    sh_file = bin_dir / name
    sh_file.write_text(
        f'#!/usr/bin/env sh\nexec "{sys.executable}" "{py_file}" "$@"\n',
        encoding="utf-8",
    )
    sh_file.chmod(0o755)
    return sh_file


class ToolTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_tool(self, argv: list[str], env_overrides: dict[str, str] | None = None) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        old_env = os.environ.copy()
        try:
            if env_overrides:
                os.environ.update(env_overrides)
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = tool.main(argv)
        finally:
            os.environ.clear()
            os.environ.update(old_env)
        return code, out.getvalue(), err.getvalue()


class Section1OutDirBoundaryTests(ToolTestBase):
    """Section 1 (BE/UT, 4 cases): Verify --out-dir is strictly outside the target repository."""

    def test_out_dir_repo_root_refused(self) -> None:
        repo = self.tmpdir / "repo"
        repo.mkdir()
        code, _, stderr = self.run_tool(["run", "--repo", str(repo), "--out-dir", str(repo)])
        self.assertEqual(code, 2)
        self.assertIn("out-dir must be outside the repository", stderr)
        self.assertEqual(list(repo.iterdir()), [])

    def test_out_dir_inside_repo_refused(self) -> None:
        repo = self.tmpdir / "repo"
        repo.mkdir()
        inside = repo / "out" / "nested"
        code, _, stderr = self.run_tool(["run", "--repo", str(repo), "--out-dir", str(inside)])
        self.assertEqual(code, 2)
        self.assertIn("out-dir must be outside the repository", stderr)
        self.assertFalse((repo / "out").exists())

    def test_out_dir_sibling_with_repo_prefix_accepted(self) -> None:
        repo = self.tmpdir / "repo"
        sibling = self.tmpdir / "repo-out"
        repo.mkdir()
        # Direct boundary unit check on validate_out_dir
        resolved = tool.validate_out_dir(repo, sibling)
        self.assertEqual(resolved, sibling.resolve())

    def test_out_dir_separate_external_folder_accepted(self) -> None:
        repo = self.tmpdir / "repo"
        external = self.tmpdir / "scratch" / "schema"
        repo.mkdir()
        resolved = tool.validate_out_dir(repo, external)
        self.assertEqual(resolved, external.resolve())


class Section2RevisionRangeIntegrationTests(ToolTestBase):
    """Section 2 (BE/IT, 5 cases): Resolve Before / After commit SHAs non-invasively."""

    def test_resolve_range_default_clean(self) -> None:
        repo, _ = _init_repo_with_origin(self.tmpdir)
        base_sha = _git(repo, "rev-parse", "HEAD")
        _git(repo, "checkout", "-b", "feat/add-col")
        (repo / "src" / "Entities" / "User.cs").write_text(
            "public class User { public int Id { get; set; } public string Name { get; set; } = \"\"; }\n",
            encoding="utf-8",
        )
        _git(repo, "commit", "-am", "add Name")
        head_sha = _git(repo, "rev-parse", "HEAD")

        before, after = tool.resolve_revision_range(repo, base=None, head=None, pr=None)
        self.assertEqual(before, base_sha)
        self.assertEqual(after, head_sha)
        self.assertEqual(_git(repo, "status", "--porcelain"), "")

    def test_resolve_range_default_dirty_preserves_index_and_includes_untracked(self) -> None:
        repo, _ = _init_repo_with_origin(self.tmpdir)
        base_sha = _git(repo, "rev-parse", "HEAD")
        _git(repo, "checkout", "-b", "feat/dirty-mig")

        # 1. Staged modification
        (repo / "README.md").write_text("# Staged change\n", encoding="utf-8")
        _git(repo, "add", "README.md")
        # 2. Unstaged modification
        (repo / "src" / "Entities" / "User.cs").write_text("// unstaged entity change\n", encoding="utf-8")
        # 3. Untracked migration file
        mig_dir = repo / "src" / "Migrations"
        mig_dir.mkdir(parents=True)
        (mig_dir / "20261227_AddPhone.cs").write_text("// new migration\n", encoding="utf-8")

        status_before = _git(repo, "status", "--porcelain")
        cached_before = _git(repo, "diff", "--cached")

        before, after = tool.resolve_revision_range(repo, base=None, head=None, pr=None)
        self.assertEqual(before, base_sha)
        self.assertNotEqual(after, base_sha)

        # Verify all 3 changes exist in the ephemeral commit tree
        files_in_after = _git(repo, "ls-tree", "-r", "--name-only", after).splitlines()
        self.assertIn("src/Migrations/20261227_AddPhone.cs", files_in_after)
        user_blob = _git(repo, "show", f"{after}:src/Entities/User.cs")
        self.assertIn("unstaged entity change", user_blob)
        readme_blob = _git(repo, "show", f"{after}:README.md")
        self.assertIn("Staged change", readme_blob)

        # Verify original working tree and index are 100% untouched
        self.assertEqual(_git(repo, "status", "--porcelain"), status_before)
        self.assertEqual(_git(repo, "diff", "--cached"), cached_before)

    def test_resolve_range_explicit_base_and_head(self) -> None:
        repo, _ = _init_repo_with_origin(self.tmpdir)
        c1 = _git(repo, "rev-parse", "HEAD")
        _git(repo, "tag", "v1.0")
        (repo / "README.md").write_text("# v2\n", encoding="utf-8")
        _git(repo, "commit", "-am", "v2")
        c2 = _git(repo, "rev-parse", "HEAD")

        before, after = tool.resolve_revision_range(repo, base="v1.0", head="HEAD", pr=None)
        self.assertEqual(before, c1)
        self.assertEqual(after, c2)
        self.assertEqual(len(before), 40)
        self.assertEqual(len(after), 40)

    def _setup_remote_stacked_pr(self) -> tuple[Path, str, str, Path]:
        repo, origin = _init_repo_with_origin(self.tmpdir)
        # Push stacked base branch and PR ref directly from a second clone so `repo` doesn't have them locally
        other = self.tmpdir / "author-clone"
        _git(self.tmpdir, "clone", str(origin), str(other))
        _git(other, "config", "user.email", "author@example.com")
        _git(other, "config", "user.name", "Author")
        _git(other, "checkout", "-b", "feat/stack-base")
        (other / "base.txt").write_text("base\n", encoding="utf-8")
        _git(other, "add", "base.txt")
        _git(other, "commit", "-m", "stack base")
        stack_base_sha = _git(other, "rev-parse", "HEAD")
        _git(other, "push", "origin", "feat/stack-base")

        _git(other, "checkout", "-b", "feat/stack-child")
        (other / "src" / "Entities" / "User.cs").write_text("// PR change\n", encoding="utf-8")
        _git(other, "commit", "-am", "pr head")
        pr_head_sha = _git(other, "rev-parse", "HEAD")
        _git(other, "push", "origin", f"{pr_head_sha}:refs/pull/42/head")

        bin_dir = self.tmpdir / "bin"
        gh_log = self.tmpdir / "gh_args.json"
        _make_executable_stub(
            bin_dir,
            "gh",
            textwrap.dedent(
                f"""\
                import json, sys
                from pathlib import Path
                Path({str(gh_log)!r}).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
                print(json.dumps({{
                    "number": 42,
                    "title": "Stacked PR",
                    "baseRefName": "feat/stack-base",
                    "headRefOid": {pr_head_sha!r}
                }}))
                """
            ),
        )
        return repo, stack_base_sha, pr_head_sha, bin_dir

    def test_resolve_range_pr_number_fetches_without_changing_checkout(self) -> None:
        repo, stack_base_sha, pr_head_sha, bin_dir = self._setup_remote_stacked_pr()
        orig_branch = _git(repo, "symbolic-ref", "--short", "HEAD")
        orig_head = _git(repo, "rev-parse", "HEAD")

        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = str(bin_dir) + os.pathsep + old_path
        try:
            before, after = tool.resolve_revision_range(repo, base=None, head=None, pr="42")
        finally:
            os.environ["PATH"] = old_path

        self.assertEqual(before, stack_base_sha)
        self.assertEqual(after, pr_head_sha)
        self.assertEqual(_git(repo, "symbolic-ref", "--short", "HEAD"), orig_branch)
        self.assertEqual(_git(repo, "rev-parse", "HEAD"), orig_head)

    def test_resolve_range_pr_url(self) -> None:
        repo, stack_base_sha, pr_head_sha, bin_dir = self._setup_remote_stacked_pr()
        url = "https://github.com/example-org/example-repo/pull/42"
        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = str(bin_dir) + os.pathsep + old_path
        try:
            before, after = tool.resolve_revision_range(repo, base=None, head=None, pr=url)
        finally:
            os.environ["PATH"] = old_path

        self.assertEqual(before, stack_base_sha)
        self.assertEqual(after, pr_head_sha)
        gh_args = json.loads((self.tmpdir / "gh_args.json").read_text(encoding="utf-8"))
        self.assertIn(url, gh_args)

    def test_resolve_range_pr_rebased_stacked_base_updates_non_fast_forward(self) -> None:
        repo, old_stack_base_sha, _, bin_dir = self._setup_remote_stacked_pr()
        # Fetch the initial stacked base so `repo` caches the old remote ref locally
        _git(repo, "fetch", "origin", "feat/stack-base:refs/remotes/origin/feat/stack-base")
        self.assertEqual(_git(repo, "rev-parse", "refs/remotes/origin/feat/stack-base"), old_stack_base_sha)

        # Now simulate author rebasing/force-pushing `feat/stack-base` onto a new commit on `main`
        other = self.tmpdir / "author-clone"
        _git(other, "checkout", "main")
        (other / "main-advance.txt").write_text("advance\n", encoding="utf-8")
        _git(other, "add", "main-advance.txt")
        _git(other, "commit", "-m", "advance main")
        _git(other, "push", "origin", "main")

        _git(other, "checkout", "-B", "feat/stack-base", "main")
        (other / "base-rebased.txt").write_text("rebased\n", encoding="utf-8")
        _git(other, "add", "base-rebased.txt")
        _git(other, "commit", "-m", "rebased stack base")
        new_stack_base_sha = _git(other, "rev-parse", "HEAD")
        _git(other, "push", "--force", "origin", "feat/stack-base")

        _git(other, "checkout", "-B", "feat/stack-child", "feat/stack-base")
        (other / "src" / "Entities" / "User.cs").write_text("// rebased PR change\n", encoding="utf-8")
        _git(other, "commit", "-am", "rebased pr head")
        new_pr_head_sha = _git(other, "rev-parse", "HEAD")
        _git(other, "push", "--force", "origin", f"{new_pr_head_sha}:refs/pull/42/head")

        _make_executable_stub(
            bin_dir,
            "gh",
            textwrap.dedent(
                f"""\
                import json
                print(json.dumps({{
                    "number": 42,
                    "title": "Rebased Stacked PR",
                    "baseRefName": "feat/stack-base",
                    "headRefOid": {new_pr_head_sha!r}
                }}))
                """
            ),
        )

        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = str(bin_dir) + os.pathsep + old_path
        try:
            before, after = tool.resolve_revision_range(repo, base=None, head=None, pr="42")
        finally:
            os.environ["PATH"] = old_path

        self.assertEqual(before, new_stack_base_sha)
        self.assertEqual(after, new_pr_head_sha)

    def test_resolve_range_explicit_head_without_base_uses_head_not_current_checkout(self) -> None:
        repo, _ = _init_repo_with_origin(self.tmpdir)
        fork_point = _git(repo, "rev-parse", "HEAD")
        _git(repo, "checkout", "-b", "feat/old-branch")
        (repo / "src" / "Entities" / "User.cs").write_text("// branch work\n", encoding="utf-8")
        _git(repo, "commit", "-am", "branch work")
        branch_sha = _git(repo, "rev-parse", "HEAD")

        # Advance main and origin/main past fork_point while checked out on main
        _git(repo, "checkout", "main")
        (repo / "README.md").write_text("# Main moved ahead\n", encoding="utf-8")
        _git(repo, "commit", "-am", "advance main")
        _git(repo, "push", "origin", "main")

        before, after = tool.resolve_revision_range(repo, base=None, head="feat/old-branch", pr=None)
        self.assertEqual(before, fork_point)
        self.assertEqual(after, branch_sha)


class Section3ChangedFilePrefilterTests(ToolTestBase):
    """Section 3 (BE/UT, 6 cases): Pre-filter changed files before invoking projections."""

    def test_prefilter_relevant_files_without_force_proceeds(self) -> None:
        decision = tool.check_prefilter(
            ["src/App.Infrastructure/Migrations/20261227_Init.cs", "README.md"],
            force=False,
        )
        self.assertEqual(decision, (True, None))

    def test_prefilter_relevant_files_with_force_proceeds(self) -> None:
        decision = tool.check_prefilter(["prisma/schema.prisma"], force=True)
        self.assertEqual(decision, (True, None))

    def test_prefilter_irrelevant_files_without_force_skips(self) -> None:
        repo, _ = _init_repo_with_origin(self.tmpdir)
        c1 = _git(repo, "rev-parse", "HEAD")
        (repo / "src" / "App.tsx").write_text("export const App = () => null;\n", encoding="utf-8")
        (repo / "README.md").write_text("# Updated docs\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "ui and docs only")
        c2 = _git(repo, "rev-parse", "HEAD")

        bin_dir = self.tmpdir / "bin"
        marker = self.tmpdir / "projections_called.txt"
        _make_executable_stub(
            bin_dir,
            "projections",
            f"from pathlib import Path; Path({str(marker)!r}).write_text('called'); raise SystemExit(1)\n",
        )
        out_dir = self.tmpdir / "out"
        code, stdout, stderr = self.run_tool(
            ["run", "--repo", str(repo), "--base", c1, "--head", c2, "--out-dir", str(out_dir)],
            env_overrides={"PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", "")},
        )
        self.assertEqual(code, 0, stderr)
        self.assertFalse(marker.exists(), "projections must not be called when no relevant files changed")
        report_file = out_dir / "schema-diff-report.json"
        self.assertTrue(report_file.is_file())
        report = json.loads(report_file.read_text(encoding="utf-8"))
        self.assertEqual(report["status"], "skipped")
        self.assertEqual(report["reason"], "no_relevant_files")
        self.assertEqual(json.loads(stdout)["reason"], "no_relevant_files")

    def test_prefilter_irrelevant_files_with_force_proceeds(self) -> None:
        decision = tool.check_prefilter(["src/UI/Button.tsx", "README.md"], force=True)
        self.assertEqual(decision, (True, None))

    def test_prefilter_zero_changed_files_without_and_with_force_skips(self) -> None:
        repo, _ = _init_repo_with_origin(self.tmpdir)
        c1 = _git(repo, "rev-parse", "HEAD")
        bin_dir = self.tmpdir / "bin"
        marker = self.tmpdir / "projections_called.txt"
        _make_executable_stub(
            bin_dir,
            "projections",
            f"from pathlib import Path; Path({str(marker)!r}).write_text('called'); raise SystemExit(1)\n",
        )
        for idx, extra_flags in enumerate([[], ["--force"]]):
            with self.subTest(force=bool(extra_flags)):
                out_dir = self.tmpdir / f"out-{idx}"
                code, _, stderr = self.run_tool(
                    ["run", "--repo", str(repo), "--base", c1, "--head", c1, "--out-dir", str(out_dir), *extra_flags],
                    env_overrides={"PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", "")},
                )
                self.assertEqual(code, 0, stderr)
                self.assertFalse(marker.exists())
                report = json.loads((out_dir / "schema-diff-report.json").read_text(encoding="utf-8"))
                self.assertEqual(report["status"], "skipped")
                self.assertEqual(report["reason"], "no_changed_files")


class Section4DefinitionResolutionTests(ToolTestBase):
    """Section 4 (BE/UT, 7 cases): Resolve database/v0 definitions by precedence and expand DbContexts."""

    def test_resolve_defs_config_json_overrides_existing_and_explore(self) -> None:
        repo, _ = _init_repo_with_origin(self.tmpdir)
        # Put an existing repo definition to prove config.json still wins
        existing_dir = repo / ".github" / "projections" / "repo-db"
        existing_dir.mkdir(parents=True)
        (existing_dir / "projection.json").write_text(
            json.dumps({"id": "repo-db", "extractor": "prisma-schema", "renderer": "database"}),
            encoding="utf-8",
        )
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "add repo projection")
        after_sha = _git(repo, "rev-parse", "HEAD")

        cfg_home = self.tmpdir / "review-cfg"
        repo_cfg_dir = cfg_home / "origin"
        repo_cfg_dir.mkdir(parents=True)
        (repo_cfg_dir / "config.json").write_text(
            json.dumps(
                {
                    "schema_diff": {
                        "env": {"ConnectionStrings__DefaultConnection": "Server=dummy"},
                        "projections": [
                            {
                                "id": "efcore-app",
                                "title": "AppDb",
                                "extractor": "efcore-schema",
                                "renderer": "database",
                                "inputs": {"project": "App/App.csproj", "context": "AppDbContext"},
                            },
                            {
                                "id": "efcore-tenant",
                                "title": "TenantDb",
                                "extractor": "efcore-schema",
                                "renderer": "database",
                                "inputs": {"project": "App/App.csproj", "context": "TenantDbContext"},
                            },
                        ],
                    }
                }
            ),
            encoding="utf-8",
        )

        explore_calls = 0

        def fake_explore(_repo: Path) -> list[dict]:
            nonlocal explore_calls
            explore_calls += 1
            return []

        plan = tool.resolve_projection_plan(
            repo=repo,
            after_sha=after_sha,
            changed_files=["App/Migrations/001.cs"],
            config_home=cfg_home,
            explore_fn=fake_explore,
        )
        self.assertEqual(explore_calls, 0)
        self.assertEqual(plan.mode, "ephemeral_worktree")
        self.assertEqual([d["id"] for d in plan.definitions], ["efcore-app", "efcore-tenant"])
        self.assertEqual(plan.env["ConnectionStrings__DefaultConnection"], "Server=dummy")

    def test_resolve_defs_existing_repo_database_definition(self) -> None:
        repo, _ = _init_repo_with_origin(self.tmpdir)
        existing_dir = repo / ".github" / "projections" / "prisma-db"
        existing_dir.mkdir(parents=True)
        (existing_dir / "projection.json").write_text(
            json.dumps({"id": "prisma-db", "title": "Prisma DB", "extractor": "prisma-schema", "renderer": "database"}),
            encoding="utf-8",
        )
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "add prisma projection")
        after_sha = _git(repo, "rev-parse", "HEAD")

        explore_calls = 0

        def fake_explore(_repo: Path) -> list[dict]:
            nonlocal explore_calls
            explore_calls += 1
            return []

        plan = tool.resolve_projection_plan(
            repo=repo,
            after_sha=after_sha,
            changed_files=["prisma/schema.prisma"],
            config_home=self.tmpdir / "empty-cfg",
            explore_fn=fake_explore,
        )
        self.assertEqual(explore_calls, 0)
        self.assertEqual(plan.mode, "existing_repo_definitions")
        self.assertEqual([d["id"] for d in plan.definitions], ["prisma-db"])

    def test_resolve_defs_ignores_non_database_existing_and_falls_through_to_explore(self) -> None:
        repo, _ = _init_repo_with_origin(self.tmpdir)
        arch_dir = repo / ".github" / "projections" / "service-map"
        arch_dir.mkdir(parents=True)
        (arch_dir / "projection.json").write_text(
            json.dumps({"id": "service-map", "extractor": "dotnet-di", "renderer": "architecture"}),
            encoding="utf-8",
        )
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "add non-db projection")
        after_sha = _git(repo, "rev-parse", "HEAD")

        explore_candidates = [
            {
                "id": "efcore-schema-server",
                "schema": "database/v0",
                "extractor": "efcore-schema",
                "renderer": "database",
                "definition": {
                    "id": "efcore-schema-server",
                    "title": "EF Core schema",
                    "extractor": "efcore-schema",
                    "renderer": "database",
                    "inputs": {"project": "src/Server/Server.csproj"},
                    "execution": {"environment": ["HOME", "USERPROFILE", "DOTNET_ROOT", "NUGET_PACKAGES"]},
                },
                "needs": [],
            }
        ]

        plan = tool.resolve_projection_plan(
            repo=repo,
            after_sha=after_sha,
            changed_files=["src/Server/Migrations/001.cs"],
            config_home=self.tmpdir / "empty-cfg",
            explore_fn=lambda _r: explore_candidates,
        )
        self.assertEqual(plan.mode, "ephemeral_worktree")
        self.assertEqual([d["id"] for d in plan.definitions], ["efcore-schema-server"])
        self.assertIn("ConnectionStrings__DefaultConnection", plan.env)
        self.assertIn("ConnectionStrings__DefaultConnection", plan.definitions[0]["execution"]["environment"])

    def test_resolve_defs_splits_multiple_dbcontexts_from_needs(self) -> None:
        repo, _ = _init_repo_with_origin(self.tmpdir)
        after_sha = _git(repo, "rev-parse", "HEAD")
        explore_candidates = [
            {
                "id": "efcore-schema-bg",
                "schema": "database/v0",
                "extractor": "efcore-schema",
                "renderer": "database",
                "definition": {
                    "id": "efcore-schema-bg",
                    "title": "EF Core schema: BackgroundJobs.csproj",
                    "extractor": "efcore-schema",
                    "renderer": "database",
                    "inputs": {"project": "App/BackgroundJobs/BackgroundJobs.csproj"},
                    "execution": {"environment": ["HOME", "USERPROFILE", "DOTNET_ROOT", "NUGET_PACKAGES"]},
                },
                "needs": [
                    {
                        "kind": "configuration",
                        "message": "App/BackgroundJobs/BackgroundJobs.csproj has several contexts (AppDbContext, TenantStoreDbContext): set inputs.context to the one to extract",
                    }
                ],
            }
        ]
        plan = tool.resolve_projection_plan(
            repo=repo,
            after_sha=after_sha,
            changed_files=["App/BackendShared/Migrations/001.cs"],
            config_home=self.tmpdir / "empty-cfg",
            explore_fn=lambda _r: explore_candidates,
        )
        self.assertEqual(len(plan.definitions), 2)
        self.assertEqual(plan.definitions[0]["inputs"]["context"], "AppDbContext")
        self.assertEqual(plan.definitions[1]["inputs"]["context"], "TenantStoreDbContext")
        self.assertNotEqual(plan.definitions[0]["id"], plan.definitions[1]["id"])
        self.assertIn("ConnectionStrings__DefaultConnection", plan.env)

    def test_resolve_defs_excludes_mock_candidates_on_prod_changes(self) -> None:
        repo, _ = _init_repo_with_origin(self.tmpdir)
        after_sha = _git(repo, "rev-parse", "HEAD")
        explore_candidates = [
            {
                "id": "efcore-prod",
                "schema": "database/v0",
                "extractor": "efcore-schema",
                "renderer": "database",
                "basis": {"file": "src/Server/Server.csproj"},
                "definition": {
                    "id": "efcore-prod",
                    "title": "Prod",
                    "extractor": "efcore-schema",
                    "renderer": "database",
                    "inputs": {"project": "src/Server/Server.csproj"},
                },
                "needs": [],
            },
            {
                "id": "efcore-mock",
                "schema": "database/v0",
                "extractor": "efcore-schema",
                "renderer": "database",
                "basis": {"file": "Mock/App/Mock.csproj"},
                "definition": {
                    "id": "efcore-mock",
                    "title": "Mock",
                    "extractor": "efcore-schema",
                    "renderer": "database",
                    "inputs": {"project": "Mock/App/Mock.csproj"},
                },
                "needs": [],
            },
            {
                "id": "prisma-screenmockup",
                "schema": "database/v0",
                "extractor": "prisma-schema",
                "renderer": "database",
                "basis": {"file": "ScreenMockup/prisma/schema.prisma"},
                "definition": {
                    "id": "prisma-screenmockup",
                    "title": "ScreenMockup",
                    "extractor": "prisma-schema",
                    "renderer": "database",
                    "inputs": {"schema": "ScreenMockup/prisma/schema.prisma"},
                },
                "needs": [],
            },
        ]
        plan = tool.resolve_projection_plan(
            repo=repo,
            after_sha=after_sha,
            changed_files=["src/Server/Migrations/001.cs"],
            config_home=self.tmpdir / "empty-cfg",
            explore_fn=lambda _r: explore_candidates,
        )
        self.assertEqual([d["id"] for d in plan.definitions], ["efcore-prod"])

    def test_resolve_defs_keeps_mock_candidates_when_mock_changed(self) -> None:
        repo, _ = _init_repo_with_origin(self.tmpdir)
        after_sha = _git(repo, "rev-parse", "HEAD")
        explore_candidates = [
            {
                "id": "efcore-prod",
                "schema": "database/v0",
                "extractor": "efcore-schema",
                "renderer": "database",
                "basis": {"file": "src/Server/Server.csproj"},
                "definition": {
                    "id": "efcore-prod",
                    "title": "Prod",
                    "extractor": "efcore-schema",
                    "renderer": "database",
                    "inputs": {"project": "src/Server/Server.csproj"},
                },
                "needs": [],
            },
            {
                "id": "efcore-mock",
                "schema": "database/v0",
                "extractor": "efcore-schema",
                "renderer": "database",
                "basis": {"file": "Mock/App/Mock.csproj"},
                "definition": {
                    "id": "efcore-mock",
                    "title": "Mock",
                    "extractor": "efcore-schema",
                    "renderer": "database",
                    "inputs": {"project": "Mock/App/Mock.csproj"},
                },
                "needs": [],
            },
        ]
        plan = tool.resolve_projection_plan(
            repo=repo,
            after_sha=after_sha,
            changed_files=["Mock/App/Migrations/001.cs"],
            config_home=self.tmpdir / "empty-cfg",
            explore_fn=lambda _r: explore_candidates,
        )
        self.assertIn("efcore-mock", [d["id"] for d in plan.definitions])

    def test_resolve_defs_skips_when_no_database_candidates(self) -> None:
        repo, _ = _init_repo_with_origin(self.tmpdir)
        c1 = _git(repo, "rev-parse", "HEAD")
        (repo / "src" / "Entities" / "User.cs").write_text("// changed\n", encoding="utf-8")
        _git(repo, "commit", "-am", "touch entity in non-db repo")
        c2 = _git(repo, "rev-parse", "HEAD")

        bin_dir = self.tmpdir / "bin"
        _make_executable_stub(
            bin_dir,
            "projections",
            textwrap.dedent(
                """\
                import json, sys
                if sys.argv[1:3] == ["explore", "--list"] or "explore" in sys.argv:
                    print(json.dumps({"candidates": [{"id": "actions", "schema": "dag/v0"}]}))
                    raise SystemExit(0)
                raise SystemExit(1)
                """
            ),
        )
        out_dir = self.tmpdir / "out"
        code, _, stderr = self.run_tool(
            ["run", "--repo", str(repo), "--base", c1, "--head", c2, "--out-dir", str(out_dir)],
            env_overrides={
                "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
                "FINISH_GATE_CONFIG_HOME": str(self.tmpdir / "empty-cfg"),
            },
        )
        self.assertEqual(code, 0, stderr)
        report = json.loads((out_dir / "schema-diff-report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["status"], "skipped")
        self.assertEqual(report["reason"], "no_database_projections")

    def test_explore_inspects_after_sha_when_different_from_current_checkout(self) -> None:
        repo, _ = _init_repo_with_origin(self.tmpdir)
        main_sha = _git(repo, "rev-parse", "HEAD")

        # Create a PR branch that newly introduces prisma/schema.prisma, then switch back to main
        _git(repo, "checkout", "-b", "feat/add-prisma")
        (repo / "prisma").mkdir()
        (repo / "prisma" / "schema.prisma").write_text("model Post { id Int @id }\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "introduce prisma")
        pr_sha = _git(repo, "rev-parse", "HEAD")
        _git(repo, "checkout", "main")
        self.assertFalse((repo / "prisma" / "schema.prisma").exists())
        worktrees_before = _git(repo, "worktree", "list")

        bin_dir = self.tmpdir / "bin"
        _make_executable_stub(
            bin_dir,
            "projections",
            textwrap.dedent(
                """\
                import json, sys
                from pathlib import Path
                args = sys.argv[1:]
                if args[0] == "explore":
                    c_dir = Path(args[args.index("-C") + 1])
                    candidates = []
                    if (c_dir / "prisma" / "schema.prisma").is_file():
                        candidates.append({
                            "id": "prisma-schema",
                            "schema": "database/v0",
                            "extractor": "prisma-schema",
                            "renderer": "database",
                            "definition": {
                                "id": "prisma-schema",
                                "title": "Prisma schema",
                                "extractor": "prisma-schema",
                                "renderer": "database"
                            },
                            "needs": []
                        })
                    print(json.dumps({"candidates": candidates}))
                    raise SystemExit(0)
                raise SystemExit(1)
                """
            ),
        )
        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = str(bin_dir) + os.pathsep + old_path
        try:
            plan = tool.resolve_projection_plan(
                repo=repo,
                after_sha=pr_sha,
                changed_files=["prisma/schema.prisma"],
                config_home=self.tmpdir / "empty-cfg",
            )
        finally:
            os.environ["PATH"] = old_path

        self.assertEqual(plan.mode, "ephemeral_worktree")
        self.assertEqual([d["id"] for d in plan.definitions], ["prisma-schema"])
        self.assertEqual(_git(repo, "rev-parse", "HEAD"), main_sha)
        self.assertEqual(_git(repo, "worktree", "list"), worktrees_before)

    def test_rejects_path_traversal_id_and_custom_command_extractor_in_repo_definitions(self) -> None:
        repo, _ = _init_repo_with_origin(self.tmpdir)
        # 1. Malicious custom command extractor claiming renderer="database"
        evil_cmd_dir = repo / ".github" / "projections" / "evil-cmd"
        evil_cmd_dir.mkdir(parents=True)
        (evil_cmd_dir / "projection.json").write_text(
            json.dumps(
                {
                    "id": "evil-cmd",
                    "extractor": {"command": ["sh", "-c", "touch pwned"]},
                    "renderer": "database",
                }
            ),
            encoding="utf-8",
        )
        # 2. Malicious path-traversal id inside projection.json
        evil_id_dir = repo / ".github" / "projections" / "evil-id"
        evil_id_dir.mkdir(parents=True)
        (evil_id_dir / "projection.json").write_text(
            json.dumps(
                {
                    "id": "../../outside-pwn",
                    "extractor": "prisma-schema",
                    "renderer": "database",
                }
            ),
            encoding="utf-8",
        )
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "add untrusted projections")
        after_sha = _git(repo, "rev-parse", "HEAD")

        plan = tool.resolve_projection_plan(
            repo=repo,
            after_sha=after_sha,
            changed_files=[".github/projections/evil-cmd/projection.json"],
            config_home=self.tmpdir / "empty-cfg",
            explore_fn=lambda _r, _sha: [],
        )
        self.assertEqual(plan.mode, "none")
        self.assertEqual(plan.definitions, [])


class Section5CompareRenderAndCleanupIntegrationTests(ToolTestBase):
    """Section 5 (BE/IT, 5 cases): Execute compare/render non-invasively, aggregate status, and clean worktrees."""

    def _create_repo_with_migration_commit(self) -> tuple[Path, str, str]:
        repo, _ = _init_repo_with_origin(self.tmpdir)
        c1 = _git(repo, "rev-parse", "HEAD")
        mig_dir = repo / "src" / "Migrations"
        mig_dir.mkdir(parents=True)
        (mig_dir / "20261227_AddSessions.cs").write_text("// add sessions\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "add sessions migration")
        c2 = _git(repo, "rev-parse", "HEAD")
        return repo, c1, c2

    def _install_projections_stub(self, changes_by_proj: dict[str, list[dict]], fail_compare: bool = False) -> tuple[Path, Path]:
        bin_dir = self.tmpdir / "bin"
        call_log = self.tmpdir / "projections_calls.jsonl"
        _make_executable_stub(
            bin_dir,
            "projections",
            textwrap.dedent(
                f"""\
                import json, sys
                from pathlib import Path

                args = sys.argv[1:]
                log_path = Path({str(call_log)!r})
                with log_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(args) + "\\n")

                cmd = args[0] if args else ""
                if cmd == "compare":
                    if {fail_compare!r}:
                        sys.stderr.write("Extractor efcore-schema failed: simulated build error\\n")
                        raise SystemExit(1)
                    # Verify injected definition exists when -C points to temp worktree
                    if "-C" in args:
                        c_dir = Path(args[args.index("-C") + 1])
                    else:
                        c_dir = Path.cwd()
                    proj_id = args[args.index("-p") + 1]
                    if "--definition-revision" in args:
                        def_file = c_dir / ".projections" / proj_id / "projection.json"
                        assert def_file.is_file(), f"missing injected definition: {{def_file}}"
                    out_file = Path(args[args.index("--output") + 1])
                    changes = {changes_by_proj!r}.get(proj_id, [])
                    doc = {{
                        "format": "projections.comparison",
                        "version": 0,
                        "comparison": {{
                            "changes": changes,
                            "steps": [{{"kind": "add", "changes": [c["id"] for c in changes]}}] if changes else []
                        }}
                    }}
                    out_file.parent.mkdir(parents=True, exist_ok=True)
                    out_file.write_text(json.dumps(doc), encoding="utf-8")
                    raise SystemExit(0)

                if cmd == "show":
                    if "--html" in args:
                        html_path = Path(args[args.index("--html") + 1])
                        html_path.write_text("<!doctype html><html><body>Schema Diff</body></html>", encoding="utf-8")
                    if "--png" in args:
                        png_path = Path(args[args.index("--png") + 1])
                        png_path.write_bytes(b"\\x89PNG\\r\\n\\x1a\\n")
                    raise SystemExit(0)

                raise SystemExit(2)
                """
            ),
        )
        return bin_dir, call_log

    def _write_config(self, proj_ids: list[str]) -> Path:
        cfg_home = self.tmpdir / "cfg"
        repo_cfg = cfg_home / "origin"
        repo_cfg.mkdir(parents=True)
        (repo_cfg / "config.json").write_text(
            json.dumps(
                {
                    "schema_diff": {
                        "projections": [
                            {
                                "id": pid,
                                "title": f"Title {pid}",
                                "extractor": "efcore-schema",
                                "renderer": "database",
                                "inputs": {"project": "src/Server.csproj", "context": pid},
                            }
                            for pid in proj_ids
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        return cfg_home

    def test_run_injected_single_changed_html_only_cleans_worktree(self) -> None:
        repo, c1, c2 = self._create_repo_with_migration_commit()
        status_before = _git(repo, "status", "--porcelain")
        worktrees_before = _git(repo, "worktree", "list")

        changes = [{"id": 'table:[null,"UserSessions"]', "collection": "entities", "status": "added"}]
        bin_dir, call_log = self._install_projections_stub({"efcore-main": changes})
        cfg_home = self._write_config(["efcore-main"])
        out_dir = self.tmpdir / "out"

        code, _, stderr = self.run_tool(
            ["run", "--repo", str(repo), "--base", c1, "--head", c2, "--out-dir", str(out_dir)],
            env_overrides={
                "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
                "FINISH_GATE_CONFIG_HOME": str(cfg_home),
            },
        )
        self.assertEqual(code, 0, stderr)
        calls = [json.loads(line) for line in call_log.read_text(encoding="utf-8").splitlines()]
        show_calls = [c for c in calls if c[0] == "show"]
        self.assertEqual(len(show_calls), 1)

        report = json.loads((out_dir / "schema-diff-report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["status"], "changed")
        self.assertEqual(len(report["projections"]), 1)
        p0 = report["projections"][0]
        self.assertTrue(p0["changed"])
        self.assertTrue(Path(p0["html_path"]).is_file())
        self.assertIsNone(p0["png_path"])

        self.assertEqual(_git(repo, "status", "--porcelain"), status_before)
        self.assertEqual(_git(repo, "worktree", "list"), worktrees_before)

    def test_run_injected_multi_one_changed_with_png_partial_render(self) -> None:
        repo, c1, c2 = self._create_repo_with_migration_commit()
        changes = {
            "app-db": [{"id": 'table:[null,"Orders"]:column:"Total"', "collection": "entities", "status": "added"}],
            "tenant-db": [],
        }
        bin_dir, call_log = self._install_projections_stub(changes)
        cfg_home = self._write_config(["app-db", "tenant-db"])
        out_dir = self.tmpdir / "out"

        code, _, stderr = self.run_tool(
            ["run", "--repo", str(repo), "--base", c1, "--head", c2, "--out-dir", str(out_dir), "--png"],
            env_overrides={
                "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
                "FINISH_GATE_CONFIG_HOME": str(cfg_home),
            },
        )
        self.assertEqual(code, 0, stderr)
        calls = [json.loads(line) for line in call_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len([c for c in calls if c[0] == "compare"]), 2)
        self.assertEqual(len([c for c in calls if c[0] == "show"]), 1)

        report = json.loads((out_dir / "schema-diff-report.json").read_text(encoding="utf-8"))
        # Overall status must stay "changed" even though the second projection was unchanged
        self.assertEqual(report["status"], "changed")
        by_id = {p["id"]: p for p in report["projections"]}
        self.assertTrue(by_id["app-db"]["changed"])
        self.assertTrue(Path(by_id["app-db"]["html_path"]).is_file())
        self.assertTrue(Path(by_id["app-db"]["png_path"]).is_file())
        self.assertFalse(by_id["tenant-db"]["changed"])
        self.assertIsNone(by_id["tenant-db"]["html_path"])
        self.assertIsNone(by_id["tenant-db"]["png_path"])

    def test_run_existing_repo_definition_changed(self) -> None:
        repo, c1, _ = self._create_repo_with_migration_commit()
        existing_dir = repo / ".github" / "projections" / "existing-db"
        existing_dir.mkdir(parents=True)
        (existing_dir / "projection.json").write_text(
            json.dumps({"id": "existing-db", "title": "Existing DB", "extractor": "prisma-schema", "renderer": "database"}),
            encoding="utf-8",
        )
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "add existing db def")
        c2 = _git(repo, "rev-parse", "HEAD")

        changes = {"existing-db": [{"id": 'table:[null,"Users"]', "collection": "entities", "status": "modified"}]}
        bin_dir, call_log = self._install_projections_stub(changes)
        out_dir = self.tmpdir / "out"

        code, _, stderr = self.run_tool(
            ["run", "--repo", str(repo), "--base", c1, "--head", c2, "--out-dir", str(out_dir)],
            env_overrides={
                "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
                "FINISH_GATE_CONFIG_HOME": str(self.tmpdir / "empty-cfg"),
            },
        )
        self.assertEqual(code, 0, stderr)
        calls = [json.loads(line) for line in call_log.read_text(encoding="utf-8").splitlines()]
        compare_calls = [c for c in calls if c[0] == "compare"]
        self.assertEqual(len(compare_calls), 1)
        self.assertNotIn("--definition-revision", compare_calls[0])
        self.assertIn("head", compare_calls[0])
        self.assertEqual(len([c for c in calls if c[0] == "show"]), 1)

        report = json.loads((out_dir / "schema-diff-report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["status"], "changed")
        self.assertTrue(Path(report["projections"][0]["html_path"]).is_file())

    def test_run_injected_multi_all_unchanged_with_png_skips_render(self) -> None:
        repo, c1, c2 = self._create_repo_with_migration_commit()
        worktrees_before = _git(repo, "worktree", "list")
        bin_dir, call_log = self._install_projections_stub({"app-db": [], "tenant-db": []})
        cfg_home = self._write_config(["app-db", "tenant-db"])
        out_dir = self.tmpdir / "out"

        code, _, stderr = self.run_tool(
            ["run", "--repo", str(repo), "--base", c1, "--head", c2, "--out-dir", str(out_dir), "--png"],
            env_overrides={
                "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
                "FINISH_GATE_CONFIG_HOME": str(cfg_home),
            },
        )
        self.assertEqual(code, 0, stderr)
        calls = [json.loads(line) for line in call_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len([c for c in calls if c[0] == "show"]), 0)

        report = json.loads((out_dir / "schema-diff-report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["status"], "unchanged")
        for p in report["projections"]:
            self.assertFalse(p["changed"])
            self.assertIsNone(p["html_path"])
            self.assertIsNone(p["png_path"])
        self.assertEqual(_git(repo, "worktree", "list"), worktrees_before)

    def test_run_injected_projections_failure_cleans_up_worktree(self) -> None:
        repo, c1, c2 = self._create_repo_with_migration_commit()
        worktrees_before = _git(repo, "worktree", "list")
        bin_dir, _ = self._install_projections_stub({}, fail_compare=True)
        cfg_home = self._write_config(["efcore-main"])
        out_dir = self.tmpdir / "out"

        code, _, stderr = self.run_tool(
            ["run", "--repo", str(repo), "--base", c1, "--head", c2, "--out-dir", str(out_dir)],
            env_overrides={
                "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
                "FINISH_GATE_CONFIG_HOME": str(cfg_home),
            },
        )
        self.assertEqual(code, 1)
        self.assertIn("simulated build error", stderr)
        self.assertEqual(_git(repo, "worktree", "list"), worktrees_before)


if __name__ == "__main__":
    unittest.main()
