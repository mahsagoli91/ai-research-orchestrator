import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from research_orchestrator.store import Store, ResearchError, validate_handoff, read_json
from research_orchestrator.cli import main
from research_orchestrator.privacy import scan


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
