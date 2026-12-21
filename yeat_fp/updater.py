"""Safe cross-platform git repository self-updater for yeat_fp."""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import load_env

REPO_URL = "https://github.com/gustownis/yeat-fingerprinter.git"
DEFAULT_FETCH_TIMEOUT_SEC = 8.0
DEFAULT_PULL_TIMEOUT_SEC = 25.0
DEFAULT_PIP_TIMEOUT_SEC = 120.0


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_auto_update_enabled() -> bool:
    """Return True unless YEAT_FP_AUTO_UPDATE is explicitly turned off."""
    load_env()
    val = os.environ.get("YEAT_FP_AUTO_UPDATE", "1").strip().lower()
    return val not in {"0", "false", "no", "off"}


def find_repo_root(start: Path | None = None) -> Path | None:
    """Locate the repository root containing `.git`, checking start and up to 2 parents."""
    base = (start if start is not None else Path(__file__).resolve().parent.parent).resolve()
    candidates = [base, *list(base.parents)[:2]]
    for cand in candidates:
        if (cand / ".git").exists():
            return cand
    return None


def _run_git(args: list[str], cwd: Path, timeout: float) -> tuple[int, str, str]:
    """Run a non-interactive git command and return (returncode, stdout, stderr)."""
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except FileNotFoundError:
        return -1, "", "git executable not found on PATH"
    except subprocess.TimeoutExpired:
        return -2, "", f"git {args[0]} timed out after {timeout:.0f}s"
    except OSError as exc:
        return -3, "", str(exc)


@dataclass(slots=True)
class UpdateStatus:
    """Result of checking whether the local git clone is behind its remote."""

    is_git_repo: bool
    git_available: bool
    branch: str = ""
    upstream: str = ""
    current_commit: str = ""
    remote_commit: str = ""
    commits_behind: int = 0
    commits_ahead: int = 0
    behind_subjects: list[str] = field(default_factory=list)
    dirty: bool = False
    update_available: bool = False
    can_auto_update: bool = False
    checked_at: str = field(default_factory=_now_iso)
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class UpdateResult:
    """Result of attempting a safe fast-forward git update."""

    updated: bool
    skipped_reason: str = ""
    old_commit: str = ""
    new_commit: str = ""
    changed_files: list[str] = field(default_factory=list)
    deps_reinstalled: bool = False
    restart_required: bool = False
    message: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _split_upstream(upstream: str, branch: str) -> tuple[str, str]:
    if "/" in upstream:
        remote, rem_branch = upstream.split("/", 1)
        return remote, rem_branch
    return "origin", branch


def check_for_updates(
    repo_root: Path | None = None,
    *,
    fetch: bool = True,
    timeout_sec: float = DEFAULT_FETCH_TIMEOUT_SEC,
) -> UpdateStatus:
    """Check whether the local git repository has new commits on its upstream branch."""
    root = find_repo_root(repo_root) if repo_root is None else (
        repo_root.resolve() if (repo_root / ".git").exists() else None
    )
    if root is None:
        return UpdateStatus(is_git_repo=False, git_available=True)

    rc, branch, err = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], root, timeout_sec)
    if rc == -1:
        return UpdateStatus(is_git_repo=True, git_available=False, error=err)
    if rc != 0:
        return UpdateStatus(is_git_repo=True, git_available=True, error=err or "Could not determine branch")

    _, cur_sha, _ = _run_git(["rev-parse", "--short", "HEAD"], root, timeout_sec)
    if branch == "HEAD" or not branch:
        return UpdateStatus(
            is_git_repo=True,
            git_available=True,
            branch="HEAD",
            current_commit=cur_sha,
            error="Detached HEAD",
        )

    rc_up, upstream, _ = _run_git(
        ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], root, timeout_sec
    )
    if rc_up != 0 or not upstream:
        fallback = f"origin/{branch}"
        rc_fb, _, _ = _run_git(["rev-parse", "--verify", fallback], root, timeout_sec)
        if rc_fb == 0:
            upstream = fallback
        else:
            return UpdateStatus(
                is_git_repo=True,
                git_available=True,
                branch=branch,
                current_commit=cur_sha,
                error="No upstream branch configured",
            )

    remote, rem_branch = _split_upstream(upstream, branch)

    rc_dirty, dirty_out, _ = _run_git(
        ["status", "--porcelain", "--untracked-files=no"], root, timeout_sec
    )
    dirty = rc_dirty == 0 and bool(dirty_out.strip())

    fetch_err = ""
    if fetch:
        rc_f, _, ferr = _run_git(["fetch", "--quiet", remote, rem_branch], root, timeout_sec)
        if rc_f != 0:
            fetch_err = ferr or "Could not fetch updates from remote"

    _, rem_sha, _ = _run_git(["rev-parse", "--short", upstream], root, timeout_sec)

    ahead = 0
    behind = 0
    rc_cnt, cnt_out, cnt_err = _run_git(
        ["rev-list", "--left-right", "--count", f"HEAD...{upstream}"], root, timeout_sec
    )
    if rc_cnt == 0 and cnt_out:
        parts = cnt_out.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            ahead, behind = int(parts[0]), int(parts[1])
    elif not fetch_err:
        fetch_err = cnt_err or "Could not compare commits with upstream"

    subjects: list[str] = []
    if behind > 0:
        rc_log, log_out, _ = _run_git(
            ["log", "--format=%s", "-n", "5", f"HEAD..{upstream}"], root, timeout_sec
        )
        if rc_log == 0 and log_out:
            subjects = [ln.strip() for ln in log_out.splitlines() if ln.strip()]

    update_available = behind > 0
    can_auto_update = update_available and not dirty and ahead == 0

    return UpdateStatus(
        is_git_repo=True,
        git_available=True,
        branch=branch,
        upstream=upstream,
        current_commit=cur_sha,
        remote_commit=rem_sha,
        commits_behind=behind,
        commits_ahead=ahead,
        behind_subjects=subjects,
        dirty=dirty,
        update_available=update_available,
        can_auto_update=can_auto_update,
        error=fetch_err,
    )


def apply_update(
    repo_root: Path | None = None,
    *,
    fetch: bool = True,
    install_deps: bool = True,
    timeout_sec: float = DEFAULT_PULL_TIMEOUT_SEC,
) -> UpdateResult:
    """Safely fast-forward pull updates when the repo is clean and strictly behind upstream."""
    root = find_repo_root(repo_root) if repo_root is None else (
        repo_root.resolve() if (repo_root / ".git").exists() else None
    )
    if root is None:
        return UpdateResult(
            updated=False,
            skipped_reason="not_git_repo",
            message=f"Not a git clone. Clone {REPO_URL} for automatic updates.",
        )

    status = check_for_updates(root, fetch=fetch, timeout_sec=min(timeout_sec, DEFAULT_FETCH_TIMEOUT_SEC))
    if not status.git_available:
        return UpdateResult(
            updated=False,
            skipped_reason="git_missing",
            error=status.error or "git executable not found on PATH",
        )
    if status.branch == "HEAD":
        return UpdateResult(
            updated=False,
            skipped_reason="detached_head",
            old_commit=status.current_commit,
            new_commit=status.current_commit,
            error=status.error,
        )
    if not status.upstream:
        return UpdateResult(
            updated=False,
            skipped_reason="no_upstream",
            old_commit=status.current_commit,
            new_commit=status.current_commit,
            error=status.error,
        )
    if status.error and status.commits_behind == 0:
        return UpdateResult(
            updated=False,
            skipped_reason="fetch_failed",
            old_commit=status.current_commit,
            new_commit=status.current_commit,
            error=status.error,
        )
    if status.commits_behind == 0:
        return UpdateResult(
            updated=False,
            skipped_reason="up_to_date",
            old_commit=status.current_commit,
            new_commit=status.current_commit,
            message="Already up to date.",
        )
    if status.dirty:
        return UpdateResult(
            updated=False,
            skipped_reason="dirty_worktree",
            old_commit=status.current_commit,
            new_commit=status.current_commit,
            message="Auto-update skipped: local uncommitted changes detected.",
        )
    if status.commits_ahead > 0:
        return UpdateResult(
            updated=False,
            skipped_reason="diverged",
            old_commit=status.current_commit,
            new_commit=status.current_commit,
            message="Auto-update skipped: local branch has unpushed commits.",
        )

    old_commit = status.current_commit
    remote, rem_branch = _split_upstream(status.upstream, status.branch)
    rc_pull, _, pull_err = _run_git(
        ["pull", "--ff-only", remote, rem_branch], root, timeout_sec
    )
    if rc_pull != 0:
        return UpdateResult(
            updated=False,
            skipped_reason="pull_failed",
            old_commit=old_commit,
            new_commit=old_commit,
            error=pull_err or "git pull --ff-only failed",
        )

    _, new_commit, _ = _run_git(["rev-parse", "--short", "HEAD"], root, timeout_sec)
    changed_files: list[str] = []
    if old_commit and new_commit and old_commit != new_commit:
        rc_diff, diff_out, _ = _run_git(
            ["diff", "--name-only", f"{old_commit}..{new_commit}"], root, timeout_sec
        )
        if rc_diff == 0 and diff_out:
            changed_files = [ln.strip() for ln in diff_out.splitlines() if ln.strip()]

    restart_required = any(
        f.endswith(".py") or f == "pyproject.toml" for f in changed_files
    )

    deps_reinstalled = False
    if install_deps and "pyproject.toml" in changed_files:
        try:
            pip_proc = subprocess.run(
                [sys.executable, "-m", "pip", "install", "-e", ".[server]", "--quiet"],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=DEFAULT_PIP_TIMEOUT_SEC,
                check=False,
            )
            deps_reinstalled = pip_proc.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            deps_reinstalled = False

    n = status.commits_behind
    msg = f"Updated repo: {old_commit} -> {new_commit} ({n} commit{'s' if n != 1 else ''})"
    if deps_reinstalled:
        msg += " · dependencies refreshed"
    elif install_deps and "pyproject.toml" in changed_files:
        msg += ' · new dependencies did NOT install, run: python -m pip install -e ".[server]"'
    return UpdateResult(
        updated=True,
        old_commit=old_commit,
        new_commit=new_commit,
        changed_files=changed_files,
        deps_reinstalled=deps_reinstalled,
        restart_required=restart_required,
        message=msg,
    )
