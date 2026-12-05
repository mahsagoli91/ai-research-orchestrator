"""Transactional task store. Never executes or transmits recorded prompts."""
from __future__ import annotations
import json
import logging
import os
import re
import sqlite3
import stat
import subprocess
from contextlib import contextmanager, closing
from datetime import datetime, timezone, timedelta
from pathlib import Path


class ResearchError(ValueError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def timestamp(value):
    if value is None or value == "":
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None or dt.utcoffset() is None:
            raise ValueError
        return dt.astimezone(timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, AttributeError, OverflowError) as exc:
        raise ResearchError("Expected ISO-8601 timestamp with timezone") from exc


def nonempty(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ResearchError(f"{field} must be nonempty text")
    return value


def identity(value):
    return nonempty(value, "agent/reviewer").strip().casefold()


def task_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value):
        raise ResearchError("Task ID must contain 1–64 letters, digits, hyphens or underscores")
    return value


SCHEMA = """
CREATE TABLE tasks(id TEXT PRIMARY KEY, title TEXT NOT NULL, project TEXT NOT NULL,
 objective TEXT NOT NULL, acceptance TEXT NOT NULL, due TEXT, status TEXT NOT NULL,
 revision INTEGER NOT NULL DEFAULT 0, handoff_id INTEGER, owner TEXT,
 updated TEXT NOT NULL);
CREATE TABLE prompts(task TEXT NOT NULL REFERENCES tasks(id), revision INTEGER NOT NULL,
 body TEXT NOT NULL, author TEXT NOT NULL, created TEXT NOT NULL,
 PRIMARY KEY(task, revision));
CREATE TABLE handoffs(id INTEGER PRIMARY KEY, task TEXT NOT NULL REFERENCES tasks(id),
 revision INTEGER NOT NULL, agent TEXT NOT NULL, body TEXT NOT NULL, created TEXT NOT NULL);
CREATE TABLE reviews(id INTEGER PRIMARY KEY, task TEXT NOT NULL REFERENCES tasks(id),
 revision INTEGER NOT NULL, handoff_id INTEGER NOT NULL REFERENCES handoffs(id),
 reviewer TEXT NOT NULL, decision TEXT NOT NULL, note TEXT NOT NULL, created TEXT NOT NULL);
CREATE TABLE events(id INTEGER PRIMARY KEY, task TEXT NOT NULL REFERENCES tasks(id),
 action TEXT NOT NULL, detail TEXT NOT NULL, created TEXT NOT NULL);
PRAGMA user_version=1;
"""

HANDOFF_REQUIRED = ("agent", "last_action", "remaining_work", "continuation_prompt",
                    "expected_deliverables", "next_action")
HANDOFF_OPTIONAL = ("branch", "base_commit", "commit", "pr", "working_directory",
                    "commands", "outputs", "tests", "blocker", "resume_at", "next_agent",
                    "uncommitted_changes")


def validate_handoff(data):
    if not isinstance(data, dict):
        raise ResearchError("Handoff must be a JSON object")
    unknown = set(data) - set(HANDOFF_REQUIRED + HANDOFF_OPTIONAL + ("status", "prompt_revision"))
    if unknown:
        raise ResearchError("Unknown handoff field(s): " + ", ".join(sorted(unknown)))
    clean = {k: nonempty(data.get(k), k) for k in HANDOFF_REQUIRED}
    if data.get("status") not in ("running", "waiting", "review"):
        raise ResearchError("Handoff status must be running, waiting or review")
    clean["status"] = data["status"]
    rev = data.get("prompt_revision")
    if type(rev) is not int or rev < 1:
        raise ResearchError("prompt_revision must be a positive integer")
    clean["prompt_revision"] = rev
    for key in HANDOFF_OPTIONAL:
        if key == "resume_at":
            clean[key] = timestamp(data.get(key))
        elif key in data and data[key] is not None:
            clean[key] = nonempty(data[key], key)
    if clean["status"] == "waiting" and not clean.get("blocker"):
        raise ResearchError("Waiting handoff requires a blocker/reason")
    if clean["status"] == "review" and clean.get("uncommitted_changes", "").strip().casefold() != "none":
        raise ResearchError("Review handoff requires uncommitted_changes = 'none'")
    return clean


def read_json(path):
    def unique(pairs):
        d = {}
        for k, v in pairs:
            if k in d:
                raise ResearchError(f"Duplicate JSON key: {k}")
            d[k] = v
        return d
    return json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=unique)


def protect_workspace_files(directory):
    """Preserve the existing rules, giving private workspace contents final precedence."""
    ignore = directory / ".gitignore"
    # Git counts a synthetic trailing LF towards its 100 MiB pattern buffer limit.
    max_size = 100 * 1024 * 1024 - 1
    try:
        info = ignore.lstat()
    except FileNotFoundError:
        info = None
    covered = False
    separator = b""
    newline = b"\n"
    if info is not None:
        if not stat.S_ISREG(info.st_mode):
            raise ResearchError("Unsafe workspace ignore file")
        if info.st_size > max_size:
            raise ResearchError("Workspace ignore file exceeds Git's size limit")
        with ignore.open("rb") as existing:
            for line in existing:
                rule = line.removesuffix(b"\n").removesuffix(b"\r")
                if rule in (b"*", b"/*"):
                    covered = True
                elif rule.startswith(b"!") and rule not in (b"!.gitignore", b"!/.gitignore"):
                    covered = False
                if line.endswith(b"\r\n"):
                    newline = b"\r\n"
                separator = b"" if line.endswith(b"\n") else newline
        if covered:
            return
        if info.st_nlink > 1:
            raise ResearchError("Refusing to edit a hard-linked workspace ignore file")
    addition = separator + b"*" + newline
    if info is not None and info.st_size + len(addition) > max_size:
        raise ResearchError("Workspace ignore file would exceed Git's size limit")
    with ignore.open("ab") as f:
        f.write(addition)


def warn_if_workspace_tracked(root):
    """Inspect only the containing worktree's index. Never print its filenames."""
    if not any((parent / ".git").exists() for parent in (root, *root.parents)):
        return
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_ALLOW_PROTOCOL"] = ""  # This index check is local, including in partial clones.
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "ls-files", "--cached", "-z",
             "--", ".research/", ":(exclude).research/.gitignore"],
            cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False,
        )
    except OSError:
        result = None
    if result is None or result.returncode:
        logging.getLogger(__name__).warning("Could not check the local Git index for tracked workspace files.")
    elif result.stdout:
        logging.getLogger(__name__).warning(
            "Warning: Git already tracks files under .research/. Ignore rules do not protect tracked files. "
            "Review the index before committing or pushing."
        )


class Store:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.directory = self.root / ".research"
        self.path = self.directory / "state.sqlite3"

    def _safe(self):
        if self.directory.is_symlink() or self.path.is_symlink():
            raise ResearchError("Refusing symlinked state path")
        if self.path.exists() and not self.path.is_file():
            raise ResearchError("State path is not a regular file")
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = self.path.with_name(self.path.name + suffix)
            if sidecar.is_symlink() or (sidecar.exists() and not sidecar.is_file()):
                raise ResearchError("Refusing unsafe SQLite sidecar")

    def init(self):
        self._safe()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        warn_if_workspace_tracked(self.root)
        protect_workspace_files(self.directory)
        # Reserve the filename privately. SQLite serializes competing initializers.
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            self._safe()
        else:
            os.close(fd)
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 1:
                return False
            if version or db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                raise ResearchError("Unsupported or incomplete state database")
            # executescript would commit the transaction before executing the DDL.
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    db.execute(statement)
        return True

    @contextmanager
    def transaction(self):
        self._safe()
        if not self.path.is_file():
            raise ResearchError("Workspace not initialized; run research init")
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            if db.execute("PRAGMA user_version").fetchone()[0] != 1:
                raise ResearchError("Unsupported or incomplete state database")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def get(db, tid):
        row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id(tid),)).fetchone()
        if row is None:
            raise ResearchError(f"Unknown task: {tid}")
        return dict(row)

    @staticmethod
    def event(db, tid, action, detail):
        db.execute("INSERT INTO events(task,action,detail,created) VALUES(?,?,?,?)",
                   (tid, action, json.dumps(detail, ensure_ascii=False), now()))

    def create(self, tid, title, project, objective, acceptance, due=None):
        with self.transaction() as db:
            if db.execute("SELECT 1 FROM tasks WHERE id=?", (task_id(tid),)).fetchone():
                raise ResearchError(f"Task already exists: {tid}")
            db.execute("INSERT INTO tasks(id,title,project,objective,acceptance,due,status,updated) VALUES(?,?,?,?,?,?,?,?)",
                       (tid, nonempty(title,"title"), nonempty(project,"project"), nonempty(objective,"objective"),
                        nonempty(acceptance,"acceptance"), timestamp(due), "draft", now()))
            self.event(db, tid, "created", {})

    def prompt(self, tid, body, author):
        body, author = nonempty(body,"prompt"), nonempty(author,"author")
        with self.transaction() as db:
            t = self.get(db, tid)
            if t["status"] == "running":
                raise ResearchError("Record a waiting or review handoff before revising a running task")
            rev = t["revision"] + 1
            db.execute("INSERT INTO prompts VALUES(?,?,?,?,?)", (tid, rev, body, author, now()))
            db.execute("UPDATE tasks SET revision=?,handoff_id=NULL,owner=NULL,status='ready',updated=? WHERE id=?", (rev,now(),tid))
            self.event(db, tid, "prompt_saved", {"revision":rev, "previous_status":t["status"]})
            return rev

    def start(self, tid, agent):
        agent = nonempty(agent,"agent")
        with self.transaction() as db:
            t = self.get(db,tid)
            if t["status"] not in ("ready", "waiting"):
                raise ResearchError("Only ready/waiting tasks can be started; save a handoff before switching agents")
            db.execute("UPDATE tasks SET owner=?,status='running',updated=? WHERE id=?",(agent,now(),tid))
            self.event(db,tid,"started",{"agent":agent})

    def handoff(self, tid, data):
        data = validate_handoff(data)
        with self.transaction() as db:
            t = self.get(db,tid)
            if t["status"] != "running" or identity(t["owner"]) != identity(data["agent"]):
                raise ResearchError("Only the assigned running agent can record a handoff")
            if t["revision"] != data["prompt_revision"]:
                raise ResearchError("Handoff prompt revision is stale")
            cur = db.execute("INSERT INTO handoffs(task,revision,agent,body,created) VALUES(?,?,?,?,?)",
                             (tid,t["revision"],data["agent"],json.dumps(data,ensure_ascii=False),now()))
            hid = cur.lastrowid
            db.execute("UPDATE tasks SET handoff_id=?,status=?,updated=? WHERE id=?",(hid,data["status"],now(),tid))
            self.event(db,tid,"handoff_saved",{"handoff_id":hid,"status":data["status"]})
            return hid

    def review(self, tid, reviewer, decision, note, handoff_id):
        reviewer, note = nonempty(reviewer,"reviewer"), nonempty(note,"note")
        if decision not in ("pass", "fail", "inconclusive"):
            raise ResearchError("Invalid review decision")
        with self.transaction() as db:
            t = self.get(db,tid)
            if t["status"] != "review" or t["handoff_id"] != handoff_id:
                raise ResearchError("Review must target the current review handoff")
            # All implementing agents in this prompt revision are excluded, not just the final one.
            agents = db.execute("SELECT agent FROM handoffs WHERE task=? AND revision=?",(tid,t["revision"]))
            if any(identity(a[0]) == identity(reviewer) for a in agents):
                raise ResearchError("Reviewer identifier matches an implementation agent")
            db.execute("INSERT INTO reviews(task,revision,handoff_id,reviewer,decision,note,created) VALUES(?,?,?,?,?,?,?)",
                       (tid,t["revision"],handoff_id,reviewer,decision,note,now()))
            self.event(db,tid,"review_recorded",{"handoff_id":handoff_id,"decision":decision,"reviewer":reviewer})

    @staticmethod
    def current_reviews(db,t):
        rows = db.execute("SELECT * FROM reviews WHERE task=? AND revision=? AND handoff_id=? ORDER BY id",
                          (t["id"],t["revision"],t["handoff_id"]))
        return list({identity(r["reviewer"]):dict(r) for r in rows}.values())

    def approve(self,tid,researcher,note,handoff_id):
        researcher, note = nonempty(researcher,"researcher"),nonempty(note,"note")
        with self.transaction() as db:
            t = self.get(db,tid)
            if t["status"] != "review" or t["handoff_id"] != handoff_id:
                raise ResearchError("Approval must target the current review handoff")
            reviews = self.current_reviews(db,t)
            if not reviews or any(r["decision"] != "pass" for r in reviews):
                raise ResearchError("Approval requires at least one current pass and no current fail/inconclusive")
            db.execute("UPDATE tasks SET status='approved',updated=? WHERE id=?",(now(),tid))
            self.event(db,tid,"approved",{"researcher":researcher,"note":note,"handoff_id":handoff_id})

    def resume(self,tid):
        with self.transaction() as db:
            t = self.get(db,tid)
            if t["revision"] == 0:
                raise ResearchError("No saved prompt")
            p = dict(db.execute("SELECT * FROM prompts WHERE task=? AND revision=?",(tid,t["revision"])).fetchone())
            h = None
            if t["handoff_id"] is not None:
                row = db.execute("SELECT * FROM handoffs WHERE id=?",(t["handoff_id"],)).fetchone()
                h = {**dict(row),"body":json.loads(row["body"])}
            return {"task":t,"prompt":p,"handoff":h,"current_reviews":self.current_reviews(db,t)}

    def history(self,tid):
        with self.transaction() as db:
            self.get(db,tid)
            result = {}
            for table in ("prompts","handoffs","reviews","events"):
                order = "revision" if table == "prompts" else "id"
                result[table] = [dict(r) for r in db.execute(f"SELECT * FROM {table} WHERE task=? ORDER BY {order}",(tid,))]
            for r in result["handoffs"]: r["body"] = json.loads(r["body"])
            for r in result["events"]: r["detail"] = json.loads(r["detail"])
            return result

    def sync_states(self):
        """Return only the identifiers and workflow states needed by the exporter."""
        with self.transaction() as db:
            return {r[0]: r[1] for r in db.execute("SELECT id,status FROM tasks")}

    def status(self):
        with self.transaction() as db:
            rows = [dict(r) for r in db.execute("SELECT * FROM tasks ORDER BY id")]
            for t in rows:
                if t["handoff_id"] is not None:
                    row = db.execute("SELECT body FROM handoffs WHERE id=?",(t["handoff_id"],)).fetchone()
                    h = json.loads(row[0]); t["next_action"] = h["next_action"]; t["resume_at"] = h.get("resume_at")
                    t["blocker"] = h.get("blocker") if t["status"] == "waiting" else None
                else:
                    t["next_action"] = None; t["resume_at"] = None; t["blocker"] = None
                t["review_decisions"] = [r["decision"] for r in self.current_reviews(db,t)]
            return rows

    def weekly(self, days=14, stale_days=7):
        if days < 0 or stale_days < 0:
            raise ResearchError("Report day counts must be nonnegative")
        at = datetime.now(timezone.utc)
        try:
            deadline = at + timedelta(days=days)
            stale_before = at - timedelta(days=stale_days)
        except OverflowError:
            raise ResearchError("Report day counts exceed the supported date range") from None
        rows = [t for t in self.status() if t["status"] != "approved"]
        def due(v, limit): return v is not None and datetime.fromisoformat(v) <= limit
        return {"as_of":at.isoformat(),"open":len(rows),
                "deadlines": [t for t in rows if due(t["due"],deadline)],
                "waiting": [t for t in rows if t["status"] == "waiting"],
                "followups_due": [t for t in rows if t["status"] == "waiting" and due(t["resume_at"],at)],
                "awaiting_review": [t for t in rows if t["status"] == "review"],
                "stale": [t for t in rows if due(t["updated"],stale_before)]}
