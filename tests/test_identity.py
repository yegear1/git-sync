"""
Hermetic unit and CLI tests for Git commit identity audit & standardization (`git-sync identity`).

# INVARIANT: All tests isolate HOME, XDG_CONFIG_HOME, and GIT_CONFIG_SYSTEM so host ~/.gitconfig is never touched.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from git_sync.cli import main
from git_sync.config import DEFAULT_CONFIG_TEMPLATE, load_config, resolve_config
from git_sync.core import (
    apply_identities,
    audit_identities,
    check_credentials_sanity,
    get_global_identity,
    inspect_repo_identity,
    is_noreply_email,
    set_global_identity,
    set_repo_identity,
)
from git_sync.installer import generate_completion_script
from git_sync.ui.formatters import (
    compact_doctor_report,
    compact_identity_report,
    print_doctor_report,
)


def _init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(path)], check=True, capture_output=True, text=True)


class TestGitIdentityEngineAndCLI(unittest.TestCase):
    """Hermetic tests for engine/identity.py, config.py, doctor integration, and CLI."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.fake_home = self.base / "home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self.fake_xdg = self.base / "xdg"
        self.fake_xdg.mkdir(parents=True, exist_ok=True)
        self.ws_root = self.base / "workspace"
        self.ws_root.mkdir(parents=True, exist_ok=True)

        self.env_patch = patch.dict(
            os.environ,
            {
                "HOME": str(self.fake_home),
                "XDG_CONFIG_HOME": str(self.fake_xdg),
                "GIT_CONFIG_GLOBAL": str(self.fake_home / ".gitconfig"),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_TERMINAL_PROMPT": "0",
            },
            clear=False,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

        # Clear any inherited GIT_SYNC_* vars that could leak from host environment
        for key in list(os.environ.keys()):
            if key.startswith("GIT_SYNC_"):
                p = patch.dict(os.environ, {key: ""})
                p.start()
                self.addCleanup(p.stop)

        # Isolate cwd to ws_root so ./.git-sync.json discovery is scoped to the temp dir
        self.cwd_patch = patch("pathlib.Path.cwd", return_value=self.ws_root)
        self.cwd_patch.start()
        self.addCleanup(self.cwd_patch.stop)

    def _invoke(self, argv: list[str]) -> tuple[int, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = main(argv)
        return code, buf.getvalue()

    def _invoke_json(self, argv: list[str]) -> tuple[int, dict[str, Any]]:
        code, out = self._invoke(argv)
        return code, json.loads(out)

    def test_is_noreply_email_patterns(self) -> None:
        self.assertTrue(is_noreply_email("105177734+yegear1@users.noreply.github.com"))
        self.assertTrue(is_noreply_email("yegear1@users.noreply.github.com"))
        self.assertTrue(is_noreply_email("12345-dev@users.noreply.gitlab.com"))
        self.assertTrue(is_noreply_email("user@noreply.codeberg.org"))
        self.assertTrue(is_noreply_email("noreply@example.com"))

        self.assertFalse(is_noreply_email("alice@gmail.com"))
        self.assertFalse(is_noreply_email("dev@company.com"))
        self.assertFalse(is_noreply_email(""))
        self.assertFalse(is_noreply_email(None))
        self.assertFalse(is_noreply_email("not-an-email"))

    def test_global_and_repo_identity_classification(self) -> None:
        repo_match = self.ws_root / "repo-match"
        repo_mismatch = self.ws_root / "repo-mismatch"
        repo_personal = self.ws_root / "repo-personal"
        _init_git_repo(repo_match)
        _init_git_repo(repo_mismatch)
        _init_git_repo(repo_personal)

        # Initially global is unset -> UNSET
        g_unset = get_global_identity()
        self.assertFalse(g_unset["configured"])
        rec_unset = inspect_repo_identity(str(repo_match), root_dir=str(self.ws_root))
        self.assertEqual(rec_unset["status"], "UNSET")
        self.assertFalse(rec_unset["ok"])

        # Set global noreply identity inside isolated HOME
        set_res = set_global_identity(
            name="yegear1",
            email="105177734+yegear1@users.noreply.github.com",
        )
        self.assertTrue(set_res["success"])
        self.assertTrue(set_res["changed"])

        g_set = get_global_identity()
        self.assertTrue(g_set["configured"])
        self.assertTrue(g_set["is_noreply"])
        self.assertFalse(g_set["personal_email_detected"])

        # Local overrides on mismatch and personal repos
        set_repo_identity(
            str(repo_mismatch),
            name="other-user",
            email="999+other@users.noreply.github.com",
            root_dir=str(self.ws_root),
        )
        set_repo_identity(
            str(repo_personal),
            name="yegear1",
            email="yegear1@gmail.com",
            root_dir=str(self.ws_root),
        )

        report = audit_identities(
            root_dir=str(self.ws_root),
            expected_name="yegear1",
            expected_email="105177734+yegear1@users.noreply.github.com",
            require_noreply=True,
        )
        self.assertEqual(report["total"], 3)
        self.assertEqual(report["matched"], 1)
        self.assertEqual(report["mismatched"], 2)  # mismatch + personal email mismatch against expected_email
        self.assertEqual(report["local_overrides"], 2)
        self.assertFalse(report["ok"])

        # Without expected_email, repo-personal is flagged as PERSONAL_EMAIL
        report_policy = audit_identities(root_dir=str(self.ws_root), require_noreply=True)
        statuses = {item["rel_path"]: item["status"] for item in report_policy["items"]}
        self.assertEqual(statuses["repo-match"], "CONFIGURED")
        self.assertEqual(statuses["repo-mismatch"], "CONFIGURED")
        self.assertEqual(statuses["repo-personal"], "PERSONAL_EMAIL")
        self.assertEqual(report_policy["personal_email"], 1)
        self.assertFalse(report_policy["ok"])

        # Allowing personal email marks repo-personal as CONFIGURED
        report_allow = audit_identities(root_dir=str(self.ws_root), require_noreply=False)
        self.assertTrue(report_allow["ok"])
        self.assertEqual(report_allow["personal_email"], 0)

    def test_unset_local_and_dry_run_invariant(self) -> None:
        repo = self.ws_root / "repo-a"
        _init_git_repo(repo)
        set_global_identity(name="yegear1", email="105177734+yegear1@users.noreply.github.com")
        set_repo_identity(str(repo), name="stale", email="stale@gmail.com", root_dir=str(self.ws_root))

        git_config_before = (repo / ".git" / "config").read_text(encoding="utf-8")
        # Dry-run must not mutate .git/config
        dry_res = set_repo_identity(
            str(repo),
            unset_local=True,
            dry_run=True,
            root_dir=str(self.ws_root),
        )
        self.assertTrue(dry_res["success"])
        self.assertTrue(dry_res["dry_run"])
        self.assertTrue(dry_res["changed"])
        self.assertEqual((repo / ".git" / "config").read_text(encoding="utf-8"), git_config_before)

        # Actual unset restores global inheritance
        real_res = set_repo_identity(str(repo), unset_local=True, root_dir=str(self.ws_root))
        self.assertTrue(real_res["success"])
        self.assertTrue(real_res["changed"])
        rec = inspect_repo_identity(
            str(repo),
            expected_name="yegear1",
            expected_email="105177734+yegear1@users.noreply.github.com",
            root_dir=str(self.ws_root),
        )
        self.assertFalse(rec["has_local_override"])
        self.assertEqual(rec["status"], "MATCH")

        # Global dry-run must not alter ~/.gitconfig
        global_cfg_before = (self.fake_home / ".gitconfig").read_text(encoding="utf-8")
        g_dry = set_global_identity(name="new-name", email="new@users.noreply.github.com", dry_run=True)
        self.assertTrue(g_dry["dry_run"])
        self.assertTrue(g_dry["changed"])
        self.assertEqual((self.fake_home / ".gitconfig").read_text(encoding="utf-8"), global_cfg_before)

    def test_config_identity_profiles_and_env_vars(self) -> None:
        self.assertIn("identity", DEFAULT_CONFIG_TEMPLATE)
        self.assertTrue(DEFAULT_CONFIG_TEMPLATE["identity"]["require_noreply"])

        raw = {
            "root": str(self.ws_root),
            "identity": {
                "name": "yegear1",
                "email": "105177734+yegear1@users.noreply.github.com",
                "require_noreply": True,
            },
            "profiles": {
                "work": {
                    "identity": {
                        "name": "Alice Corp",
                        "email": "alice@corp.example.com",
                    }
                },
                "work-strict": {
                    "identity": {
                        "name": "Alice Corp",
                        "email": "alice@corp.example.com",
                        "require_noreply": True,
                    }
                },
            },
        }
        cfg_base = resolve_config(raw)
        self.assertEqual(cfg_base.identity_name, "yegear1")
        self.assertEqual(cfg_base.identity_email, "105177734+yegear1@users.noreply.github.com")
        self.assertTrue(cfg_base.identity_require_noreply)
        self.assertEqual(
            cfg_base.to_dict()["identity"],
            {
                "name": "yegear1",
                "email": "105177734+yegear1@users.noreply.github.com",
                "require_noreply": True,
            },
        )

        # Profile setting a non-noreply email without require_noreply defaults require_noreply to False
        cfg_work = resolve_config(raw, profile_name="work")
        self.assertEqual(cfg_work.identity_name, "Alice Corp")
        self.assertEqual(cfg_work.identity_email, "alice@corp.example.com")
        self.assertFalse(cfg_work.identity_require_noreply)

        # Explicit require_noreply=True inside profile is preserved
        cfg_strict = resolve_config(raw, profile_name="work-strict")
        self.assertTrue(cfg_strict.identity_require_noreply)

        # Environment variables override file config
        cfg_file = self.ws_root / ".git-sync.json"
        cfg_file.write_text(json.dumps(raw), encoding="utf-8")
        with patch.dict(
            os.environ,
            {
                "GIT_SYNC_IDENTITY_NAME": "env-user",
                "GIT_SYNC_IDENTITY_EMAIL": "env-user@gmail.com",
                "GIT_SYNC_IDENTITY_REQUIRE_NOREPLY": "0",
            },
        ):
            cfg_env = load_config(config_path=str(cfg_file))
        self.assertEqual(cfg_env.identity_name, "env-user")
        self.assertEqual(cfg_env.identity_email, "env-user@gmail.com")
        self.assertFalse(cfg_env.identity_require_noreply)

    def test_cli_identity_check_defaults_compact_full_and_missing(self) -> None:
        repo_ok = self.ws_root / "repo-ok"
        repo_bad = self.ws_root / "repo-bad"
        _init_git_repo(repo_ok)
        _init_git_repo(repo_bad)

        set_global_identity(name="yegear1", email="105177734+yegear1@users.noreply.github.com")
        set_repo_identity(str(repo_bad), name="yegear1", email="personal@gmail.com", root_dir=str(self.ws_root))

        # Default action is `check`, default output is compact JSON (anomalies only)
        code, payload = self._invoke_json(["--root", str(self.ws_root), "identity"])
        self.assertEqual(code, 1)
        self.assertEqual(payload["total"], 2)
        self.assertEqual(payload["personal_email"], 1)
        self.assertEqual(len(payload["items"]), 1)
        self.assertEqual(payload["items"][0]["rel_path"], "repo-bad")

        # Full JSON includes all repos
        code_full, payload_full = self._invoke_json(["--root", str(self.ws_root), "identity", "check", "--full"])
        self.assertEqual(code_full, 1)
        self.assertEqual(len(payload_full["items"]), 2)

        # --allow-personal-email / --no-require-noreply passes
        code_allow, payload_allow = self._invoke_json(
            ["--root", str(self.ws_root), "identity", "--allow-personal-email"]
        )
        self.assertEqual(code_allow, 0)
        self.assertTrue(payload_allow["ok"])

        # Positional repo targeting without typing `check`
        code_pos, payload_pos = self._invoke_json(["--root", str(self.ws_root), "identity", "repo-ok"])
        self.assertEqual(code_pos, 0)
        self.assertEqual(payload_pos["total"], 1)

        # Missing positional target emits REPO_NOT_FOUND with exit code 1
        code_miss, payload_miss = self._invoke_json(["--root", str(self.ws_root), "identity", "nonexistent-repo"])
        self.assertEqual(code_miss, 1)
        self.assertFalse(payload_miss["ok"])
        self.assertEqual(payload_miss["not_found"][0]["error"], "REPO_NOT_FOUND")

        # Human output renders cleanly
        code_hum, out_hum = self._invoke(["--root", str(self.ws_root), "identity", "--human"])
        self.assertEqual(code_hum, 1)
        self.assertIn("GIT COMMIT IDENTITY AUDIT", out_hum)
        self.assertIn("repo-bad", out_hum)

    def test_cli_identity_set_preview_confirm_and_from_config(self) -> None:
        repo1 = self.ws_root / "repo1"
        repo2 = self.ws_root / "repo2"
        _init_git_repo(repo1)
        _init_git_repo(repo2)

        cfg_file = self.ws_root / ".git-sync.json"
        cfg_file.write_text(
            json.dumps(
                {
                    "root": str(self.ws_root),
                    "identity": {
                        "name": "yegear1",
                        "email": "105177734+yegear1@users.noreply.github.com",
                        "require_noreply": True,
                    },
                }
            ),
            encoding="utf-8",
        )

        # Missing target fails
        code_no_tgt, err_tgt = self._invoke_json(["--config", str(cfg_file), "identity", "set", "--from-config"])
        self.assertEqual(code_no_tgt, 1)
        self.assertIn("error", err_tgt)

        # Missing operation fails
        code_no_op, err_op = self._invoke_json(["--config", str(cfg_file), "identity", "set", "--all"])
        self.assertEqual(code_no_op, 1)
        self.assertIn("error", err_op)

        # --preview in JSON mode does not mutate
        code_prev, prev_payload = self._invoke_json(
            ["--config", str(cfg_file), "identity", "set", "--all", "--from-config", "--preview"]
        )
        self.assertEqual(code_prev, 0)
        self.assertTrue(prev_payload["preview"])
        self.assertEqual(prev_payload["total"], 2)
        self.assertEqual(inspect_repo_identity(str(repo1))["status"], "UNSET")

        # --confirm in JSON mode fails fast without hanging
        code_conf, conf_payload = self._invoke_json(
            ["--config", str(cfg_file), "identity", "set", "--all", "--from-config", "--confirm", "--json"]
        )
        self.assertEqual(code_conf, 1)
        self.assertIn("Pass --yes to confirm", conf_payload["error"])

        # --confirm with -y applies cleanly
        code_yes, yes_payload = self._invoke_json(
            ["--config", str(cfg_file), "identity", "set", "--all", "--from-config", "--confirm", "-y"]
        )
        self.assertEqual(code_yes, 0)
        self.assertTrue(yes_payload["ok"])
        self.assertEqual(yes_payload["changed"], 2)

        # Human interactive --confirm with 'n' aborts without changes
        set_repo_identity(str(repo1), name="other", email="other@gmail.com")
        with patch("builtins.input", return_value="n"):
            code_hum_no, _ = self._invoke(
                ["--config", str(cfg_file), "identity", "set", "repo1", "--unset-local", "--confirm", "--human"]
            )
        self.assertEqual(code_hum_no, 0)
        self.assertEqual(inspect_repo_identity(str(repo1))["local_email"], "other@gmail.com")

        # Global set via CLI (isolated HOME) + unset-local on repos
        code_g, g_payload = self._invoke_json(
            ["--config", str(cfg_file), "identity", "set", "--global", "--all", "--from-config", "--unset-local"]
        )
        self.assertEqual(code_g, 0)
        self.assertTrue(g_payload["global_result"]["success"])
        code_chk, chk_payload = self._invoke_json(["--config", str(cfg_file), "identity", "check"])
        self.assertEqual(code_chk, 0)
        self.assertTrue(chk_payload["ok"])
        self.assertEqual(chk_payload["local_overrides"], 0)

    def test_doctor_integration_preserves_ok_and_warns_on_personal_email(self) -> None:
        repo = self.ws_root / "repo-personal"
        _init_git_repo(repo)
        set_global_identity(name="yegear1", email="yegear1@gmail.com")

        sanity = check_credentials_sanity(str(self.ws_root), test_remotes=False)
        # Backward compatibility: identity warnings do not break sanity['ok']
        self.assertTrue(sanity["ok"])
        self.assertIn("identity", sanity)
        self.assertEqual(sanity["identity"]["personal_email"], 1)
        self.assertTrue(any("non-noreply" in w for w in sanity["warnings"]))

        # Compact doctor filters identity items to anomalies only while preserving source report
        original = deepcopy(sanity)
        compacted = compact_doctor_report(sanity)
        self.assertEqual(sanity, original)
        self.assertEqual(len(compacted["identity"]["items"]), 1)

        # Human doctor report prints identity section
        buf = io.StringIO()
        with redirect_stdout(buf):
            print_doctor_report(sanity)
        self.assertIn("GIT COMMIT IDENTITY AUDIT", buf.getvalue())

    def test_completion_scripts_include_identity_subcommand(self) -> None:
        bash_script = generate_completion_script("bash")
        self.assertIn("identity)", bash_script)
        self.assertIn("check set", bash_script)
        self.assertIn("--unset-local", bash_script)
        self.assertIn("--allow-personal-email", bash_script)

        zsh_script = generate_completion_script("zsh")
        self.assertIn("identity:Audit or standardize Git commit identity", zsh_script)
        self.assertIn("--from-config", zsh_script)
        self.assertIn("--unset-local", zsh_script)

    def test_apply_identities_serializes_worktrees_cleanly(self) -> None:
        main_repo = self.ws_root / "main-repo"
        _init_git_repo(main_repo)
        subprocess.run(
            ["git", "-C", str(main_repo), "-c", "user.name=Init", "-c", "user.email=init@users.noreply.github.com", "commit", "--allow-empty", "-m", "init"],
            check=True,
            capture_output=True,
            text=True,
        )
        wt_repo = self.ws_root / "main-repo-wt"
        subprocess.run(
            ["git", "-C", str(main_repo), "worktree", "add", "-b", "feat/wt", str(wt_repo)],
            check=True,
            capture_output=True,
            text=True,
        )

        res = apply_identities(
            root_dir=str(self.ws_root),
            repos=[str(main_repo), str(wt_repo)],
            name="yegear1",
            email="105177734+yegear1@users.noreply.github.com",
            workers=4,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["errors"], 0)
        rec_wt = inspect_repo_identity(str(wt_repo), root_dir=str(self.ws_root))
        self.assertTrue(rec_wt["is_worktree"])
        self.assertEqual(rec_wt["email"], "105177734+yegear1@users.noreply.github.com")


if __name__ == "__main__":
    unittest.main()
