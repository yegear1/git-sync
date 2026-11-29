"""
Git commit identity (user.name / user.email) audit, privacy validation, and bulk standardization.

# INVARIANT: Zero external dependencies; standard library only.
# INVARIANT: All git subprocesses enforce GIT_TERMINAL_PROMPT=0 and explicit timeouts.
"""

from __future__ import annotations

import concurrent.futures
import os
import subprocess
from pathlib import Path
from typing import Any

from git_sync.engine.concurrency import DEFAULT_WORKERS, AdaptiveConcurrencyController
from git_sync.engine.topology import get_repo_git_dir
from git_sync.engine.types import (
    GitIdentityScopeDict,
    IdentityAuditReport,
    IdentityMutationResult,
    RepoIdentityRecord,
)

_NOREPLY_EXACT_DOMAINS = frozenset({
    "users.noreply.github.com",
    "noreply.github.com",
    "users.noreply.gitlab.com",
    "noreply.gitlab.com",
    "noreply.codeberg.org",
    "noreply.gitea.com",
    "users.noreply.gitea.com",
    "users.noreply.bitbucket.org",
})


def _get_git_env() -> dict[str, str]:
    from git_sync.engine.git import get_git_env
    return get_git_env()


def _run_git(repo_path: str, args: list[str], timeout: int = 5) -> subprocess.CompletedProcess[str]:
    from git_sync.engine.git import run_git
    return run_git(repo_path, args, timeout=timeout)


def _discover_repos(root_dir: str, exclude: list[str] | None = None) -> list[str]:
    from git_sync.engine.git import discover_repos
    return discover_repos(root_dir, exclude=exclude)


def is_noreply_email(email: str | None) -> bool:
    """
    Determine whether an email address is a Git hosting provider noreply address.
    Recognizes GitHub (*@users.noreply.github.com), GitLab (*@users.noreply.gitlab.com),
    Codeberg/Gitea/Bitbucket noreply domains, and explicit noreply local-parts.
    """
    if not email or not isinstance(email, str):
        return False
    addr = email.strip().lower()
    if "@" not in addr or " " in addr:
        return False
    local_part, _, domain = addr.rpartition("@")
    if not local_part or not domain or "." not in domain:
        return False

    if domain in _NOREPLY_EXACT_DOMAINS:
        return True
    if domain.startswith("users.noreply.") or domain.startswith("noreply."):
        return True
    if any(
        domain.endswith(suffix)
        for suffix in (
            ".users.noreply.github.com",
            ".noreply.github.com",
            ".users.noreply.gitlab.com",
            ".noreply.gitlab.com",
        )
    ):
        return True
    if local_part == "noreply" or local_part.startswith("noreply+") or local_part.endswith("+noreply"):
        return True
    return False


def _parse_show_origin_output(stdout: str) -> tuple[str | None, str | None]:
    """Parse `git config --show-origin --get <key>` output into `(value, origin)`."""
    lines = [ln for ln in stdout.splitlines() if ln.strip()]
    if not lines:
        return None, None
    raw_line = lines[-1]
    if "\t" in raw_line:
        origin_raw, _, val_raw = raw_line.partition("\t")
        origin = origin_raw[5:] if origin_raw.startswith("file:") else origin_raw
        val = val_raw.strip()
        return (val or None), (origin.strip() or None)
    val = raw_line.strip()
    return (val or None), None


def _read_config_key(
    key: str,
    *,
    scope: str | None = None,
    show_origin: bool = False,
    repo_path: str | None = None,
    timeout: int = 5,
) -> tuple[str | None, str | None]:
    """
    Read a single Git config key (`user.name` / `user.email`) safely with timeout.
    # INVARIANT: Uses GIT_TERMINAL_PROMPT=0 and never blocks on missing directories or config keys.
    """
    args: list[str] = []
    if scope:
        args.append(f"--{scope}")
    if show_origin:
        args.append("--show-origin")
    args.extend(["--get", key])

    try:
        if repo_path is not None:
            proc = _run_git(repo_path, ["config", *args], timeout=timeout)
        else:
            proc = subprocess.run(
                ["git", "config", *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=_get_git_env(),
            )
    except (OSError, subprocess.SubprocessError):
        return None, None

    if proc.returncode != 0:
        return None, None

    if show_origin:
        return _parse_show_origin_output(proc.stdout)

    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if not lines:
        return None, None
    return lines[-1], None


def get_global_identity(timeout: int = 5) -> GitIdentityScopeDict:
    """
    Inspect global Git commit identity (`git config --global --show-origin --get user.name/email`).
    """
    name, name_origin = _read_config_key(
        "user.name", scope="global", show_origin=True, timeout=timeout
    )
    email, email_origin = _read_config_key(
        "user.email", scope="global", show_origin=True, timeout=timeout
    )
    noreply = is_noreply_email(email)
    personal_detected = bool(email) and not noreply
    return {
        "name": name,
        "email": email,
        "name_origin": name_origin,
        "email_origin": email_origin,
        "is_noreply": noreply,
        "personal_email_detected": personal_detected,
        "configured": bool(name and email),
    }


def _is_linked_worktree(repo_path: str) -> bool:
    """Fast filesystem check to identify linked Git worktrees without spawning subprocesses."""
    git_entry = Path(repo_path) / ".git"
    if not git_entry.is_file():
        return False
    git_dir = get_repo_git_dir(repo_path)
    return (git_dir / "commondir").is_file()


def inspect_repo_identity(
    repo_path: str,
    expected_name: str | None = None,
    expected_email: str | None = None,
    require_noreply: bool = True,
    timeout: int = 5,
    root_dir: str | None = None,
) -> RepoIdentityRecord:
    """
    Inspect effective and local-override Git commit identity for a single repository.
    Classifies status into MATCH, MISMATCH, UNSET, PERSONAL_EMAIL, or CONFIGURED.
    """
    rel_path = os.path.relpath(repo_path, root_dir) if root_dir else os.path.basename(repo_path)
    eff_name, name_origin = _read_config_key(
        "user.name", show_origin=True, repo_path=repo_path, timeout=timeout
    )
    eff_email, email_origin = _read_config_key(
        "user.email", show_origin=True, repo_path=repo_path, timeout=timeout
    )
    local_name, _ = _read_config_key(
        "user.name", scope="local", show_origin=False, repo_path=repo_path, timeout=timeout
    )
    local_email, _ = _read_config_key(
        "user.email", scope="local", show_origin=False, repo_path=repo_path, timeout=timeout
    )

    has_local_override = (local_name is not None) or (local_email is not None)
    noreply = is_noreply_email(eff_email)
    personal_detected = bool(eff_email) and not noreply

    mismatch_fields: list[str] = []
    if not eff_name or not eff_email:
        status = "UNSET"
    elif expected_name is not None or expected_email is not None:
        if expected_name is not None and eff_name != expected_name:
            mismatch_fields.append("name")
        if expected_email is not None and eff_email.strip().lower() != expected_email.strip().lower():
            mismatch_fields.append("email")
        if mismatch_fields:
            status = "MISMATCH"
        elif require_noreply and not noreply:
            status = "PERSONAL_EMAIL"
        else:
            status = "MATCH"
    elif require_noreply and not noreply:
        status = "PERSONAL_EMAIL"
    else:
        status = "CONFIGURED"

    ok = status in ("MATCH", "CONFIGURED")
    remediation: str | None = None
    if status == "UNSET":
        target_name = expected_name or "<name>"
        target_email = expected_email or "<id>+<user>@users.noreply.github.com"
        remediation = f'git-sync identity set \'{rel_path}\' --name "{target_name}" --email "{target_email}"'
    elif status == "PERSONAL_EMAIL":
        target_email = expected_email or "<id>+<user>@users.noreply.github.com"
        remediation = f'git-sync identity set \'{rel_path}\' --email "{target_email}"'
    elif status == "MISMATCH":
        parts: list[str] = [f"git-sync identity set '{rel_path}'"]
        if expected_name is not None and "name" in mismatch_fields:
            parts.append(f'--name "{expected_name}"')
        if expected_email is not None and "email" in mismatch_fields:
            parts.append(f'--email "{expected_email}"')
        remediation = " ".join(parts)

    return {
        "repo": repo_path,
        "rel_path": rel_path,
        "name": eff_name,
        "email": eff_email,
        "name_origin": name_origin,
        "email_origin": email_origin,
        "local_name": local_name,
        "local_email": local_email,
        "has_local_override": has_local_override,
        "is_noreply": noreply,
        "personal_email_detected": personal_detected,
        "status": status,
        "mismatch_fields": mismatch_fields,
        "ok": ok,
        "is_worktree": _is_linked_worktree(repo_path),
        "remediation": remediation,
    }


def audit_identities(
    root_dir: str,
    repos: list[str] | None = None,
    group: str | None = None,
    expected_name: str | None = None,
    expected_email: str | None = None,
    require_noreply: bool = True,
    workers: int | str = DEFAULT_WORKERS,
    timeout: int = 5,
    exclude: list[str] | None = None,
) -> IdentityAuditReport:
    """
    Concurrently audit Git commit identities across workspace repositories and global config.
    """
    global_identity = get_global_identity(timeout=timeout)

    target_repos = repos
    if target_repos is None:
        target_repos = _discover_repos(root_dir, exclude=exclude)
        if group:
            target_repos = [r for r in target_repos if os.path.relpath(r, root_dir).startswith(group)]

    items: list[RepoIdentityRecord] = []
    if target_repos:
        controller = AdaptiveConcurrencyController()
        auto_tuned = isinstance(workers, str) and workers.strip().lower() == "auto"
        configured_w = None if auto_tuned else int(workers)
        eff_workers = controller.determine_workers(
            len(target_repos),
            is_fetch=False,
            configured_workers=configured_w,
        )
        if eff_workers > 1 and len(target_repos) > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=eff_workers) as executor:
                futures = [
                    executor.submit(
                        inspect_repo_identity,
                        repo_path,
                        expected_name=expected_name,
                        expected_email=expected_email,
                        require_noreply=require_noreply,
                        timeout=timeout,
                        root_dir=root_dir,
                    )
                    for repo_path in target_repos
                ]
                for fut in concurrent.futures.as_completed(futures):
                    items.append(fut.result())
        else:
            for repo_path in target_repos:
                items.append(
                    inspect_repo_identity(
                        repo_path,
                        expected_name=expected_name,
                        expected_email=expected_email,
                        require_noreply=require_noreply,
                        timeout=timeout,
                        root_dir=root_dir,
                    )
                )
        items.sort(key=lambda r: str(r.get("rel_path", "")))

    total = len(items)
    matched = sum(1 for r in items if r.get("status") == "MATCH")
    mismatched = sum(1 for r in items if r.get("status") == "MISMATCH")
    unset = sum(1 for r in items if r.get("status") == "UNSET")
    personal_email = sum(1 for r in items if r.get("status") == "PERSONAL_EMAIL")
    configured = sum(1 for r in items if r.get("status") == "CONFIGURED")
    local_overrides = sum(1 for r in items if r.get("has_local_override"))

    warnings: list[str] = []
    suggestions: list[str] = []

    if not global_identity.get("configured"):
        warnings.append("Global Git commit identity (user.name / user.email) is not configured.")
        suggestions.append(
            'Configure global identity: git-sync identity set --global --name "<name>" --email "<id>+<user>@users.noreply.github.com"'
        )
    elif require_noreply and global_identity.get("personal_email_detected"):
        warnings.append(
            f"Global Git user.email '{global_identity.get('email')}' is a non-noreply (personal) address."
        )
        suggestions.append(
            'Switch global email to a GitHub noreply address: git-sync identity set --global --email "<id>+<user>@users.noreply.github.com"'
        )

    if expected_name is not None and global_identity.get("name") and global_identity.get("name") != expected_name:
        warnings.append(
            f"Global Git user.name '{global_identity.get('name')}' does not match expected '{expected_name}'."
        )
    if (
        expected_email is not None
        and global_identity.get("email")
        and str(global_identity.get("email")).strip().lower() != expected_email.strip().lower()
    ):
        warnings.append(
            f"Global Git user.email '{global_identity.get('email')}' does not match expected '{expected_email}'."
        )

    if personal_email > 0:
        warnings.append(
            f"{personal_email} repository(s) resolve to a non-noreply (personal) user.email."
        )
        suggestions.append(
            "Standardize repository emails with 'git-sync identity set --all --email \"<id>+<user>@users.noreply.github.com\"' "
            "(or pass '--no-require-noreply' if intentional)."
        )
    if mismatched > 0:
        warnings.append(
            f"{mismatched} repository(s) do not match the expected Git commit identity."
        )
        suggestions.append(
            "Align mismatched repositories via 'git-sync identity set --all --from-config' or '--unset-local'."
        )
    if unset > 0:
        warnings.append(
            f"{unset} repository(s) have unset Git user.name or user.email."
        )
        if not any("identity set --global" in s for s in suggestions):
            suggestions.append(
                'Set identity globally or per-repository with \'git-sync identity set --global --name "<name>" --email "<email>"\'.'
            )

    global_ok = bool(global_identity.get("configured"))
    if require_noreply and global_identity.get("personal_email_detected"):
        global_ok = False
    if expected_name is not None and global_identity.get("name") != expected_name:
        global_ok = False
    if expected_email is not None and (global_identity.get("email") or "").strip().lower() != expected_email.strip().lower():
        global_ok = False

    if total > 0:
        overall_ok = (mismatched == 0) and (unset == 0) and (personal_email == 0 or not require_noreply)
    else:
        overall_ok = global_ok

    return {
        "root": root_dir,
        "total": total,
        "matched": matched,
        "mismatched": mismatched,
        "unset": unset,
        "personal_email": personal_email,
        "configured": configured,
        "local_overrides": local_overrides,
        "global_identity": global_identity,
        "expected": {
            "name": expected_name,
            "email": expected_email,
        },
        "require_noreply": require_noreply,
        "ok": overall_ok,
        "items": items,
        "warnings": warnings,
        "suggestions": suggestions,
    }


def _mutate_global_key(args: list[str], timeout: int = 5) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "config", "--global", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=_get_git_env(),
    )


def set_global_identity(
    name: str | None = None,
    email: str | None = None,
    unset: bool = False,
    dry_run: bool = False,
    timeout: int = 5,
) -> IdentityMutationResult:
    """
    Set or unset global Git `user.name` and `user.email`.
    # INVARIANT: When dry_run is True, no git config mutations are written to disk.
    """
    before_scope = get_global_identity(timeout=timeout)
    before: dict[str, str | None] = {
        "name": before_scope.get("name"),
        "email": before_scope.get("email"),
    }

    if unset:
        after: dict[str, str | None] = {"name": None, "email": None}
        changed = bool(before["name"] is not None or before["email"] is not None)
        action = "unset"
        if dry_run:
            return {
                "scope": "global",
                "target": "global",
                "repo": None,
                "repo_rel": None,
                "action": action,
                "success": True,
                "dry_run": True,
                "changed": changed,
                "before": before,
                "after": after,
                "message": "[DRY-RUN] Would unset global user.name and user.email." if changed else "[DRY-RUN] Global identity is already unset.",
                "error": None,
            }
        try:
            for key in ("user.name", "user.email"):
                proc = _mutate_global_key(["--unset-all", key], timeout=timeout)
                # Exit code 5 means key was not present, which is idempotent for unset.
                if proc.returncode not in (0, 5):
                    err = proc.stderr.strip() or f"git config --global --unset-all {key} failed"
                    return {
                        "scope": "global",
                        "target": "global",
                        "repo": None,
                        "repo_rel": None,
                        "action": "error",
                        "success": False,
                        "dry_run": False,
                        "changed": False,
                        "before": before,
                        "after": before,
                        "message": err,
                        "error": err,
                    }
        except (OSError, subprocess.SubprocessError) as exc:
            return {
                "scope": "global",
                "target": "global",
                "repo": None,
                "repo_rel": None,
                "action": "error",
                "success": False,
                "dry_run": False,
                "changed": False,
                "before": before,
                "after": before,
                "message": str(exc),
                "error": str(exc),
            }
        return {
            "scope": "global",
            "target": "global",
            "repo": None,
            "repo_rel": None,
            "action": action if changed else "noop",
            "success": True,
            "dry_run": False,
            "changed": changed,
            "before": before,
            "after": after,
            "message": "Unset global Git identity." if changed else "Global Git identity was already unset.",
            "error": None,
        }

    after = {
        "name": name if name is not None else before["name"],
        "email": email if email is not None else before["email"],
    }
    changed = after != before
    if name is None and email is None:
        return {
            "scope": "global",
            "target": "global",
            "repo": None,
            "repo_rel": None,
            "action": "noop",
            "success": True,
            "dry_run": dry_run,
            "changed": False,
            "before": before,
            "after": after,
            "message": "No global identity changes requested.",
            "error": None,
        }

    if dry_run:
        return {
            "scope": "global",
            "target": "global",
            "repo": None,
            "repo_rel": None,
            "action": "set",
            "success": True,
            "dry_run": True,
            "changed": changed,
            "before": before,
            "after": after,
            "message": f"[DRY-RUN] Would set global identity to {after['name'] or '<unchanged>'} <{after['email'] or '<unchanged>'}>.",
            "error": None,
        }

    try:
        if name is not None:
            proc_n = _mutate_global_key(["user.name", name], timeout=timeout)
            if proc_n.returncode != 0:
                err = proc_n.stderr.strip() or "Failed to set global user.name"
                return {
                    "scope": "global",
                    "target": "global",
                    "repo": None,
                    "repo_rel": None,
                    "action": "error",
                    "success": False,
                    "dry_run": False,
                    "changed": False,
                    "before": before,
                    "after": before,
                    "message": err,
                    "error": err,
                }
        if email is not None:
            proc_e = _mutate_global_key(["user.email", email], timeout=timeout)
            if proc_e.returncode != 0:
                err = proc_e.stderr.strip() or "Failed to set global user.email"
                return {
                    "scope": "global",
                    "target": "global",
                    "repo": None,
                    "repo_rel": None,
                    "action": "error",
                    "success": False,
                    "dry_run": False,
                    "changed": False,
                    "before": before,
                    "after": before,
                    "message": err,
                    "error": err,
                }
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "scope": "global",
            "target": "global",
            "repo": None,
            "repo_rel": None,
            "action": "error",
            "success": False,
            "dry_run": False,
            "changed": False,
            "before": before,
            "after": before,
            "message": str(exc),
            "error": str(exc),
        }

    return {
        "scope": "global",
        "target": "global",
        "repo": None,
        "repo_rel": None,
        "action": "set" if changed else "noop",
        "success": True,
        "dry_run": False,
        "changed": changed,
        "before": before,
        "after": after,
        "message": f"Updated global Git identity to {after['name']} <{after['email']}>." if changed else "Global Git identity already matches.",
        "error": None,
    }


def set_repo_identity(
    repo_path: str,
    name: str | None = None,
    email: str | None = None,
    unset_local: bool = False,
    dry_run: bool = False,
    timeout: int = 5,
    root_dir: str | None = None,
) -> IdentityMutationResult:
    """
    Set or unset local `.git/config` `user.name` / `user.email` for a repository.
    # INVARIANT: When dry_run is True, no repository .git/config mutations are performed.
    """
    rel_path = os.path.relpath(repo_path, root_dir) if root_dir else os.path.basename(repo_path)
    local_name, _ = _read_config_key(
        "user.name", scope="local", show_origin=False, repo_path=repo_path, timeout=timeout
    )
    local_email, _ = _read_config_key(
        "user.email", scope="local", show_origin=False, repo_path=repo_path, timeout=timeout
    )
    before: dict[str, str | None] = {"name": local_name, "email": local_email}

    if unset_local:
        after: dict[str, str | None] = {"name": None, "email": None}
        changed = bool(local_name is not None or local_email is not None)
        if dry_run:
            return {
                "scope": "local",
                "target": rel_path,
                "repo": repo_path,
                "repo_rel": rel_path,
                "action": "unset",
                "success": True,
                "dry_run": True,
                "changed": changed,
                "before": before,
                "after": after,
                "message": (
                    f"[DRY-RUN] Would unset local identity override in {rel_path}."
                    if changed
                    else f"[DRY-RUN] No local identity override in {rel_path}."
                ),
                "error": None,
            }
        try:
            for key in ("user.name", "user.email"):
                proc = _run_git(repo_path, ["config", "--local", "--unset-all", key], timeout=timeout)
                if proc.returncode not in (0, 5):
                    err = proc.stderr.strip() or f"git config --local --unset-all {key} failed"
                    return {
                        "scope": "local",
                        "target": rel_path,
                        "repo": repo_path,
                        "repo_rel": rel_path,
                        "action": "error",
                        "success": False,
                        "dry_run": False,
                        "changed": False,
                        "before": before,
                        "after": before,
                        "message": err,
                        "error": err,
                    }
        except (OSError, subprocess.SubprocessError) as exc:
            return {
                "scope": "local",
                "target": rel_path,
                "repo": repo_path,
                "repo_rel": rel_path,
                "action": "error",
                "success": False,
                "dry_run": False,
                "changed": False,
                "before": before,
                "after": before,
                "message": str(exc),
                "error": str(exc),
            }
        return {
            "scope": "local",
            "target": rel_path,
            "repo": repo_path,
            "repo_rel": rel_path,
            "action": "unset" if changed else "noop",
            "success": True,
            "dry_run": False,
            "changed": changed,
            "before": before,
            "after": after,
            "message": (
                f"Removed local identity override in {rel_path}."
                if changed
                else f"No local identity override present in {rel_path}."
            ),
            "error": None,
        }

    after = {
        "name": name if name is not None else local_name,
        "email": email if email is not None else local_email,
    }
    changed = after != before
    if name is None and email is None:
        return {
            "scope": "local",
            "target": rel_path,
            "repo": repo_path,
            "repo_rel": rel_path,
            "action": "noop",
            "success": True,
            "dry_run": dry_run,
            "changed": False,
            "before": before,
            "after": after,
            "message": f"No identity changes requested for {rel_path}.",
            "error": None,
        }

    if dry_run:
        return {
            "scope": "local",
            "target": rel_path,
            "repo": repo_path,
            "repo_rel": rel_path,
            "action": "set",
            "success": True,
            "dry_run": True,
            "changed": changed,
            "before": before,
            "after": after,
            "message": f"[DRY-RUN] Would set local identity in {rel_path} to {after['name'] or '<inherited>'} <{after['email'] or '<inherited>'}>.",
            "error": None,
        }

    try:
        if name is not None:
            proc_n = _run_git(repo_path, ["config", "--local", "user.name", name], timeout=timeout)
            if proc_n.returncode != 0:
                err = proc_n.stderr.strip() or f"Failed to set local user.name in {rel_path}"
                return {
                    "scope": "local",
                    "target": rel_path,
                    "repo": repo_path,
                    "repo_rel": rel_path,
                    "action": "error",
                    "success": False,
                    "dry_run": False,
                    "changed": False,
                    "before": before,
                    "after": before,
                    "message": err,
                    "error": err,
                }
        if email is not None:
            proc_e = _run_git(repo_path, ["config", "--local", "user.email", email], timeout=timeout)
            if proc_e.returncode != 0:
                err = proc_e.stderr.strip() or f"Failed to set local user.email in {rel_path}"
                return {
                    "scope": "local",
                    "target": rel_path,
                    "repo": repo_path,
                    "repo_rel": rel_path,
                    "action": "error",
                    "success": False,
                    "dry_run": False,
                    "changed": False,
                    "before": before,
                    "after": before,
                    "message": err,
                    "error": err,
                }
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "scope": "local",
            "target": rel_path,
            "repo": repo_path,
            "repo_rel": rel_path,
            "action": "error",
            "success": False,
            "dry_run": False,
            "changed": False,
            "before": before,
            "after": before,
            "message": str(exc),
            "error": str(exc),
        }

    return {
        "scope": "local",
        "target": rel_path,
        "repo": repo_path,
        "repo_rel": rel_path,
        "action": "set" if changed else "noop",
        "success": True,
        "dry_run": False,
        "changed": changed,
        "before": before,
        "after": after,
        "message": (
            f"Updated local identity in {rel_path} to {after['name'] or '<inherited>'} <{after['email'] or '<inherited>'}>."
            if changed
            else f"Local identity in {rel_path} already matches."
        ),
        "error": None,
    }


def _repo_config_family_key(repo_path: str) -> str:
    """Resolve shared git common dir so linked worktrees serialize .git/config writes."""
    git_dir = get_repo_git_dir(repo_path)
    commondir_file = git_dir / "commondir"
    if commondir_file.is_file():
        try:
            target = commondir_file.read_text(encoding="utf-8").strip()
            return str((git_dir / target).resolve())
        except OSError:
            pass
    try:
        return str(git_dir.resolve())
    except OSError:
        return os.path.realpath(repo_path)


def apply_identities(
    root_dir: str,
    repos: list[str] | None = None,
    name: str | None = None,
    email: str | None = None,
    apply_global: bool = False,
    unset_local: bool = False,
    unset_global: bool = False,
    dry_run: bool = False,
    workers: int | str = DEFAULT_WORKERS,
    timeout: int = 5,
) -> dict[str, Any]:
    """
    Apply global and/or concurrent per-repository Git commit identity updates.
    # INVARIANT: Linked worktrees sharing a common gitdir are serialized to prevent .git/config.lock races.
    # INVARIANT: When dry_run is True, zero disk or config mutations are executed.
    """
    global_res: IdentityMutationResult | None = None
    if apply_global:
        global_res = set_global_identity(
            name=name,
            email=email,
            unset=unset_global,
            dry_run=dry_run,
            timeout=timeout,
        )

    target_repos = list(repos or [])
    repo_results: list[IdentityMutationResult] = []

    if target_repos:
        # Group by shared config family to avoid concurrent .git/config.lock collisions across worktrees.
        families: dict[str, list[str]] = {}
        for r_path in target_repos:
            families.setdefault(_repo_config_family_key(r_path), []).append(r_path)

        controller = AdaptiveConcurrencyController()
        auto_tuned = isinstance(workers, str) and workers.strip().lower() == "auto"
        configured_w = None if auto_tuned else int(workers)
        eff_workers = controller.determine_workers(
            len(families),
            is_fetch=False,
            configured_workers=configured_w,
        )

        def _apply_family(paths: list[str]) -> list[IdentityMutationResult]:
            return [
                set_repo_identity(
                    p,
                    name=name,
                    email=email,
                    unset_local=unset_local,
                    dry_run=dry_run,
                    timeout=timeout,
                    root_dir=root_dir,
                )
                for p in paths
            ]

        if eff_workers > 1 and len(families) > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=eff_workers) as executor:
                futs = [executor.submit(_apply_family, fam_paths) for fam_paths in families.values()]
                for fut in concurrent.futures.as_completed(futs):
                    repo_results.extend(fut.result())
        else:
            for fam_paths in families.values():
                repo_results.extend(_apply_family(fam_paths))

        repo_results.sort(key=lambda r: str(r.get("repo_rel") or r.get("target") or ""))

    changed_count = sum(1 for r in repo_results if r.get("changed")) + (
        1 if (global_res and global_res.get("changed")) else 0
    )
    error_count = sum(1 for r in repo_results if not r.get("success", False)) + (
        1 if (global_res and not global_res.get("success", True)) else 0
    )
    ok = (error_count == 0)

    return {
        "root": root_dir,
        "dry_run": dry_run,
        "global_result": global_res,
        "results": repo_results,
        "total": len(repo_results),
        "changed": changed_count,
        "errors": error_count,
        "ok": ok,
    }


__all__ = [
    "apply_identities",
    "audit_identities",
    "get_global_identity",
    "inspect_repo_identity",
    "is_noreply_email",
    "set_global_identity",
    "set_repo_identity",
]
