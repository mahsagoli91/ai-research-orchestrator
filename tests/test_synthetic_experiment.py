import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

EXAMPLE = Path(__file__).resolve().parents[1] / 'examples' / 'synthetic_experiment'
ARTEFACTS = ('manifest.json', 'evidence/draws.csv', 'evidence/summary.json')


class SyntheticExperimentExampleTests(unittest.TestCase):
    """End-to-end check of examples/synthetic_experiment (issue #9).

    Each test works on a copy: running the script in the repository would rewrite
    the committed artefacts, and an accidental edit there is exactly the mistake
    the ledger is meant to catch.
    """

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'synthetic_experiment'
        shutil.copytree(EXAMPLE, self.root)

    def run_script(self):
        return subprocess.run([sys.executable, str(self.root / 'run_experiment.py')],
                              capture_output=True, text=True, encoding='utf-8',
                              cwd=self.root, timeout=120)

    def audit(self, *extra):
        return subprocess.run([sys.executable, '-m', 'researchproof', 'audit',
                               str(self.root / 'claims.json'), *extra],
                              capture_output=True, text=True, encoding='utf-8', timeout=120)

    def test_runs_under_two_seconds_and_reproduces_the_committed_bytes(self):
        started = time.perf_counter()
        result = self.run_script()
        elapsed = time.perf_counter() - started
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(elapsed, 2.0, f'example took {elapsed:.3f}s')
        for name in ARTEFACTS:
            with self.subTest(artefact=name):
                self.assertEqual((self.root / name).read_bytes(), (EXAMPLE / name).read_bytes(),
                                 f'{name} is not reproducible from seed=7, draws=4000')

    def test_committed_ledger_is_current_pass_for_both_claims(self):
        result = self.audit('--require-human')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count('current-pass'), 2, result.stdout)
        self.assertNotIn('stale', result.stdout)

    def test_changed_artefact_makes_the_claims_stale(self):
        # Negative control: a ledger that passes no matter what the evidence says
        # would pass the test above too.
        draws = self.root / 'evidence' / 'draws.csv'
        draws.write_bytes(draws.read_bytes() + b'4000,0.000000,0.000000,1\n')
        result = self.audit('--require-human')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('stale', result.stdout)

    def test_rerunning_the_script_keeps_the_reviews_current(self):
        self.assertEqual(self.audit('--require-human').returncode, 0)
        self.assertEqual(self.run_script().returncode, 0)
        result = self.audit('--require-human')
        self.assertEqual(result.returncode, 0,
                         're-running the script invalidated the recorded reviews: '
                         'the artefacts are not deterministic\n' + result.stdout)


if __name__ == '__main__':
    unittest.main()
