"""Conservative, local-only publication screening; not a DLP or secret scanner."""
from __future__ import annotations
import os
import re
from pathlib import Path
from .store import ResearchError

RULES = {
    "private-key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "token-shape": re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|pypi-[A-Za-z0-9_-]{20,}|sk-[A-Za-z0-9_-]{20,}|AKIA[A-Z0-9]{16})\b"),
    "credential-assignment": re.compile(r'''(?i)\b(?:api[_-]?key|password|access[_-]?token|secret[_-]?key)\s*[:=]\s*["']?[^\s"'<>]{8,}'''),
    "local-user-path": re.compile(r"(?:/Users/[A-Za-z0-9_.-]+/|/home/[A-Za-z0-9_.-]+/|[A-Za-z]:\\Users\\[A-Za-z0-9_. -]+\\)"),
    "account-email": re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
}
SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "build", "dist", ".pytest_cache"}
PRIVATE_NAMES = {".research", ".env", ".pypirc", "state.sqlite3", "credentials.json", "secrets.json"}


def scan(root, terms=(), max_bytes=1_000_000):
    root = Path(root).absolute()
    if root.is_symlink() or not root.is_dir():
        raise ResearchError("Scan root must be a real directory")
    if max_bytes < 1:
        raise ResearchError("max_bytes must be positive")
    terms = tuple(t for t in terms if t.strip())
    findings, scanned, skipped = [], 0, []
    def flag(p, rule, line=None):
        findings.append({"path":p.relative_to(root).as_posix(),"rule":rule,"line":line})
    def walk_error(exc):
        raise ResearchError(f"Cannot completely scan directory: {exc.filename}")
    for folder, dirs, files in os.walk(root, followlinks=False, onerror=walk_error):
        folder = Path(folder)
        for name in sorted(dirs):
            p = folder / name
            if p.is_symlink():
                flag(p,"symlink"); dirs.remove(name)
            elif name in PRIVATE_NAMES or name.startswith(".env."):
                flag(p,"private-state"); dirs.remove(name)
            elif name in SKIP_DIRS or name.endswith(".egg-info"):
                skipped.append(p.relative_to(root).as_posix()); dirs.remove(name)
        dirs.sort()
        for name in sorted(files):
            p = folder / name
            if p.is_symlink() or not p.is_file():
                flag(p,"symlink-or-special-file"); continue
            if name in PRIVATE_NAMES or name.startswith(".env.") or p.suffix.lower() in {".pem", ".key", ".p12", ".sqlite", ".sqlite3", ".db"}:
                flag(p,"potential-private-file"); continue
            if p.stat().st_size > max_bytes:
                flag(p,"oversize-manual-review"); continue
            try:
                data = p.read_bytes()
                if b"\x00" in data: raise UnicodeError
                body = data.decode("utf-8")
            except UnicodeError:
                flag(p,"binary-manual-review"); continue
            scanned += 1
            for line_no,line in enumerate(body.splitlines(),1):
                for rule,pattern in RULES.items():
                    if pattern.search(line): flag(p,rule,line_no)
                for index,term in enumerate(terms,1):
                    if term.casefold() in line.casefold(): flag(p,f"custom-term-{index}",line_no)
            for index,term in enumerate(terms,1):
                if term.casefold() in p.relative_to(root).as_posix().casefold(): flag(p,f"custom-path-term-{index}")
    return {"scanned_files":scanned,"skipped_directories":sorted(skipped),"findings":findings,
            "notice":"Heuristic screening only; inspect content, history, dependencies and rights manually. Matches are not printed."}
