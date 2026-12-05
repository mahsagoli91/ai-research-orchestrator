import json
import os
from unittest.mock import patch
from pathlib import Path
import tempfile
import unittest

from researchproof.cli import audit, load, record, LedgerError


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / 'claims.json'
        self.evidence = self.root / 'data.txt'
        self.evidence.write_text('3+4+5=12\n')
        self.data = {'schema': 1, 'claims': [{'id': 'C1', 'statement': 'Sum is 12', 'evidence': ['data.txt']}]}
        self.save()

    def save(self):
        self.path.write_text(json.dumps(self.data))

    def status(self, human=False):
        return audit(self.path, load(self.path), human)['claims'][0]['status']

    def review(self, decision='pass', kind='ai', reviewer='reviewer'):
        record(self.path, load(self.path), 'C1', reviewer, kind, decision, 'Synthetic test review')

    def test_initial_unreviewed(self):
        self.assertEqual(self.status(), 'unreviewed')

    def test_review_and_changed_file(self):
        self.review()
        self.assertEqual(self.status(), 'current-pass')
        self.evidence.write_text('different')
        self.assertEqual(self.status(), 'stale')

    def test_stale_writer_preserves_first_review(self):
        old = load(self.path)
        self.review("fail", reviewer="first")
        with self.assertRaisesRegex(LedgerError, "Ledger changed"):
            record(self.path, old, "C1", "second", "ai", "pass", "sample")
        self.assertEqual(self.status(), "failed")
        self.review(reviewer="second")
        self.assertEqual(len(load(self.path)["claims"][0]["reviews"]), 2)
        self.assertEqual(self.status(), "failed")

    def test_failed_replace_preserves_ledger_and_releases_lock(self):
        before = self.path.read_bytes()
        snapshot = load(self.path)
        with patch("researchproof.cli.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                record(self.path, snapshot, "C1", "one", "ai", "pass", "sample")
        self.assertEqual(snapshot, load(self.path))
        self.assertEqual(before, self.path.read_bytes())
        self.review()

    def test_writer_contention_preserves_ledger(self):
        lock = self.root / ".claims.json.researchproof-lock"
        lock.touch()
        with self.assertRaisesRegex(LedgerError, "writer"):
            self.review()
        self.assertTrue(lock.exists())
        self.assertEqual(self.status(), "unreviewed")

    def test_duplicate_evidence_file_identity(self):
        alias = self.root / "alias.txt"
        try:
            os.link(self.evidence, alias)
        except OSError:
            self.skipTest("Hard links unavailable")
        self.data["claims"][0]["evidence"].append(alias.name)
        self.save()
        with self.assertRaisesRegex(LedgerError, "Duplicate evidence"):
            load(self.path)

    def test_nonportable_evidence_names(self):
        for name in ("AUX.txt", "sample:revision", "result.", "sample "):
            with self.subTest(name=name), self.assertRaises(LedgerError):
                self.data["claims"][0]["evidence"] = [name]
                self.save()
                load(self.path)

    def test_changed_claim(self):
        self.review()
        self.data = load(self.path)
        self.data['claims'][0]['statement'] = 'Different claim'
        self.save()
        self.assertEqual(self.status(), 'stale')

    def test_missing(self):
        self.review()
        self.evidence.unlink()
        self.assertEqual(self.status(), 'missing')
        with self.assertRaises(LedgerError): self.review()

    def test_human_gate(self):
        self.review()
        self.assertEqual(self.status(True), 'human-review-required')
        self.review(kind='human', reviewer='human reviewer')
        self.assertEqual(self.status(True), 'current-pass')

    def test_conflicting_reviews(self):
        self.review()
        self.review('fail', reviewer='another reviewer')
        self.assertEqual(self.status(), 'failed')
        self.review('pass', reviewer='another reviewer')
        self.assertEqual(self.status(), 'current-pass')

    def test_inconclusive(self):
        self.review('inconclusive')
        self.assertEqual(self.status(), 'inconclusive')

    def test_traversal(self):
        self.data['claims'][0]['evidence'] = ['../secret']
        self.save()
        with self.assertRaises(LedgerError): load(self.path)

    def test_duplicate_claim(self):
        self.data['claims'].append(self.data['claims'][0])
        self.save()
        with self.assertRaises(LedgerError): load(self.path)

    def test_symlink(self):
        link = self.root / 'link'
        try: link.symlink_to(self.evidence)
        except (OSError, NotImplementedError): self.skipTest('Symlinks unavailable')
        self.data['claims'][0]['evidence'] = ['link']
        self.save()
        with self.assertRaises(LedgerError): load(self.path)

    def test_duplicate_json_key(self):
        self.path.write_text('{"schema": 1, "schema": 1, "claims": []}')
        with self.assertRaises(LedgerError): load(self.path)

    def test_self_reference(self):
        self.data['claims'][0]['evidence'] = ['claims.json']
        self.save()
        with self.assertRaises(LedgerError): load(self.path)

    def test_changed_evidence_set(self):
        self.review()
        self.data = load(self.path)
        (self.root / 'other.txt').write_text('more data')
        self.data['claims'][0]['evidence'].append('other.txt')
        self.save()
        self.assertEqual(self.status(), 'stale')

    def test_unknown_id(self):
        with self.assertRaises(LedgerError):
            record(self.path, load(self.path), 'C2', 'reviewer', 'ai', 'pass', 'test')

    def test_invalid_hash(self):
        self.review()
        self.data = load(self.path)
        self.data['claims'][0]['reviews'][0]['claim_hash'] = 'fake'
        self.save()
        with self.assertRaises(LedgerError): load(self.path)

if __name__ == '__main__': unittest.main()
