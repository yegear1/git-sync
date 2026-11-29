# git-sync

Concurrent multi-repository status auditor and synchronization CLI tool for Git workspaces.

**[English](README.md)** | **[Português (Brasil)](README.pt-br.md)**

[![CI](https://github.com/yegear1/git-sync/actions/workflows/ci.yml/badge.svg)](https://github.com/yegear1/git-sync/actions)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.10%20%7C%203.11%20%7C%203.12%20%7C%203.13-blue.svg)](https://www.python.org/)

---

## Overview

git-sync manages bulk Git repository operations across multi-project developer workspaces. It inspects local branch divergence, upstream commits, uncommitted working tree changes, and unpushed commits in parallel, replacing repetitive manual inspection loops with a single deterministic command.

Built specifically for high-throughput developer workflows and autonomous AI agents (such as Google Antigravity), git-sync is agent-first: it emits token-dense compact JSON by default to minimize context token consumption and latency, and renders human-readable ANSI terminal tables on request with `--human`.

- **Concurrent Inspection:** Scans 30+ repositories in ~2 seconds using a managed `ThreadPoolExecutor` worker pool with adaptive concurrency tuning.
- **Zero External Runtime Dependencies:** Implemented entirely using Python 3.10+ standard library modules (`argparse`, `subprocess`, `concurrent.futures`, `json`, `dataclasses`).
- **Interactive Hang Prevention:** Injects `GIT_TERMINAL_PROMPT=0` and configurable execution timeouts (default: 20s) across all Git subprocesses to prevent orphaned background tasks.
- **Fast-Forward Safety Invariants:** Enforces `--ff-only` by default on all pull operations and atomically updates auxiliary tracking branches without disruptive worktree switching.
- **Autonomous Agent Payloads:** `--json --compact` is the default output mode: compact JSON summaries that list only anomalies. Pass `--full` for complete per-repository item payloads and `--human` for formatted terminal tables and progress indicators. Use `--pending` and positional repository targets (`git-sync status <repo>`, `git-sync dirty <repo>`) to isolate pull/push/dirty repositories with minimal token overhead.
- **Native Git Subcommand & Completion:** Invocable either as `git-sync` or directly via Git's subcommand dispatcher as `git sync`, with full Bash and Zsh tab completion.

<p align="center">
  <img src="docs/demo.svg" alt="git-sync terminal showcase" width="840">
</p>

<details>
<summary>View plain-text terminal transcript</summary>

```text
➜ ~/github $ git sync status --human --pending --changelog
REPOSITORY               BRANCH     STATUS          SYNC    DIRTY   CHANGELOG
─────────────────────────────────────────────────────────────────────────────────────────────
ye-dev/api-gateway       main       PULL_PENDING    ↓2      clean   Added: 1, Fixed: 1
  └─ ↓ a1b2c3d [Added] feat(router): add rate-limit token bucket middleware
  └─ ↓ f4e5d6c [Fixed] fix(tls): renew upstream mTLS session ticket cache
ye-dev/auth-service      main       PULL_PENDING    ↓1      ~2      Security: 1
  └─ ↓ 9c8b7a6 [Security] sec(jwt): enforce strict EdDSA key rotation window
ye-dev/git-sync          main       PUSH_PENDING    ↑1      clean   Added: 1
ye-dev/infra-deploy      main       SYNCED          ✓       clean   —

Summary: 30 total | 27 synced | 2 pull pending | 1 push pending | 1 dirty  (0.38s)

➜ ~/github $ git sync pull --all --human
✓ ye-dev/api-gateway    fast-forward main (2 commits) + 1 aux branch
✓ ye-dev/auth-service   autostashed 2 files → fast-forward main → restored stash
✨ Synchronized 2 repositories cleanly in 0.42s (zero conflicts).
```

</details>

## Architecture

```mermaid
flowchart LR
    User["CLI / AI Agent"] -->|"Invocations & Flags"| CLI["CLI Parser (argparse)"]
    CLI -->|"Workspace Configuration"| Config["Config Resolver (.git-sync.json)"]
    CLI -->|"Scan & Action Dispatch"| Pool["Adaptive Worker Pool"]
    Pool -->|"Concurrent Workers"| Subshell["Git Subshell (GIT_TERMINAL_PROMPT=0)"]
    Subshell -->|"Status / Fetch / Pull / Push"| Repos["Local & Remote Repositories"]
    Pool -->|"Telemetry & Progress"| UI["UI Formatter (ANSI / JSON)"]
```

## Quickstart

### Prerequisites

- Python 3.10 or higher (standard library only)
- Git 2.25 or higher

### Setup & Run

```bash
# 1. Clone the repository
git clone https://github.com/yegear1/git-sync.git
cd git-sync

# 2. Install executable into ~/.local/bin
PYTHONPATH=src python3 -m git_sync.cli install
# Alternatively, run the installer script:
# ./scripts/install.sh

# 3. Enable shell autocompletion (optional)
git-sync completion bash --install  # For Bash
git-sync completion zsh --install   # For Zsh

# 4. Verify installation and run local smoke check
git-sync status --no-fetch
```

## Configuration

### Environment Variables

| Variable | Description | Default | Required |
| :--- | :--- | :--- | :--- |
| `GIT_SYNC_ROOT` | Base directory containing Git repositories | `~/github`, `~/Github`, `~/src`, or `.` | No |
| `GIT_SYNC_CONFIG` | Explicit path to JSON workspace configuration file | `~/.git-sync.json` or `~/.config/git-sync/config.json` | No |
| `XDG_CONFIG_HOME` | XDG base directory for configuration resolution | `~/.config` | No |
| `GITHUB_TOKEN` | Optional GitHub personal access token for higher rate-limits | None | No |

Persistent settings can also be defined per repository or globally using a `.git-sync.json` file in the workspace root or `$XDG_CONFIG_HOME/git-sync/config.json`.

## Usage

```bash
# Inspect all repositories with parallel remote fetch (compact JSON by default)
git-sync status

# Render formatted terminal tables and progress indicators instead of JSON
git-sync status --human

# Instant local status check (no network calls, < 0.5s)
git-sync status --no-fetch

# Display only repositories with pending pull/push or uncommitted changes
git-sync status --pending

# Emit the full JSON payload with complete per-repository items (default is --json --compact)
git-sync status --pending --full

# Inspect specific repositories only (positional targets)
git-sync status repo-a repo-b

# Fast-forward pull all repositories with upstream changes
git-sync pull --all

# Pull specific repositories by name
git-sync pull repo-a repo-b

# Dry-run push audit across all repositories with unpushed commits
git-sync push --dry-run --all

# Push pending commits across all repositories
git-sync push --all

# Push commits for specific repositories
git-sync push repo-a repo-b

# List uncommitted or untracked file modifications across all repositories
git-sync dirty

# List uncommitted or untracked file modifications for specific repositories
git-sync dirty repo-a

# Inspect linked worktrees (anomalies only in compact mode)
git-sync worktree list

# Prune stale linked worktree metadata (preview first with --preview)
git-sync worktree prune --preview
git-sync worktree prune

# Audit Git commit identities and noreply email compliance across repos
git-sync identity check --human

# Standardize commit identity across all repositories (dry-run preview first)
git-sync identity set --all --name "your-name" --email "id+user@users.noreply.github.com" --dry-run
git-sync identity set --all --from-config
```

## Development

### Project Structure

```text
├── src/git_sync/       # Core CLI parser, execution engine, UI, and telemetry
│   ├── engine/         # Subshell Git abstraction and adaptive concurrency
│   └── ui/             # Terminal progress reporters and formatting
├── tests/              # Unit and integration test harness
├── scripts/            # Standalone installer and distribution packaging scripts
├── docs/adr/           # Architecture Decision Records
├── .agent/             # AI agent directives, skills, and knowledge cards
├── .env.example        # Environment variable schema template
└── pyproject.toml      # Package metadata and tool configurations
```

### Validation Commands

```bash
# Run unit test harness
python3 -m unittest discover -s tests

# Check syntax and bytecode compilation
python3 -m py_compile src/git_sync/*.py tests/*.py scripts/*.py

# Smoke test CLI execution
python3 -m git_sync.cli status --no-fetch
```

### Packaging & Distribution

```bash
# Build source distribution and binary wheel packages
python3 scripts/build.py

# Audit package metadata and distribution hygiene
python3 scripts/build.py --check-dist

# Clean transient build artifacts
python3 scripts/build.py --clean

# Install local wheel package (or via PyPI: pip install git-sync-cli)
pip install dist/git_sync_cli-*.whl
```

## License

Released under the [MIT License](LICENSE).
