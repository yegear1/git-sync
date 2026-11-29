"""
Unit tests for git-sync core functionality.
"""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

# Add src to sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from git_sync.cli import main
from git_sync.core import (
    classify_commit,
    discover_repos,
    find_push_pending_repos,
    format_bytes_human,
    format_changelog_summary,
    get_lfs_info,
    get_submodules_status,
    get_worktree_info,
    inspect_git_lfs,
    inspect_repo,
    is_branch_protected,
    is_lfs_pointer_file,
    is_shallow_repository,
    match_repo,
    parse_commit_log,
    preflight_push_check,
    prune_repo_worktrees,
    pull_repo,
    push_repo,
    run_git,
    summarize_commit_categories,
    unshallow_submodule,
    update_submodules,
)
from git_sync.ui.dashboard import InteractiveDashboard


def _setup_isolated_temp_root(case: unittest.TestCase) -> Path:
    """Create a hermetic temp workspace and isolate HOME/XDG/GIT_SYNC_* from host config."""
    temp_dir = tempfile.TemporaryDirectory()
    case.addCleanup(temp_dir.cleanup)
    env_dir = tempfile.TemporaryDirectory()
    case.addCleanup(env_dir.cleanup)
    env_base = Path(env_dir.name)
    isolated_home = env_base / "home"
    isolated_xdg = env_base / "xdg"
    isolated_home.mkdir(parents=True, exist_ok=True)
    isolated_xdg.mkdir(parents=True, exist_ok=True)
    env_overrides = {
        "HOME": str(isolated_home),
        "XDG_CONFIG_HOME": str(isolated_xdg),
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    for key in list(os.environ.keys()):
        if key.startswith("GIT_SYNC_"):
            env_overrides[key] = ""
    env_patch = patch.dict(os.environ, env_overrides, clear=False)
    env_patch.start()
    case.addCleanup(env_patch.stop)
    return Path(temp_dir.name)


class TestGitSyncCore(unittest.TestCase):

    def setUp(self):
        self.root = _setup_isolated_temp_root(self)

    def _init_repo(self, path: Path) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        run_git(str(path), ["init", "-b", "main"])
        run_git(str(path), ["config", "user.email", "test@example.com"])
        run_git(str(path), ["config", "user.name", "Test User"])
        return path

    def _init_bare_remote(self, path: Path) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        run_git(str(path), ["init", "--bare", "-b", "main"])
        return path

    def test_discover_repos_empty(self):
        repos = discover_repos(str(self.root))
        self.assertEqual(repos, [])

    def test_discover_repos_with_git(self):
        # Create 2 fake repos
        repo1 = self.root / "org" / "repo1"
        (repo1 / ".git").mkdir(parents=True)

        repo2 = self.root / "repo2"
        (repo2 / ".git").mkdir(parents=True)

        # Create ignored dirs
        (self.root / "node_modules" / "sub" / ".git").mkdir(parents=True)
        (self.root / ".venv" / ".git").mkdir(parents=True)

        discovered = discover_repos(str(self.root))
        expected = [str(repo2.resolve()), str(repo1.resolve())]
        self.assertEqual(sorted(discovered), sorted(expected))

    def test_match_repo(self):
        root = "/workspace/repos"
        all_repos = [
            f"{root}/group-a/template-agent",
            f"{root}/group-a/hydra-proxy",
            f"{root}/group-b/taskctl",
        ]

        # Exact match
        self.assertEqual(
            match_repo(f"{root}/group-b/taskctl", all_repos, root),
            f"{root}/group-b/taskctl",
        )

        # Relative path match
        self.assertEqual(
            match_repo("group-a/hydra-proxy", all_repos, root),
            f"{root}/group-a/hydra-proxy",
        )

        # Basename match
        self.assertEqual(
            match_repo("template-agent", all_repos, root),
            f"{root}/group-a/template-agent",
        )

        # Non-existent
        self.assertIsNone(match_repo("non-existent-repo", all_repos, root))

    def test_run_git_timeout_handling(self):
        res = run_git(str(self.root), ["--version"], timeout=5)
        self.assertEqual(res.returncode, 0)
        self.assertIn("git version", res.stdout)

    def test_push_repo_no_remote(self):
        repo = self._init_repo(self.root / "no_remote_repo")
        res = push_repo(str(repo))
        self.assertFalse(res["success"])
        self.assertIn("No remote configured", res["stderr"])

    def test_push_repo_dry_run_and_real_push(self):
        bare_remote = self._init_bare_remote(self.root / "remote.git")
        local_repo = self._init_repo(self.root / "local_repo")

        # Initial commit & push
        (local_repo / "README.md").write_text("# Test Repo\n")
        run_git(str(local_repo), ["add", "README.md"])
        run_git(str(local_repo), ["commit", "-m", "Initial commit"])
        run_git(str(local_repo), ["remote", "add", "origin", str(bare_remote)])
        run_git(str(local_repo), ["push", "-u", "origin", "main"])

        # Second commit (unpushed)
        (local_repo / "file.txt").write_text("Pending push\n")
        run_git(str(local_repo), ["add", "file.txt"])
        run_git(str(local_repo), ["commit", "-m", "Second commit"])

        # Verify ahead detection
        info = inspect_repo(str(local_repo), str(self.root), do_fetch=False)
        self.assertEqual(info["ahead"], 1)
        self.assertEqual(info["status"], "PUSH_PENDING")

        # Dry-run push
        res_dry = push_repo(str(local_repo), dry_run=True)
        self.assertTrue(res_dry["success"])
        self.assertTrue(res_dry["dry_run"])
        self.assertEqual(res_dry["ahead"], 1)

        # Confirm remote has not received second commit yet
        p_count = run_git(str(bare_remote), ["rev-list", "--count", "main"])
        self.assertEqual(p_count.stdout.strip(), "1")

        # Real push
        res_real = push_repo(str(local_repo), dry_run=False)
        self.assertTrue(res_real["success"])
        self.assertFalse(res_real["dry_run"])

        # Confirm remote has received second commit
        p_count_after = run_git(str(bare_remote), ["rev-list", "--count", "main"])
        self.assertEqual(p_count_after.stdout.strip(), "2")

    def test_push_repo_diverged_safety_guard(self):
        bare_remote = self._init_bare_remote(self.root / "remote_diverged.git")

        # Clone A: initial commit
        repo_a = self._init_repo(self.root / "repo_a")
        (repo_a / "README.md").write_text("# Initial\n")
        run_git(str(repo_a), ["add", "README.md"])
        run_git(str(repo_a), ["commit", "-m", "Initial"])
        run_git(str(repo_a), ["remote", "add", "origin", str(bare_remote)])
        run_git(str(repo_a), ["push", "-u", "origin", "main"])

        # Clone B: clone from remote
        repo_b = self._init_repo(self.root / "repo_b")
        run_git(str(repo_b), ["remote", "add", "origin", str(bare_remote)])
        run_git(str(repo_b), ["pull", "origin", "main"])
        run_git(str(repo_b), ["branch", "-u", "origin/main", "main"])

        # Repo A makes commit and pushes
        (repo_a / "file_a.txt").write_text("from A\n")
        run_git(str(repo_a), ["add", "file_a.txt"])
        run_git(str(repo_a), ["commit", "-m", "commit from A"])
        run_git(str(repo_a), ["push", "origin", "main"])

        # Repo B makes independent local commit without pulling
        (repo_b / "file_b.txt").write_text("from B\n")
        run_git(str(repo_b), ["add", "file_b.txt"])
        run_git(str(repo_b), ["commit", "-m", "commit from B"])

        # Fetch remote on Repo B so it knows it is both ahead and behind
        run_git(str(repo_b), ["fetch", "origin"])

        info = inspect_repo(str(repo_b), str(self.root), do_fetch=False)
        self.assertEqual(info["status"], "DIVERGED")
        self.assertEqual(info["ahead"], 1)
        self.assertEqual(info["behind"], 1)

        # Attempt push on diverged repo -> must be rejected by safety guard
        res = push_repo(str(repo_b))
        self.assertFalse(res["success"])
        self.assertIn("diverged", res["stderr"])

    def test_find_push_pending_repos(self):
        bare = self._init_bare_remote(self.root / "bare.git")
        r1 = self._init_repo(self.root / "r1")
        r2 = self._init_repo(self.root / "r2")

        # Initial commits
        (r1 / "f.txt").write_text("r1\n")
        run_git(str(r1), ["add", "f.txt"])
        run_git(str(r1), ["commit", "-m", "init"])
        run_git(str(r1), ["remote", "add", "origin", str(bare)])
        run_git(str(r1), ["push", "-u", "origin", "main"])

        # r1 has pending commit
        (r1 / "f2.txt").write_text("r1 pending\n")
        run_git(str(r1), ["add", "f2.txt"])
        run_git(str(r1), ["commit", "-m", "r1 pending"])

        # r2 is up to date with its remote
        bare2 = self._init_bare_remote(self.root / "bare2.git")
        (r2 / "f.txt").write_text("r2\n")
        run_git(str(r2), ["add", "f.txt"])
        run_git(str(r2), ["commit", "-m", "init"])
        run_git(str(r2), ["remote", "add", "origin", str(bare2)])
        run_git(str(r2), ["push", "-u", "origin", "main"])

        pending = find_push_pending_repos([str(r1), str(r2)], str(self.root), do_fetch=False)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["path"], str(r1))

    def test_discover_repos_worktree_and_submodule_filtering(self):
        main = self._init_repo(self.root / "main")
        (main / "f.txt").write_text("main\n")
        run_git(str(main), ["add", "f.txt"])
        run_git(str(main), ["commit", "-m", "init"])

        # Add linked worktree as sibling
        wt = self.root / "main-wt"
        run_git(str(main), ["worktree", "add", str(wt), "-b", "feature"])

        # Add submodule repo
        sub = self._init_repo(self.root / "sub_source")
        (sub / "s.txt").write_text("sub\n")
        run_git(str(sub), ["add", "s.txt"])
        run_git(str(sub), ["commit", "-m", "sub init"])

        run_git(str(main), ["-c", "protocol.file.allow=always", "submodule", "add", str(sub), "vendor/sub"])
        run_git(str(main), ["commit", "-m", "add submodule"])

        discovered = discover_repos(str(self.root))
        # main, main-wt, and sub_source should be discovered
        # vendor/sub (nested submodule) MUST NOT be discovered as top-level repo
        expected = sorted([str(main.resolve()), str(wt.resolve()), str(sub.resolve())])
        self.assertEqual(discovered, expected)

    def test_inspect_worktree_no_false_dirty_nested(self):
        main = self._init_repo(self.root / "main_nested")
        (main / "f.txt").write_text("main\n")
        run_git(str(main), ["add", "f.txt"])
        run_git(str(main), ["commit", "-m", "init"])

        # Create nested worktree inside main_nested
        nested_wt = main / "worktrees" / "feature-wt"
        run_git(str(main), ["worktree", "add", str(nested_wt), "-b", "nested-feat"])

        info = inspect_repo(str(main), str(self.root), do_fetch=False)
        # Should not be flagged as dirty due to untracked worktrees/ folder
        self.assertFalse(info["is_dirty"])
        self.assertEqual(info["dirty_files"], [])
        self.assertFalse(info["is_worktree"])
        self.assertEqual(len(info["worktrees"]), 2)

    def test_inspect_worktree_remote_inheritance_and_topology(self):
        bare = self._init_bare_remote(self.root / "remote_wt.git")
        main = self._init_repo(self.root / "main_remote")
        (main / "f.txt").write_text("main\n")
        run_git(str(main), ["add", "f.txt"])
        run_git(str(main), ["commit", "-m", "init"])
        run_git(str(main), ["remote", "add", "origin", str(bare)])
        run_git(str(main), ["push", "-u", "origin", "main"])

        # Add linked worktree
        wt = self.root / "wt_remote"
        run_git(str(main), ["worktree", "add", str(wt), "-b", "wt-branch"])

        info_wt = inspect_repo(str(wt), str(self.root), do_fetch=False)
        self.assertTrue(info_wt["is_worktree"])
        self.assertEqual(info_wt["worktree_main_path"], str(main.resolve()))
        self.assertEqual(info_wt["remote_url"], str(bare.resolve()))
        self.assertNotEqual(info_wt["status"], "NO_REMOTE")

    def test_inspect_submodules_status(self):
        sub = self._init_repo(self.root / "sub_pkg")
        (sub / "lib.py").write_text("print('lib')\n")
        run_git(str(sub), ["add", "lib.py"])
        run_git(str(sub), ["commit", "-m", "sub init"])

        parent = self._init_repo(self.root / "parent_pkg")
        (parent / "main.py").write_text("print('main')\n")
        run_git(str(parent), ["add", "main.py"])
        run_git(str(parent), ["commit", "-m", "parent init"])
        run_git(str(parent), ["-c", "protocol.file.allow=always", "submodule", "add", str(sub), "vendor/pkg"])
        run_git(str(parent), ["commit", "-m", "add vendor/pkg"])

        info = inspect_repo(str(parent), str(self.root), do_fetch=False)
        self.assertEqual(len(info["submodules"]), 1)
        sub_info = info["submodules"][0]
        self.assertEqual(sub_info["path"], "vendor/pkg")
        self.assertEqual(sub_info["status"], "UP_TO_DATE")

        # Make commit in sub without committing pointer in parent
        (parent / "vendor" / "pkg" / "lib.py").write_text("print('lib v2')\n")
        run_git(str(parent / "vendor" / "pkg"), ["commit", "-am", "sub update"])

        info_modified = inspect_repo(str(parent), str(self.root), do_fetch=False)
        self.assertEqual(len(info_modified["submodules"]), 1)
        self.assertEqual(info_modified["submodules"][0]["status"], "MODIFIED")

    def test_update_submodules_drift_and_dry_run(self):
        # Non-submodule repo returns clean false
        non_sub = self._init_repo(self.root / "no_sub_pkg")
        res_none = update_submodules(str(non_sub))
        self.assertFalse(res_none["has_submodules"])
        self.assertTrue(res_none["success"])

        # Setup parent and sub
        sub = self._init_repo(self.root / "sub_lib")
        (sub / "code.py").write_text("v1\n")
        run_git(str(sub), ["add", "code.py"])
        run_git(str(sub), ["commit", "-m", "init sub"])

        parent = self._init_repo(self.root / "parent_app")
        (parent / "app.py").write_text("app\n")
        run_git(str(parent), ["add", "app.py"])
        run_git(str(parent), ["commit", "-m", "parent init"])
        run_git(str(parent), ["-c", "protocol.file.allow=always", "submodule", "add", str(sub), "vendor/lib"])
        run_git(str(parent), ["commit", "-m", "add submodule vendor/lib"])

        # 1. Update submodules when already up to date
        res_clean = update_submodules(str(parent))
        self.assertTrue(res_clean["has_submodules"])
        self.assertTrue(res_clean["updated"])
        self.assertTrue(res_clean["success"])
        self.assertEqual(len(res_clean["submodules"]), 1)
        self.assertEqual(res_clean["submodules"][0]["status"], "UP_TO_DATE")

        # 2. Induce drift inside submodule
        (parent / "vendor" / "lib" / "code.py").write_text("v2 modified\n")
        run_git(str(parent / "vendor" / "lib"), ["commit", "-am", "sub drift"])

        # Dry run check
        dry_res = update_submodules(str(parent), dry_run=True)
        self.assertTrue(dry_res["has_submodules"])
        self.assertTrue(dry_res["dry_run"])
        self.assertFalse(dry_res["updated"])
        self.assertEqual(dry_res["drift_count"], 1)

        # Actual update should restore pointer to parent's committed index
        up_res = update_submodules(str(parent), dry_run=False)
        self.assertTrue(up_res["success"])
        self.assertTrue(up_res["updated"])
        status_after = get_submodules_status(str(parent))
        self.assertEqual(status_after[0]["status"], "UP_TO_DATE")

    def test_pull_repo_with_submodules_recursive(self):
        bare_sub = self._init_bare_remote(self.root / "sub_remote.git")
        sub_local = self._init_repo(self.root / "sub_local")
        (sub_local / "lib.py").write_text("1\n")
        run_git(str(sub_local), ["add", "lib.py"])
        run_git(str(sub_local), ["commit", "-m", "sub 1"])
        run_git(str(sub_local), ["remote", "add", "origin", str(bare_sub)])
        run_git(str(sub_local), ["push", "-u", "origin", "main"])

        bare_parent = self._init_bare_remote(self.root / "parent_remote.git")
        parent_dev = self._init_repo(self.root / "parent_dev")
        (parent_dev / "main.py").write_text("main\n")
        run_git(str(parent_dev), ["add", "main.py"])
        run_git(str(parent_dev), ["commit", "-m", "parent 1"])
        run_git(str(parent_dev), ["-c", "protocol.file.allow=always", "submodule", "add", str(bare_sub), "vendor/sub"])
        run_git(str(parent_dev), ["commit", "-m", "add sub"])
        run_git(str(parent_dev), ["remote", "add", "origin", str(bare_parent)])
        run_git(str(parent_dev), ["push", "-u", "origin", "main"])

        # Clone parent
        parent_clone = self.root / "parent_clone"
        run_git(str(self.root), ["-c", "protocol.file.allow=always", "clone", "--recurse-submodules", str(bare_parent), str(parent_clone)])

        # Update sub in dev and push to parent remote
        (parent_dev / "vendor" / "sub" / "lib.py").write_text("2\n")
        run_git(str(parent_dev / "vendor" / "sub"), ["commit", "-am", "sub 2"])
        run_git(str(parent_dev / "vendor" / "sub"), ["push", "origin", "main"])
        run_git(str(parent_dev), ["commit", "-am", "update sub ref to 2"])
        run_git(str(parent_dev), ["push", "origin", "main"])

        # In clone, pull without submodules leaves sub out of sync
        pull_res_no_sub = pull_repo(str(parent_clone), submodules=False)
        self.assertTrue(pull_res_no_sub["success"])
        subs_drift = get_submodules_status(str(parent_clone))
        self.assertEqual(subs_drift[0]["status"], "MODIFIED")

        # Now pull with submodules=True updates submodule
        pull_res_with_sub = pull_repo(str(parent_clone), submodules=True)
        self.assertTrue(pull_res_with_sub["success"])
        self.assertIsNotNone(pull_res_with_sub.get("submodules"))
        self.assertTrue(pull_res_with_sub["submodules"]["updated"])
        subs_synced = get_submodules_status(str(parent_clone))
        self.assertEqual(subs_synced[0]["status"], "UP_TO_DATE")

    def test_cli_pull_and_status_submodules(self):
        sub = self._init_repo(self.root / "cli_sub")
        (sub / "pkg.py").write_text("v1\n")
        run_git(str(sub), ["add", "pkg.py"])
        run_git(str(sub), ["commit", "-m", "v1"])

        parent = self._init_repo(self.root / "cli_parent")
        (parent / "run.py").write_text("run\n")
        run_git(str(parent), ["add", "run.py"])
        run_git(str(parent), ["commit", "-m", "init parent"])
        run_git(str(parent), ["-c", "protocol.file.allow=always", "submodule", "add", str(sub), "vendor/cli_sub"])
        run_git(str(parent), ["commit", "-m", "add sub"])
        bare_parent = self._init_bare_remote(self.root / "cli_parent_remote.git")
        run_git(str(parent), ["remote", "add", "origin", str(bare_parent)])
        run_git(str(parent), ["push", "-u", "origin", "main"])

        # Induce drift in submodule
        (parent / "vendor" / "cli_sub" / "pkg.py").write_text("v2\n")
        run_git(str(parent / "vendor" / "cli_sub"), ["commit", "-am", "drift v2"])

        # 1. status --submodules text mode
        f_out = io.StringIO()
        with patch("sys.stdout", f_out):
            ret = main(["--root", str(self.root), "status", "--no-fetch", "--submodules", "--human"])
        self.assertEqual(ret, 0)
        out = f_out.getvalue()
        self.assertIn("submodules", out)
        self.assertIn("vendor/cli_sub", out)

        # 2. status --json includes submodule_drift and remediation
        f_json = io.StringIO()
        with patch("sys.stdout", f_json):
            ret = main(["--root", str(self.root), "status", "--no-fetch", "--json", "--compact"])
        self.assertEqual(ret, 0)
        data = json.loads(f_json.getvalue())
        self.assertIn("cli_parent", data.get("submodule_drift", []))
        drift_remeds = [rem for rem in data.get("remediations", []) if rem.get("action_required") == "update_submodules"]
        self.assertTrue(len(drift_remeds) >= 1)
        self.assertEqual(drift_remeds[0]["repo"], "cli_parent")

        # 3. pull cli_parent --submodules updates the submodule
        f_pull = io.StringIO()
        with patch("sys.stdout", f_pull):
            ret = main(["--root", str(self.root), "pull", "cli_parent", "--submodules", "--human"])
        self.assertEqual(ret, 0)
        pull_out = f_pull.getvalue()
        self.assertIn("Submodule 'vendor/cli_sub':", pull_out)

        # Status after pull should no longer have drift
        status_clean = get_submodules_status(str(parent))
        self.assertEqual(status_clean[0]["status"], "UP_TO_DATE")

        # 4. pull --submodules --json output structure
        f_pull_json = io.StringIO()
        with patch("sys.stdout", f_pull_json):
            ret = main(["--root", str(self.root), "pull", "cli_parent", "--submodules", "--json"])
        self.assertEqual(ret, 0)
        pull_data = json.loads(f_pull_json.getvalue())
        self.assertTrue(len(pull_data) >= 1)
        self.assertIn("submodules", pull_data[0])
        self.assertTrue(pull_data[0]["submodules"]["has_submodules"])

    def test_shallow_submodule_detection_and_unshallow_recovery(self):
        # 1. Setup remote submodule with multiple commits
        sub_remote = self._init_repo(self.root / "sub_remote_pkg")
        (sub_remote / "pkg.py").write_text("v1\n")
        run_git(str(sub_remote), ["add", "pkg.py"])
        run_git(str(sub_remote), ["commit", "-m", "sub commit 1"])
        (sub_remote / "pkg.py").write_text("v2\n")
        run_git(str(sub_remote), ["commit", "-am", "sub commit 2"])

        # 2. Setup superproject and add shallow submodule with depth 1
        parent = self._init_repo(self.root / "parent_shallow_pkg")
        (parent / "main.py").write_text("app\n")
        run_git(str(parent), ["add", "main.py"])
        run_git(str(parent), ["commit", "-m", "parent commit 1"])
        run_git(str(parent), ["-c", "protocol.file.allow=always", "submodule", "add", "--depth", "1", f"file://{sub_remote.resolve()}", "vendor/shallow_sub"])
        run_git(str(parent), ["commit", "-m", "add shallow submodule"])

        sub_path = parent / "vendor" / "shallow_sub"
        self.assertTrue(is_shallow_repository(str(sub_path)))
        self.assertFalse(is_shallow_repository(str(parent)))

        # 3. get_submodules_status detects shallow status
        subs = get_submodules_status(str(parent))
        self.assertEqual(len(subs), 1)
        self.assertTrue(subs[0]["is_shallow"])
        self.assertTrue(subs[0]["shallow"])

        # 4. inspect_repo surfaces shallow submodule and repo shallow state
        insp = inspect_repo(str(parent), str(self.root), do_fetch=False)
        self.assertFalse(insp["is_shallow"])
        self.assertTrue(insp["submodules"][0]["is_shallow"])

        # 5. update_submodules dry-run reports would_unshallow
        dry_res = update_submodules(str(parent), dry_run=True, unshallow=True)
        self.assertTrue(dry_res["has_submodules"])
        self.assertEqual(dry_res["would_unshallow"], ["vendor/shallow_sub"])
        self.assertTrue(is_shallow_repository(str(sub_path)))

        # 6. unshallow_submodule safely unshallows and deepens the submodule
        unsh_res = unshallow_submodule(str(parent), "vendor/shallow_sub")
        self.assertTrue(unsh_res["success"])
        self.assertTrue(unsh_res["was_shallow"])
        self.assertTrue(unsh_res["unshallowed"])
        self.assertFalse(is_shallow_repository(str(sub_path)))

        # 7. Repeated unshallow_submodule is idempotent and skips redundant fetch
        unsh_repeat = unshallow_submodule(str(parent), "vendor/shallow_sub")
        self.assertTrue(unsh_repeat["success"])
        self.assertFalse(unsh_repeat["was_shallow"])
        self.assertFalse(unsh_repeat["unshallowed"])

        # 8. Unshallow on non-existent submodule handles error cleanly
        bad_res = unshallow_submodule(str(parent), "non_existent")
        self.assertFalse(bad_res["success"])

    def test_cli_pull_and_status_unshallow(self):
        sub_remote = self._init_repo(self.root / "cli_sub_remote")
        (sub_remote / "lib.py").write_text("v1\n")
        run_git(str(sub_remote), ["add", "lib.py"])
        run_git(str(sub_remote), ["commit", "-m", "sub 1"])
        (sub_remote / "lib.py").write_text("v2\n")
        run_git(str(sub_remote), ["commit", "-am", "sub 2"])

        parent = self._init_repo(self.root / "cli_shallow_parent")
        (parent / "run.py").write_text("run\n")
        run_git(str(parent), ["add", "run.py"])
        run_git(str(parent), ["commit", "-m", "init"])
        run_git(str(parent), ["-c", "protocol.file.allow=always", "submodule", "add", "--depth", "1", f"file://{sub_remote.resolve()}", "vendor/cli_sub"])
        run_git(str(parent), ["commit", "-m", "add shallow sub"])

        bare_parent = self._init_bare_remote(self.root / "cli_shallow_remote.git")
        run_git(str(parent), ["remote", "add", "origin", str(bare_parent)])
        run_git(str(parent), ["push", "-u", "origin", "main"])

        # 1. status --submodules text mode displays [shallow]
        f_out = io.StringIO()
        with patch("sys.stdout", f_out):
            ret = main(["--root", str(self.root), "status", "--no-fetch", "--submodules", "--human"])
        self.assertEqual(ret, 0)
        out = f_out.getvalue()
        self.assertIn("[shallow]", out)
        self.assertIn("1 shallow", out)

        # 2. status --json includes shallow_submodules and unshallow remediation
        f_json = io.StringIO()
        with patch("sys.stdout", f_json):
            ret = main(["--root", str(self.root), "status", "--no-fetch", "--json", "--compact"])
        self.assertEqual(ret, 0)
        data = json.loads(f_json.getvalue())
        self.assertIn("cli_shallow_parent", data.get("shallow_submodules", []))
        unsh_remeds = [rem for rem in data.get("remediations", []) if rem.get("action_required") == "unshallow_submodules"]
        self.assertTrue(len(unsh_remeds) >= 1)
        self.assertIn("--unshallow", unsh_remeds[0]["remediation"])

        # 3. pull with --submodules --unshallow deepens submodule
        f_pull = io.StringIO()
        with patch("sys.stdout", f_pull):
            ret = main(["--root", str(self.root), "pull", "cli_shallow_parent", "--submodules", "--unshallow", "--human"])
        self.assertEqual(ret, 0)
        pull_out = f_pull.getvalue()
        self.assertIn("[unshallowed]", pull_out)

        sub_dir = parent / "vendor" / "cli_sub"
        self.assertFalse(is_shallow_repository(str(sub_dir)))

    def test_pull_repo_with_unshallow_primary_and_submodules(self):
        # 1. Bare remote for primary
        bare = self._init_bare_remote(self.root / "primary_remote.git")
        dev = self._init_repo(self.root / "dev_primary")
        (dev / "a.txt").write_text("1\n")
        run_git(str(dev), ["add", "a.txt"])
        run_git(str(dev), ["commit", "-m", "1"])
        (dev / "a.txt").write_text("2\n")
        run_git(str(dev), ["commit", "-am", "2"])
        run_git(str(dev), ["remote", "add", "origin", str(bare)])
        run_git(str(dev), ["push", "-u", "origin", "main"])

        # 2. Shallow clone of primary
        shallow_primary = self.root / "shallow_primary"
        run_git(str(self.root), ["clone", "--depth", "1", f"file://{bare.resolve()}", str(shallow_primary)])
        self.assertTrue(is_shallow_repository(str(shallow_primary)))

        # 3. Pull with unshallow=True on shallow primary
        res = pull_repo(str(shallow_primary), unshallow=True)
        self.assertTrue(res["success"])
        self.assertFalse(is_shallow_repository(str(shallow_primary)))

    def test_pull_repo_skips_active_worktree_branch(self):
        bare = self._init_bare_remote(self.root / "pull_wt_remote.git")
        main = self._init_repo(self.root / "main_pull_wt")
        (main / "f.txt").write_text("1\n")
        run_git(str(main), ["add", "f.txt"])
        run_git(str(main), ["commit", "-m", "1"])
        run_git(str(main), ["remote", "add", "origin", str(bare)])
        run_git(str(main), ["push", "-u", "origin", "main"])

        # Create feat branch and push
        run_git(str(main), ["checkout", "-b", "feat"])
        (main / "f2.txt").write_text("feat1\n")
        run_git(str(main), ["add", "f2.txt"])
        run_git(str(main), ["commit", "-m", "feat1"])
        run_git(str(main), ["push", "-u", "origin", "feat"])
        run_git(str(main), ["checkout", "main"])

        # Create linked worktree with feat
        wt = self.root / "wt_pull"
        run_git(str(main), ["worktree", "add", str(wt), "feat"])

        # Commit directly to remote via secondary clone
        clone = self.root / "secondary_clone"
        run_git(str(self.root), ["clone", "-b", "feat", str(bare), str(clone)])
        run_git(str(clone), ["config", "user.email", "test@example.com"])
        run_git(str(clone), ["config", "user.name", "Test User"])
        (clone / "f3.txt").write_text("feat2\n")
        run_git(str(clone), ["add", "f3.txt"])
        run_git(str(clone), ["commit", "-m", "feat2"])
        run_git(str(clone), ["push", "origin", "feat"])

        # Fetch in main
        run_git(str(main), ["fetch", "origin"])

        # Dry run in main should isolate feat
        res_dry = pull_repo(str(main), ff_only=True, sync_branches=True, dry_run=True)
        self.assertTrue(res_dry["success"])
        self.assertIn("feat", res_dry.get("worktree_isolated", {}))
        self.assertNotIn("feat", res_dry["aux_branches"])

        # Pull in main should not crash trying to fetch into feat checked out in wt
        res = pull_repo(str(main), ff_only=True, sync_branches=True)
        self.assertTrue(res["success"])
        # feat should be safely skipped from aux_branches and recorded in worktree_isolated
        self.assertNotIn("feat", res["aux_branches"])
        self.assertIn("feat", res.get("worktree_isolated", {}))
        self.assertEqual(res["worktree_isolated"]["feat"], str(wt.resolve()))
        self.assertFalse(res.get("is_worktree"))

        # Pull directly in the secondary worktree should succeed and update feat
        res_wt = pull_repo(str(wt), ff_only=True)
        self.assertTrue(res_wt["success"])
        self.assertTrue(res_wt["is_worktree"])
        self.assertEqual(res_wt["branch"], "feat")
        self.assertEqual(res_wt["worktree_main_path"], str(main.resolve()))

    def test_worktree_auxiliary_branch_conflict_isolation_and_granular_progress(self):
        """Verify bulk pull isolates auxiliary branches active in secondary worktrees and reports granular progress."""
        bare = self._init_bare_remote(self.root / "granular_wt_remote.git")
        main_repo = self._init_repo(self.root / "main_repo")
        (main_repo / "base.txt").write_text("base\n")
        run_git(str(main_repo), ["add", "base.txt"])
        run_git(str(main_repo), ["commit", "-m", "base commit"])
        run_git(str(main_repo), ["remote", "add", "origin", str(bare)])
        run_git(str(main_repo), ["push", "-u", "origin", "main"])

        # Create topic-a branch
        run_git(str(main_repo), ["checkout", "-b", "topic-a"])
        (main_repo / "topic_a.txt").write_text("topic-a v1\n")
        run_git(str(main_repo), ["add", "topic_a.txt"])
        run_git(str(main_repo), ["commit", "-m", "topic-a v1"])
        run_git(str(main_repo), ["push", "-u", "origin", "topic-a"])
        run_git(str(main_repo), ["checkout", "main"])

        # Create secondary worktree for topic-a
        wt = self.root / "wt_topic_a"
        run_git(str(main_repo), ["worktree", "add", str(wt), "topic-a"])

        # Remote commits on topic-a via separate clone
        clone = self.root / "tmp_clone"
        run_git(str(self.root), ["clone", "-b", "topic-a", str(bare), str(clone)])
        run_git(str(clone), ["config", "user.email", "test@example.com"])
        run_git(str(clone), ["config", "user.name", "Test User"])
        (clone / "topic_a_update.txt").write_text("topic-a v2\n")
        run_git(str(clone), ["add", "topic_a_update.txt"])
        run_git(str(clone), ["commit", "-m", "topic-a v2"])
        run_git(str(clone), ["push", "origin", "topic-a"])

        # Also push a commit on main
        run_git(str(clone), ["checkout", "main"])
        (clone / "main_update.txt").write_text("main update\n")
        run_git(str(clone), ["add", "main_update.txt"])
        run_git(str(clone), ["commit", "-m", "main update"])
        run_git(str(clone), ["push", "origin", "main"])

        # Fetch in main_repo so remotes/origin/* are updated
        run_git(str(main_repo), ["fetch", "origin"])

        # 1. Test JSON output for worktree isolation metadata in dry-run mode
        buf_json = io.StringIO()
        with patch("sys.stdout", buf_json):
            ret_json = main(["--root", str(self.root), "pull", "--all", "--sync-branches", "--dry-run", "--json"])
        self.assertEqual(ret_json, 0)
        data = json.loads(buf_json.getvalue())
        self.assertTrue(isinstance(data, list))
        # Find entry for main_repo
        main_entry = next((e for e in data if e.get("repo_rel") == "main_repo"), None)
        self.assertIsNotNone(main_entry)
        self.assertIn("topic-a", main_entry.get("worktree_isolated", {}))
        self.assertFalse(main_entry.get("is_worktree", True))

        # Find entry for wt_topic_a
        wt_entry = next((e for e in data if e.get("repo_rel") == "wt_topic_a"), None)
        self.assertIsNotNone(wt_entry)
        self.assertTrue(wt_entry.get("is_worktree", False))
        self.assertEqual(wt_entry.get("worktree_main_path"), str(main_repo.resolve()))

        # 2. Test CLI cmd_pull actual execution text output
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            ret = main(["--root", str(self.root), "pull", "--all", "--sync-branches", "--human"])
        self.assertEqual(ret, 0)
        output = buf.getvalue()
        # Output must report worktree tag and branch isolation
        self.assertIn("excluded", output)
        self.assertIn("topic-a", output)
        self.assertIn("[wt_topic_a] [worktree]", output)

    def test_discover_repos_pruning_tool_dirs(self):
        # 1. Normal repos
        r1 = self._init_repo(self.root / "r1")
        (r1 / "file.txt").write_text("r1")
        run_git(str(r1), ["add", "file.txt"])
        run_git(str(r1), ["commit", "-m", "init"])

        # 2. Fake repos inside tool directories under root
        for tool_dir in [".multigravity", ".agent", ".claude", ".git-sync", ".gemini", ".idea", ".vscode"]:
            tool_repo = self.root / tool_dir / "hidden_repo"
            tool_repo.mkdir(parents=True, exist_ok=True)
            run_git(str(tool_repo), ["init", "-b", "main"])

        # 3. Worktree nested inside a tool directory within a repo
        mg_wt = r1 / ".multigravity" / "worktrees" / "ghost_wt"
        mg_wt.parent.mkdir(parents=True, exist_ok=True)
        run_git(str(r1), ["worktree", "add", str(mg_wt), "-b", "ghost_branch"])

        # 4. Valid sibling worktree outside tool dirs
        valid_wt = self.root / "r1_valid_wt"
        run_git(str(r1), ["worktree", "add", str(valid_wt), "-b", "valid_branch"])

        discovered = discover_repos(str(self.root))
        expected = sorted([str(r1.resolve()), str(valid_wt.resolve())])
        self.assertEqual(discovered, expected)
        # Ensure no tool directories were crawled
        for path in discovered:
            self.assertNotIn(".multigravity", path)
            self.assertNotIn(".agent", path)
            self.assertNotIn(".claude", path)
            self.assertNotIn(".git-sync", path)
            self.assertNotIn(".gemini", path)

    def test_status_json_compact_and_summary_flags(self):
        repo = self._init_repo(self.root / "active_repo")
        (repo / "f.txt").write_text("hello\n")
        run_git(str(repo), ["add", "f.txt"])
        run_git(str(repo), ["commit", "-m", "initial"])

        # 0. Agent-First default (no flags) outputs compact JSON omitting 'items'
        buf_default = io.StringIO()
        with patch("sys.stdout", buf_default):
            ret_def = main(["--root", str(self.root), "status", "--no-fetch"])
        self.assertEqual(ret_def, 0)
        data_default = json.loads(buf_default.getvalue())
        self.assertNotIn("items", data_default)
        self.assertEqual(data_default["total"], 1)

        # 1. --json --full has 'items'
        buf_full = io.StringIO()
        with patch("sys.stdout", buf_full):
            ret = main(["--root", str(self.root), "status", "--no-fetch", "--json", "--full"])
        self.assertEqual(ret, 0)
        data_full = json.loads(buf_full.getvalue())
        self.assertIn("items", data_full)
        self.assertEqual(len(data_full["items"]), 1)
        self.assertEqual(data_full["total"], 1)
        self.assertIn("pull_pending", data_full)
        self.assertIn("push_pending", data_full)
        self.assertIn("dirty", data_full)
        self.assertIn("diverged", data_full)

        # 2. --compact --json omits 'items'
        buf_compact = io.StringIO()
        with patch("sys.stdout", buf_compact):
            ret = main(["--root", str(self.root), "status", "--no-fetch", "--compact", "--json"])
        self.assertEqual(ret, 0)
        data_compact = json.loads(buf_compact.getvalue())
        self.assertNotIn("items", data_compact)
        self.assertEqual(data_compact["total"], 1)
        self.assertIn("pull_pending", data_compact)
        self.assertIn("push_pending", data_compact)
        self.assertIn("dirty", data_compact)
        self.assertIn("diverged", data_compact)
        self.assertIn("worktrees", data_compact)
        self.assertIn("has_submodules", data_compact)
        self.assertIn("no_remote", data_compact)
        self.assertIn("errors", data_compact)

        # 3. --summary --json alias omits 'items'
        buf_summary = io.StringIO()
        with patch("sys.stdout", buf_summary):
            ret = main(["--root", str(self.root), "status", "--no-fetch", "--summary", "--json"])
        self.assertEqual(ret, 0)
        data_summary = json.loads(buf_summary.getvalue())
        self.assertNotIn("items", data_summary)
        self.assertEqual(data_summary, data_compact)

        # 4. Text mode with --compact outputs single summary line
        buf_text_compact = io.StringIO()
        with patch("sys.stdout", buf_text_compact):
            ret = main(["--root", str(self.root), "status", "--no-fetch", "--human", "--compact"])
        self.assertEqual(ret, 0)
        out_text = buf_text_compact.getvalue()
        self.assertIn("Total: 1 repositories", out_text)
        self.assertNotIn("STATUS          REPOSITORY", out_text)

    def test_status_compact_json_empty_root(self):
        empty_dir = self.root / "empty_workspace"
        empty_dir.mkdir(parents=True, exist_ok=True)

        buf = io.StringIO()
        with patch("sys.stdout", buf):
            ret = main(["--root", str(empty_dir), "status", "--no-fetch", "--compact", "--json"])
        self.assertEqual(ret, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["total"], 0)
        self.assertNotIn("items", data)
        self.assertEqual(data["pull_pending"], [])
        self.assertEqual(data["push_pending"], [])
        self.assertEqual(data["dirty"], [])
        self.assertEqual(data["no_remote"], [])
        self.assertEqual(data["errors"], [])

    def test_inspect_no_remote_preserves_branch_and_dirty(self):
        """Verify repositories without remote still capture local branch and dirty status."""
        local_repo = self._init_repo(self.root / "local_unconfigured")
        run_git(str(local_repo), ["checkout", "-b", "feature/offline"])
        (local_repo / "offline_note.txt").write_text("work in progress\n")

        # Repository has no remote, custom branch, and untracked file
        info = inspect_repo(str(local_repo), str(self.root), do_fetch=False)
        self.assertEqual(info["status"], "NO_REMOTE")
        self.assertEqual(info["branch"], "feature/offline")
        self.assertTrue(info["is_dirty"])
        self.assertTrue(any("offline_note.txt" in f for f in info["dirty_files"]))

    def test_status_cli_table_and_json_no_remote_semantics(self):
        """Verify CLI table avoids 'sincronizado' oxymoron and JSON segregates no_remote from errors."""
        unconfigured_repo = self._init_repo(self.root / "pkg_offline")
        run_git(str(unconfigured_repo), ["checkout", "-b", "main"])

        # 1. Text table formatting
        buf_text = io.StringIO()
        with patch("sys.stdout", buf_text):
            ret = main(["--root", str(self.root), "status", "--no-fetch", "--human"])
        self.assertEqual(ret, 0)
        output = buf_text.getvalue()
        self.assertIn("no remote configured", output)
        self.assertNotIn("❌ NO REMOTE   pkg_offline              main         synced", output)

        # 2. JSON summary segregation
        buf_json = io.StringIO()
        with patch("sys.stdout", buf_json):
            ret_json = main(["--root", str(self.root), "status", "--no-fetch", "--compact", "--json"])
        self.assertEqual(ret_json, 0)
        data = json.loads(buf_json.getvalue())
        self.assertIn("pkg_offline", data["no_remote"])
        self.assertEqual(data["errors"], [])

    def test_conventional_commit_classifier_categories(self):
        """Verify deterministic Conventional Commit classification into Keep-a-Changelog buckets."""
        # Added (feat, feature, add)
        c1 = classify_commit("a1b2c3d", "feat(api): add v2 telemetry endpoint")
        self.assertEqual(c1.type, "feat")
        self.assertEqual(c1.scope, "api")
        self.assertEqual(c1.description, "add v2 telemetry endpoint")
        self.assertEqual(c1.category, "Added")
        self.assertFalse(c1.is_breaking)

        # Fixed (fix, bugfix, hotfix)
        c2 = classify_commit("b2c3d4e", "fix(engine): handle empty diff in hunk chunker")
        self.assertEqual(c2.type, "fix")
        self.assertEqual(c2.scope, "engine")
        self.assertEqual(c2.category, "Fixed")
        self.assertFalse(c2.is_breaking)

        # Changed (perf, refactor, docs, chore, style, build, ci, test)
        c3 = classify_commit("c3d4e5f", "perf(cli): speed up repo discovery walk")
        self.assertEqual(c3.category, "Changed")

        c4 = classify_commit("d4e5f6a", "refactor(config): simplify source provenance tracking")
        self.assertEqual(c4.category, "Changed")

        c5 = classify_commit("e5f6a7b", "docs(agent): update NOTES with changelog schema")
        self.assertEqual(c5.category, "Changed")

        c6 = classify_commit("f6a7b8c", "chore(deps): update test fixtures")
        self.assertEqual(c6.category, "Changed")

        # Removed (revert, remove, deprecate, delete)
        c7 = classify_commit("0123456", "revert(core): rollback broken auth interceptor")
        self.assertEqual(c7.category, "Removed")

        c8 = classify_commit("1234567", "deprecate(api): mark v1 endpoint as obsolete")
        self.assertEqual(c8.category, "Removed")

        # Security (sec, security, vuln)
        c9 = classify_commit("2345678", "sec(auth): sanitize bearer token in stdout logs")
        self.assertEqual(c9.category, "Security")
        self.assertEqual(c9.scope, "auth")

    def test_conventional_commit_breaking_changes(self):
        """Verify breaking changes are flagged via '!' in prefix or body footer."""
        # 1. Breaking via '!' in header
        c1 = classify_commit("3456789", "feat!: drop python 3.9 support")
        self.assertTrue(c1.is_breaking)
        self.assertEqual(c1.category, "Breaking")
        self.assertEqual(c1.type, "feat")

        # 2. Breaking via '!' with scope
        c2 = classify_commit("4567890", "fix(auth)!: require signed tokens for all routes")
        self.assertTrue(c2.is_breaking)
        self.assertEqual(c2.category, "Breaking")
        self.assertEqual(c2.scope, "auth")

        # 3. Breaking via body BREAKING CHANGE: footer
        body3 = "Refactors response schemas.\n\nBREAKING CHANGE: payload key 'user_id' renamed to 'id'."
        c3 = classify_commit("5678901", "feat(api): overhaul user response payload", body=body3)
        self.assertTrue(c3.is_breaking)
        self.assertEqual(c3.category, "Breaking")
        self.assertIn("payload key 'user_id' renamed to 'id'", c3.breaking_note or "")

        # 4. Breaking via body BREAKING-CHANGE: footer
        body4 = "Removes old flag.\n\nBREAKING-CHANGE: --legacy-mode is no longer supported."
        c4 = classify_commit("6789012", "refactor(cli): remove legacy mode", body=body4)
        self.assertTrue(c4.is_breaking)
        self.assertEqual(c4.category, "Breaking")
        self.assertIn("--legacy-mode is no longer supported", c4.breaking_note or "")

    def test_non_conventional_commit_heuristic_fallback(self):
        """Verify non-conventional commit messages fall back to intuitive heuristics."""
        c1 = classify_commit("7890123", "Add support for dark mode theme")
        self.assertEqual(c1.category, "Added")

        c2 = classify_commit("8901234", "Fix race condition in socket multiplexer")
        self.assertEqual(c2.category, "Fixed")

        c3 = classify_commit("9012345", "Remove obsolete helper functions")
        self.assertEqual(c3.category, "Removed")

        c4 = classify_commit("0123456", "Security patch for credential leak")
        self.assertEqual(c4.category, "Security")

        c5 = classify_commit("1234567", "Update README.md with badges")
        self.assertEqual(c5.category, "Changed")

        c6 = classify_commit("2345678", "Breaking change: drop deprecated endpoints")
        self.assertTrue(c6.is_breaking)
        self.assertEqual(c6.category, "Breaking")

    def test_parse_commit_log_unit_separator(self):
        """Verify parsing git log output delimited with null and unit separator."""
        log_output = (
            "a1b2c3d\x00feat(cli): add --changelog flag\x00Adds Conventional Commit triage\x1f"
            "b2c3d4e\x00fix!: prevent panic on null ref\x00BREAKING CHANGE: null no longer accepted\x1f"
            "c3d4e5f\x00docs: update changelog guide\x00\x1f"
        )
        commits = parse_commit_log(log_output)
        self.assertEqual(len(commits), 3)

        self.assertEqual(commits[0].hash, "a1b2c3d")
        self.assertEqual(commits[0].category, "Added")
        self.assertFalse(commits[0].is_breaking)

        self.assertEqual(commits[1].hash, "b2c3d4e")
        self.assertEqual(commits[1].category, "Breaking")
        self.assertTrue(commits[1].is_breaking)

        self.assertEqual(commits[2].hash, "c3d4e5f")
        self.assertEqual(commits[2].category, "Changed")
        self.assertFalse(commits[2].is_breaking)

        # Empty or whitespace output
        self.assertEqual(parse_commit_log(""), [])
        self.assertEqual(parse_commit_log("\n  \n"), [])

    def test_summarize_and_format_changelog(self):
        """Verify category summarization and canonical ordering."""
        commits = [
            classify_commit("1", "feat!: breaking api change"),
            classify_commit("2", "feat: new feature 1"),
            classify_commit("3", "feat: new feature 2"),
            classify_commit("4", "fix: resolve bug 1"),
            classify_commit("5", "docs: update docs"),
            classify_commit("6", "sec: patch leak"),
        ]
        summary = summarize_commit_categories(commits)
        self.assertEqual(summary["Breaking"], 1)
        self.assertEqual(summary["Security"], 1)
        self.assertEqual(summary["Added"], 2)
        self.assertEqual(summary["Fixed"], 1)
        self.assertEqual(summary["Changed"], 1)

        summary_str = format_changelog_summary(summary)
        self.assertEqual(summary_str, "Breaking: 1, Security: 1, Added: 2, Fixed: 1, Changed: 1")
        self.assertEqual(format_changelog_summary({}), "")

    def test_get_repo_pending_changelog_real_git(self):
        """Verify live git commit classification between local and upstream."""
        origin = self._init_repo(self.root / "origin_changelog")
        run_git(str(origin), ["checkout", "-b", "main"])
        (origin / "init.txt").write_text("initial\n")
        run_git(str(origin), ["add", "init.txt"])
        run_git(str(origin), ["commit", "-m", "chore: initial commit"])

        # Clone to local
        local = self.root / "local_changelog"
        run_git(str(self.root), ["clone", str(origin), str(local)])

        # Upstream adds incoming commits
        (origin / "feat1.txt").write_text("feature 1\n")
        run_git(str(origin), ["add", "feat1.txt"])
        run_git(str(origin), ["commit", "-m", "feat(api): add endpoint v2"])

        (origin / "fix1.txt").write_text("fix 1\n")
        run_git(str(origin), ["add", "fix1.txt"])
        run_git(str(origin), ["commit", "-m", "fix(db): reconnect on timeout"])

        # Local adds outgoing commits (diverged)
        (local / "feat_local.txt").write_text("local feature\n")
        run_git(str(local), ["add", "feat_local.txt"])
        run_git(str(local), ["commit", "-m", "feat!: breaking schema revamp"])

        (local / "docs_local.txt").write_text("local docs\n")
        run_git(str(local), ["add", "docs_local.txt"])
        run_git(str(local), ["commit", "-m", "docs: update install steps"])

        # Fetch remote refs in local repo
        run_git(str(local), ["fetch", "origin"])

        # Inspect repo with changelog=True
        info = inspect_repo(str(local), str(self.root), do_fetch=False, changelog=True)
        self.assertEqual(info["status"], "DIVERGED")
        self.assertEqual(info["ahead"], 2)
        self.assertEqual(info["behind"], 2)

        cl = info["changelog"]
        self.assertIsNotNone(cl)
        self.assertEqual(len(cl["incoming"]), 2)
        self.assertEqual(len(cl["outgoing"]), 2)
        self.assertEqual(cl["incoming_categories"], {"Added": 1, "Fixed": 1})
        self.assertEqual(cl["outgoing_categories"], {"Breaking": 1, "Changed": 1})
        self.assertTrue(cl["has_breaking"])
        self.assertEqual(cl["outgoing_breaking"], 1)
        self.assertEqual(cl["incoming_breaking"], 0)

    def test_status_cli_changelog_table_and_json(self):
        """Verify CLI status --changelog renders table summaries and structured JSON."""
        origin = self._init_repo(self.root / "srv_changelog")
        run_git(str(origin), ["checkout", "-b", "main"])
        (origin / "base.txt").write_text("base\n")
        run_git(str(origin), ["add", "base.txt"])
        run_git(str(origin), ["commit", "-m", "chore: base"])

        local = self.root / "app_changelog"
        run_git(str(self.root), ["clone", str(origin), str(local)])

        # Add commit in local
        (local / "patch.txt").write_text("patch\n")
        run_git(str(local), ["add", "patch.txt"])
        run_git(str(local), ["commit", "-m", "feat(ui): add compact dashboard"])

        # 1. Text table with --changelog
        buf_text = io.StringIO()
        with patch("sys.stdout", buf_text):
            ret = main(["--root", str(self.root), "status", "--no-fetch", "--changelog", "--human"])
        self.assertEqual(ret, 0)
        table_output = buf_text.getvalue()
        self.assertIn("app_changelog", table_output)
        self.assertIn("outgoing[Added: 1]", table_output)
        self.assertIn("feat(ui): add compact dashboard", table_output)

        # 2. JSON compact with --changelog
        buf_json = io.StringIO()
        with patch("sys.stdout", buf_json):
            ret_json = main(["--root", str(self.root), "status", "--no-fetch", "--changelog", "--compact", "--json"])
        self.assertEqual(ret_json, 0)
        compact_data = json.loads(buf_json.getvalue())
        self.assertIn("app_changelog", compact_data["changelogs"])
        self.assertEqual(compact_data["changelogs"]["app_changelog"]["outgoing_categories"], {"Added": 1})

        # 3. JSON full items with --changelog
        buf_items = io.StringIO()
        with patch("sys.stdout", buf_items):
            ret_items = main(["--root", str(self.root), "status", "--no-fetch", "--changelog", "--json", "--full"])
        self.assertEqual(ret_items, 0)
        items_data = json.loads(buf_items.getvalue())
        app_item = next(item for item in items_data["items"] if item["rel_path"] == "app_changelog")
        self.assertIn("changelog", app_item)
        self.assertEqual(len(app_item["changelog"]["outgoing"]), 1)
        self.assertEqual(app_item["changelog"]["outgoing"][0]["type"], "feat")
        self.assertEqual(app_item["changelog"]["outgoing"][0]["scope"], "ui")

    def test_dashboard_changelog_action(self):
        """Verify InteractiveDashboard action_inspect_changelog renders changelog details."""
        repo_dict = {
            "name": "mock-repo",
            "rel_path": "mock-repo",
            "path": str(self.root),
            "branch": "main",
            "status": "PUSH_PENDING",
            "ahead": 1,
            "behind": 0,
            "upstream": "origin/main",
            "changelog": {
                "incoming": [],
                "outgoing": [
                    {
                        "hash": "1a2b3c4",
                        "subject": "feat(core)!: major breaking redesign",
                        "type": "feat",
                        "scope": "core",
                        "description": "major breaking redesign",
                        "is_breaking": True,
                        "category": "Breaking",
                    }
                ],
                "incoming_categories": {},
                "outgoing_categories": {"Breaking": 1},
                "incoming_breaking": 0,
                "outgoing_breaking": 1,
                "has_breaking": True,
            },
        }
        buf = io.StringIO()
        dashboard = InteractiveDashboard(
            root=str(self.root),
            repos=[repo_dict],
            stream=buf,
            key_reader=lambda: "q",
        )
        report = dashboard.action_inspect_changelog()
        self.assertIn("Changelog: mock-repo", report)
        self.assertIn("major breaking redesign", report)
        self.assertIn("[BREAKING]", report)
        self.assertIn("Inspected changelog for 'mock-repo'", dashboard.last_message)

    def test_prune_repo_worktrees_cleans_missing_worktree_metadata(self):
        """Verify prune_repo_worktrees cleans missing worktree metadata and updates topology."""
        import shutil
        repo = self._init_repo(self.root / "wt_main")
        wt_dir = self.root / "wt_to_delete"
        run_git(str(repo), ["worktree", "add", "-b", "feat-wt", str(wt_dir)])

        # Verify worktree was added
        info_before = get_worktree_info(str(repo))
        self.assertEqual(len(info_before["worktrees"]), 2)

        # Delete worktree directory from disk without git worktree remove
        shutil.rmtree(wt_dir)

        # Check that get_worktree_info identifies it as stale
        info_stale = get_worktree_info(str(repo))
        self.assertEqual(len(info_stale["stale_worktrees"]), 1)
        self.assertTrue(info_stale["stale_worktrees"][0]["is_prunable"])

        # Prune worktree
        res = prune_repo_worktrees(str(repo), dry_run=False)
        self.assertTrue(res["success"])
        self.assertTrue(any("feat-wt" in str(p.get("name")) or "wt_to_delete" in str(p.get("name")) for p in res["pruned"]))

        # Verify topology is clean
        info_after = get_worktree_info(str(repo))
        self.assertEqual(len(info_after["worktrees"]), 1)
        self.assertEqual(len(info_after["stale_worktrees"]), 0)

    def test_prune_repo_worktrees_warns_on_dirty_linked_worktree(self):
        """Verify prune_repo_worktrees warns on dirty linked worktrees without destroying modifications."""
        import shutil
        repo = self._init_repo(self.root / "wt_warn_main")
        wt_dirty = self.root / "wt_dirty"
        wt_stale = self.root / "wt_stale"

        run_git(str(repo), ["worktree", "add", "-b", "feat-dirty", str(wt_dirty)])
        run_git(str(repo), ["worktree", "add", "-b", "feat-stale", str(wt_stale)])

        # Make wt_dirty dirty
        (wt_dirty / "uncommitted.txt").write_text("modified", encoding="utf-8")

        # Delete wt_stale
        shutil.rmtree(wt_stale)

        res = prune_repo_worktrees(str(repo), dry_run=False)
        self.assertTrue(res["success"])
        # Should prune stale worktree
        self.assertTrue(any("feat-stale" in str(p.get("name")) or "wt_stale" in str(p.get("name")) for p in res["pruned"]))
        # Should report warning for dirty linked worktree
        self.assertEqual(len(res["dirty_worktrees"]), 1)
        self.assertEqual(res["dirty_worktrees"][0]["branch"], "feat-dirty")
        self.assertTrue(any("uncommitted changes" in w for w in res["warnings"]))
        # Dirty file must remain untouched
        self.assertTrue((wt_dirty / "uncommitted.txt").exists())

    def test_prune_repo_worktrees_dry_run_and_orphaned_admin(self):
        """Verify dry-run prune mode and recovery of orphaned corrupt admin directories."""
        import shutil
        repo = self._init_repo(self.root / "wt_orphan_main")
        wt_dir = self.root / "wt_dry"
        run_git(str(repo), ["worktree", "add", "-b", "feat-dry", str(wt_dir)])
        shutil.rmtree(wt_dir)

        # Create orphaned admin directory in .git/worktrees/corrupt
        corrupt_admin = repo / ".git" / "worktrees" / "corrupt_wt"
        corrupt_admin.mkdir(parents=True, exist_ok=True)

        # Dry run
        res_dry = prune_repo_worktrees(str(repo), dry_run=True)
        self.assertTrue(res_dry["success"])
        self.assertTrue(res_dry["dry_run"])
        self.assertGreaterEqual(len(res_dry["pruned"]), 1)
        # Corrupt admin must still exist after dry run
        self.assertTrue(corrupt_admin.exists())

        # Live run
        res_live = prune_repo_worktrees(str(repo), dry_run=False)
        self.assertTrue(res_live["success"])
        self.assertFalse(res_live["dry_run"])
        # Corrupt admin should now be cleaned
        self.assertFalse(corrupt_admin.exists())

    def test_cli_worktree_commands_and_status_diagnostics(self):
        """Verify CLI worktree prune, worktree list, and status diagnostic integration."""
        import shutil
        repo = self._init_repo(self.root / "wt_cli_main")
        wt_dir = self.root / "wt_cli_del"
        run_git(str(repo), ["worktree", "add", "-b", "feat-cli", str(wt_dir)])
        shutil.rmtree(wt_dir)

        # 1. Test status --json contains stale_worktrees and remediation
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            code = main(["status", "--root", str(self.root), "--no-fetch", "--json", "--compact"])
        self.assertEqual(code, 0)
        status_data = json.loads(buf.getvalue())
        self.assertIn("stale_worktrees", status_data)
        self.assertIn("wt_cli_main", status_data["stale_worktrees"])
        remeds = [rem for rem in status_data.get("remediations", []) if rem.get("action_required") == "prune_worktrees"]
        self.assertEqual(len(remeds), 1)
        self.assertEqual(remeds[0]["status"], "STALE_WORKTREE")

        # 2. Test worktree list command
        buf_list = io.StringIO()
        with patch("sys.stdout", buf_list):
            code_list = main(["worktree", "list", "--root", str(self.root), "--human"])
        self.assertEqual(code_list, 0)
        self.assertIn("prunable", buf_list.getvalue())

        # 3. Test worktree prune --dry-run CLI
        buf_prune_dry = io.StringIO()
        with patch("sys.stdout", buf_prune_dry):
            code_dry = main(["worktree", "prune", "--root", str(self.root), "--dry-run", "--json"])
        self.assertEqual(code_dry, 0)
        prune_dry_data = json.loads(buf_prune_dry.getvalue())
        self.assertTrue(prune_dry_data["dry_run"])
        self.assertEqual(prune_dry_data["total_pruned"], 1)

        # 4. Test worktree prune live CLI
        buf_prune_live = io.StringIO()
        with patch("sys.stdout", buf_prune_live):
            code_live = main(["worktree", "prune", "--root", str(self.root), "--human"])
        self.assertEqual(code_live, 0)
        self.assertIn("Pruned worktree", buf_prune_live.getvalue())

        # 5. Subsequent status should be clean
        buf_after = io.StringIO()
        with patch("sys.stdout", buf_after):
            code_after = main(["status", "--root", str(self.root), "--no-fetch", "--json", "--compact"])
        self.assertEqual(code_after, 0)
        status_after_data = json.loads(buf_after.getvalue())
        self.assertEqual(len(status_after_data.get("stale_worktrees", [])), 0)


class TestSparseCheckoutSupport(unittest.TestCase):
    """Test suite for git sparse-checkout cone pattern detection, diagnostics, and synchronization."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        # Create standard non-sparse repo
        self.standard_repo = self.root / "standard_repo"
        self._init_repo(self.standard_repo)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _init_repo(self, repo_path: Path):
        repo_path.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", str(repo_path)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo_path), "config", "user.name", "Tester"], check=True)
        subprocess.run(["git", "-C", str(repo_path), "config", "user.email", "tester@example.com"], check=True)
        (repo_path / "README.md").write_text("# Test Repo\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo_path), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo_path), "commit", "-m", "Initial commit"], check=True, capture_output=True)

    def test_is_path_in_cone_semantics(self):
        from git_sync.core import is_path_in_cone

        patterns = ["src", "client/ui"]
        # Root-level files are always inside cone
        self.assertTrue(is_path_in_cone("README.md", patterns))
        self.assertTrue(is_path_in_cone("setup.py", patterns))
        self.assertTrue(is_path_in_cone(".gitignore", patterns))

        # Files directly in configured cone directories
        self.assertTrue(is_path_in_cone("src/main.py", patterns))
        self.assertTrue(is_path_in_cone("src/utils/math.py", patterns))
        self.assertTrue(is_path_in_cone("client/ui/button.tsx", patterns))

        # Intermediate parent directories leading to a sub-cone
        self.assertTrue(is_path_in_cone("client/index.ts", patterns))

        # Files outside configured cones
        self.assertFalse(is_path_in_cone("docs/index.md", patterns))
        self.assertFalse(is_path_in_cone("client/backend/api.ts", patterns))
        self.assertFalse(is_path_in_cone("build/output.log", patterns))

    def test_get_sparse_checkout_info_non_sparse(self):
        from git_sync.core import get_sparse_checkout_info

        info = get_sparse_checkout_info(str(self.standard_repo))
        self.assertFalse(info["enabled"])
        self.assertFalse(info["cone_mode"])
        self.assertEqual(info["patterns"], [])
        self.assertEqual(info["pattern_count"], 0)
        self.assertIsNone(info["warning"])

    def test_get_sparse_checkout_info_cone_mode(self):
        from git_sync.core import get_sparse_checkout_info

        sparse_repo = self.root / "sparse_cone_repo"
        self._init_repo(sparse_repo)
        subprocess.run(
            ["git", "-C", str(sparse_repo), "sparse-checkout", "set", "--cone", "src", "docs"],
            check=True,
            capture_output=True,
        )

        info = get_sparse_checkout_info(str(sparse_repo))
        self.assertTrue(info["enabled"])
        self.assertTrue(info["cone_mode"])
        self.assertIn("src", info["patterns"])
        self.assertIn("docs", info["patterns"])
        self.assertEqual(info["pattern_count"], 2)
        self.assertIsNone(info["warning"])

    def test_out_of_cone_dirty_files_warning(self):
        from git_sync.core import get_sparse_checkout_info

        sparse_repo = self.root / "sparse_warn_repo"
        self._init_repo(sparse_repo)
        subprocess.run(
            ["git", "-C", str(sparse_repo), "sparse-checkout", "set", "--cone", "src"],
            check=True,
            capture_output=True,
        )

        dirty_files = ["src/main.py", "untracked_outside/file.txt", "README.md"]
        info = get_sparse_checkout_info(str(sparse_repo), dirty_files=dirty_files)
        self.assertTrue(info["enabled"])
        self.assertTrue(info["cone_mode"])
        self.assertEqual(info["out_of_cone_files"], ["untracked_outside/file.txt"])
        self.assertIsNotNone(info["warning"])
        self.assertIn("1 uncommitted file(s) exist outside sparse cone patterns", info["warning"])

    def test_reapply_sparse_checkout(self):
        from git_sync.core import reapply_sparse_checkout

        sparse_repo = self.root / "sparse_reapply_repo"
        self._init_repo(sparse_repo)
        subprocess.run(
            ["git", "-C", str(sparse_repo), "sparse-checkout", "set", "--cone", "src"],
            check=True,
            capture_output=True,
        )

        res = reapply_sparse_checkout(str(sparse_repo), cone=True)
        self.assertTrue(res["success"])
        self.assertTrue(res["cone"])

    def test_diagnose_git_error_sparse_and_checkout_conflicts(self):
        from git_sync.core import diagnose_git_error

        diag1 = diagnose_git_error("fatal: sparse checkout leaves no entry on working directory")
        self.assertIsNotNone(diag1)
        self.assertEqual(diag1["category"], "SPARSE_CHECKOUT_CONFLICT")
        self.assertEqual(diag1["action_required"], "reapply_sparse_checkout")

        diag2 = diagnose_git_error("error: The following untracked working tree files would be overwritten by checkout: foo.txt")
        self.assertIsNotNone(diag2)
        self.assertEqual(diag2["category"], "CHECKOUT_CONFLICT")
        self.assertEqual(diag2["action_required"], "resolve_checkout_conflict")

    def test_bulk_cache_sparse_checkout(self):
        from git_sync.telemetry import BulkCache

        sparse_repo = self.root / "sparse_cached_repo"
        self._init_repo(sparse_repo)
        subprocess.run(
            ["git", "-C", str(sparse_repo), "sparse-checkout", "set", "--cone", "app"],
            check=True,
            capture_output=True,
        )

        cache = BulkCache(enabled=True)
        info1 = cache.get_sparse_checkout_info(str(sparse_repo))
        self.assertTrue(info1["enabled"])
        self.assertEqual(cache.stats["misses"], 1)

        info2 = cache.get_sparse_checkout_info(str(sparse_repo))
        self.assertTrue(info2["enabled"])
        self.assertEqual(cache.stats["hits"], 1)

        cache.invalidate(str(sparse_repo))
        self.assertEqual(cache.stats["cached_sparse_checkout"], 0)

    def test_inspect_and_pull_sparse_repo(self):
        from git_sync.core import inspect_repo, pull_repo

        # Create upstream origin
        origin = self.root / "upstream_sparse"
        self._init_repo(origin)
        (origin / "src").mkdir()
        (origin / "src" / "code.py").write_text("print(1)\n", encoding="utf-8")
        (origin / "docs").mkdir()
        (origin / "docs" / "doc.txt").write_text("doc\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(origin), "add", "."], check=True)
        subprocess.run(["git", "-C", str(origin), "commit", "-m", "Add src and docs"], check=True)

        # Clone client
        client = self.root / "client_sparse"
        subprocess.run(["git", "clone", str(origin), str(client)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(client), "config", "user.name", "Client"], check=True)
        subprocess.run(["git", "-C", str(client), "config", "user.email", "client@example.com"], check=True)
        subprocess.run(
            ["git", "-C", str(client), "sparse-checkout", "set", "--cone", "src"],
            check=True,
            capture_output=True,
        )

        # Inspect repo detects sparse checkout
        insp = inspect_repo(str(client), str(self.root), do_fetch=False)
        self.assertTrue(insp["sparse_checkout"]["enabled"])
        self.assertTrue(insp["sparse_checkout"]["cone_mode"])
        self.assertEqual(insp["sparse_checkout"]["patterns"], ["src"])

        # Add commit in upstream
        (origin / "src" / "code.py").write_text("print(2)\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(origin), "add", "."], check=True)
        subprocess.run(["git", "-C", str(origin), "commit", "-m", "Upstream update"], check=True)

        # Pull repo with reapply_sparse=True
        pull_res = pull_repo(str(client), reapply_sparse=True)
        self.assertTrue(pull_res["success"])
        self.assertTrue(pull_res["sparse_checkout"]["enabled"])
        self.assertIsNotNone(pull_res["sparse_reapply"])
        self.assertTrue(pull_res["sparse_reapply"]["success"])

        # Docs folder was never populated in client tree (cone enforced)
        self.assertFalse((client / "docs").exists())
        self.assertTrue((client / "src" / "code.py").exists())

    def test_cli_status_and_pull_sparse_checkout(self):
        from git_sync.cli import main

        sparse_repo = self.root / "cli_sparse_repo"
        self._init_repo(sparse_repo)
        subprocess.run(
            ["git", "-C", str(sparse_repo), "sparse-checkout", "set", "--cone", "modules"],
            check=True,
            capture_output=True,
        )

        buf = io.StringIO()
        with patch("sys.stdout", buf):
            code = main(["status", "--root", str(self.root), "--no-fetch", "--json", "--compact"])
        self.assertEqual(code, 0)
        out = json.loads(buf.getvalue())
        self.assertIn("sparse_checkout", out)
        self.assertIn("cli_sparse_repo", out["sparse_checkout"])

        # Status text rendering
        buf_text = io.StringIO()
        with patch("sys.stdout", buf_text):
            code_text = main(["status", "--root", str(self.root), "--no-fetch", "--human"])
        self.assertEqual(code_text, 0)
        self.assertIn("sparse(cone:1)", buf_text.getvalue())
        self.assertIn("📐 sparse-checkout: cone mode (1 pattern(s): modules)", buf_text.getvalue())


class TestProtectedBranchAndPushPreflight(unittest.TestCase):
    def setUp(self):
        self.root = _setup_isolated_temp_root(self)

    def _init_repo(self, path: Path) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        run_git(str(path), ["init", "-b", "main"])
        run_git(str(path), ["config", "user.email", "test@example.com"])
        run_git(str(path), ["config", "user.name", "Test User"])
        return path

    def _init_bare_remote(self, path: Path) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        run_git(str(path), ["init", "--bare", "-b", "main"])
        return path

    def test_is_branch_protected(self):
        # Default protected patterns: main, master, release/*, production, prod
        self.assertTrue(is_branch_protected("main"))
        self.assertTrue(is_branch_protected("master"))
        self.assertTrue(is_branch_protected("release/1.0.0"))
        self.assertTrue(is_branch_protected("release/v2"))
        self.assertTrue(is_branch_protected("production"))
        self.assertTrue(is_branch_protected("prod"))

        # Unprotected branch names
        self.assertFalse(is_branch_protected("feature/login"))
        self.assertFalse(is_branch_protected("fix/crash"))
        self.assertFalse(is_branch_protected("dev"))
        self.assertFalse(is_branch_protected("staging"))
        self.assertFalse(is_branch_protected(""))

        # Custom patterns
        custom = ["develop", "stage-*", "stable/*"]
        self.assertTrue(is_branch_protected("develop", custom))
        self.assertTrue(is_branch_protected("stage-alpha", custom))
        self.assertTrue(is_branch_protected("stable/2026", custom))
        self.assertFalse(is_branch_protected("main", custom))

    def test_preflight_push_check_telemetry(self):
        bare_remote = self._init_bare_remote(self.root / "preflight_remote.git")
        local_repo = self._init_repo(self.root / "preflight_repo")

        # Initial commit & push
        (local_repo / "file.txt").write_text("Hello\n")
        run_git(str(local_repo), ["add", "file.txt"])
        run_git(str(local_repo), ["commit", "-m", "init"])
        run_git(str(local_repo), ["remote", "add", "origin", str(bare_remote)])
        run_git(str(local_repo), ["push", "-u", "origin", "main"])

        # Second unpushed commit
        (local_repo / "file.txt").write_text("Hello v2\n")
        run_git(str(local_repo), ["add", "file.txt"])
        run_git(str(local_repo), ["commit", "-m", "second"])

        # Preflight check on main branch
        pre = preflight_push_check(str(local_repo))
        self.assertTrue(pre["passed"])
        self.assertTrue(pre["is_protected"])
        self.assertEqual(pre["ahead"], 1)
        self.assertEqual(pre["behind"], 0)
        self.assertFalse(pre["diverged"])
        self.assertTrue(pre["upstream_configured"])
        self.assertGreaterEqual(pre["latency_seconds"], 0.0)
        self.assertEqual(pre["safety_checks"]["protected_branch_guard"], "PASS")
        self.assertEqual(pre["safety_checks"]["force_push_guard"], "PASS")

        # Check detached HEAD state handling
        head_commit = run_git(str(local_repo), ["rev-parse", "HEAD"]).stdout.strip()
        run_git(str(local_repo), ["checkout", head_commit])
        pre_detached = preflight_push_check(str(local_repo))
        self.assertFalse(pre_detached["passed"])
        self.assertEqual(pre_detached["safety_checks"]["branch_state"], "FAIL")
        self.assertEqual(pre_detached["diagnostic"]["category"], "DETACHED_HEAD")

        # Restore branch
        run_git(str(local_repo), ["checkout", "main"])

    def test_push_repo_force_push_defense_on_protected_branch(self):
        bare_remote = self._init_bare_remote(self.root / "force_defense_remote.git")
        local_repo = self._init_repo(self.root / "force_defense_repo")

        (local_repo / "init.txt").write_text("v1\n")
        run_git(str(local_repo), ["add", "init.txt"])
        run_git(str(local_repo), ["commit", "-m", "Initial commit on main"])
        run_git(str(local_repo), ["remote", "add", "origin", str(bare_remote)])
        run_git(str(local_repo), ["push", "-u", "origin", "main"])

        # Local makes another commit
        (local_repo / "init.txt").write_text("v2 local\n")
        run_git(str(local_repo), ["add", "init.txt"])
        run_git(str(local_repo), ["commit", "-m", "Local override"])

        # Attempt force-push to protected branch 'main' -> MUST BE BLOCKED
        res = push_repo(str(local_repo), force=True)
        self.assertFalse(res["success"])
        self.assertIn("strictly prohibited", res["stderr"])
        self.assertEqual(res["diagnostic"]["category"], "PROTECTED_BRANCH_FORCE_PUSH")
        self.assertTrue(res["preflight"]["force_defended"])
        self.assertEqual(res["preflight"]["safety_checks"]["force_push_guard"], "BLOCKED")

    def test_push_repo_force_push_allowed_on_feature_branch(self):
        bare_remote = self._init_bare_remote(self.root / "feat_remote.git")
        local_repo = self._init_repo(self.root / "feat_repo")

        (local_repo / "main.txt").write_text("main\n")
        run_git(str(local_repo), ["add", "main.txt"])
        run_git(str(local_repo), ["commit", "-m", "main commit"])
        run_git(str(local_repo), ["remote", "add", "origin", str(bare_remote)])
        run_git(str(local_repo), ["push", "-u", "origin", "main"])

        # Create feature branch
        run_git(str(local_repo), ["checkout", "-b", "feature/my-work"])
        (local_repo / "feat.txt").write_text("feature content\n")
        run_git(str(local_repo), ["add", "feat.txt"])
        run_git(str(local_repo), ["commit", "-m", "feature commit"])
        run_git(str(local_repo), ["push", "-u", "origin", "feature/my-work"])

        # Add another commit and push with force=True on feature branch
        (local_repo / "feat.txt").write_text("feature content updated\n")
        run_git(str(local_repo), ["add", "feat.txt"])
        run_git(str(local_repo), ["commit", "--amend", "-m", "feature amended"])

        res = push_repo(str(local_repo), force=True)
        self.assertTrue(res["success"])
        self.assertFalse(res["preflight"]["is_protected"])
        self.assertFalse(res["preflight"]["force_defended"])

    def test_push_repo_block_protected_safeguard(self):
        bare_remote = self._init_bare_remote(self.root / "block_prot_remote.git")
        local_repo = self._init_repo(self.root / "block_prot_repo")

        (local_repo / "data.txt").write_text("v1\n")
        run_git(str(local_repo), ["add", "data.txt"])
        run_git(str(local_repo), ["commit", "-m", "initial"])
        run_git(str(local_repo), ["remote", "add", "origin", str(bare_remote)])
        run_git(str(local_repo), ["push", "-u", "origin", "main"])

        # Second commit
        (local_repo / "data.txt").write_text("v2\n")
        run_git(str(local_repo), ["add", "data.txt"])
        run_git(str(local_repo), ["commit", "-m", "second commit"])

        # Direct push blocked by configuration safeguard
        res_blocked = push_repo(str(local_repo), block_protected=True, allow_protected=False)
        self.assertFalse(res_blocked["success"])
        self.assertIn("blocked by workspace safety policy", res_blocked["stderr"])
        self.assertEqual(res_blocked["diagnostic"]["category"], "PROTECTED_BRANCH_DIRECT_PUSH")

        # Direct push permitted with allow_protected=True
        res_allowed = push_repo(str(local_repo), block_protected=True, allow_protected=True)
        self.assertTrue(res_allowed["success"])

    def test_cli_push_protected_branch_defense_and_flags(self):
        bare_remote = self._init_bare_remote(self.root / "cli_prot_remote.git")
        local_repo = self._init_repo(self.root / "cli_prot_repo")

        (local_repo / "code.txt").write_text("1\n")
        run_git(str(local_repo), ["add", "code.txt"])
        run_git(str(local_repo), ["commit", "-m", "c1"])
        run_git(str(local_repo), ["remote", "add", "origin", str(bare_remote)])
        run_git(str(local_repo), ["push", "-u", "origin", "main"])

        # New unpushed commit
        (local_repo / "code.txt").write_text("2\n")
        run_git(str(local_repo), ["add", "code.txt"])
        run_git(str(local_repo), ["commit", "-m", "c2"])

        # 1. Test CLI push --force on protected branch
        buf_force = io.StringIO()
        with patch("sys.stdout", buf_force):
            code_force = main([
                "push",
                "--root", str(self.root),
                "cli_prot_repo",
                "--force",
                "--json",
            ])
        self.assertEqual(code_force, 1)
        res_force = json.loads(buf_force.getvalue())
        self.assertFalse(res_force[0]["success"])
        self.assertEqual(res_force[0]["diagnostic"]["category"], "PROTECTED_BRANCH_FORCE_PUSH")

        # 2. Test CLI push --block-protected
        buf_block = io.StringIO()
        with patch("sys.stdout", buf_block):
            code_block = main([
                "push",
                "--root", str(self.root),
                "cli_prot_repo",
                "--block-protected",
                "--json",
            ])
        self.assertEqual(code_block, 1)
        res_block = json.loads(buf_block.getvalue())
        self.assertFalse(res_block[0]["success"])
        self.assertEqual(res_block[0]["diagnostic"]["category"], "PROTECTED_BRANCH_DIRECT_PUSH")

        # 3. Test CLI push --block-protected with --allow-protected (dry-run)
        buf_allow = io.StringIO()
        with patch("sys.stdout", buf_allow):
            code_allow = main([
                "push",
                "--root", str(self.root),
                "cli_prot_repo",
                "--block-protected",
                "--allow-protected",
                "--dry-run",
                "--json",
            ])
        self.assertEqual(code_allow, 0)
        res_allow = json.loads(buf_allow.getvalue())
        self.assertTrue(res_allow[0]["success"])
        self.assertTrue(res_allow[0]["dry_run"])

    def test_aux_push_pending_remediation(self):
        bare_remote = self._init_bare_remote(self.root / "aux_rem_test.git")
        local_repo = self._init_repo(self.root / "aux_rem_repo")

        (local_repo / "main.txt").write_text("main\n")
        run_git(str(local_repo), ["add", "main.txt"])
        run_git(str(local_repo), ["commit", "-m", "main c1"])
        run_git(str(local_repo), ["remote", "add", "origin", str(bare_remote)])
        run_git(str(local_repo), ["push", "-u", "origin", "main"])

        # Create aux branch tracking origin
        run_git(str(local_repo), ["checkout", "-b", "aux_feature"])
        (local_repo / "feat.txt").write_text("feat1\n")
        run_git(str(local_repo), ["add", "feat.txt"])
        run_git(str(local_repo), ["commit", "-m", "feat c1"])
        run_git(str(local_repo), ["push", "-u", "origin", "aux_feature"])

        # Second commit on aux_feature (unpushed)
        (local_repo / "feat.txt").write_text("feat2\n")
        run_git(str(local_repo), ["add", "feat.txt"])
        run_git(str(local_repo), ["commit", "-m", "feat c2"])

        # Switch back to main
        run_git(str(local_repo), ["checkout", "main"])

        info = inspect_repo(str(local_repo), str(self.root), do_fetch=False)
        self.assertEqual(info["status"], "AUX_PUSH_PENDING")
        self.assertEqual(info["action_required"], "push_aux")
        self.assertIn("aux_rem_repo", info["remediation"])
        self.assertIn("--sync-branches", info["remediation"])
        self.assertEqual(info["remediation"], "git-sync push aux_rem_repo --sync-branches")

    def test_push_repo_aux_branches(self):
        bare_remote = self._init_bare_remote(self.root / "aux_push_test.git")
        local_repo = self._init_repo(self.root / "aux_push_repo")

        (local_repo / "main.txt").write_text("main\n")
        run_git(str(local_repo), ["add", "main.txt"])
        run_git(str(local_repo), ["commit", "-m", "init"])
        run_git(str(local_repo), ["remote", "add", "origin", str(bare_remote)])
        run_git(str(local_repo), ["push", "-u", "origin", "main"])

        # Auxiliary branch
        run_git(str(local_repo), ["checkout", "-b", "aux_feat"])
        (local_repo / "f.txt").write_text("f1\n")
        run_git(str(local_repo), ["add", "f.txt"])
        run_git(str(local_repo), ["commit", "-m", "feat 1"])
        run_git(str(local_repo), ["push", "-u", "origin", "aux_feat"])

        (local_repo / "f.txt").write_text("f2\n")
        run_git(str(local_repo), ["add", "f.txt"])
        run_git(str(local_repo), ["commit", "-m", "feat 2"])
        run_git(str(local_repo), ["checkout", "main"])

        # 1. With sync_branches=False, aux branch is not pushed
        res_no_sync = push_repo(str(local_repo), sync_branches=False)
        self.assertTrue(res_no_sync["success"])
        self.assertFalse(res_no_sync.get("aux_branches", {}))
        p_c1 = run_git(str(bare_remote), ["rev-list", "--count", "aux_feat"])
        self.assertEqual(p_c1.stdout.strip(), "2")  # init + feat 1

        # 2. Dry run with sync_branches=True
        res_dry = push_repo(str(local_repo), sync_branches=True, dry_run=True)
        self.assertTrue(res_dry["success"])
        self.assertTrue(res_dry["dry_run"])
        self.assertIn("aux_feat", res_dry.get("aux_branches", {}))
        self.assertTrue(res_dry["aux_branches"]["aux_feat"])
        p_c2 = run_git(str(bare_remote), ["rev-list", "--count", "aux_feat"])
        self.assertEqual(p_c2.stdout.strip(), "2")

        # 3. Real push with sync_branches=True
        res_real = push_repo(str(local_repo), sync_branches=True, dry_run=False)
        self.assertTrue(res_real["success"])
        self.assertIn("aux_feat", res_real.get("aux_branches", {}))
        self.assertTrue(res_real["aux_branches"]["aux_feat"])
        p_c3 = run_git(str(bare_remote), ["rev-list", "--count", "aux_feat"])
        self.assertEqual(p_c3.stdout.strip(), "3")  # init + feat 1 + feat 2

    def test_push_repo_aux_branch_safety_defenses(self):
        bare_remote = self._init_bare_remote(self.root / "aux_def_remote.git")
        local_repo = self._init_repo(self.root / "aux_def_repo")

        (local_repo / "main.txt").write_text("main\n")
        run_git(str(local_repo), ["add", "main.txt"])
        run_git(str(local_repo), ["commit", "-m", "init"])
        run_git(str(local_repo), ["remote", "add", "origin", str(bare_remote)])
        run_git(str(local_repo), ["push", "-u", "origin", "main"])

        # Create protected aux branch prod
        run_git(str(local_repo), ["checkout", "-b", "prod"])
        (local_repo / "prod.txt").write_text("p1\n")
        run_git(str(local_repo), ["add", "prod.txt"])
        run_git(str(local_repo), ["commit", "-m", "prod 1"])
        run_git(str(local_repo), ["push", "-u", "origin", "prod"])

        # Commit on prod
        (local_repo / "prod.txt").write_text("p2\n")
        run_git(str(local_repo), ["add", "prod.txt"])
        run_git(str(local_repo), ["commit", "-m", "prod 2"])
        run_git(str(local_repo), ["checkout", "main"])

        # 1. Force push defense on protected aux branch
        res_force = push_repo(
            str(local_repo),
            sync_branches=True,
            force=True,
            protected_branches=["prod"],
        )
        self.assertFalse(res_force["success"])
        self.assertIn("prod", res_force.get("aux_branches", {}))
        self.assertFalse(res_force["aux_branches"]["prod"])
        self.assertEqual(
            res_force.get("aux_diagnostics", {}).get("prod", {}).get("category"),
            "PROTECTED_BRANCH_FORCE_PUSH",
        )

        # 2. Block protected direct push on aux branch
        res_blocked = push_repo(
            str(local_repo),
            sync_branches=True,
            block_protected=True,
            allow_protected=False,
            protected_branches=["prod"],
        )
        self.assertFalse(res_blocked["success"])
        self.assertFalse(res_blocked["aux_branches"]["prod"])
        self.assertEqual(
            res_blocked.get("aux_diagnostics", {}).get("prod", {}).get("category"),
            "PROTECTED_BRANCH_DIRECT_PUSH",
        )

        # 3. Allow protected override on aux branch
        res_allowed = push_repo(
            str(local_repo),
            sync_branches=True,
            block_protected=True,
            allow_protected=True,
            protected_branches=["prod"],
        )
        self.assertTrue(res_allowed["success"])
        self.assertTrue(res_allowed["aux_branches"]["prod"])

        # 4. Divergence guard on auxiliary branch
        # Create diverged_aux branch
        run_git(str(local_repo), ["checkout", "-b", "diverged_aux"])
        (local_repo / "div.txt").write_text("d1\n")
        run_git(str(local_repo), ["add", "div.txt"])
        run_git(str(local_repo), ["commit", "-m", "div 1"])
        run_git(str(local_repo), ["push", "-u", "origin", "diverged_aux"])

        # Advance remote with commit from second clone
        clone_dir = self.root / "div_clone"
        run_git(str(self.root), ["clone", str(bare_remote), "div_clone"])
        run_git(str(clone_dir), ["config", "user.name", "Test User"])
        run_git(str(clone_dir), ["checkout", "diverged_aux"])
        (clone_dir / "div_remote.txt").write_text("remote advance\n")
        run_git(str(clone_dir), ["add", "div_remote.txt"])
        run_git(str(clone_dir), ["commit", "-m", "remote commit"])
        run_git(str(clone_dir), ["push", "origin", "diverged_aux"])

        # Add local commit on diverged_aux
        (local_repo / "div_local.txt").write_text("local advance\n")
        run_git(str(local_repo), ["add", "div_local.txt"])
        run_git(str(local_repo), ["commit", "-m", "local commit"])
        run_git(str(local_repo), ["fetch", "origin"])
        run_git(str(local_repo), ["checkout", "main"])

        # Push with sync_branches should block divergent aux branch
        res_div = push_repo(str(local_repo), sync_branches=True)
        self.assertFalse(res_div["success"])
        self.assertIn("diverged_aux", res_div.get("aux_branches", {}))
        self.assertFalse(res_div["aux_branches"]["diverged_aux"])
        self.assertEqual(
            res_div.get("aux_diagnostics", {}).get("diverged_aux", {}).get("category"),
            "DIVERGED",
        )

    def test_cli_push_smart_disambiguation_and_aux_branches(self):
        bare_remote = self._init_bare_remote(self.root / "cli_smart_remote.git")
        local_repo = self._init_repo(self.root / "cli_smart_repo")

        (local_repo / "main.txt").write_text("main\n")
        run_git(str(local_repo), ["add", "main.txt"])
        run_git(str(local_repo), ["commit", "-m", "init"])
        run_git(str(local_repo), ["remote", "add", "origin", str(bare_remote)])
        run_git(str(local_repo), ["push", "-u", "origin", "main"])

        # Create aux branch ahead of upstream
        run_git(str(local_repo), ["checkout", "-b", "feat_smart"])
        (local_repo / "f.txt").write_text("f1\n")
        run_git(str(local_repo), ["add", "f.txt"])
        run_git(str(local_repo), ["commit", "-m", "f1"])
        run_git(str(local_repo), ["push", "-u", "origin", "feat_smart"])

        (local_repo / "f.txt").write_text("f2\n")
        run_git(str(local_repo), ["add", "f.txt"])
        run_git(str(local_repo), ["commit", "-m", "f2"])
        run_git(str(local_repo), ["checkout", "main"])

        # 1. Test CLI smart disambiguation: git-sync push <repo> --all
        buf_all = io.StringIO()
        with patch("sys.stdout", buf_all):
            code_all = main([
                "push",
                "cli_smart_repo",
                "--all",
                "--root", str(self.root),
                "--json",
            ])
        self.assertEqual(code_all, 0)
        res_all = json.loads(buf_all.getvalue())
        self.assertEqual(len(res_all), 1)
        self.assertTrue(res_all[0]["success"])
        self.assertIn("feat_smart", res_all[0].get("aux_branches", {}))
        self.assertTrue(res_all[0]["aux_branches"]["feat_smart"])

        # 2. Test CLI --all-branches alias
        (local_repo / "feat_smart_f3.txt").write_text("f3\n")
        run_git(str(local_repo), ["checkout", "feat_smart"])
        run_git(str(local_repo), ["add", "feat_smart_f3.txt"])
        run_git(str(local_repo), ["commit", "-m", "f3"])
        run_git(str(local_repo), ["checkout", "main"])

        buf_alias = io.StringIO()
        with patch("sys.stdout", buf_alias):
            code_alias = main([
                "push",
                "cli_smart_repo",
                "--all-branches",
                "--root", str(self.root),
                "--json",
            ])
        self.assertEqual(code_alias, 0)
        res_alias = json.loads(buf_alias.getvalue())
        self.assertTrue(res_alias[0]["success"])
        self.assertTrue(res_alias[0]["aux_branches"]["feat_smart"])

        # 3. Test CLI --no-sync-branches
        (local_repo / "feat_smart_f4.txt").write_text("f4\n")
        run_git(str(local_repo), ["checkout", "feat_smart"])
        run_git(str(local_repo), ["add", "feat_smart_f4.txt"])
        run_git(str(local_repo), ["commit", "-m", "f4"])
        run_git(str(local_repo), ["checkout", "main"])

        buf_no_sync = io.StringIO()
        with patch("sys.stdout", buf_no_sync):
            code_no_sync = main([
                "push",
                "cli_smart_repo",
                "--no-sync-branches",
                "--root", str(self.root),
                "--json",
            ])
        self.assertEqual(code_no_sync, 0)
        res_no_sync = json.loads(buf_no_sync.getvalue())
        self.assertFalse(res_no_sync[0].get("aux_branches", {}))

        # 4. Test terminal output and preview mode
        buf_prev = io.StringIO()
        with patch("sys.stdout", buf_prev):
            code_prev = main([
                "push",
                "cli_smart_repo",
                "--preview",
                "--root", str(self.root),
                "--human",
            ])
        self.assertEqual(code_prev, 0)
        prev_out = buf_prev.getvalue()
        self.assertIn("auxiliary branch(es) pending push", prev_out)

        # 5. Test render_push_item with aux branches
        buf_render = io.StringIO()
        with patch("sys.stdout", buf_render):
            code_render = main([
                "push",
                "cli_smart_repo",
                "--sync-branches",
                "--dry-run",
                "--root", str(self.root),
                "--human",
            ])
        self.assertEqual(code_render, 0)
        render_out = buf_render.getvalue()
        self.assertIn("Auxiliary branch 'feat_smart': push planned", render_out)



class TestGitLFSSupport(unittest.TestCase):
    """
    Test suite for Git LFS object tracking, bandwidth-aware fetch controls,
    and diagnostics across core engine, CLI status/doctor/pull commands.
    """

    def setUp(self):
        self.root = _setup_isolated_temp_root(self)

    def _init_repo(self, path: Path) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        run_git(str(path), ["init", "-b", "main"])
        run_git(str(path), ["config", "user.email", "test@example.com"])
        run_git(str(path), ["config", "user.name", "Test User"])
        (path / "README.md").write_text("# Test Repo\n", encoding="utf-8")
        run_git(str(path), ["add", "README.md"])
        run_git(str(path), ["commit", "-m", "chore: initial commit"])
        return path

    def test_is_lfs_pointer_file(self):
        repo = self._init_repo(self.root / "lfs_detect")
        ptr_file = repo / "weights.bin"
        ptr_content = (
            "version https://git-lfs.github.com/spec/v1\n"
            "oid sha256:4d7a214614ab2935c943f9e0ff69d22ecd5421d0fecf22c92494617723297f3c\n"
            "size 1234567\n"
        )
        ptr_file.write_text(ptr_content, encoding="utf-8")
        self.assertTrue(is_lfs_pointer_file(str(ptr_file)))

        regular_file = repo / "notes.txt"
        regular_file.write_text("Just some notes\n", encoding="utf-8")
        self.assertFalse(is_lfs_pointer_file(str(regular_file)))

        self.assertFalse(is_lfs_pointer_file(str(repo / "nonexistent.bin")))

    def test_format_bytes_human(self):
        self.assertEqual(format_bytes_human(500), "500 B")
        self.assertEqual(format_bytes_human(1024), "1.0 KB")
        self.assertEqual(format_bytes_human(1024 * 512), "512.0 KB")
        self.assertEqual(format_bytes_human(1024 * 1024 * 15), "15.0 MB")
        self.assertEqual(format_bytes_human(1024 * 1024 * 1024 * 2), "2.00 GB")

    def test_get_lfs_info_no_lfs(self):
        repo = self._init_repo(self.root / "no_lfs")
        info = get_lfs_info(str(repo))
        self.assertFalse(info["has_lfs"])
        self.assertEqual(info["files_count"], 0)
        self.assertEqual(info["pointers_count"], 0)
        self.assertEqual(info["patterns"], [])

    def test_get_lfs_info_with_gitattributes(self):
        repo = self._init_repo(self.root / "with_lfs")
        (repo / ".gitattributes").write_text("*.onnx filter=lfs diff=lfs merge=lfs -text\n", encoding="utf-8")

        model_file = repo / "model.onnx"
        model_file.write_text(
            "version https://git-lfs.github.com/spec/v1\n"
            "oid sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08\n"
            "size 9876543\n",
            encoding="utf-8"
        )
        run_git(str(repo), ["add", ".gitattributes", "model.onnx"])
        run_git(str(repo), ["commit", "-m", "feat: add lfs model pointer"])

        info = get_lfs_info(str(repo))
        self.assertTrue(info["has_lfs"])
        self.assertIn("*.onnx", info["patterns"])
        self.assertGreaterEqual(info["files_count"], 1)
        self.assertGreaterEqual(info["pointers_count"], 1)

    def test_bulk_cache_lfs_info(self):
        from git_sync.telemetry import BulkCache
        repo = self._init_repo(self.root / "cached_lfs_repo")
        (repo / ".gitattributes").write_text("*.psd filter=lfs\n", encoding="utf-8")

        cache = BulkCache(enabled=True)
        info1 = cache.get_lfs_info(str(repo))
        self.assertTrue(info1["has_lfs"])
        self.assertEqual(cache.stats["cached_lfs"], 1)

        info2 = cache.get_lfs_info(str(repo))
        self.assertEqual(info2["pattern_count"], 1)
        self.assertGreaterEqual(cache.stats["hits"], 1)

        cache.invalidate(str(repo))
        self.assertEqual(cache.stats["cached_lfs"], 0)

    def test_inspect_git_lfs_probe(self):
        with patch("subprocess.run") as mock_subproc:
            mock_subproc.return_value.returncode = 0
            mock_subproc.return_value.stdout = "git-lfs/3.4.0 (GitHub; linux amd64; go 1.20.5)\n"
            res = inspect_git_lfs(timeout=5)
            self.assertTrue(res["installed"])
            self.assertIn("git-lfs/3.4.0", res["version"])

        with patch("subprocess.run", side_effect=FileNotFoundError):
            res = inspect_git_lfs(timeout=5)
            self.assertFalse(res["installed"])
            self.assertIsNone(res["version"])

    def test_inspect_repo_integrates_lfs(self):
        from git_sync.core import inspect_repo
        repo = self._init_repo(self.root / "inspect_lfs_repo")
        (repo / ".gitattributes").write_text("*.bin filter=lfs\n", encoding="utf-8")
        run_git(str(repo), ["add", ".gitattributes"])
        run_git(str(repo), ["commit", "-m", "chore: add lfs tracking"])

        status = inspect_repo(str(repo), str(self.root))
        self.assertTrue(status.get("has_lfs"))
        self.assertIn("lfs", status)
        self.assertTrue(status["lfs"]["has_lfs"])
        self.assertIn("*.bin", status["lfs"]["patterns"])

    def test_pull_repo_bandwidth_controls(self):
        from git_sync.core import pull_repo
        remote = self.root / "remote_lfs.git"
        remote.mkdir(parents=True, exist_ok=True)
        run_git(str(remote), ["init", "--bare", "-b", "main"])

        repo = self._init_repo(self.root / "pull_lfs_repo")
        run_git(str(repo), ["remote", "add", "origin", str(remote)])
        run_git(str(repo), ["push", "-u", "origin", "main"])

        (repo / ".gitattributes").write_text("*.bin filter=lfs\n", encoding="utf-8")
        run_git(str(repo), ["add", ".gitattributes"])
        run_git(str(repo), ["commit", "-m", "chore: add gitattributes"])
        run_git(str(repo), ["push", "origin", "main"])

        res_no_lfs = pull_repo(str(repo), no_lfs=True)
        self.assertTrue(res_no_lfs["success"])
        self.assertIn("lfs", res_no_lfs)
        self.assertTrue(res_no_lfs["lfs"]["skipped"])

        res_lfs = pull_repo(str(repo), lfs=True, dry_run=True)
        self.assertTrue(res_lfs["success"])
        self.assertTrue(res_lfs["dry_run"])
        self.assertTrue(res_lfs["lfs"]["fetched"])

    def test_cli_status_and_doctor_lfs_json(self):
        repo = self._init_repo(self.root / "cli_lfs_repo")
        (repo / ".gitattributes").write_text("*.weights filter=lfs\n", encoding="utf-8")
        run_git(str(repo), ["add", ".gitattributes"])
        run_git(str(repo), ["commit", "-m", "chore: add gitattributes"])

        buf_status = io.StringIO()
        with patch("sys.stdout", buf_status):
            code = main(["status", "--root", str(self.root), "--json", "--full"])
        self.assertEqual(code, 0)
        data = json.loads(buf_status.getvalue())
        items = data.get("items", [])
        lfs_repo_entry = next((r for r in items if r["rel_path"] == "cli_lfs_repo"), None)
        self.assertIsNotNone(lfs_repo_entry)
        self.assertTrue(lfs_repo_entry.get("has_lfs"))
        self.assertIn("lfs", lfs_repo_entry)
        self.assertIn("has_lfs", data)
        self.assertIn("cli_lfs_repo", data["has_lfs"])

        # Table output check
        buf_table = io.StringIO()
        with patch("sys.stdout", buf_table):
            code_tbl = main(["status", "--root", str(self.root), "--no-fetch", "--human"])
        self.assertEqual(code_tbl, 0)
        self.assertIn("lfs", buf_table.getvalue())

        buf_doc = io.StringIO()
        with patch("sys.stdout", buf_doc):
            code_doc = main(["doctor", "--root", str(self.root), "--json"])
        self.assertEqual(code_doc, 0)
        doc_data = json.loads(buf_doc.getvalue())
        self.assertIn("git_lfs", doc_data)
        self.assertIn("lfs_repos", doc_data)
        self.assertIn("cli_lfs_repo", doc_data["lfs_repos"])

        # Doctor text output check
        buf_doc_txt = io.StringIO()
        with patch("sys.stdout", buf_doc_txt):
            main(["doctor", "--root", str(self.root), "--human"])
        self.assertIn("Git LFS", buf_doc_txt.getvalue())


if __name__ == "__main__":
    unittest.main()
