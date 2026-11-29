"""
Command Line Interface (CLI) entrypoint for git-sync.
Handles argument parsing, command dispatch, workspace profiles, and output formatting.
"""

import argparse
import concurrent.futures
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from git_sync import __version__
from git_sync.config import (
    GitSyncConfig,
    get_default_config_path,
    init_config_file,
    load_config,
)
from git_sync.engine import (
    DEFAULT_COMPACT_DIFF_TOKENS,
    DEFAULT_PROTECTED_BRANCHES,
    DEFAULT_RETRIES,
    DEFAULT_WORKERS,
    AdaptiveConcurrencyController,
    PullResult,
    PushResult,
    RepoStatusRecord,
    ResolveResult,
    apply_identities,
    audit_identities,
    audit_ssh_multiplexing,
    check_credentials_sanity,
    discover_repos,
    find_diverged_repos,
    find_locked_repos,
    find_push_pending_repos,
    get_divergence_details,
    get_divergence_diff,
    get_global_identity,
    get_worktree_info,
    inspect_repo,
    inspect_repo_identity,
    is_branch_protected,
    is_noreply_email,
    match_repo,
    prune_repo_worktrees,
    pull_repo,
    push_repo,
    resolve_divergence,
)
from git_sync.engine.types import RepoNotFoundResult
from git_sync.installer import (
    generate_completion_script,
    install_agent_skills,
    install_completion,
    install_symlink,
    uninstall_agent_skills,
    uninstall_symlink,
)
from git_sync.telemetry import BulkCache, TelemetryBenchmark
from git_sync.ui import (
    BulkActionItem,
    InteractiveDashboard,
    ProgressIndicator,
    build_status_summary,
    compact_doctor_report,
    compact_identity_report,
    compact_pull_item,
    compact_push_item,
    compact_resolve_item,
    format_bulk_action_preview,
    format_compact_summary_line,
    format_diff_stat,
    is_pull_updated,
    is_push_updated,
    print_benchmark_report,
    print_dirty_report,
    print_doctor_report,
    print_identity_check_report,
    print_identity_set_report,
    print_ssh_audit_report,
    print_status_compact,
    print_status_table,
    print_unlock_report,
    print_worktree_list_report,
    print_worktree_prune_report,
    prompt_bulk_confirmation,
    prompt_resolution_choice,
    render_pull_item,
    render_push_item,
)


def _match_requested_repos(
    queries: list[str], repos: list[str], root: str, json_mode: bool,
) -> tuple[list[str], list[RepoNotFoundResult]]:
    """Match targets while preserving every unmatched query as a failure."""
    targets: list[str] = []
    errors: list[RepoNotFoundResult] = []
    for query in queries:
        matched = match_repo(query, repos, root)
        if matched:
            targets.append(matched)
            continue
        message = f"No repository found matching: '{query}'"
        errors.append({
            "repo": query,
            "repo_rel": query,
            "success": False,
            "error": "REPO_NOT_FOUND",
            "diagnostic": {
                "category": "REPO_NOT_FOUND",
                "action_required": "verify_repo_name",
                "message": message,
                "suggestion": "git-sync status",
            },
        })
        if not json_mode:
            print(f"❌ {message}")
    return targets, errors


def _filter_requested_subset(
    queries: list[str], repos: list[str], root: str, json_mode: bool,
) -> tuple[list[str], list[RepoNotFoundResult]]:
    """Narrow discovered repos to matched targets, de-duplicated in discovery order."""
    targets, errors = _match_requested_repos(queries, repos, root, json_mode)
    matched = set(targets)
    return [r for r in repos if r in matched], errors


def _parse_workers_arg(val: str) -> int | str:
    """Parse --workers CLI argument accepting a positive integer or 'auto'."""
    s = val.strip().lower()
    if s == "auto":
        return "auto"
    try:
        n = int(s)
        if n < 1:
            raise ValueError()
        return n
    except (ValueError, TypeError):
        raise argparse.ArgumentTypeError(f"Invalid workers value: '{val}'. Must be a positive integer or 'auto'.")


def _filter_by_group(
    repos: list[str],
    root: str,
    group: str | None = None,
    groups: list[str] | None = None,
) -> list[str]:
    """
    Filter repository paths by explicit CLI group or configured preferred workspace groups.
    # INVARIANT: CLI group takes precedence when non-empty; otherwise configured groups list is applied.
    """
    effective_groups = [group] if group else (groups or [])
    if not effective_groups:
        return repos
    return [
        r for r in repos
        if any(os.path.relpath(r, root).startswith(g) for g in effective_groups)
    ]


_print_ssh_audit_output = print_ssh_audit_report


def cmd_doctor(args: argparse.Namespace, config: GitSyncConfig | None = None) -> int:
    """
    Perform proactive credential health diagnostics and network reachability check.
    # INVARIANT: Probing enforces GIT_TERMINAL_PROMPT=0 and never blocks in headless/agent environments.
    """
    root = args.root
    group = getattr(args, "group", None)
    timeout = args.timeout
    ssh_flag = getattr(args, "ssh", False)
    cfg = config or getattr(args, "_config", None)

    if not args.json:
        print(f"\n🩺 Running credential and connectivity diagnostics in {root}...")

    workers = getattr(args, "workers", DEFAULT_WORKERS)
    sanity = check_credentials_sanity(
        root_dir=root,
        group=group,
        timeout=timeout,
        test_remotes=True,
        workers=workers,
        expected_name=getattr(cfg, "identity_name", None) if cfg else None,
        expected_email=getattr(cfg, "identity_email", None) if cfg else None,
        require_noreply=getattr(cfg, "identity_require_noreply", True) if cfg else True,
    )

    ssh_audit = None
    if ssh_flag:
        ssh_audit = audit_ssh_multiplexing(
            root_dir=root,
            group=group,
            timeout=timeout,
        )
        sanity["ssh_audit"] = ssh_audit

    if args.json:
        payload = compact_doctor_report(sanity) if getattr(args, "compact", False) else sanity
        print(json.dumps(payload, indent=2))
        return 0 if sanity["ok"] else 1

    return print_doctor_report(sanity, ssh_audit=ssh_audit)


_print_benchmark_output = print_benchmark_report


def cmd_status(args: argparse.Namespace) -> int:
    root = args.root
    exclude = getattr(args, "exclude", None)
    remote = getattr(args, "remote", None)
    use_cache = not getattr(args, "no_cache", False)
    cache = BulkCache(enabled=use_cache)
    controller = AdaptiveConcurrencyController()
    auto_tuned = getattr(args, "auto_tune", False) or (args.workers == "auto")
    benchmark = TelemetryBenchmark(workers=args.workers, auto_tuned=auto_tuned)

    if getattr(args, "preflight", False):
        if not args.json:
            print("🩺 Running credential preflight checks...")
        preflight_res = check_credentials_sanity(root, group=getattr(args, "group", None), timeout=args.timeout, test_remotes=True)
        if not preflight_res["ok"]:
            if args.json:
                print(json.dumps({"error": "Preflight credential sanity check failed", "preflight": preflight_res}, indent=2))
                return 1
            print("❌ Credential preflight failed:")
            for err in preflight_res["errors"]:
                print(f"  • {err}")
            for sug in preflight_res["suggestions"]:
                print(f"  💡 {sug}")
            return 1
        elif not args.json:
            print("✅ Pre-flight: credentials verified successfully.")

    t0 = time.perf_counter()
    all_repos = discover_repos(root, exclude=exclude)
    t_disc = time.perf_counter() - t0
    benchmark.record_stage("discovery", t_disc)

    requested_repos: list[str] = list(getattr(args, "repos", None) or [])

    if not all_repos:
        empty_not_found: list[RepoNotFoundResult] = []
        if requested_repos:
            _, empty_not_found = _filter_requested_subset(requested_repos, [], root, args.json)
        benchmark.stop()
        if args.json:
            if getattr(args, "compact", False):
                empty_summary = build_status_summary(
                    [],
                    root=root,
                    changelog_enabled=False,
                    compact=True,
                    benchmark=benchmark if getattr(args, "benchmark", False) else None,
                )
                if empty_not_found:
                    empty_summary["not_found"] = empty_not_found
                print(json.dumps(empty_summary, indent=2))
            else:
                resp: dict[str, Any] = {"error": f"No repositories found in {root}", "results": []}
                if getattr(args, "benchmark", False):
                    resp["telemetry"] = benchmark.to_dict()
                if empty_not_found:
                    resp["not_found"] = empty_not_found
                print(json.dumps(resp))
        else:
            if getattr(args, "dashboard", False) or getattr(args, "tui", False):
                cfg_obj = getattr(args, "_config", None)
                dashboard = InteractiveDashboard(
                    root=root,
                    repos=[],
                    do_fetch=not args.no_fetch,
                    workers=args.workers,
                    timeout=args.timeout,
                    retries=getattr(args, "retries", DEFAULT_RETRIES),
                    remote=remote,
                    exclude=exclude,
                    group=getattr(args, "group", None),
                    groups=getattr(args, "groups", None),
                    ff_only=getattr(args, "ff_only", True),
                    sync_branches=getattr(args, "sync_branches", True),
                    autostash=getattr(args, "autostash", True),
                    dry_run=getattr(args, "dry_run", False),
                    config=cfg_obj,
                    active_profile=getattr(cfg_obj, "active_profile", None) if cfg_obj else None,
                    available_profiles=getattr(cfg_obj, "available_profiles", None) if cfg_obj else None,
                    config_path=getattr(cfg_obj, "config_path", None) if cfg_obj else None,
                )
                return dashboard.run()
            print(f"No repositories found in {root}")
            if getattr(args, "benchmark", False):
                _print_benchmark_output(benchmark, getattr(args, "json", False))
        return 1 if empty_not_found else 0

    all_repos = _filter_by_group(
        all_repos,
        root,
        group=getattr(args, "group", None),
        groups=getattr(args, "groups", None),
    )

    not_found: list[RepoNotFoundResult] = []
    if requested_repos:
        # INVARIANT: No positional targets preserves full workspace discovery.
        all_repos, not_found = _filter_requested_subset(requested_repos, all_repos, root, args.json)
        if not all_repos:
            benchmark.stop()
            if args.json:
                none_summary = build_status_summary(
                    [],
                    root=root,
                    changelog_enabled=False,
                    compact=getattr(args, "compact", False),
                    benchmark=benchmark if getattr(args, "benchmark", False) else None,
                )
                none_summary["not_found"] = not_found
                print(json.dumps(none_summary, indent=2))
            return 1

    t1 = time.perf_counter()
    results: list[RepoStatusRecord | dict[str, Any]] = []
    show_progress = False if (args.json or getattr(args, "compact", False) or getattr(args, "summary", False)) else None
    retries = getattr(args, "retries", DEFAULT_RETRIES)
    is_fetch = not args.no_fetch
    changelog_flag = getattr(args, "changelog", None)
    config_obj = getattr(args, "_config", None)
    changelog_enabled = bool(changelog_flag if changelog_flag is not None else getattr(config_obj, "status_changelog", False))
    configured_w = None if auto_tuned else args.workers
    effective_workers = controller.determine_workers(
        len(all_repos),
        is_fetch=is_fetch,
        configured_workers=configured_w,
    )
    benchmark.active_workers = effective_workers
    benchmark.optimal_workers = effective_workers
    with concurrent.futures.ThreadPoolExecutor(max_workers=effective_workers) as executor:
        futures = {
            executor.submit(
                inspect_repo,
                r,
                root,
                not args.no_fetch,
                args.timeout,
                cache,
                remote,
                benchmark,
                retries,
                False,
                False,
                changelog_enabled,
            ): r
            for r in all_repos
        }
        with ProgressIndicator("Inspecting repositories...", total=len(all_repos), enabled=show_progress) as progress:
            for future in concurrent.futures.as_completed(futures):
                repo_path = futures[future]
                res_item = future.result()
                results.append(res_item)
                prog_label = os.path.relpath(repo_path, root)
                if res_item.get("is_worktree"):
                    prog_label = f"{prog_label} [worktree]"
                progress.advance(prog_label)
    t_insp = time.perf_counter() - t1
    benchmark.record_stage("inspection", t_insp)
    benchmark.total_repos = len(all_repos)
    benchmark.active_workers = effective_workers
    c_stats = cache.stats
    benchmark.cache_hits = c_stats["hits"]
    benchmark.cache_misses = c_stats["misses"]
    benchmark.stop()
    benchmark.evaluate_thresholds(controller)

    results.sort(key=lambda x: x["rel_path"])

    if args.pending:
        results = [r for r in results if r["status"] != "UP_TO_DATE" or r["is_dirty"]]

    if args.json:
        summary = build_status_summary(
            results,
            root=root,
            changelog_enabled=changelog_enabled,
            compact=getattr(args, "compact", False),
            benchmark=benchmark if getattr(args, "benchmark", False) else None,
        )
        if not_found:
            summary["not_found"] = not_found
        print(json.dumps(summary, indent=2))
        return 1 if not_found else 0

    if getattr(args, "compact", False):
        print_status_compact(
            results,
            changelog_enabled=changelog_enabled,
            benchmark=benchmark if getattr(args, "benchmark", False) else None,
        )
        return 1 if not_found else 0

    if getattr(args, "dashboard", False) or getattr(args, "tui", False):
        cfg_obj = getattr(args, "_config", None)
        dashboard = InteractiveDashboard(
            root=root,
            repos=results,
            do_fetch=not args.no_fetch,
            workers=args.workers,
            timeout=args.timeout,
            retries=retries,
            remote=remote,
            exclude=exclude,
            group=getattr(args, "group", None),
            groups=getattr(args, "groups", None),
            ff_only=getattr(args, "ff_only", True),
            sync_branches=getattr(args, "sync_branches", True),
            autostash=getattr(args, "autostash", True),
            dry_run=getattr(args, "dry_run", False),
            config=cfg_obj,
            active_profile=getattr(cfg_obj, "active_profile", None) if cfg_obj else None,
            available_profiles=getattr(cfg_obj, "available_profiles", None) if cfg_obj else None,
            config_path=getattr(cfg_obj, "config_path", None) if cfg_obj else None,
        )
        return dashboard.run()

    print_status_table(
        results,
        changelog_enabled=changelog_enabled,
        show_submodules=getattr(args, "submodules", False),
        benchmark=benchmark if getattr(args, "benchmark", False) else None,
    )
    return 1 if not_found else 0


_prompt_resolution_choice = prompt_resolution_choice


def cmd_pull(args: argparse.Namespace) -> int:
    root = args.root
    exclude = getattr(args, "exclude", None)
    remote = getattr(args, "remote", None)
    use_cache = not getattr(args, "no_cache", False)
    cache = BulkCache(enabled=use_cache)
    controller = AdaptiveConcurrencyController()
    auto_tuned = getattr(args, "auto_tune", False) or (args.workers == "auto")
    benchmark = TelemetryBenchmark(workers=args.workers, auto_tuned=auto_tuned)
    dry_run = getattr(args, "dry_run", False)
    retries = getattr(args, "retries", DEFAULT_RETRIES)

    if getattr(args, "preflight", False):
        if not args.json:
            print("🩺 Running credential preflight checks...")
        preflight_res = check_credentials_sanity(root, group=getattr(args, "group", None), timeout=args.timeout, test_remotes=True)
        if not preflight_res["ok"]:
            if args.json:
                print(json.dumps({"error": "Preflight credential sanity check failed", "preflight": preflight_res}, indent=2))
                return 1
            print("❌ Credential preflight failed:")
            for err in preflight_res["errors"]:
                print(f"  • {err}")
            for sug in preflight_res["suggestions"]:
                print(f"  💡 {sug}")
            return 1
        elif not args.json:
            print("✅ Pre-flight: credentials verified successfully.")

    t0 = time.perf_counter()
    all_repos = discover_repos(root, exclude=exclude)
    all_repos = _filter_by_group(
        all_repos,
        root,
        group=getattr(args, "group", None),
        groups=getattr(args, "groups", None),
    )
    t_disc = time.perf_counter() - t0
    benchmark.record_stage("discovery", t_disc)
    targets: list[str] = []
    missing: list[RepoNotFoundResult] = []
    show_progress = False if (args.json or getattr(args, "compact", False) or getattr(args, "summary", False)) else None

    if args.all:
        if not args.json and not getattr(args, "compact", False):
            mode_prefix = "[DRY-RUN] " if dry_run else ""
            print(f"🔍 {mode_prefix}Identifying repositories with pending updates...")
        t1 = time.perf_counter()
        inspections: list[RepoStatusRecord] = []
        configured_w = None if auto_tuned else args.workers
        effective_workers = controller.determine_workers(
            len(all_repos),
            is_fetch=True,
            configured_workers=configured_w,
        )
        benchmark.active_workers = effective_workers
        benchmark.optimal_workers = effective_workers
        with concurrent.futures.ThreadPoolExecutor(max_workers=effective_workers) as executor:
            futures = {
                executor.submit(inspect_repo, r, root, True, args.timeout, cache, remote, benchmark, retries): r
                for r in all_repos
            }
            with ProgressIndicator("Auditing repositories...", total=len(all_repos), enabled=show_progress) as progress:
                for future in concurrent.futures.as_completed(futures):
                    res_item = future.result()
                    inspections.append(res_item)
                    prog_label = os.path.relpath(futures[future], root)
                    if res_item.get("is_worktree"):
                        prog_label = f"{prog_label} [worktree]"
                    progress.advance(prog_label)
        t_insp = time.perf_counter() - t1
        benchmark.record_stage("inspection", t_insp)

        def _submodule_out_of_sync(r: RepoStatusRecord) -> bool:
            sub = r.get("submodules")
            sub_list = sub if isinstance(sub, list) else (sub.get("submodules", []) if isinstance(sub, dict) else [])
            return any(isinstance(s, dict) and (s.get("status") != "UP_TO_DATE" or s.get("out_of_sync")) for s in sub_list)

        def _submodule_is_shallow(r: RepoStatusRecord) -> bool:
            sub = r.get("submodules")
            sub_list = sub if isinstance(sub, list) else (sub.get("submodules", []) if isinstance(sub, dict) else [])
            return any(isinstance(s, dict) and s.get("is_shallow") for s in sub_list)

        targets = [
            r["path"] for r in inspections
            if "PULL" in r.get("status", "")
            or r.get("aux_branches_behind")
            or (getattr(args, "submodules", False) and _submodule_out_of_sync(r))
            or (getattr(args, "unshallow", False) and (r.get("is_shallow") or _submodule_is_shallow(r)))
            or (getattr(args, "reapply_sparse", False) and bool((r.get("sparse_checkout") or {}).get("enabled")))
            or (getattr(args, "lfs", False) and (r.get("has_lfs") or bool((r.get("lfs") or {}).get("has_lfs"))))
        ]
        if not targets:
            benchmark.stop()
            if args.json:
                res_obj: dict[str, Any] = {"success": True, "message": "All repositories are already up to date.", "pulled": [], "dry_run": dry_run}
                if getattr(args, "benchmark", False):
                    res_obj["telemetry"] = benchmark.to_dict()
                print(json.dumps(res_obj))
            else:
                if getattr(args, "compact", False):
                    print(format_compact_summary_line(len(all_repos), 0, len(all_repos), 0))
                else:
                    mode_prefix = "[DRY-RUN] " if dry_run else ""
                    print(f"✅ {mode_prefix}All repositories are already up to date.")
                if getattr(args, "benchmark", False):
                    _print_benchmark_output(benchmark, getattr(args, "json", False))
            return 0
    else:
        if not args.repos:
            if args.json:
                print(json.dumps({"error": "Specify repository name(s) or pass --all"}))
            else:
                print("Specify repository name(s) or pass --all")
            return 1
        targets, missing = _match_requested_repos(args.repos, all_repos, root, args.json)

    pull_results: list[PullResult | dict[str, Any]] = []
    strategy = getattr(args, "strategy", None)
    is_interactive = getattr(args, "interactive", False)

    preview_mode = getattr(args, "preview", False)
    confirm_mode = getattr(args, "confirm", False)

    if (preview_mode or confirm_mode) and (targets or missing):
        insp_map = {r["path"]: r for r in inspections} if args.all else {}
        preview_items: list[BulkActionItem] = []
        for r in targets:
            rel = os.path.relpath(r, root)
            if r in insp_map:
                info = insp_map[r]
            else:
                info = inspect_repo(r, root, False, args.timeout, cache, remote, benchmark, retries)
            branch = info.get("branch")
            behind = int(info.get("behind", 0))
            ahead = int(info.get("ahead", 0))
            is_dirty = bool(info.get("is_dirty", False))
            dirty_files_count = len(info.get("dirty_files", []))
            submodules_count = len(info.get("submodules", []))
            warnings: list[str] = []
            if is_dirty:
                warnings.append(
                    f"Dirty working tree ({dirty_files_count} file(s)) - autostash enabled"
                    if getattr(args, "autostash", True)
                    else f"Dirty working tree ({dirty_files_count} file(s))"
                )
            if info.get("aux_branches_behind"):
                warnings.append(f"{len(info['aux_branches_behind'])} auxiliary branch(es) pending")
            if info.get("is_shallow"):
                warnings.append("Shallow repository")
            lfs_d = info.get("lfs") or {}
            if (info.get("has_lfs") or lfs_d.get("has_lfs")) and lfs_d.get("missing_objects", 0) > 0:
                warnings.append(f"Git LFS: {lfs_d['missing_objects']} object(s) pending download")
            action_label = f"PULL ({strategy})" if strategy else "PULL (ff-only)"
            preview_items.append(
                BulkActionItem(
                    repo=r,
                    repo_rel=rel,
                    action=action_label,
                    branch=branch,
                    ahead=ahead,
                    behind=behind,
                    is_dirty=is_dirty,
                    dirty_files_count=dirty_files_count,
                    submodules_count=submodules_count,
                    warnings=warnings,
                    details=info,
                )
            )

        if preview_mode:
            if args.json:
                print(json.dumps({"preview": True, "action": "pull", "total": len(preview_items), "items": [*[i.to_dict() for i in preview_items], *missing]}, indent=2))
            else:
                print(format_bulk_action_preview(preview_items, title="BULK PULL PREVIEW"))
            return 1 if missing else 0

        if confirm_mode:
            if args.json:
                print(json.dumps({"error": "Interactive confirmation cannot be prompted in JSON mode. Pass --yes to confirm.", "preview": [*[i.to_dict() for i in preview_items], *missing]}, indent=2))
                return 1
            if not preview_items:
                return 1 if missing else 0
            confirmed = prompt_bulk_confirmation(
                preview_items,
                title="BULK PULL PREVIEW",
                prompt_text=f"Confirm update for {len(preview_items)} repository(s)? [y/N]: ",
            )
            if not confirmed:
                return 1 if missing else 0

    t2 = time.perf_counter()
    msg_prog = "Simulating pull..." if dry_run else "Updating repositories..."
    # INVARIANT: Interactive resolution prompts require a TTY and must never run from worker threads.
    sequential_interactive = bool(is_interactive and not args.json and sys.stdin.isatty())

    def _pull_one(r: str) -> PullResult:
        return pull_repo(
            r,
            remote=remote,
            ff_only=args.ff_only,
            sync_branches=args.sync_branches,
            strategy=strategy,
            autostash=getattr(args, "autostash", True),
            timeout=args.timeout,
            cache=cache,
            dry_run=dry_run,
            benchmark=benchmark,
            retries=retries,
            recover_stale_lock=getattr(args, "recover_locks", False),
            submodules=getattr(args, "submodules", False),
            unshallow=getattr(args, "unshallow", False),
            reapply_sparse=getattr(args, "reapply_sparse", False),
            lfs=getattr(args, "lfs", False),
            no_lfs=getattr(args, "no_lfs", False),
        )

    configured_w = None if auto_tuned else args.workers

    def _family_key(r: str) -> str:
        # INVARIANT: A main repo and its linked worktrees share refs; pulling them concurrently races branch isolation.
        try:
            proc = subprocess.run(
                ["git", "-C", r, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                capture_output=True,
                text=True,
                check=False,
                timeout=args.timeout,
            )
            out = proc.stdout.strip()
            if proc.returncode == 0 and out:
                return os.path.realpath(out)
        except (OSError, subprocess.SubprocessError):
            pass
        return r

    def _pull_guarded(r: str) -> PullResult | dict[str, Any]:
        try:
            return _pull_one(r)
        except Exception as exc:
            return {
                "repo": r,
                "success": False,
                "stdout": "",
                "stderr": str(exc),
                "dry_run": dry_run,
                "behind": 0,
                "is_worktree": False,
                "worktree_main_path": None,
                "diagnostic": {
                    "category": "PULL_EXCEPTION",
                    "message": str(exc),
                    "action_required": "inspect_exception",
                },
            }

    def _pull_family(paths: list[str]) -> list[tuple[str, PullResult | dict[str, Any]]]:
        return [(p, _pull_guarded(p)) for p in paths]

    with ProgressIndicator(msg_prog, total=len(targets), enabled=show_progress) as progress:
        if sequential_interactive:
            for r in targets:
                rel = os.path.relpath(r, root)
                res = _pull_one(r)
                res["repo_rel"] = rel

                # If pull failed and user requested interactive resolution
                if not res["success"] and not dry_run:
                    details = get_divergence_details(r, timeout=args.timeout)
                    if details.get("is_diverged"):
                        res_prompt = _prompt_resolution_choice(r, rel, details, timeout=args.timeout)
                        res["resolved"] = res_prompt
                        if res_prompt.get("success") and res_prompt.get("strategy") in ("rebase", "merge"):
                            res["success"] = True

                pull_results.append(res)
                prog_label = f"{rel} [worktree]" if res.get("is_worktree") else rel
                progress.advance(prog_label)

                if not getattr(args, "compact", False):
                    render_pull_item(res, root, dry_run=dry_run)
        else:
            families: dict[str, list[str]] = {}
            for r in targets:
                families.setdefault(_family_key(r) if len(targets) > 1 else r, []).append(r)
            pull_pool_workers = controller.determine_workers(
                len(families),
                is_fetch=True,
                configured_workers=configured_w,
            )
            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, pull_pool_workers)) as executor:
                family_futures = [executor.submit(_pull_family, paths) for paths in families.values()]
                for fam_future in concurrent.futures.as_completed(family_futures):
                    for fam_path, fam_res in fam_future.result():
                        fam_rel = os.path.relpath(fam_path, root)
                        fam_res["repo_rel"] = fam_rel
                        pull_results.append(fam_res)
                        fam_label = f"{fam_rel} [worktree]" if fam_res.get("is_worktree") else fam_rel
                        progress.advance(fam_label)

    # INVARIANT: Output order is deterministic regardless of worker completion order.
    pull_results.sort(key=lambda x: str(x.get("repo_rel", "")))
    if not sequential_interactive and not args.json and not getattr(args, "compact", False):
        for item in pull_results:
            render_pull_item(item, root, dry_run=dry_run)

    t_pull = time.perf_counter() - t2
    benchmark.record_stage("pull", t_pull)
    benchmark.total_repos = len(targets)
    configured_w = None if auto_tuned else args.workers
    effective_workers = controller.determine_workers(
        len(all_repos),
        is_fetch=True,
        configured_workers=configured_w,
    )
    benchmark.active_workers = effective_workers
    c_stats = cache.stats
    benchmark.cache_hits = c_stats["hits"]
    benchmark.cache_misses = c_stats["misses"]
    benchmark.stop()
    benchmark.evaluate_thresholds(controller)

    if args.json:
        payload = [compact_pull_item(r) for r in pull_results] if getattr(args, "compact", False) else pull_results
        # INVARIANT: Selection failures retain their schema outside domain compact formatters.
        payload = [*payload, *missing]
        if getattr(args, "benchmark", False):
            print(json.dumps({"results": payload, "dry_run": dry_run, "telemetry": benchmark.to_dict()}, indent=2))
        else:
            print(json.dumps(payload, indent=2))
    else:
        if getattr(args, "compact", False):
            total_count = len(all_repos) if args.all else len(pull_results) + len(missing)
            updated_count = sum(1 for r in pull_results if is_pull_updated(r))
            errors_count = len(missing) + sum(1 for r in pull_results if not r.get("success"))
            uptodate_count = max(0, total_count - updated_count - errors_count)
            print(format_compact_summary_line(total_count, updated_count, uptodate_count, errors_count))
        if getattr(args, "benchmark", False):
            _print_benchmark_output(benchmark, getattr(args, "json", False))

    has_failures = any(not r.get("success", True) for r in pull_results)
    return 1 if missing or has_failures else 0


def cmd_resolve(args: argparse.Namespace) -> int:
    """
    Inspect and resolve divergent branches across repositories.
    Supports interactive diagnostics, diff preview, and automated batch strategies.
    # INVARIANT: Conflicts automatically abort to preserve clean git working state.
    # INVARIANT: When --dry-run is active, no rebases, merges, or working tree mutations are performed.
    """
    root = args.root
    exclude = getattr(args, "exclude", None)
    dry_run = getattr(args, "dry_run", False)
    all_repos = discover_repos(root, exclude=exclude)
    all_repos = _filter_by_group(
        all_repos,
        root,
        group=getattr(args, "group", None),
        groups=getattr(args, "groups", None),
    )
    targets: list[str] = []
    missing: list[RepoNotFoundResult] = []
    show_progress = False if (args.json or getattr(args, "compact", False) or getattr(args, "summary", False)) else None

    if getattr(args, "all", False):
        if not args.json:
            mode_prefix = "[DRY-RUN] " if dry_run else ""
            print(f"🔍 {mode_prefix}Identifying repositories with diverged branches...")
        diverged = find_diverged_repos(
            all_repos,
            root,
            do_fetch=not getattr(args, "no_fetch", False),
            workers=args.workers,
            timeout=args.timeout,
        )
        targets = [r["path"] for r in diverged]
        if not targets:
            if args.json:
                print(json.dumps({"success": True, "message": "No diverged repositories found.", "resolved": [], "dry_run": dry_run}))
            else:
                mode_prefix = "[DRY-RUN] " if dry_run else ""
                print(f"✅ {mode_prefix}No diverged repositories found.")
            return 0
    else:
        if not getattr(args, "repos", None):
            if args.json:
                print(json.dumps({"error": "Specify repository name(s) or pass --all"}))
            else:
                print("Specify repository name(s) or pass --all")
            return 1
        targets, missing = _match_requested_repos(args.repos, all_repos, root, args.json)

    results: list[ResolveResult | dict[str, Any]] = []
    strategy = getattr(args, "strategy", None)
    show_diff_only = getattr(args, "diff", False)
    preview_mode = getattr(args, "preview", False)
    confirm_mode = getattr(args, "confirm", False)

    if (preview_mode or confirm_mode) and strategy and (targets or missing):
        preview_items = []
        for r in targets:
            rel = os.path.relpath(r, root)
            details = get_divergence_details(r, timeout=args.timeout)
            is_dirty = bool(details.get("is_dirty", False))
            dirty_count = len(details.get("dirty_files", []))
            warnings = []
            if is_dirty:
                warnings.append(f"Dirty working tree: {dirty_count} file(s)")
            preview_items.append(
                BulkActionItem(
                    repo=r,
                    repo_rel=rel,
                    action=f"RESOLVE ({strategy})",
                    branch=details.get("branch"),
                    ahead=details.get("ahead", 0),
                    behind=details.get("behind", 0),
                    is_dirty=is_dirty,
                    dirty_files_count=dirty_count,
                    warnings=warnings,
                    details=details,
                )
            )

        if preview_mode:
            if args.json:
                print(json.dumps({"preview": True, "action": "resolve", "strategy": strategy, "total": len(preview_items), "items": [*[i.to_dict() for i in preview_items], *missing]}, indent=2))
            else:
                print(format_bulk_action_preview(preview_items, title="BULK RESOLUTION PREVIEW"))
            return 1 if missing else 0

        if confirm_mode:
            if args.json:
                print(json.dumps({"error": "Interactive confirmation cannot be prompted in JSON mode. Pass --yes to confirm.", "preview": [*[i.to_dict() for i in preview_items], *missing]}, indent=2))
                return 1
            if not preview_items:
                return 1 if missing else 0
            confirmed = prompt_bulk_confirmation(
                preview_items,
                title="BULK RESOLUTION PREVIEW",
                prompt_text=f"Confirm resolution ({strategy}) for {len(preview_items)} repository(s)? [y/N]: ",
            )
            if not confirmed:
                return 1 if missing else 0

    is_interactive = (not dry_run) and (getattr(args, "interactive", False) or (
        not args.json and not strategy and not show_diff_only and sys.stdin.isatty()
    ))

    msg_prog = "Simulating resolution..." if dry_run else "Resolving divergence..."
    with ProgressIndicator(msg_prog, total=len(targets), enabled=show_progress) as progress:
        for r in targets:
            rel = os.path.relpath(r, root)
            details = get_divergence_details(r, timeout=args.timeout)

            if show_diff_only:
                max_tokens = getattr(args, "max_tokens", None)
                if max_tokens is None and (getattr(args, "compact", False) or getattr(args, "summary", False)):
                    max_tokens = DEFAULT_COMPACT_DIFF_TOKENS
                diff_text = get_divergence_diff(
                    r,
                    branch=details.get("branch"),
                    timeout=args.timeout,
                    max_tokens=max_tokens,
                )
                if args.json:
                    results.append({"repo": r, "repo_rel": rel, "details": details, "diff": diff_text, "dry_run": dry_run})
                else:
                    print(f"\n📂 Divergence diff for {rel} ({details.get('branch')} ↔ {details.get('upstream')}):")
                    print("=" * 60)
                    print(format_diff_stat(diff_text) if diff_text else "(No differences or no upstream)")
                progress.advance(rel)
                continue

            res: ResolveResult | dict[str, Any]
            if strategy:
                res = resolve_divergence(r, strategy=strategy, branch=details.get("branch"), timeout=args.timeout, dry_run=dry_run)
                res["repo_rel"] = rel
                res["details"] = details
                results.append(res)
                progress.advance(rel)
                if not args.json and not getattr(args, "compact", False):
                    mode_str = "[DRY-RUN] " if res.get("dry_run") else ""
                    icon = "ℹ️" if res.get("dry_run") else ("✅" if res["success"] else "❌")
                    status_msg = res.get("message") or res.get("stderr") or "OK"
                    print(f"{icon} {mode_str}[{rel}] ({details.get('branch')} -> {strategy}): {status_msg}")
            elif is_interactive:
                config_obj = getattr(args, "_config", None)
                max_tokens = getattr(args, "max_tokens", None) or getattr(config_obj, "max_tokens", None)
                res = _prompt_resolution_choice(r, rel, details, timeout=args.timeout, max_tokens=max_tokens)
                res["repo_rel"] = rel
                res["details"] = details
                results.append(res)
                progress.advance(rel)
            else:
                # Non-interactive without strategy or diff: report details
                res = {
                    "repo": r,
                    "repo_rel": rel,
                    "strategy": "none",
                    "success": True,
                    "details": details,
                    "dry_run": dry_run,
                }
                results.append(res)
                progress.advance(rel)
                if not args.json and not getattr(args, "compact", False):
                    mode_str = "[DRY-RUN] " if dry_run else ""
                    print(f"⚠️ {mode_str}[{rel}] ({details.get('branch')} ↔ {details.get('upstream')}): {details.get('ahead')} ahead, {details.get('behind')} behind")

    compact_mode = getattr(args, "compact", False)
    if args.json:
        # INVARIANT: --diff entries and selection failures retain their schema outside the compact formatter.
        payload = [
            compact_resolve_item(r) if compact_mode and "diff" not in r else r
            for r in results
        ]
        print(json.dumps([*payload, *missing], indent=2))
    elif compact_mode and not show_diff_only:
        total_count = len(results) + len(missing)
        errors_count = len(missing) + sum(1 for r in results if not r.get("success", True))
        updated_count = sum(
            1
            for r in results
            if r.get("success", True) and not r.get("dry_run") and r.get("strategy") not in (None, "none", "abort")
        )
        uptodate_count = max(0, total_count - updated_count - errors_count)
        print(format_compact_summary_line(total_count, updated_count, uptodate_count, errors_count))

    has_failures = any(not r.get("success", True) for r in results)
    return 1 if missing or has_failures else 0


def cmd_push(args: argparse.Namespace) -> int:
    root = args.root
    exclude = getattr(args, "exclude", None)
    remote = getattr(args, "remote", None)
    use_cache = not getattr(args, "no_cache", False)
    cache = BulkCache(enabled=use_cache)
    controller = AdaptiveConcurrencyController()
    auto_tuned = getattr(args, "auto_tune", False) or (args.workers == "auto")
    benchmark = TelemetryBenchmark(workers=args.workers, auto_tuned=auto_tuned)
    retries = getattr(args, "retries", DEFAULT_RETRIES)

    if getattr(args, "preflight", False):
        if not args.json:
            print("🩺 Running credential preflight checks...")
        preflight_res = check_credentials_sanity(root, group=getattr(args, "group", None), timeout=args.timeout, test_remotes=True)
        if not preflight_res["ok"]:
            if args.json:
                print(json.dumps({"error": "Preflight credential sanity check failed", "preflight": preflight_res}, indent=2))
                return 1
            print("❌ Credential preflight failed:")
            for err in preflight_res["errors"]:
                print(f"  • {err}")
            for sug in preflight_res["suggestions"]:
                print(f"  💡 {sug}")
            return 1
        elif not args.json:
            print("✅ Pre-flight: credentials verified successfully.")

    t0 = time.perf_counter()
    all_repos = discover_repos(root, exclude=exclude)
    all_repos = _filter_by_group(
        all_repos,
        root,
        group=getattr(args, "group", None),
        groups=getattr(args, "groups", None),
    )
    t_disc = time.perf_counter() - t0
    benchmark.record_stage("discovery", t_disc)
    targets: list[str] = []
    missing: list[RepoNotFoundResult] = []

    if args.all:
        if not args.json and not getattr(args, "compact", False):
            mode_prefix = "[DRY-RUN] " if args.dry_run else ""
            print(f"🔍 {mode_prefix}Identifying repositories with commits pending push...")
        do_fetch = not getattr(args, "no_fetch", False)
        t1 = time.perf_counter()
        configured_w = None if auto_tuned else args.workers
        effective_workers = controller.determine_workers(
            len(all_repos),
            is_fetch=do_fetch,
            configured_workers=configured_w,
        )
        benchmark.active_workers = effective_workers
        benchmark.optimal_workers = effective_workers
        pending_repos = find_push_pending_repos(
            all_repos, root, do_fetch=do_fetch, workers=effective_workers, timeout=args.timeout, cache=cache, remote=remote
        )
        t_insp = time.perf_counter() - t1
        benchmark.record_stage("inspection", t_insp)
        targets = [r["path"] for r in pending_repos]
        if not targets:
            benchmark.stop()
            if args.json:
                res_obj: dict[str, Any] = {"success": True, "message": "No repositories have pending commits to push.", "pushed": []}
                if getattr(args, "benchmark", False):
                    res_obj["telemetry"] = benchmark.to_dict()
                print(json.dumps(res_obj))
            else:
                if getattr(args, "compact", False):
                    print(format_compact_summary_line(len(all_repos), 0, len(all_repos), 0))
                else:
                    print("✅ No repositories have commits pending push.")
                if getattr(args, "benchmark", False):
                    _print_benchmark_output(benchmark, getattr(args, "json", False))
            return 0
    else:
        if not args.repos:
            if args.json:
                print(json.dumps({"error": "Specify repository name(s) or pass --all"}))
            else:
                print("Specify repository name(s) or pass --all")
            return 1
        targets, missing = _match_requested_repos(args.repos, all_repos, root, args.json)

    push_results: list[PushResult | dict[str, Any]] = []
    preview_mode = getattr(args, "preview", False)
    confirm_mode = getattr(args, "confirm", False)
    force = getattr(args, "force", False)
    block_prot = getattr(args, "block_protected", False)
    allow_prot = getattr(args, "allow_protected", False)
    prot_branches = getattr(args, "effective_protected_branches", DEFAULT_PROTECTED_BRANCHES)

    if (preview_mode or confirm_mode) and (targets or missing):
        pending_map = {r["path"]: r for r in pending_repos} if args.all else {}
        preview_items: list[BulkActionItem] = []
        for r in targets:
            rel = os.path.relpath(r, root)
            chk_info: dict[str, Any]
            if r in pending_map:
                chk_info = dict(pending_map[r])
            else:
                chk_info = dict(inspect_repo(r, root, do_fetch=False, timeout=args.timeout))
            branch = str(chk_info.get("branch") or args.branch or "")
            ahead = int(chk_info.get("ahead", 0))
            is_prot = is_branch_protected(branch, prot_branches) if branch else False
            warnings: list[str] = []
            if is_prot:
                warnings.append(f"Protected branch: {branch}")
            if force:
                warnings.append("Force push (--force)")
            aux_ahead = chk_info.get("aux_branches_ahead") or {}
            if aux_ahead:
                aux_desc = ", ".join(f"{b} (+{cnt})" for b, cnt in aux_ahead.items())
                warnings.append(f"{len(aux_ahead)} auxiliary branch(es) pending push ({aux_desc})")
            action_label = "PUSH (--force)" if force else "PUSH"
            preview_items.append(
                BulkActionItem(
                    repo=r,
                    repo_rel=rel,
                    action=action_label,
                    branch=branch,
                    ahead=ahead,
                    is_protected=is_prot,
                    warnings=warnings,
                    details=chk_info,
                )
            )

        if preview_mode:
            if args.json:
                print(json.dumps({"preview": True, "action": "push", "total": len(preview_items), "items": [*[i.to_dict() for i in preview_items], *missing]}, indent=2))
            else:
                print(format_bulk_action_preview(preview_items, title="BULK PUSH PREVIEW"))
            return 1 if missing else 0

        if confirm_mode:
            if args.json:
                print(json.dumps({"error": "Interactive confirmation cannot be prompted in JSON mode. Pass --yes to confirm.", "preview": [*[i.to_dict() for i in preview_items], *missing]}, indent=2))
                return 1
            if not preview_items:
                return 1 if missing else 0
            confirmed = prompt_bulk_confirmation(
                preview_items,
                title="BULK PUSH PREVIEW",
                prompt_text=f"Confirm push for {len(preview_items)} repository(s)? [y/N]: ",
            )
            if not confirmed:
                return 1 if missing else 0

    t2 = time.perf_counter()
    show_progress = False if (args.json or getattr(args, "compact", False) or getattr(args, "summary", False)) else None
    msg_prog = "Simulating push..." if args.dry_run else "Pushing commits..."

    configured_w = None if auto_tuned else args.workers
    effective_workers = controller.determine_workers(
        len(targets),
        is_fetch=True,
        configured_workers=configured_w,
    )
    benchmark.active_workers = effective_workers
    benchmark.optimal_workers = effective_workers

    with ProgressIndicator(msg_prog, total=len(targets), enabled=show_progress) as progress:
        with concurrent.futures.ThreadPoolExecutor(max_workers=effective_workers) as executor:
            futures = {
                executor.submit(
                    push_repo,
                    r,
                    branch=args.branch,
                    remote=remote,
                    dry_run=args.dry_run,
                    force=force,
                    protected_branches=prot_branches,
                    block_protected=block_prot,
                    allow_protected=allow_prot,
                    timeout=args.timeout,
                    cache=cache,
                    benchmark=benchmark,
                    retries=retries,
                    sync_branches=getattr(args, "sync_branches", False),
                ): r
                for r in targets
            }
            for future in concurrent.futures.as_completed(futures):
                r_path = futures[future]
                rel = os.path.relpath(r_path, root)
                try:
                    res: PushResult | dict[str, Any] = future.result()
                except Exception as exc:
                    res = {
                        "repo": r_path,
                        "branch": getattr(args, "branch", None),
                        "remote": remote,
                        "success": False,
                        "stdout": "",
                        "stderr": str(exc),
                        "dry_run": args.dry_run,
                        "ahead": 0,
                        "aux_branches": {},
                        "is_worktree": False,
                        "worktree_main_path": None,
                        "diagnostic": {
                            "category": "PUSH_EXCEPTION",
                            "message": str(exc),
                            "action_required": "inspect_exception",
                        },
                    }
                res["repo_rel"] = rel
                push_results.append(res)
                prog_label = f"{rel} [worktree]" if res.get("is_worktree") else rel
                progress.advance(prog_label)

    push_results.sort(key=lambda x: str(x.get("repo_rel", "")))

    if not args.json:
        if getattr(args, "compact", False):
            total_count = len(all_repos) if args.all else len(push_results) + len(missing)
            updated_count = sum(1 for r in push_results if is_push_updated(r))
            errors_count = len(missing) + sum(1 for r in push_results if not r.get("success"))
            uptodate_count = max(0, total_count - updated_count - errors_count)
            print(format_compact_summary_line(total_count, updated_count, uptodate_count, errors_count))
        else:
            for res in push_results:
                render_push_item(res, dry_run=args.dry_run)

    t_push = time.perf_counter() - t2
    benchmark.record_stage("push", t_push)
    benchmark.total_repos = len(targets)
    c_stats = cache.stats
    benchmark.cache_hits = c_stats["hits"]
    benchmark.cache_misses = c_stats["misses"]
    benchmark.stop()
    benchmark.evaluate_thresholds(controller)

    if args.json:
        payload = [compact_push_item(r) for r in push_results] if getattr(args, "compact", False) else push_results
        # INVARIANT: Selection failures retain their schema outside domain compact formatters.
        payload = [*payload, *missing]
        if getattr(args, "benchmark", False):
            print(json.dumps({"results": payload, "telemetry": benchmark.to_dict()}, indent=2))
        else:
            print(json.dumps(payload, indent=2))
    else:
        if getattr(args, "benchmark", False):
            _print_benchmark_output(benchmark, getattr(args, "json", False))

    has_failures = any(not r.get("success", False) for r in push_results)
    return 1 if missing or has_failures else 0


def cmd_dirty(args: argparse.Namespace) -> int:
    root = args.root
    exclude = getattr(args, "exclude", None)
    all_repos = discover_repos(root, exclude=exclude)
    all_repos = _filter_by_group(
        all_repos,
        root,
        group=getattr(args, "group", None),
        groups=getattr(args, "groups", None),
    )

    missing: list[RepoNotFoundResult] = []
    requested_repos: list[str] = list(getattr(args, "repos", None) or [])
    if requested_repos:
        # INVARIANT: No positional targets preserves full workspace discovery.
        all_repos, missing = _filter_requested_subset(requested_repos, all_repos, root, args.json)

    controller = AdaptiveConcurrencyController()
    auto_tuned = getattr(args, "auto_tune", False) or (args.workers == "auto")
    configured_w = None if auto_tuned else args.workers
    effective_workers = controller.determine_workers(
        len(all_repos),
        is_fetch=False,
        configured_workers=configured_w,
    )
    inspections: list[Any] = []
    if all_repos:
        with concurrent.futures.ThreadPoolExecutor(max_workers=effective_workers) as executor:
            inspections = list(executor.map(lambda r: inspect_repo(r, root, do_fetch=False), all_repos))

    dirty = [r for r in inspections if r["is_dirty"]]
    if args.json:
        payload: list[Any] = [{"repo": r["rel_path"], "files": r["dirty_files"]} for r in dirty]
        print(json.dumps([*payload, *missing], indent=2))
        return 1 if missing else 0

    print_dirty_report(dirty)
    return 1 if missing else 0


def cmd_config(args: argparse.Namespace, config: GitSyncConfig) -> int:
    """
    Display active workspace profile and resolved runtime configuration,
    or initialize/edit configuration templates.
    # INVARIANT: --init creates templates without clobbering; --edit opens $EDITOR on TTY or prints path on non-TTY.
    """
    if getattr(args, "init", False):
        res = init_config_file(
            target_path=getattr(args, "config", None),
            global_config=getattr(args, "global_config", False),
            root=getattr(args, "root", None),
        )
        if getattr(args, "json", False):
            print(json.dumps(res, indent=2))
            return 0 if res.get("ok") else 1
        if res.get("action") == "already_exists":
            print(f"ℹ️  {res.get('message')}")
        elif res.get("action") == "created":
            print(f"✨ {res.get('message')}")
        else:
            print(f"❌ {res.get('message')}", file=sys.stderr)
            return 1
        if not getattr(args, "edit", False):
            return 0

    if getattr(args, "edit", False):
        target_path_str = get_default_config_path(
            global_config=getattr(args, "global_config", False),
            custom_path=getattr(args, "config", None) or config.config_path,
        )
        target_path = Path(target_path_str)
        if not target_path.is_file():
            res = init_config_file(
                target_path=str(target_path),
                global_config=getattr(args, "global_config", False),
                root=getattr(args, "root", None),
            )
            if not res.get("ok"):
                if getattr(args, "json", False):
                    print(json.dumps(res, indent=2))
                else:
                    print(f"❌ {res.get('message')}", file=sys.stderr)
                return 1

        is_tty = sys.stdin.isatty() and sys.stdout.isatty()
        if not is_tty:
            if getattr(args, "json", False):
                print(json.dumps({"ok": True, "path": str(target_path), "is_tty": False}, indent=2))
            else:
                print(str(target_path))
            return 0

        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "nano"
        try:
            p = subprocess.run([editor, str(target_path)])
            return p.returncode
        except FileNotFoundError:
            try:
                p = subprocess.run(["vi", str(target_path)])
                return p.returncode
            except FileNotFoundError:
                print(f"⚠️  Editor '{editor}' not found. Configuration file path: {target_path}", file=sys.stderr)
                return 1

    if getattr(args, "json", False):
        print(json.dumps(config.to_dict(), indent=2))
        return 0

    print("\n⚙️  Active git-sync configuration:")
    print("=" * 60)
    print(f"  Config file:   {config.config_path or '(none / using defaults)'}")
    print(f"  Sources:    {', '.join(config.sources) if config.sources else 'defaults'}")
    print(f"  Active profile:        {config.active_profile or '(default / root)'}")
    print(f"  Available profiles:  {', '.join(config.available_profiles) if config.available_profiles else '(none)'}")
    print(f"  Root directory:      {args.root}")
    print(f"  Workers:             {args.workers}{' (auto-tuned)' if getattr(args, 'auto_tune', False) else ''}")
    print(f"  Auto-tune:           {getattr(args, 'auto_tune', config.auto_tune)}")
    print(f"  Timeout (s):         {args.timeout}")
    print(f"  Exclusions:           {', '.join(args.exclude) if args.exclude else '(none)'}")
    print(f"  Preferred groups:   {', '.join(args.groups) if args.groups else '(all)'}")
    print(f"  Pull (ff-only):      {getattr(args, 'ff_only', config.pull_ff_only)}")
    print(f"  Pull (sync-branches):{getattr(args, 'sync_branches', config.pull_sync_branches)}")
    print(f"  Pull (strategy):     {getattr(args, 'strategy', config.pull_strategy) or '(none)'}")
    print(f"  Pull (autostash):    {getattr(args, 'autostash', config.pull_autostash)}")
    print(f"  Pull (dry-run):      {args.dry_run if getattr(args, 'dry_run', None) is not None else config.pull_dry_run}")
    print(f"  Push (dry-run):      {args.dry_run if getattr(args, 'dry_run', None) is not None else config.push_dry_run}")
    print(f"  Confirm (bulk):      {getattr(args, 'confirm', config.confirm)}")
    print(f"  Push (protected):    {', '.join(getattr(config, 'push_protected_branches', DEFAULT_PROTECTED_BRANCHES))}")
    print(f"  Push (block-prot):   {getattr(config, 'push_block_protected', False)}")
    print(f"  Push (sync-branches):{getattr(args, 'push_sync_branches', getattr(config, 'push_sync_branches', False))}")
    print(f"  Output (JSON):       {getattr(args, 'json', config.json)}")
    print(f"  Output (compact):    {getattr(args, 'compact', config.compact)}")
    print(f"  Status (compact):    {getattr(args, 'compact', config.status_compact)}")
    print(f"  Benchmark:           {getattr(args, 'benchmark', config.benchmark)}")
    print(f"  Bulk Cache:          {not getattr(args, 'no_cache', not config.use_cache)}")
    print(f"  Remote:              {getattr(args, 'remote', config.remote) or '(automatic / origin)'}")
    print(f"  Retries:             {getattr(args, 'retries', config.retries)}")
    print(f"  Pre-flight:          {getattr(args, 'preflight', config.preflight)}")
    print("=" * 60 + "\n")
    return 0


def cmd_install(args: argparse.Namespace) -> int:
    """
    Install or uninstall global symlink to git-sync launcher in target directory.
    # INVARIANT: Preserves idempotency and provides actionable feedback on PATH integration.
    """
    target_dir = getattr(args, "target_dir", None)
    force = getattr(args, "force", False)
    uninstall = getattr(args, "uninstall", False)

    if uninstall:
        result = uninstall_symlink(target_dir=target_dir)
        skill_results = uninstall_agent_skills()
        result["skills"] = skill_results
        if getattr(args, "json", False):
            print(json.dumps(result, indent=2))
            return 0 if result["ok"] else 1
        if result["ok"]:
            print(f"🗑️  {result['message']}")
            for sk in skill_results:
                if sk.get("ok") and sk.get("action") == "uninstalled":
                    print(f"🗑️  {sk['message']}")
            return 0
        else:
            print(f"❌ {result['error']}", file=sys.stderr)
            return 1

    result = install_symlink(target_dir=target_dir, force=force)
    skill_results = install_agent_skills(force=force)
    result["skills"] = skill_results
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
        return 0 if result["ok"] else 1

    if not result["ok"]:
        print(f"❌ Installation error: {result['error']}", file=sys.stderr)
        return 1

    if result["action"] == "already_installed":
        print(f"✅ {result['message']}")
    else:
        print(f"🚀 {result['message']}")

    for sk in skill_results:
        if sk.get("ok"):
            if sk.get("action") == "installed" or sk.get("action") == "already_installed":
                print(f"🧠 {sk['message']}")
        else:
            print(f"⚠️  {sk.get('error')}", file=sys.stderr)

    if not result["in_path"]:
        install_dir = str(Path(result["path"]).parent)
        print("\n⚠️  WARNING: The installation directory is not in your PATH!")
        print("   Add the following line to ~/.bashrc or ~/.zshrc:")
        print(f'   export PATH="{install_dir}:$PATH"\n')

    return 0


def cmd_completion(args: argparse.Namespace) -> int:
    """
    Generate or install shell completion script for Bash or Zsh.
    # INVARIANT: Emits clean zero-dependency completion scripts compatible with standard shell engines.
    """
    shell = getattr(args, "shell", "bash")
    do_install = getattr(args, "install", False)
    target_dir = getattr(args, "target_dir", None)

    if do_install:
        result = install_completion(shell=shell, target_dir=target_dir)
        if getattr(args, "json", False):
            print(json.dumps(result, indent=2))
            return 0 if result["ok"] else 1
        if result["ok"]:
            print(f"✅ {result['message']}")
            if result.get("instructions"):
                print(f"\n{result['instructions']}\n")
            return 0
        else:
            print(f"❌ {result['error']}", file=sys.stderr)
            return 1

    try:
        script = generate_completion_script(shell=shell)
    except ValueError as err:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(err)}, indent=2))
        else:
            print(f"❌ {err}", file=sys.stderr)
        return 1

    if getattr(args, "json", False):
        print(json.dumps({"ok": True, "shell": shell, "script": script}, indent=2))
    else:
        sys.stdout.write(script)
    return 0


def cmd_unlock(args: argparse.Namespace) -> int:
    """
    Safely inspect and recover locked repositories (.git/*.lock).
    # INVARIANT: Preserves active locks (<300s) unless --force is specified to prevent data corruption.
    """
    root = args.root
    all_repos = discover_repos(root, exclude=args.exclude)
    filtered = _filter_by_group(
        all_repos,
        root,
        group=getattr(args, "group", None),
        groups=getattr(args, "groups", None),
    )

    targets: list[str] = []
    missing: list[RepoNotFoundResult] = []
    if getattr(args, "unlock_all", False):
        targets = filtered
    elif getattr(args, "repos", None):
        targets, missing = _match_requested_repos(args.repos, filtered, root, args.json)
    else:
        targets = filtered

    locked_items = find_locked_repos(root, repos=targets, timeout=args.timeout)

    if not locked_items:
        if args.json:
            print(json.dumps({"root": root, "total_locked": 0, "unlocked": missing}, indent=2))
        else:
            print(f"\n✅ No active or stale lock files (.git/*.lock) found in {root}.\n")
        return 1 if missing else 0

    results = []
    for lk in locked_items:
        repo_path = lk["repo"]
        lock_path = Path(lk["lock_file"])
        age = lk["age_seconds"]
        is_stale = lk["stale"]
        force = getattr(args, "force", False)

        if not force and not is_stale:
            results.append({
                "repo": repo_path,
                "rel_path": lk["rel_path"],
                "lock_name": lk["lock_name"],
                "age_seconds": age,
                "status": "SKIPPED_ACTIVE",
                "message": f"Lock is active (age: {age:.1f}s < threshold 300s). Use --force to override.",
            })
            continue

        try:
            lock_path.unlink()
            results.append({
                "repo": repo_path,
                "rel_path": lk["rel_path"],
                "lock_name": lk["lock_name"],
                "age_seconds": age,
                "status": "UNLOCKED",
                "message": f"Successfully removed {'stale ' if is_stale else 'active '}lock '{lk['lock_name']}'",
            })
        except Exception as exc:
            results.append({
                "repo": repo_path,
                "rel_path": lk["rel_path"],
                "lock_name": lk["lock_name"],
                "age_seconds": age,
                "status": "ERROR",
                "message": f"Failed to remove lock: {exc}",
            })

    if args.json:
        print(json.dumps({
            "root": root,
            "total_locked": len(locked_items),
            "unlocked": [*results, *missing],
        }, indent=2))
        return 1 if missing else 0

    print_unlock_report(results)
    return 1 if missing else 0


def cmd_worktree(args: argparse.Namespace) -> int:
    """
    Inspect or prune linked worktrees across repository workspaces.
    """
    action = getattr(args, "worktree_action", None)
    if action == "prune":
        return cmd_worktree_prune(args)
    return cmd_worktree_list(args)


def cmd_worktree_prune(args: argparse.Namespace) -> int:
    """
    Clean missing worktree metadata and orphaned admin directories, and warn on dirty linked worktrees.
    # INVARIANT: Preserves active dirty linked worktrees and warns without deleting working files.
    """
    root = args.root
    all_repos = discover_repos(root, exclude=args.exclude)
    filtered = _filter_by_group(
        all_repos,
        root,
        group=getattr(args, "group", None),
        groups=getattr(args, "groups", None),
    )

    targets: list[str] = []
    missing: list[RepoNotFoundResult] = []
    if getattr(args, "prune_all", False):
        targets = filtered
    elif getattr(args, "repos", None):
        targets, missing = _match_requested_repos(args.repos, filtered, root, args.json)
    else:
        targets = filtered

    dry_run = getattr(args, "dry_run", False)
    expire = getattr(args, "expire", "now")
    cache = BulkCache(enabled=not getattr(args, "no_cache", False))
    preview_mode = getattr(args, "preview", False)
    confirm_mode = getattr(args, "confirm", False)

    if (preview_mode or confirm_mode) and (targets or missing):
        sim_pruned_repos: list[dict[str, Any]] = []
        for repo_path in targets:
            res_sim = prune_repo_worktrees(
                repo_path,
                dry_run=True,
                expire=expire,
                timeout=args.timeout,
                cache=cache,
                root_dir=root,
            )
            if res_sim["pruned"]:
                sim_pruned_repos.append(res_sim)

        preview_items: list[BulkActionItem] = []
        for pr in sim_pruned_repos:
            for p_item in pr["pruned"]:
                preview_items.append(
                    BulkActionItem(
                        repo=pr["repo"],
                        repo_rel=pr["rel_path"],
                        action="PRUNE WORKTREE",
                        warnings=[f"{p_item.get('name', '')}: {p_item.get('reason', '')}"],
                        details=p_item,
                    )
                )

        if preview_mode:
            if getattr(args, "json", False):
                print(json.dumps({"preview": True, "action": "worktree_prune", "total": len(preview_items), "items": [*[i.to_dict() for i in preview_items], *missing]}, indent=2))
            else:
                print(format_bulk_action_preview(preview_items, title="WORKTREE PRUNE PREVIEW"))
            return 1 if missing else 0

        if confirm_mode:
            if getattr(args, "json", False):
                print(json.dumps({"error": "Interactive confirmation cannot be prompted in JSON mode. Pass --yes to confirm.", "preview": [*[i.to_dict() for i in preview_items], *missing]}, indent=2))
                return 1
            if not targets:
                return 1 if missing else 0
            if preview_items:
                confirmed = prompt_bulk_confirmation(
                    preview_items,
                    title="WORKTREE PRUNE PREVIEW",
                    prompt_text=f"Confirm pruning of {len(preview_items)} worktree(s)? [y/N]: ",
                )
                if not confirmed:
                    return 1 if missing else 0

    pruned_repos: list[dict[str, Any]] = []
    all_warnings: list[str] = []
    total_pruned = 0

    for repo_path in targets:
        res = prune_repo_worktrees(
            repo_path,
            dry_run=dry_run,
            expire=expire,
            timeout=args.timeout,
            cache=cache,
            root_dir=root,
        )
        if res["pruned"] or res["dirty_worktrees"] or getattr(args, "repos", None):
            pruned_repos.append(res)
            total_pruned += len(res["pruned"])
            all_warnings.extend(res["warnings"])

    if getattr(args, "json", False):
        print(json.dumps({
            "root": root,
            "dry_run": dry_run,
            "total_checked": len(targets),
            "total_pruned": total_pruned,
            "total_warnings": len(all_warnings),
            "pruned_repos": [*pruned_repos, *missing],
        }, indent=2))
        return 1 if missing else 0

    print_worktree_prune_report(pruned_repos, total_pruned, all_warnings, root, dry_run=dry_run)
    return 1 if missing else 0


def cmd_worktree_list(args: argparse.Namespace) -> int:
    """
    List linked worktrees across repositories.
    """
    root = args.root
    all_repos = discover_repos(root, exclude=args.exclude)
    filtered = _filter_by_group(
        all_repos,
        root,
        group=getattr(args, "group", None),
        groups=getattr(args, "groups", None),
    )

    targets: list[str] = []
    missing: list[RepoNotFoundResult] = []
    if getattr(args, "repos", None):
        targets, missing = _match_requested_repos(args.repos, filtered, root, args.json)
    else:
        targets = filtered

    cache = BulkCache(enabled=not getattr(args, "no_cache", False))
    entries: list[dict[str, Any]] = []
    full_json = getattr(args, "json", False) and not getattr(args, "compact", False)

    for repo_path in targets:
        wt_info = cache.get_worktree_info(repo_path, timeout=args.timeout) if cache else get_worktree_info(repo_path, timeout=args.timeout)
        worktrees = wt_info.get("worktrees", [])
        # INVARIANT: Full JSON includes ordinary main worktrees; compact retains topology and safety anomalies.
        if (
            full_json
            or len(worktrees) > 1
            or wt_info.get("stale_worktrees")
            or any(w.get("is_prunable") or w.get("is_locked") for w in worktrees)
        ):
            rel = os.path.relpath(repo_path, root)
            entries.append({
                "repo": repo_path,
                "rel_path": rel,
                "is_worktree": wt_info.get("is_worktree", False),
                "main_worktree": wt_info.get("main_worktree"),
                "worktrees": worktrees,
                "stale_worktrees": wt_info.get("stale_worktrees", []),
            })

    if getattr(args, "json", False):
        print(json.dumps({
            "root": root,
            "total_repos_with_worktrees": len(entries),
            "repositories": [*entries, *missing],
        }, indent=2))
        return 1 if missing else 0

    print_worktree_list_report(entries, root)
    return 1 if missing else 0


def cmd_identity(args: argparse.Namespace, config: GitSyncConfig) -> int:
    """Audit or standardize Git commit identity (`user.name` / `user.email`) across workspace repositories."""
    action = getattr(args, "identity_action", None)
    if action == "set":
        return cmd_identity_set(args, config)
    return cmd_identity_check(args, config)


def cmd_identity_check(args: argparse.Namespace, config: GitSyncConfig) -> int:
    """Audit global and per-repository Git commit identities and noreply privacy compliance."""
    root = args.root
    all_repos = discover_repos(root, exclude=args.exclude)
    filtered = _filter_by_group(
        all_repos,
        root,
        group=getattr(args, "group", None),
        groups=getattr(args, "groups", None),
    )

    requested_repos: list[str] = list(getattr(args, "repos", None) or [])
    missing: list[RepoNotFoundResult] = []
    if requested_repos:
        target_repos, missing = _filter_requested_subset(requested_repos, filtered, root, args.json)
    else:
        target_repos = filtered

    cli_name = getattr(args, "identity_name", None)
    cli_email = getattr(args, "identity_email", None)
    cli_req_noreply = getattr(args, "require_noreply", None)

    expected_name = cli_name if cli_name is not None else config.identity_name
    expected_email = cli_email if cli_email is not None else config.identity_email
    if cli_req_noreply is not None:
        require_noreply = bool(cli_req_noreply)
    elif cli_email is not None and cli_email.strip() and not is_noreply_email(cli_email):
        # Explicit non-noreply CLI --email implies expecting that address unless --require-noreply is passed.
        require_noreply = False
    else:
        require_noreply = config.identity_require_noreply

    report = audit_identities(
        root_dir=root,
        repos=target_repos,
        expected_name=expected_name,
        expected_email=expected_email,
        require_noreply=require_noreply,
        workers=args.workers,
        timeout=args.timeout,
    )

    if missing:
        report["not_found"] = missing  # type: ignore[typeddict-unknown-key]
        report["ok"] = False

    if args.json:
        payload = compact_identity_report(report) if getattr(args, "compact", False) else report
        print(json.dumps(payload, indent=2))
    elif not (requested_repos and not target_repos):
        print_identity_check_report(report)

    return 0 if report.get("ok") and not missing else 1


def cmd_identity_set(args: argparse.Namespace, config: GitSyncConfig) -> int:
    """Standardize global and/or per-repository Git commit identities with dry-run, preview, and confirm guards."""
    root = args.root
    apply_global = bool(getattr(args, "apply_global", False))
    identity_all = bool(getattr(args, "identity_all", False))
    requested_repos: list[str] = list(getattr(args, "repos", None) or [])
    unset_local = bool(getattr(args, "unset_local", False))
    from_config = bool(getattr(args, "from_config", False))
    dry_run = bool(getattr(args, "dry_run", False))
    preview_mode = bool(getattr(args, "preview", False))
    confirm_mode = bool(getattr(args, "confirm", False))

    if not apply_global and not identity_all and not requested_repos:
        err_msg = "Specify repository name(s), --all, or --global"
        if args.json:
            print(json.dumps({"ok": False, "error": err_msg}, indent=2))
        else:
            print(f"❌ {err_msg}")
        return 1

    name = getattr(args, "identity_name", None)
    email = getattr(args, "identity_email", None)
    if from_config:
        if name is None:
            name = config.identity_name
        if email is None:
            email = config.identity_email

    if unset_local and not (identity_all or requested_repos) and name is None and email is None:
        err_msg = "--unset-local requires repository name(s) or --all"
        if args.json:
            print(json.dumps({"ok": False, "error": err_msg}, indent=2))
        else:
            print(f"❌ {err_msg}")
        return 1

    if not unset_local and name is None and email is None:
        err_msg = (
            "No identity.name or identity.email configured for --from-config"
            if from_config
            else "Specify at least one of --name, --email, --unset-local, or --from-config"
        )
        if args.json:
            print(json.dumps({"ok": False, "error": err_msg}, indent=2))
        else:
            print(f"❌ {err_msg}")
        return 1

    targets: list[str] = []
    missing: list[RepoNotFoundResult] = []
    if identity_all or requested_repos:
        all_repos = discover_repos(root, exclude=args.exclude)
        filtered = _filter_by_group(
            all_repos,
            root,
            group=getattr(args, "group", None),
            groups=getattr(args, "groups", None),
        )
        if identity_all:
            targets = filtered
        else:
            targets, missing = _match_requested_repos(requested_repos, filtered, root, args.json)

    if (preview_mode or confirm_mode) and (apply_global or targets or missing):
        preview_items: list[BulkActionItem] = []
        if apply_global:
            curr_global = get_global_identity(timeout=args.timeout)
            g_warnings: list[str] = []
            if email and not is_noreply_email(email):
                g_warnings.append(f"Non-noreply email: {email}")
            preview_items.append(
                BulkActionItem(
                    repo="global",
                    repo_rel="global (~/.gitconfig)",
                    action="SET GLOBAL IDENTITY",
                    warnings=g_warnings,
                    details={
                        "before": {"name": curr_global.get("name"), "email": curr_global.get("email")},
                        "after": {"name": name or curr_global.get("name"), "email": email or curr_global.get("email")},
                    },
                )
            )
        for r in targets:
            rec = inspect_repo_identity(r, timeout=args.timeout, root_dir=root)
            r_warnings: list[str] = []
            if unset_local and rec.get("has_local_override"):
                r_warnings.append("Removes local .git/config identity override")
            if email and not is_noreply_email(email):
                r_warnings.append(f"Non-noreply email: {email}")
            act = "UNSET LOCAL IDENTITY" if unset_local else "SET LOCAL IDENTITY"
            preview_items.append(
                BulkActionItem(
                    repo=r,
                    repo_rel=rec["rel_path"],
                    action=act,
                    warnings=r_warnings,
                    details=dict(rec),
                )
            )

        if preview_mode:
            if args.json:
                print(json.dumps({"preview": True, "action": "identity_set", "total": len(preview_items), "items": [*[i.to_dict() for i in preview_items], *missing]}, indent=2))
            else:
                print(format_bulk_action_preview(preview_items, title="BULK IDENTITY UPDATE PREVIEW"))
            return 1 if missing else 0

        if confirm_mode:
            if args.json:
                print(json.dumps({"error": "Interactive confirmation cannot be prompted in JSON mode. Pass --yes to confirm.", "preview": [*[i.to_dict() for i in preview_items], *missing]}, indent=2))
                return 1
            if not preview_items:
                return 1 if missing else 0
            confirmed = prompt_bulk_confirmation(
                preview_items,
                title="BULK IDENTITY UPDATE PREVIEW",
                prompt_text=f"Confirm identity update for {len(preview_items)} target(s)? [y/N]: ",
            )
            if not confirmed:
                return 1 if missing else 0

    res = apply_identities(
        root_dir=root,
        repos=targets,
        name=name,
        email=email,
        apply_global=apply_global,
        unset_local=unset_local,
        dry_run=dry_run,
        workers=args.workers,
        timeout=args.timeout,
    )
    if missing:
        res["not_found"] = missing
        res["ok"] = False

    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print_identity_set_report(res)

    return 0 if res.get("ok") and not missing else 1


_IDENTITY_VALUE_FLAGS = frozenset({
    "--config",
    "--profile",
    "--root",
    "--workers",
    "--timeout",
    "--retries",
    "--max-tokens",
    "--remote",
    "--group",
    "--name",
    "--email",
})


def _normalize_identity_argv(argv: list[str]) -> list[str]:
    """Default `git-sync identity [repos/flags]` to `git-sync identity check ...` when no action is named."""
    i = 0
    cmd_idx: int | None = None
    while i < len(argv):
        tok = argv[i]
        if tok in _IDENTITY_VALUE_FLAGS and i + 1 < len(argv):
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        cmd_idx = i
        break

    if cmd_idx is None or argv[cmd_idx] != "identity":
        return argv

    j = cmd_idx + 1
    while j < len(argv):
        tok = argv[j]
        if tok in ("-h", "--help"):
            return argv
        if tok in _IDENTITY_VALUE_FLAGS and j + 1 < len(argv):
            j += 2
            continue
        if tok.startswith("-"):
            j += 1
            continue
        if tok in ("check", "set"):
            return argv
        return [*argv[: cmd_idx + 1], "check", *argv[cmd_idx + 1 :]]

    return [*argv[: cmd_idx + 1], "check", *argv[cmd_idx + 1 :]]


_HUMAN_OUTPUT_FLAGS = frozenset({"--human", "--no-json", "--text", "--table", "--dashboard", "--tui", "-i"})


def _report_config_error(exc: BaseException, argv: list[str]) -> int:
    """Report a pre-parse configuration/profile error as JSON (default) or human text; always exit code 1."""
    message = str(exc)
    if _HUMAN_OUTPUT_FLAGS.intersection(argv):
        print(f"❌ Configuration error: {message}", file=sys.stderr)
        return 1
    print(json.dumps({
        "ok": False,
        "error": "CONFIG_ERROR",
        "message": message,
        "diagnostic": {
            "category": "CONFIG_ERROR",
            "action_required": "fix_configuration",
            "message": message,
            "suggestion": "git-sync config --init",
        },
    }, indent=2))
    return 1


def main(argv: list[str] | None = None) -> int:
    """Main CLI entrypoint with support for workspace profiles and custom configurations."""
    if argv is None:
        argv = sys.argv[1:]
    argv = _normalize_identity_argv(list(argv))

    # Fast hook for shell completion dynamic repo lookup
    if "--complete-repos" in argv:
        pre_parser = argparse.ArgumentParser(add_help=False)
        pre_parser.add_argument("--config", help="Path to custom .git-sync.json configuration file")
        pre_parser.add_argument("--profile", help="Named workspace profile to activate")
        pre_args, _ = pre_parser.parse_known_args(argv)
        try:
            cfg = load_config(config_path=pre_args.config, profile_name=pre_args.profile)
        except Exception:
            cfg = GitSyncConfig()
        repos = discover_repos(cfg.root, exclude=cfg.exclude)
        for repo_path in repos:
            rel = os.path.relpath(repo_path, cfg.root)
            print(rel)
        return 0

    # 1. Pre-parse configuration path and workspace profile
    pre_parser = argparse.ArgumentParser(add_help=False)
    pre_parser.add_argument("--config", help="Path to custom .git-sync.json configuration file")
    pre_parser.add_argument("--profile", help="Named workspace profile to activate")
    pre_args, _ = pre_parser.parse_known_args(argv)

    try:
        config = load_config(config_path=pre_args.config, profile_name=pre_args.profile)
    except FileNotFoundError as exc:
        if "config" in argv and ("--init" in argv or "--edit" in argv):
            config = GitSyncConfig()
            if pre_args.config:
                config.config_path = str(Path(pre_args.config).expanduser().resolve())
        else:
            return _report_config_error(exc, argv)
    except (ValueError, OSError) as exc:
        return _report_config_error(exc, argv)

    if "cli" not in config.sources:
        config.sources.append("cli")

    # 2. Setup common parser options with SUPPRESS to allow arguments before or after subcommands
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=argparse.SUPPRESS, help="Path to custom .git-sync.json configuration file")
    common.add_argument("--profile", default=argparse.SUPPRESS, help="Named workspace profile to activate")
    common.add_argument("--root", default=argparse.SUPPRESS, help=f"Root directory (default: {config.root})")
    common.add_argument("--workers", type=_parse_workers_arg, default=argparse.SUPPRESS, help=f"Concurrent workers count or 'auto' (default: {config.workers})")
    common.add_argument("--auto-tune", "--adaptive", dest="auto_tune", action="store_true", default=argparse.SUPPRESS, help="Dynamically auto-tune worker concurrency based on host cores and repository count")
    common.add_argument("--timeout", type=int, default=argparse.SUPPRESS, help=f"Git timeout in seconds (default: {config.timeout})")
    common.add_argument("--retries", type=int, default=argparse.SUPPRESS, help=f"Git network retry attempts on transient errors (default: {config.retries})")
    common.add_argument("--preflight", action="store_true", default=argparse.SUPPRESS, help="Run pre-flight credential and remote sanity check before executing operations")
    common.add_argument("--exclude", nargs="*", default=argparse.SUPPRESS, help="Directories or patterns to exclude from repo discovery")
    common.add_argument("--compact", action="store_true", default=argparse.SUPPRESS, help="Output compact summary omitting repository items array (default for AI agents)")
    common.add_argument("--summary", dest="compact", action="store_true", default=argparse.SUPPRESS, help="Alias for --compact")
    common.add_argument("--full", "--no-compact", dest="compact", action="store_false", default=argparse.SUPPRESS, help="Include full detailed repository items array in JSON output or full table in human mode")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output machine-readable JSON (default)")
    common.add_argument("--human", "--no-json", "--text", "--table", dest="json", action="store_false", default=argparse.SUPPRESS, help="Output human-readable terminal tables and formatted reports")
    common.add_argument("--benchmark", action="store_true", default=argparse.SUPPRESS, help="Measure and display execution performance telemetry")
    common.add_argument("--telemetry", dest="benchmark", action="store_true", default=argparse.SUPPRESS, help="Alias for --benchmark")
    common.add_argument("--no-cache", action="store_true", default=argparse.SUPPRESS, help="Disable in-memory bulk cache across worktree and remote audits")
    common.add_argument("--remote", default=argparse.SUPPRESS, help="Target specific Git remote (e.g. origin, upstream, fork)")
    common.add_argument("--dry-run", dest="dry_run", action="store_true", default=argparse.SUPPRESS, help="Simulate execution without modifying repositories")
    common.add_argument("--no-dry-run", dest="dry_run", action="store_false", default=argparse.SUPPRESS, help="Disable dry-run simulation mode")
    common.add_argument("--confirm", dest="confirm", action="store_true", default=argparse.SUPPRESS, help="Prompt for interactive confirmation with safety preview before mutating repositories")
    common.add_argument("--no-confirm", dest="confirm", action="store_false", default=argparse.SUPPRESS, help="Disable confirmation prompts")
    common.add_argument("-y", "--yes", dest="confirm", action="store_false", default=argparse.SUPPRESS, help="Automatic yes to confirmation prompts; run non-interactively without prompting")
    common.add_argument("--preview", dest="preview", action="store_true", default=argparse.SUPPRESS, help="Show formatted bulk action preview and safety summary without mutating repositories")
    common.add_argument("--dashboard", "--tui", dest="dashboard", action="store_true", default=argparse.SUPPRESS, help="Launch interactive terminal dashboard")
    common.add_argument("--max-tokens", type=int, default=argparse.SUPPRESS, help="Maximum token budget for diff inspection (~4 chars/token)")
    common.add_argument("--changelog", action="store_true", default=argparse.SUPPRESS, help="Summarize pending incoming and outgoing commit categories (Conventional Commits)")
    common.add_argument("--submodules", action="store_true", default=argparse.SUPPRESS, help="Inspect drift and recursively update git submodules")
    common.add_argument("--no-submodules", dest="submodules", action="store_false", default=argparse.SUPPRESS, help="Do not update or inspect submodules")
    common.add_argument("--unshallow", action="store_true", default=argparse.SUPPRESS, help="Fetch full history for shallow submodules and repositories")
    common.add_argument("--reapply-sparse", action="store_true", default=argparse.SUPPRESS, help="Reapply sparse-checkout cone patterns to prevent unbounded checkout conflicts")
    common.add_argument("--lfs", dest="lfs", action="store_true", default=argparse.SUPPRESS, help="Explicitly pull Git LFS objects for repositories utilizing Git LFS")
    common.add_argument("--no-lfs", dest="no_lfs", action="store_true", default=argparse.SUPPRESS, help="Skip downloading large Git LFS binary payloads (GIT_LFS_SKIP_SMUDGE=1) for bandwidth savings")

    parser = argparse.ArgumentParser(
        prog="git-sync",
        description="Fast concurrent multi-repo synchronization for GitHub workspaces.",
        parents=[common],
    )
    parser.add_argument("-v", "--version", action="version", version=f"git-sync {__version__}")
    # Global flags on root parser (when invoked without subcommand)
    parser.add_argument("--fetch", dest="fetch", action="store_true", default=None, help="Fetch remotes")
    parser.add_argument("--no-fetch", dest="fetch", action="store_false", default=None, help="Skip remote fetch (instant local check)")
    parser.add_argument("--pending", action="store_true", default=None, help="Only show repos with pending actions or dirty files")
    parser.add_argument("--group", default=None, help="Filter by subfolder/group")
    parser.add_argument("-i", "--interactive", dest="interactive", action="store_true", default=False, help="Launch interactive terminal dashboard")

    subparsers = parser.add_subparsers(dest="command")

    # doctor
    p_doctor = subparsers.add_parser("doctor", parents=[common], help="Run proactive credential and connectivity diagnostics")
    p_doctor.add_argument("--group", default=None, help="Filter target repositories by group")
    p_doctor.add_argument("--ssh", action="store_true", default=False, help="Audit SSH connection multiplexing (ControlMaster) and measure latency")
    p_doctor.add_argument("--prune-ssh", action="store_true", default=False, help="Auto-prune stale or defunct SSH ControlMaster multiplexing sockets")

    # status
    p_status = subparsers.add_parser("status", parents=[common], help="Show status of all repositories")
    p_status.add_argument("repos", nargs="*", help="Optional repository name(s) or patterns to restrict status to")
    p_status.add_argument("--group", default=None, help="Filter by subfolder/group (e.g. work, personal, oss)")
    p_status.add_argument("--fetch", dest="fetch", action="store_true", default=None, help="Fetch remotes")
    p_status.add_argument("--no-fetch", dest="fetch", action="store_false", default=None, help="Skip remote fetch (instant local check)")
    p_status.add_argument("--pending", action="store_true", default=None, help="Only show repos with pending actions or dirty files")
    p_status.add_argument("-i", "--interactive", dest="interactive", action="store_true", default=False, help="Launch interactive terminal dashboard")

    # dashboard / tui
    for dash_cmd in ("dashboard", "tui"):
        p_dash = subparsers.add_parser(dash_cmd, parents=[common], help="Launch interactive terminal dashboard")
        p_dash.add_argument("--group", default=None, help="Filter by subfolder/group")
        p_dash.add_argument("--fetch", dest="fetch", action="store_true", default=None, help="Fetch remotes")
        p_dash.add_argument("--no-fetch", dest="fetch", action="store_false", default=None, help="Skip remote fetch (instant local check)")
        p_dash.add_argument("--pending", action="store_true", default=None, help="Only show repos with pending actions or dirty files")

    # pull
    p_pull = subparsers.add_parser("pull", parents=[common], help="Pull changes for specified repositories or --all")
    p_pull.add_argument("repos", nargs="*", help="Repository name(s) or patterns to pull")
    p_pull.add_argument("--all", dest="pull_all", action="store_true", default=None, help="Pull all repositories with pending commits")
    p_pull.add_argument("--ff-only", dest="ff_only", action="store_true", default=None, help="Require fast-forward merge")
    p_pull.add_argument("--no-ff-only", dest="ff_only", action="store_false", default=None, help="Allow non fast-forward merge")
    p_pull.add_argument("--sync-branches", dest="sync_branches", action="store_true", default=None, help="Fast-forward auxiliary tracking branches")
    p_pull.add_argument("--no-sync-branches", dest="sync_branches", action="store_false", default=None, help="Skip fast-forward auxiliary tracking branches")
    p_pull.add_argument("--autostash", dest="autostash", action="store_true", default=None, help="Automatically stash dirty changes before pull and restore after")
    p_pull.add_argument("--no-autostash", dest="autostash", action="store_false", default=None, help="Do not autostash dirty changes")
    p_pull.add_argument("--strategy", choices=["abort", "rebase", "merge"], default=None, help="Fallback resolution strategy if fast-forward is refused")
    p_pull.add_argument("-i", "--interactive", dest="interactive", action="store_true", default=False, help="Prompt interactively if fast-forward fails due to divergence")
    p_pull.add_argument("--group", default=None, help="Filter target repositories by group")
    p_pull.add_argument("--recover-locks", action="store_true", default=False, help="Automatically recover stale Git index locks (>300s) before pulling")

    # resolve
    p_resolve = subparsers.add_parser("resolve", parents=[common], help="Inspect and resolve divergent branches")
    p_resolve.add_argument("repos", nargs="*", help="Repository name(s) or patterns to resolve")
    p_resolve.add_argument("--all", dest="resolve_all", action="store_true", default=None, help="Resolve all repositories with divergent branches")
    p_resolve.add_argument("--strategy", choices=["abort", "rebase", "merge", "stash"], default=None, help="Automated non-interactive resolution strategy")
    p_resolve.add_argument("--diff", action="store_true", default=False, help="Display divergence diff without applying changes")
    p_resolve.add_argument("-i", "--interactive", dest="interactive", action="store_true", default=False, help="Prompt interactively for resolution strategy")
    p_resolve.add_argument("--group", default=None, help="Filter target repositories by group")
    p_resolve.add_argument("--fetch", dest="fetch", action="store_true", default=None, help="Fetch remotes before checking divergence")
    p_resolve.add_argument("--no-fetch", dest="fetch", action="store_false", default=None, help="Skip remote fetch before checking divergence")

    # push
    p_push = subparsers.add_parser("push", parents=[common], help="Push committed changes to remote repository")
    p_push.add_argument("repos", nargs="*", help="Repository name(s) or patterns to push")
    p_push.add_argument("--all", dest="push_all", action="store_true", default=None, help="Push all repositories with pending commits (ahead > 0)")
    p_push.add_argument("--branch", default=None, help="Specific branch to push (defaults to current branch)")
    p_push.add_argument("--fetch", dest="fetch", action="store_true", default=None, help="Fetch remotes before push inspection")
    p_push.add_argument("--no-fetch", dest="fetch", action="store_false", default=None, help="Skip remote fetch before push inspection")
    p_push.add_argument("--group", default=None, help="Filter target repositories by group")
    p_push.add_argument("--force", action="store_true", default=None, help="Force push with lease (strictly prohibited on protected branches)")
    p_push.add_argument("--block-protected", dest="block_protected", action="store_true", default=None, help="Block direct push to protected branches")
    p_push.add_argument("--allow-protected", dest="allow_protected", action="store_true", default=None, help="Allow direct push to protected branches when blocked by policy")
    p_push.add_argument("--protected-branches", default=None, help="Comma-separated patterns of protected branches (default: main,master,release/*,production,prod)")
    p_push.add_argument("--sync-branches", "--all-branches", dest="sync_branches", action="store_true", default=None, help="Push auxiliary tracking branches ahead of upstream")
    p_push.add_argument("--no-sync-branches", dest="sync_branches", action="store_false", default=None, help="Skip pushing auxiliary tracking branches")

    # dirty
    p_dirty = subparsers.add_parser("dirty", parents=[common], help="Show repositories with uncommitted or untracked changes")
    p_dirty.add_argument("repos", nargs="*", help="Optional repository name(s) or patterns to restrict the dirty check to")
    p_dirty.add_argument("--group", default=None, help="Filter repositories by group")

    # config
    p_config = subparsers.add_parser("config", parents=[common], help="Display active workspace profile and configuration")
    p_config.add_argument("--init", action="store_true", default=False, help="Initialize default .git-sync.json configuration template if missing")
    p_config.add_argument("--edit", action="store_true", default=False, help="Open configuration file in $EDITOR or print path if non-TTY")
    p_config.add_argument("--global", dest="global_config", action="store_true", default=False, help="Target global user configuration (~/.git-sync.json or XDG) instead of workspace")

    # install
    p_install = subparsers.add_parser("install", parents=[common], help="Install or update global symlink in ~/.local/bin")
    p_install.add_argument("--target-dir", default=None, help="Directory to install executable (default: ~/.local/bin)")
    p_install.add_argument("--force", action="store_true", default=False, help="Overwrite existing symlink or file")
    p_install.add_argument("--uninstall", action="store_true", default=False, help="Uninstall global symlink")

    # completion
    p_completion = subparsers.add_parser("completion", parents=[common], help="Generate shell autocompletion script")
    p_completion.add_argument("shell", choices=["bash", "zsh"], help="Target shell (bash or zsh)")
    p_completion.add_argument("--install", dest="install", action="store_true", default=False, help="Install completion script to standard shell directory")
    p_completion.add_argument("--target-dir", default=None, help="Custom target directory for completion script")

    # unlock
    p_unlock = subparsers.add_parser("unlock", parents=[common], help="Safely inspect and recover locked repositories (.git/*.lock)")
    p_unlock.add_argument("repos", nargs="*", help="Repository name(s) or patterns to unlock")
    p_unlock.add_argument("--all", dest="unlock_all", action="store_true", default=None, help="Unlock all repositories with locked index or ref files")
    p_unlock.add_argument("--force", action="store_true", default=False, help="Force remove locks even if recently active (<300s)")
    p_unlock.add_argument("--group", default=None, help="Filter target repositories by group")

    # worktree
    p_worktree = subparsers.add_parser("worktree", parents=[common], help="Inspect or prune linked worktree metadata")
    wt_sub = p_worktree.add_subparsers(dest="worktree_action")

    # worktree prune
    p_wt_prune = wt_sub.add_parser("prune", parents=[common], help="Clean missing worktree metadata and orphaned admin directories")
    p_wt_prune.add_argument("repos", nargs="*", help="Repository name(s) or patterns to prune")
    p_wt_prune.add_argument("--all", dest="prune_all", action="store_true", default=None, help="Prune worktrees across all repositories")
    p_wt_prune.add_argument("--expire", default="now", help="Only prune worktree administrative entries older than <expire> (default: now)")
    p_wt_prune.add_argument("--group", default=None, help="Filter target repositories by group")

    # worktree list
    p_wt_list = wt_sub.add_parser("list", parents=[common], help="List linked worktrees across repositories")
    p_wt_list.add_argument("repos", nargs="*", help="Repository name(s) or patterns to list")
    p_wt_list.add_argument("--group", default=None, help="Filter target repositories by group")

    # identity
    p_identity = subparsers.add_parser("identity", parents=[common], help="Audit or standardize Git commit identity (user.name / user.email)")
    id_sub = p_identity.add_subparsers(dest="identity_action")

    # identity check
    p_id_check = id_sub.add_parser("check", parents=[common], help="Audit global and repository Git commit identities")
    p_id_check.add_argument("repos", nargs="*", help="Optional repository name(s) or patterns to inspect")
    p_id_check.add_argument("--name", dest="identity_name", default=None, help="Expected git user.name")
    p_id_check.add_argument("--email", dest="identity_email", default=None, help="Expected git user.email")
    p_id_check.add_argument("--require-noreply", dest="require_noreply", action="store_true", default=None, help="Require noreply email addresses (default)")
    p_id_check.add_argument("--no-require-noreply", "--allow-personal-email", dest="require_noreply", action="store_false", default=None, help="Allow non-noreply (personal/corporate) email addresses")
    p_id_check.add_argument("--group", default=None, help="Filter target repositories by group")

    # identity set
    p_id_set = id_sub.add_parser("set", parents=[common], help="Standardize global or local repository Git commit identities")
    p_id_set.add_argument("repos", nargs="*", help="Repository name(s) or patterns to update")
    p_id_set.add_argument("--all", dest="identity_all", action="store_true", default=False, help="Apply to all discovered repositories")
    p_id_set.add_argument("--name", dest="identity_name", default=None, help="Set git user.name")
    p_id_set.add_argument("--email", dest="identity_email", default=None, help="Set git user.email")
    p_id_set.add_argument("--global", dest="apply_global", action="store_true", default=False, help="Update global ~/.gitconfig identity")
    p_id_set.add_argument("--unset-local", dest="unset_local", action="store_true", default=False, help="Remove local .git/config user.name/user.email overrides")
    p_id_set.add_argument("--from-config", dest="from_config", action="store_true", default=False, help="Use identity.name and identity.email from active config/profile")
    p_id_set.add_argument("--group", default=None, help="Filter target repositories by group")

    args = parser.parse_args(argv)
    args._config = config

    if not args.command:
        args.command = "status"
    elif args.command in ("dashboard", "tui"):
        args.command = "status"
        args.dashboard = True

    # Precedence resolution: Explicit CLI args > Selected Profile > Top-level Config > Defaults
    args.root = getattr(args, "root", None) or config.root
    raw_workers = getattr(args, "workers", None)
    auto_tune_flag = getattr(args, "auto_tune", None)

    if auto_tune_flag is not None:
        args.auto_tune = auto_tune_flag
    else:
        args.auto_tune = config.auto_tune

    if raw_workers is not None:
        if str(raw_workers).strip().lower() == "auto":
            args.workers = "auto"
            args.auto_tune = True
        else:
            args.workers = int(raw_workers)
    else:
        args.workers = config.workers
        if str(config.workers).strip().lower() == "auto":
            args.auto_tune = True
    args.timeout = getattr(args, "timeout", None) or config.timeout
    args.exclude = getattr(args, "exclude", None) if getattr(args, "exclude", None) is not None else list(config.exclude)
    args.groups = list(config.groups)

    args.interactive = getattr(args, "interactive", False)
    args.dashboard = getattr(args, "dashboard", False) or (args.command == "status" and args.interactive)

    confirm_flag = getattr(args, "confirm", None)
    if args.command == "pull":
        args.confirm = confirm_flag if confirm_flag is not None else config.pull_confirm
    elif args.command == "push":
        args.confirm = confirm_flag if confirm_flag is not None else config.push_confirm
    else:
        args.confirm = confirm_flag if confirm_flag is not None else config.confirm

    json_flag = getattr(args, "json", None)
    if json_flag is not None:
        args.json = bool(json_flag)
    elif (
        args.dashboard
        or args.interactive
        or (args.command == "completion" and not getattr(args, "install", False))
        or (args.command == "config" and getattr(args, "edit", False))
        or confirm_flag is True
    ):
        args.json = False
    else:
        args.json = getattr(config, "json", True)

    benchmark_flag = getattr(args, "benchmark", None)
    args.benchmark = benchmark_flag if benchmark_flag is not None else config.benchmark

    no_cache_flag = getattr(args, "no_cache", None)
    args.no_cache = no_cache_flag if no_cache_flag is not None else (not config.use_cache)

    retries_flag = getattr(args, "retries", None)
    args.retries = retries_flag if retries_flag is not None else config.retries

    preflight_flag = getattr(args, "preflight", None)
    args.preflight = preflight_flag if preflight_flag is not None else config.preflight

    remote_flag = getattr(args, "remote", None)
    args.remote = remote_flag if remote_flag is not None else config.remote

    fetch_flag = getattr(args, "fetch", None)
    if fetch_flag is not None:
        do_fetch = fetch_flag
    else:
        do_fetch = not config.status_no_fetch
    args.no_fetch = not do_fetch

    pending_flag = getattr(args, "pending", None)
    args.pending = pending_flag if pending_flag is not None else config.status_pending

    compact_flag = getattr(args, "compact", None)
    if compact_flag is not None:
        args.compact = bool(compact_flag)
    elif not args.json:
        # When human output is requested without an explicit --compact flag, render full human tables/reports
        args.compact = False
    else:
        args.compact = config.status_compact if args.command == "status" else getattr(config, "compact", True)

    changelog_flag = getattr(args, "changelog", None)
    args.changelog = changelog_flag if changelog_flag is not None else config.status_changelog

    ff_only_flag = getattr(args, "ff_only", None)
    args.ff_only = ff_only_flag if ff_only_flag is not None else config.pull_ff_only

    sync_branches_flag = getattr(args, "sync_branches", None)
    if args.command == "push":
        args.sync_branches = sync_branches_flag if sync_branches_flag is not None else config.push_sync_branches
    elif args.command == "pull":
        args.sync_branches = sync_branches_flag if sync_branches_flag is not None else config.pull_sync_branches
    else:
        args.sync_branches = sync_branches_flag if sync_branches_flag is not None else True

    autostash_flag = getattr(args, "autostash", None)
    args.autostash = autostash_flag if autostash_flag is not None else config.pull_autostash

    pull_all_flag = getattr(args, "pull_all", None)
    if pull_all_flag is not None:
        args.all = pull_all_flag
    elif args.command == "pull":
        args.all = config.pull_all

    resolve_all_flag = getattr(args, "resolve_all", None)
    if resolve_all_flag is not None:
        args.all = resolve_all_flag

    strategy_flag = getattr(args, "strategy", None)
    args.strategy = strategy_flag if strategy_flag is not None else config.pull_strategy

    dry_run_flag = getattr(args, "dry_run", None)
    if args.command == "pull":
        args.dry_run = dry_run_flag if dry_run_flag is not None else config.pull_dry_run
    elif args.command == "push":
        args.dry_run = dry_run_flag if dry_run_flag is not None else config.push_dry_run
    elif args.command == "resolve":
        args.dry_run = dry_run_flag if dry_run_flag is not None else False
    elif args.command == "config":
        args.dry_run = dry_run_flag
    else:
        args.dry_run = dry_run_flag if dry_run_flag is not None else False

    args.preview = getattr(args, "preview", False)

    push_all_flag = getattr(args, "push_all", None)
    if args.command == "push":
        # Smart disambiguation: passing git-sync push <repo> --all treats --all
        # as --all-branches (--sync-branches) for the specified repo rather than triggering global discovery.
        if push_all_flag and getattr(args, "repos", None):
            args.sync_branches = True
            args.all = False
        elif push_all_flag is not None:
            args.all = push_all_flag
        else:
            args.all = config.push_all

    branch_flag = getattr(args, "branch", None)
    args.branch = branch_flag if branch_flag is not None else config.push_branch

    force_flag = getattr(args, "force", None)
    args.force = force_flag if force_flag is not None else getattr(config, "push_force", False)

    block_prot_flag = getattr(args, "block_protected", None)
    args.block_protected = block_prot_flag if block_prot_flag is not None else getattr(config, "push_block_protected", False)

    allow_prot_flag = getattr(args, "allow_protected", None)
    args.allow_protected = allow_prot_flag if allow_prot_flag is not None else getattr(config, "push_allow_protected", False)

    prot_branches_flag = getattr(args, "protected_branches", None)
    if prot_branches_flag:
        args.effective_protected_branches = [b.strip() for b in prot_branches_flag.split(",") if b.strip()]
    else:
        args.effective_protected_branches = getattr(config, "push_protected_branches", DEFAULT_PROTECTED_BRANCHES)

    max_tokens_flag = getattr(args, "max_tokens", None)
    args.max_tokens = max_tokens_flag if max_tokens_flag is not None else getattr(config, "max_tokens", None)

    submodules_flag = getattr(args, "submodules", None)
    if args.command == "pull":
        args.submodules = submodules_flag if submodules_flag is not None else config.pull_submodules
    elif args.command == "status":
        args.submodules = submodules_flag if submodules_flag is not None else config.status_submodules
    else:
        args.submodules = submodules_flag if submodules_flag is not None else config.submodules

    unshallow_flag = getattr(args, "unshallow", None)
    if args.command == "pull":
        args.unshallow = unshallow_flag if unshallow_flag is not None else config.pull_unshallow
    else:
        args.unshallow = unshallow_flag if unshallow_flag is not None else config.unshallow

    if args.command == "doctor":
        return cmd_doctor(args, config)
    elif args.command == "status":
        return cmd_status(args)
    elif args.command == "pull":
        return cmd_pull(args)
    elif args.command == "resolve":
        return cmd_resolve(args)
    elif args.command == "push":
        return cmd_push(args)
    elif args.command == "dirty":
        return cmd_dirty(args)
    elif args.command == "config":
        return cmd_config(args, config)
    elif args.command == "install":
        return cmd_install(args)
    elif args.command == "completion":
        return cmd_completion(args)
    elif args.command == "unlock":
        return cmd_unlock(args)
    elif args.command == "worktree":
        return cmd_worktree(args)
    elif args.command == "identity":
        return cmd_identity(args, config)
    else:
        parser.print_help()
        return 1


if __name__ == "__main__":
    sys.exit(main())
