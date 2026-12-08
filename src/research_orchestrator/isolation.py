"""Git worktree isolation, uncommitted preservation, conflict checks, and locking."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import shutil
import stat
import subprocess
from typing import Any

from .store import ResearchError, task_id


def _clean_git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_NO_LAZY_FETCH"] = "1"
    return env


def _run_git(cwd: Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args],
        cwd=str(cwd),
        env=_clean_git_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and res.returncode != 0:
        msg = res.stderr.strip() or res.stdout.strip() or f"git {' '.join(args)} failed"
        raise ResearchError(msg)
    return res


def is_git_repo(root: Path) -> bool:
    try:
        res = _run_git(root, ["rev-parse", "--is-inside-work-tree"], check=False)
        return res.returncode == 0 and res.stdout.strip() == "true"
    except OSError:
        return False


def current_branch(root: Path) -> str | None:
    if not is_git_repo(root):
        return None
    res = _run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"], check=False)
    if res.returncode != 0:
        return None
    name = res.stdout.strip()
    return None if name in ("", "HEAD") else name


def head_commit(root: Path) -> str | None:
    if not is_git_repo(root):
        return None
    res = _run_git(root, ["rev-parse", "HEAD"], check=False)
    return res.stdout.strip() if res.returncode == 0 and res.stdout.strip() else None


def branch_exists(root: Path, branch: str) -> bool:
    res = _run_git(root, ["show-ref", "--verify", f"refs/heads/{branch}"], check=False)
    return res.returncode == 0


def is_ancestor(root: Path, ancestor_ref: str, descendant_ref: str) -> bool:
    """Return True if ancestor_ref is an ancestor of (or equal to) descendant_ref."""
    if not ancestor_ref or not descendant_ref:
        return False
    res = _run_git(root, ["merge-base", "--is-ancestor", ancestor_ref, descendant_ref], check=False)
    return res.returncode == 0


def ensure_checkpoint_dir(root: Path) -> Path:
    """Create and return the workspace-local persistent checkpoint directory under .research/."""
    ckpt_dir = Path(root).resolve() / ".research" / "checkpoints"
    ckpt_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return ckpt_dir


def _merge_dependency_branches(
    root: Path,
    wt_path: Path,
    tid: str,
    task_branch: str,
    dependency_branches: list[str] | tuple[str, ...] | None,
) -> None:
    """Merge any non-ancestor predecessor branches into wt_path without touching main."""
    if not dependency_branches:
        return
    # Skip auto-merging into a dirty resumed worktree so partial uncommitted work is never disturbed.
    if inspect_workspace(wt_path)["has_uncommitted"]:
        return
    for dep_branch in dependency_branches:
        if not dep_branch or dep_branch == task_branch or not branch_exists(root, dep_branch):
            continue
        if is_ancestor(wt_path, dep_branch, "HEAD"):
            continue
        res = _run_git(
            wt_path,
            [
                "-c",
                "user.name=ResearchOrchestrator",
                "-c",
                f"user.email={'orchestrator' + '@' + 'local.invalid'}",
                "merge",
                "--no-edit",
                dep_branch,
            ],
            check=False,
        )
        if res.returncode != 0:
            _run_git(wt_path, ["merge", "--abort"], check=False)
            raise ResearchError(
                f"Dependency branch merge conflict while preparing {tid} from {dep_branch}: "
                f"{(res.stderr or res.stdout).strip()[:200]}"
            )


@contextmanager
def workspace_lock(directory: Path):
    """Exclusive OS lock for serialized shared-directory runs when Git isolation is unavailable."""
    lock_path = directory / ".research" / "workspace.lock"
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if lock_path.is_symlink() or (lock_path.exists() and not lock_path.is_file()):
        raise ResearchError("Unsafe workspace lock file")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ResearchError("Unsafe workspace lock file")
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ResearchError("Workspace lock is already held by another active worker") from exc
        yield
    finally:
        os.close(fd)


@dataclass
class PreparedWorkspace:
    task_id: str
    root: Path
    working_dir: Path
    isolated: bool
    is_git: bool
    branch: str | None
    base_branch: str | None
    start_commit: str | None


def prepare_task_workspace(
    root: Path,
    tid: str,
    *,
    isolation_mode: str = "worktree",
    dependency_branches: list[str] | tuple[str, ...] | None = None,
) -> PreparedWorkspace:
    """Create or reuse an isolated Git worktree/branch for a task, or fall back cleanly."""
    tid = task_id(tid)
    root = Path(root).resolve()
    git_ok = is_git_repo(root)
    base_branch = current_branch(root) if git_ok else None
    base_commit = head_commit(root) if git_ok else None

    if not git_ok or isolation_mode != "worktree" or base_commit is None:
        return PreparedWorkspace(
            task_id=tid,
            root=root,
            working_dir=root,
            isolated=False,
            is_git=git_ok,
            branch=base_branch,
            base_branch=base_branch,
            start_commit=base_commit,
        )

    worktrees_dir = root / ".research" / "worktrees"
    worktrees_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    wt_path = worktrees_dir / tid
    task_branch = f"aro/{tid}"

    # Check if worktree path already exists cleanly on the task branch (failover/resume case).
    if wt_path.exists():
        if is_git_repo(wt_path) and current_branch(wt_path) == task_branch:
            _merge_dependency_branches(root, wt_path, tid, task_branch, dependency_branches)
            return PreparedWorkspace(
                task_id=tid,
                root=root,
                working_dir=wt_path,
                isolated=True,
                is_git=True,
                branch=task_branch,
                base_branch=base_branch,
                start_commit=head_commit(wt_path) or base_commit,
            )
        raise ResearchError(
            f"Refusing to overwrite unexpected existing worktree path for {tid}; inspect manually before retrying"
        )

    _run_git(root, ["worktree", "prune"], check=False)
    if branch_exists(root, task_branch):
        _run_git(root, ["worktree", "add", str(wt_path), task_branch])
    else:
        _run_git(root, ["worktree", "add", "-b", task_branch, str(wt_path), base_commit])
    _merge_dependency_branches(root, wt_path, tid, task_branch, dependency_branches)

    return PreparedWorkspace(
        task_id=tid,
        root=root,
        working_dir=wt_path,
        isolated=True,
        is_git=True,
        branch=task_branch,
        base_branch=base_branch,
        start_commit=head_commit(wt_path) or base_commit,
    )


def hash_workspace_files(directory: Path) -> dict[str, str]:
    """Compute SHA-256 digests of non-metadata workspace files (POSIX relative paths)."""
    digests: dict[str, str] = {}
    skip_dirs = {".git", ".research", "__pycache__", ".venv", "venv", ".pytest_cache"}
    for folder, dirs, files in os.walk(directory, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in skip_dirs)
        f_path = Path(folder)
        for name in sorted(files):
            fp = f_path / name
            if fp.is_symlink() or not fp.is_file():
                continue
            rel = fp.relative_to(directory).as_posix()
            h = hashlib.sha256()
            try:
                with fp.open("rb") as fh:
                    while chunk := fh.read(65536):
                        h.update(chunk)
                digests[rel] = h.hexdigest()
            except OSError:
                continue
    return digests


def inspect_workspace(
    directory: Path,
    *,
    start_commit: str | None = None,
    baseline_hashes: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Collect purely machine-observed file, diff, and Git commit evidence."""
    directory = Path(directory)
    if not directory.exists():
        return {
            "exists": False,
            "is_git": False,
            "modified_files": [],
            "committed_files": [],
            "untracked_files": [],
            "has_uncommitted": False,
            "head_commit": None,
            "branch": None,
        }

    if is_git_repo(directory):
        status_res = _run_git(directory, ["status", "--porcelain"], check=False)
        modified: list[str] = []
        untracked: list[str] = []
        for raw_line in status_res.stdout.splitlines():
            if not raw_line.strip():
                continue
            code = raw_line[:2]
            rel_path = raw_line[3:].strip().replace("\\", "/")
            if " -> " in rel_path:
                rel_path = rel_path.split(" -> ", 1)[1]
            if rel_path.startswith(".research/"):
                continue
            if code == "??":
                untracked.append(rel_path)
            else:
                modified.append(rel_path)

        cur_head = head_commit(directory)
        committed: list[str] = []
        if start_commit and cur_head and start_commit != cur_head:
            diff_res = _run_git(directory, ["diff", "--name-only", start_commit, cur_head], check=False)
            committed = [
                ln.strip().replace("\\", "/")
                for ln in diff_res.stdout.splitlines()
                if ln.strip() and not ln.strip().startswith(".research/")
            ]
        return {
            "exists": True,
            "is_git": True,
            "branch": current_branch(directory),
            "start_commit": start_commit,
            "head_commit": cur_head,
            "committed_files": sorted(set(committed)),
            "modified_files": sorted(set(modified)),
            "untracked_files": sorted(set(untracked)),
            "has_uncommitted": bool(modified or untracked),
            "all_changed_files": sorted(set(committed + modified + untracked)),
        }

    current_hashes = hash_workspace_files(directory)
    changed: list[str] = []
    if baseline_hashes is not None:
        all_keys = set(baseline_hashes) | set(current_hashes)
        changed = sorted(k for k in all_keys if baseline_hashes.get(k) != current_hashes.get(k))
    return {
        "exists": True,
        "is_git": False,
        "branch": None,
        "start_commit": None,
        "head_commit": None,
        "committed_files": [],
        "modified_files": changed,
        "untracked_files": [],
        "has_uncommitted": bool(changed),
        "all_changed_files": changed,
    }


def preserve_uncommitted_snapshot(root: Path, working_dir: Path, tid: str, attempt_id: str) -> str | None:
    """Persist an uncommitted Git diff patch under .research/snapshots without discarding changes."""
    if not is_git_repo(working_dir):
        return None
    diff = _run_git(working_dir, ["diff", "HEAD"], check=False).stdout
    status = inspect_workspace(working_dir)
    if not diff.strip() and not status["untracked_files"]:
        return None
    snap_dir = Path(root) / ".research" / "snapshots"
    snap_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    snap_path = snap_dir / f"{task_id(tid)}-{attempt_id}.patch"
    body = diff
    if status["untracked_files"]:
        body += "\n# Untracked files present:\n" + "\n".join(f"# - {p}" for p in status["untracked_files"]) + "\n"
    fd = os.open(snap_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(body)
    return str(snap_path.relative_to(Path(root)).as_posix())


def commit_worktree_for_review(working_dir: Path, tid: str, agent_name: str) -> str | None:
    """Commit isolated task-branch changes before review so uncommitted_changes == 'none' holds."""
    if not is_git_repo(working_dir):
        return None
    info = inspect_workspace(working_dir)
    if not info["has_uncommitted"]:
        return head_commit(working_dir)
    _run_git(working_dir, ["add", "-A", "--", ".", ":(exclude).research"])
    diff_cached = _run_git(working_dir, ["diff", "--cached", "--name-only"], check=False)
    if not diff_cached.stdout.strip():
        return head_commit(working_dir)
    _run_git(
        working_dir,
        [
            "-c",
            f"user.name={agent_name}",
            "-c",
            f"user.email={'agent' + '@' + 'local.invalid'}",
            "commit",
            "-m",
            f"aro({tid}): automated checkpoint by {agent_name} for independent review",
        ],
    )
    return head_commit(working_dir)


def branch_changed_files(root: Path, branch: str, base_branch: str | None) -> list[str]:
    if not is_git_repo(root) or not branch or not base_branch:
        return []
    if not branch_exists(root, branch):
        return []
    res = _run_git(root, ["diff", "--name-only", f"{base_branch}...{branch}"], check=False)
    if res.returncode != 0:
        return []
    return sorted(
        ln.strip().replace("\\", "/")
        for ln in res.stdout.splitlines()
        if ln.strip() and not ln.strip().startswith(".research/")
    )


def pair_overlapping_files(root: Path, branch_a: str, branch_b: str) -> list[str]:
    """Return files modified independently by BOTH branch_a and branch_b since their common ancestor."""
    if not is_git_repo(root) or not branch_a or not branch_b:
        return []
    if not branch_exists(root, branch_a) or not branch_exists(root, branch_b):
        return []
    mb_res = _run_git(root, ["merge-base", branch_a, branch_b], check=False)
    if mb_res.returncode != 0 or not mb_res.stdout.strip():
        return []
    mb = mb_res.stdout.strip()
    a_files = set(branch_changed_files(root, branch_a, mb))
    b_files = set(branch_changed_files(root, branch_b, mb))
    return sorted(a_files & b_files)


def detect_branch_conflicts(
    root: Path,
    branch: str,
    target_branch: str,
    other_active_files: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """Detect merge conflicts (via git merge-tree when supported) and file-overlap risks."""
    conflicts: list[str] = []
    overlapping: dict[str, list[str]] = {}
    my_files = branch_changed_files(root, branch, target_branch)

    if other_active_files:
        my_set = set(my_files)
        for other_task, other_files in other_active_files.items():
            shared = sorted(my_set & set(other_files))
            if shared:
                overlapping[other_task] = shared

    # Try `git merge-tree --write-tree` (Git >= 2.38) for conflict markers without touching working tree.
    if is_git_repo(root) and branch_exists(root, branch) and branch_exists(root, target_branch):
        mt = _run_git(root, ["merge-tree", "--write-tree", target_branch, branch], check=False)
        if mt.returncode != 0 and "usage:" not in mt.stderr.casefold():
            for line in mt.stdout.splitlines():
                if "CONFLICT" in line:
                    conflicts.append(line.strip())
            if not conflicts and mt.returncode == 1:
                conflicts.append(f"Git merge-tree reported conflict merging {branch} into {target_branch}")

    return {
        "has_conflicts": bool(conflicts or overlapping),
        "git_conflicts": conflicts,
        "overlapping_tasks": overlapping,
        "changed_files": my_files,
    }


def integrate_task_branch(
    root: Path,
    branch: str,
    target_branch: str,
    *,
    policy: str = "branch-only",
) -> dict[str, Any]:
    """Apply explicit integration policy; never silently overwrite conflicting artifacts."""
    root = Path(root).resolve()
    if policy == "branch-only":
        return {"integrated": False, "policy": policy, "reason": "Changes preserved on task branch for review"}
    if not is_git_repo(root):
        return {"integrated": False, "policy": policy, "reason": "Not a Git repository"}
    main_status = inspect_workspace(root)
    if main_status["has_uncommitted"]:
        return {"integrated": False, "policy": policy, "reason": "Primary workspace has uncommitted changes; refusing integration"}
    cur = current_branch(root)
    if cur != target_branch:
        return {"integrated": False, "policy": policy, "reason": f"Primary workspace is on {cur}, not {target_branch}"}
    chk = detect_branch_conflicts(root, branch, target_branch)
    if chk["has_conflicts"]:
        return {"integrated": False, "policy": policy, "conflict": True, "reason": "Conflict detected; manual resolution required"}
    ff = _run_git(root, ["merge", "--ff-only", branch], check=False)
    if ff.returncode != 0:
        return {"integrated": False, "policy": policy, "conflict": True, "reason": ff.stderr.strip() or "Fast-forward merge not possible cleanly; left on task branch"}
    return {"integrated": True, "policy": policy, "commit": head_commit(root), "reason": f"Fast-forwarded {target_branch} to {branch}"}
