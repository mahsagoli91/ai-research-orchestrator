import contextlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
import tempfile
import unittest
from pathlib import Path
from research_orchestrator.store import Store, ResearchError, validate_handoff, read_json
from research_orchestrator.cli import main
from research_orchestrator.privacy import scan


@unittest.skipUnless(shutil.which("git"), "Git is required to test worktree behavior")
class WorkspaceIgnoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.excludes = Path(temp.name) / "empty-excludes"
        self.excludes.touch()
        self.repo = Path(temp.name) / "repository"
        self.repo.mkdir()
        self.git("init", "-q")
        self.root = self.repo / "nested workspace"
        self.state = self.root / ".research"
        self.state.mkdir(parents=True)
        self.ignore = self.state / ".gitignore"

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "core.excludesFile=" + str(self.excludes),
                                        "-C", str(self.repo), *args])

    def init_cli(self, **env):
        return subprocess.run([sys.executable, "-m", "research_orchestrator", "--root", str(self.root), "init"],
                              capture_output=True, text=True, env={**os.environ, **env}, check=True)

    def test_empty_ignore_protects_arbitrary_payloads_before_git_add(self):
        self.ignore.touch()
        (self.state / "github-sync.json").touch()
        (self.state / "subdir").mkdir()
        (self.state / "subdir" / "notes.txt").touch()
        self.assertEqual(self.init_cli().stderr, "")
        self.assertEqual(self.ignore.read_bytes(), b"*\n")
        for name in ("state.sqlite3", "state.sqlite3-wal", "state.sqlite3-journal", "state.sqlite3-shm",
                     "github-sync.lock", "github-sync.json", "subdir/notes.txt"):
            self.git("check-ignore", "--quiet", "--", str(self.state / name))
        self.git("add", "--all")
        self.assertEqual(self.git("ls-files", "--cached"), b"")

    def test_repair_appends_after_exception_and_preserves_original_bytes(self):
        original = b"# local \xff comment\r\n*\r\n!state.sqlite3"
        self.ignore.write_bytes(original)
        self.init_cli()
        repaired = self.ignore.read_bytes()
        self.assertEqual(repaired, original + b"\r\n*\r\n")
        self.git("check-ignore", "--quiet", "--", str(self.state / "state.sqlite3"))
        self.assertIn("already initialized", self.init_cli().stdout)
        self.assertEqual(self.ignore.read_bytes(), repaired)

    def test_sufficient_rules_and_tracked_control_file_remain_untouched(self):
        original = b"/*\n!/.gitignore\n# team instructions\n"
        self.ignore.write_bytes(original)
        self.git("add", "--", str(self.ignore))
        self.assertEqual(self.init_cli().stderr, "")
        self.assertEqual(self.ignore.read_bytes(), original)
        self.assertEqual(self.git("ls-files", "--modified"), b"")

    def test_tracked_files_warn_without_revealing_names_or_changing_index(self):
        payload = self.state / "sensitive name.txt"
        payload.write_bytes(b"synthetic")
        self.git("add", "--", str(payload))
        before = self.git("ls-files", "--stage", "-z")
        for _ in range(2):
            result = self.init_cli()
            self.assertIn("already tracks files under .research/", result.stderr)
            self.assertNotIn(payload.name, result.stderr)
            self.assertEqual(self.git("ls-files", "--stage", "-z"), before)
            self.assertEqual(payload.read_bytes(), b"synthetic")

    def test_reinit_warns_about_committed_database_and_preserves_state(self):
        store = Store(self.root)
        store.init()
        store.create("S1", "title", "demo", "goal", "acceptance")
        self.ignore.write_bytes(b"*.log\n")
        database = self.state / "state.sqlite3"
        self.git("add", "--", str(database))
        self.git("-c", "user.name=Test", "-c", "user.email=test",
                 "-c", "commit.gpgSign=false", "commit", "-qm", "Synthetic fixture")
        before = self.git("ls-files", "--stage", "-z")
        self.assertIn("already tracks", self.init_cli().stderr)
        self.assertEqual(self.git("ls-files", "--stage", "-z"), before)
        self.assertEqual(self.git("diff", "--name-only", "HEAD"), b"")
        self.assertEqual(store.status()[0]["id"], "S1")
        self.git("check-ignore", "--quiet", "--no-index", "--", str(database))

    def test_hard_link_repair_preserves_external_rules(self):
        original = self.repo / "shared-rules"
        original.write_bytes(b"*.log\n")
        try:
            os.link(original, self.ignore)
        except OSError:
            self.skipTest("Hard links unavailable")
        with self.assertRaisesRegex(ResearchError, "hard-linked"):
            Store(self.root).init()
        self.assertFalse((self.state / "state.sqlite3").exists())
        self.assertEqual(original.read_bytes(), b"*.log\n")

    def test_oversized_ignore_is_refused_before_database_creation(self):
        with self.ignore.open("wb") as f:
            f.truncate(100 * 1024 * 1024)
        with self.assertRaisesRegex(ResearchError, "size limit"):
            Store(self.root).init()
        self.assertFalse((self.state / "state.sqlite3").exists())

    def test_unavailable_git_warns_and_still_protects_workspace(self):
        result = self.init_cli(PATH="")
        self.assertIn("Could not check the local Git index", result.stderr)
        self.git("check-ignore", "--quiet", "--", str(self.state / "state.sqlite3"))

    def test_symlinked_ignore_is_refused_before_database_creation(self):
        outside = self.repo / "outside"
        outside.write_bytes(b"keep")
        try:
            self.ignore.symlink_to(outside)
        except OSError:
            self.skipTest("Symlinks unavailable")
        with self.assertRaisesRegex(ResearchError, "Unsafe workspace ignore file"):
            Store(self.root).init()
        self.assertFalse((self.state / "state.sqlite3").exists())
        self.assertEqual(outside.read_bytes(), b"keep")


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name); self.store = Store(self.root)
        self.store.init()
        self.store.create('T1','Sum','Synthetic','Check a sum','Correct sum and evidence')

    def prompt(self): return self.store.prompt('T1','  Verify 3+4+5.\n','Planner')
    def handoff(self, agent='Agent A', status='review', rev=1, **overrides):
        data = dict(agent=agent,status=status,prompt_revision=rev,last_action='Checked sample',remaining_work='Independent check',continuation_prompt='Check result independently.\n',expected_deliverables='Review',next_action='Review',uncommitted_changes='none',**{})
        if status=='waiting': data['blocker']='Usage limit'
        data.update(overrides)
        return self.store.handoff('T1',data)
    def ready_review(self):
        self.prompt(); self.store.start('T1','Agent A'); return self.handoff()
    def verify(self,h,reviewer='Agent B',decision='pass'):
        self.store.review('T1',reviewer,decision,'Checked',h)

    def test_init_idempotent_and_ignored(self):
        self.assertFalse(self.store.init()); self.assertEqual((self.root/'.research/.gitignore').read_text(),'*\n')
    def test_concurrent_init_recovers_reserved_empty_file(self):
        second = Store(self.root / "second")
        second.directory.mkdir(parents=True)
        second.path.touch()
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda _: second.init(), range(4)))
        self.assertEqual(results.count(True), 1)
        second.create("A", "title", "demo", "goal", "result")
        self.assertEqual(second.status()[0]["id"], "A")

    def test_init_repairs_missing_ignore(self):
        ignore = self.store.directory / ".gitignore"
        ignore.unlink()
        self.assertFalse(self.store.init())
        self.assertEqual(ignore.read_text(), "*\n")
        self.assertEqual(len(self.store.status()), 1)

    def test_unsupported_database_preserved(self):
        with contextlib.closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("PRAGMA user_version=42")
        with self.assertRaises(ResearchError):
            self.store.init()
        with contextlib.closing(sqlite3.connect(self.store.path)) as db, db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 42)
            self.assertEqual(db.execute("SELECT count(*) FROM tasks").fetchone()[0], 1)

    def test_weekly_date_range_cli(self):
        result = subprocess.run([sys.executable, "-m", "research_orchestrator", "--root",
                                 str(self.root), "weekly-report", "--days", "9999999999"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("date range", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_database_transaction_rolls_back_after_insert(self):
        with self.assertRaises(RuntimeError):
            with self.store.transaction() as db:
                db.execute("UPDATE tasks SET status='waiting'")
                raise RuntimeError("synthetic interruption")
        self.assertEqual(self.store.status()[0]["status"], "draft")

    def test_duplicate_task(self):
        with self.assertRaises(ResearchError): self.store.create('T1','a','b','c','d')
    def test_invalid_id(self):
        with self.assertRaises(ResearchError): self.store.create('../T','a','b','c','d')
    def test_requires_prompt(self):
        with self.assertRaises(ResearchError): self.store.start('T1','A')
        with self.assertRaises(ResearchError): self.store.resume('T1')
    def test_prompt_preserved_and_versioned(self):
        self.prompt(); self.assertEqual(self.store.resume('T1')['prompt']['body'],'  Verify 3+4+5.\n')
        self.store.prompt('T1','Next','Planner'); self.assertEqual(len(self.store.history('T1')['prompts']),2)
    def test_cannot_switch_running_agent(self):
        self.prompt(); self.store.start('T1','Agent A')
        with self.assertRaises(ResearchError): self.store.start('T1','Agent B')
        with self.assertRaises(ResearchError): self.prompt()
        with self.assertRaises(ResearchError): self.handoff(agent='Agent B')
    def test_waiting_resume_and_switch(self):
        self.prompt(); self.store.start('T1','Agent A'); h=self.handoff(status='waiting',resume_at='2020-01-01T00:00:00-05:00')
        self.assertEqual(self.store.resume('T1')['handoff']['id'],h)
        self.assertEqual(len(self.store.weekly()['followups_due']),1)
        self.store.start('T1','Agent B'); new=self.handoff(agent='Agent B')
        with self.assertRaises(ResearchError): self.verify(new,' agent a ')
        self.verify(new,'Agent C'); self.store.approve('T1','Human','Accepted',new)
        self.assertEqual(self.store.status()[0]['status'],'approved')
    def test_wrong_revision(self):
        self.prompt(); self.store.start('T1','Agent A')
        with self.assertRaises(ResearchError): self.handoff(rev=2)
    def test_waiting_needs_reason(self):
        self.prompt(); self.store.start('T1','Agent A')
        with self.assertRaises(ResearchError): self.handoff(status='waiting',blocker='')
    def test_naive_timestamp_rejected(self):
        self.prompt(); self.store.start('T1','Agent A')
        with self.assertRaises(ResearchError): self.handoff(status='waiting',resume_at='2026-01-01T12:00:00')
    def test_dirty_review_rejected(self):
        self.prompt(); self.store.start('T1','Agent A')
        with self.assertRaises(ResearchError): self.handoff(uncommitted_changes='dirty')
        with self.assertRaises(ResearchError): self.handoff(uncommitted_changes=None)
    def test_approval_needs_review(self):
        h=self.ready_review()
        with self.assertRaises(ResearchError): self.store.approve('T1','Human','Accepted',h)
    def test_self_review_rejected(self):
        h=self.ready_review()
        with self.assertRaises(ResearchError): self.verify(h,' agent A ')
    def test_conflicting_reviews(self):
        h=self.ready_review(); self.verify(h); self.verify(h,'Agent C','fail')
        with self.assertRaises(ResearchError): self.store.approve('T1','Human','Accepted',h)
        self.verify(h,'Agent C','pass'); self.store.approve('T1','Human','Accepted',h)
        self.assertEqual(len(self.store.history('T1')['reviews']),3)
    def test_inconclusive_blocks(self):
        h=self.ready_review(); self.verify(h,decision='inconclusive')
        with self.assertRaises(ResearchError): self.store.approve('T1','Human','Accepted',h)
    def test_old_handoff_cannot_be_reviewed(self):
        h=self.ready_review(); self.verify(h); self.prompt(); self.store.start('T1','Agent A'); new=self.handoff(rev=2)
        with self.assertRaises(ResearchError): self.verify(h)
        with self.assertRaises(ResearchError): self.store.approve('T1','Human','Accepted',new)
    def test_approved_reopened_by_revision(self):
        h=self.ready_review(); self.verify(h); self.store.approve('T1','Human','Accepted',h); self.prompt()
        self.assertEqual(self.store.status()[0]['status'],'ready'); self.assertEqual(self.store.resume('T1')['current_reviews'],[])
    def test_weekly_excludes_approved(self):
        h=self.ready_review(); self.verify(h); self.store.approve('T1','Human','Accepted',h); self.assertEqual(self.store.weekly()['open'],0)
    def test_due_report(self):
        self.store.create('T2','Due','P','O','A','2020-01-01T00:00:00Z'); self.assertEqual([t['id'] for t in self.store.weekly()['deadlines']],['T2'])
    def test_duplicate_json_keys(self):
        f=self.root/'handoff.json'; f.write_text('{"agent":"A","agent":"B"}')
        with self.assertRaises(ResearchError): read_json(f)
    def test_unknown_handoff_field(self):
        self.prompt(); self.store.start('T1','Agent A')
        with self.assertRaises(ResearchError): self.handoff(typo='unknown')
    def test_failed_operation_rollback(self):
        self.prompt(); self.store.start('T1','Agent A')
        with self.assertRaises(ResearchError): self.handoff(rev=2)
        self.assertEqual(self.store.history('T1')['handoffs'],[]); self.assertEqual(self.store.status()[0]['status'],'running')
    def test_cli_status_json(self):
        out=io.StringIO()
        with contextlib.redirect_stdout(out): self.assertEqual(main(['--root',str(self.root),'status','--format','json']),0)
        self.assertEqual(json.loads(out.getvalue())[0]['id'],'T1')
    def test_cli_invalid_input(self):
        with contextlib.redirect_stderr(io.StringIO()): self.assertEqual(main(['--root',str(self.root),'resume','bad']),2)
    def test_state_symlink_refused(self):
        other=self.root/'other'; other.mkdir(); path=other/'.research'
        try: path.symlink_to(self.root/'.research',target_is_directory=True)
        except (OSError,NotImplementedError): self.skipTest('symlinks unavailable')
        with self.assertRaises(ResearchError): Store(other).init()


class PrivacyTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory(); self.addCleanup(t.cleanup); self.root=Path(t.name)
    def test_clean(self):
        (self.root/'ok.md').write_text('Synthetic example'); self.assertEqual(scan(self.root)['findings'],[])
    def test_secrets_not_echoed(self):
        fake='ghp_'+'x'*30
        (self.root/'sample.txt').write_text(fake+'\n'+'example'+'@'+'example.invalid')
        r=scan(self.root); self.assertEqual({f['rule'] for f in r['findings']},{'token-shape','account-email'}); self.assertNotIn(fake,json.dumps(r))
    def test_private_state_and_files(self):
        (self.root/'.research').mkdir(); (self.root/'.env').write_text('ignored contents')
        self.assertEqual({f['rule'] for f in scan(self.root)['findings']},{'private-state','potential-private-file'})
    def test_pypi_token_and_config(self):
        fake='pypi-'+'x'*40
        (self.root/'sample.txt').write_text(fake)
        (self.root/'.pypirc').write_text('config')
        (self.root/'.env.local').mkdir()
        r=scan(self.root)
        self.assertEqual({f['rule'] for f in r['findings']},{'token-shape','potential-private-file','private-state'})
        self.assertNotIn(fake,json.dumps(r))
    def test_user_path(self):
        (self.root/'path.txt').write_text('/' + 'Users/' + 'example-person/notes.txt')
        self.assertEqual(scan(self.root)['findings'][0]['rule'],'local-user-path')
    def test_custom_terms(self):
        (self.root/'name.txt').write_text('Private manuscript name'); self.assertEqual(scan(self.root,['MANUSCRIPT'])['findings'][0]['rule'],'custom-term-1')
    def test_sensitive_filename_report_is_redacted(self):
        synthetic = "ghp_" + "X" * 32
        (self.root / synthetic).touch()
        report = scan(self.root)
        self.assertEqual(report["findings"], [{"path": "<redacted>", "rule": "token-shape", "line": None}])
        self.assertNotIn(synthetic, json.dumps(report))

    def test_sqlite_sidecar_names(self):
        names = {"state.db-journal", "other.sqlite-wal", "STATE.SQLITE3-SHM"}
        for name in names:
            (self.root / name).touch()
        self.assertEqual({f["path"] for f in scan(self.root)["findings"]}, names)

    def test_binary_and_oversize(self):
        (self.root/'bin').write_bytes(b'\x00\xff'); (self.root/'big').write_bytes(b'x'*20)
        self.assertEqual({f['rule'] for f in scan(self.root,max_bytes=10)['findings']},{'binary-manual-review','oversize-manual-review'})
    def test_symlink_not_followed(self):
        (self.root/'ok').write_text('safe')
        try: (self.root/'link').symlink_to(self.root/'ok')
        except (OSError,NotImplementedError): self.skipTest('symlinks unavailable')
        self.assertEqual(scan(self.root)['findings'][0]['rule'],'symlink-or-special-file')
    def test_git_directory_excluded(self):
        (self.root/'.git').mkdir(); (self.root/'.git'/'config').write_text('private'); self.assertEqual(scan(self.root)['skipped_directories'],['.git'])

if __name__=='__main__': unittest.main()
