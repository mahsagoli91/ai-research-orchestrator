"""Private issue associations and same-workspace synchronization exclusion."""
from contextlib import contextmanager
import os
import sqlite3
import stat
import uuid

from .store import ResearchError


@contextmanager
def sync_writer(store):
    """Hold an OS lock across revalidation and writes. Process exit releases it."""
    store._safe()
    if not store.path.is_file():
        raise ResearchError("Initialize the workspace before synchronizing")
    path = store.directory / "github-sync.lock"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ResearchError("Unsafe synchronization lock file")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ResearchError("Unsafe synchronization lock file")
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ResearchError("Cannot acquire workspace sync lock; check for an active writer") from exc
        yield
    finally:
        # Keep the inode in place so all writers contend on the same file.
        os.close(fd)


def associations(store, repo_id):
    with store.transaction() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='github_issues'").fetchone():
            return {}
        rows = db.execute("SELECT alias, phase, attempt, number, node_id FROM github_issues WHERE repo_id=?",
                          (repo_id,))
        return {r["alias"]: {key: r[key] for key in ("phase", "attempt", "number", "node_id")} for r in rows}


def save_association(store, repo_id, alias, phase, *, number=None, node_id=None, attempt=None):
    """Called under sync_writer. Commit each transition separately from network I/O."""
    if phase == "ready":
        attempt = uuid.uuid4().hex
    with store.transaction() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS github_issues(
                repo_id INTEGER NOT NULL, alias TEXT NOT NULL, phase TEXT NOT NULL,
                attempt TEXT, number INTEGER, node_id TEXT,
                PRIMARY KEY(repo_id, alias), UNIQUE(repo_id, number), UNIQUE(repo_id, node_id),
                CHECK ((phase IN ('ready','pending') AND attempt IS NOT NULL AND number IS NULL AND node_id IS NULL)
                    OR (phase='bound' AND attempt IS NULL AND number IS NOT NULL AND number>0 AND node_id IS NOT NULL)))
        """)
        try:
            change = db.execute("""
                INSERT INTO github_issues(repo_id, alias, phase, attempt, number, node_id) VALUES(?,?,?,?,?,?)
                ON CONFLICT(repo_id,alias) DO UPDATE SET phase=excluded.phase, attempt=excluded.attempt,
                    number=excluded.number, node_id=excluded.node_id WHERE github_issues.phase!='bound'
            """, (repo_id, alias, phase, attempt, number, node_id))
        except sqlite3.IntegrityError as exc:
            raise ResearchError("Conflicting issue association; inspect local and remote identities") from exc
        if change.rowcount != 1:
            raise ResearchError("An established issue association cannot be replaced")
