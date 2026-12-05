# Test evidence

Local host: macOS 27.2.1 (26B131), Darwin 27.2.0 arm64. Primary interpreter: CPython 3.12.2. Minimum supported series: CPython 3.10.22, separately exercised on the same host. All test data was synthetic. The public upstream schemas, PyPI package and public Git refs were read separately from application tests.

| Subject | Method | Result |
|---|---|---|
| Development baseline 3fc9364 | Python 3.12.2 source suite and examples/demo.py | 74 passed, zero skips. Demo passed. |
| Candidate implementation 7d63402 | Python 3.12.2 source suite and demo | 96 passed, zero skips. Demo passed. |
| Minimum Python | Python 3.10.22 source suite and demo | 96 passed, zero skips. Demo passed. |
| Wheel consumer | Fresh venv, isolated interpreter, copied tests/examples, no src checkout on import path | 96 passed, zero skips. Demo passed. research reports 0.2.0a1. ResearchProof help and audit/record exercised. |
| Regression differential | Ran the candidate tests against a clean archive of 3fc9364 with its src on PYTHONPATH | unittest reported 15 failing assertions/subtests and 3 errors. One error is the old internal apply signature. This differential is separate from the 74-test baseline and from the finding count. |
| Coverage | coverage.py 7.18.0, source packages, branch mode, unittest run | 734/866 statements (84.8%), 240/320 branch destinations (75%), combined 82%. Subprocesses and the separately executed demo did not contribute. |

## Revision 2: A12 follow-up

The starting head `72bbb05a1a84198704bab2c30794cc0fa6d2db24` passed 96/96. The full revised suite passed 113/113 with zero skips under CPython 3.12.2 and 3.10.22 on macOS arm64. Both source demos passed. Commands were `PYTHONPATH=src python -m unittest discover -s tests -v` and `PYTHONPATH=src python examples/demo.py` using each interpreter. The 96-test and coverage figures above describe the earlier audit.

Seventeen new cases exercise the shipped reconciliation command, adoption, missing/stale/conflicting identities, number or node collisions, checked retry, local disk failure on both sides of POST, ambiguous acknowledgements, edits, a changed repository, and all-or-nothing conflict preflight. A real child process held the workspace lock and exited without cleanup. Both mutating entry points were excluded and a subsequent apply succeeded. Two independent synthetic workspaces then interleaved creates against one fake transport. Both writes succeeded, demonstrating the limit of local exclusion.

A workspace created and populated with the original `72bbb05` CLI acquired a durable association using the new adapter and synthetic responses. The previous CLI could still read the task afterwards. The database retained user_version 1. Earlier adapter versions bypass the new writer protocol and must be retired as writers. For installed-package and artifact evidence see the [packaging report](PACKAGING_AND_RELEASE_REPORT.md).

## Revision 3 workspace initialization (A13)

At `f5f095f100ef13a1890d519086897895b62d4134`, all 113 existing tests passed. In a separate temporary Git repository, an empty ignore file let an ordinary `git add` stage the newly initialized database. Reinitializing that workspace gave no warning. The corrected CLI warned on the same index, left its entries intact and installed a rule that Git recognized for the database.

Nine new tests exercise initialization from a nested directory in a real temporary repository. They check Git’s ignore decisions and index entries, preservation of custom rule bytes and an existing SQLite task, repeated initialization, warnings for staged and committed files, and error handling for an unavailable Git executable or unsafe ignore file. The tests use fictional data. The full 122-test suite passed with zero skips and the demo passed on both macOS interpreters (3.10.22 and 3.12.2). The clean installed wheel also passed all 122 tests and the demo. [Distribution checks](PACKAGING_AND_RELEASE_REPORT.md)

The first A13 Windows run exposed a fixture error. Git for Windows rejected the `nul` device as a value for `core.excludesFile` during four staging tests. The fixture now supplies an empty regular file outside the temporary repository on every platform. [Windows job log](https://github.com/mahsagoli91/ai-research-orchestrator/actions/runs/47460821544/job/145485647345)

## Reproduce

Run the source commands at the respective Git commit. The suite uses synthetic temporary directories and fake transports.

```sh
PYTHONPATH=src python -m unittest discover -s tests -v
PYTHONPATH=src python examples/demo.py
PYTHONPATH=src coverage run --branch --source=research_orchestrator,researchproof -m unittest discover -s tests -v
coverage report
```

For packaging, use a fresh tracked-source export and an audit-tools venv with build and twine installed. The following equivalent clean-room sequence uses POSIX paths. Set CHECKOUT to the reviewed checkout. The only copied consumer inputs are the tests and examples.

```sh
T=$(mktemp -d)
mkdir "$T/source" "$T/consumer"
git -C "$CHECKOUT" archive HEAD | tar -x -C "$T/source"
cd "$T/source"
python -m build
python -m twine check --strict dist/*
python -m venv "$T/installed"
"$T/installed/bin/python" -m pip install --no-index dist/*.whl
cp -R tests examples "$T/consumer/"
cd "$T/consumer"
unset PYTHONPATH
"$T/installed/bin/python" -I -c 'import sys,researchproof,research_orchestrator; from pathlib import Path; assert all(Path(p.__file__).is_relative_to(Path(sys.prefix)) for p in (researchproof,research_orchestrator))'
"$T/installed/bin/python" -I -m unittest discover -s tests -v
"$T/installed/bin/python" -I examples/demo.py
"$T/installed/bin/research" --version
"$T/installed/bin/researchproof" --help
"$T/installed/bin/python" -m pip wheel --no-deps --wheel-dir "$T/rebuilt" "$T/source"/dist/*.tar.gz
python -m venv "$T/released"
"$T/released/bin/python" -m pip --isolated install --index-url https://pypi.org/simple ai-research-orchestrator==0.1.0
"$T/released/bin/research" --version
```

## Behavioral coverage

- Core tests cover prompt revisions, prior-agent review exclusion, waiting/resume, stale handoffs, conflicting decisions, task reopening and history. The new rollback test raises after a successful SQL update. Four concurrent initializers exercise an empty reserved database file. A CLI subprocess checks the actual exit code for a date overflow.
- File-based proof fixtures cover evidence changes, stale snapshots, a second writer, failed atomic replacement and aliasing. Additional synthetic probes accepted a 2 MB schema-1 ledger and 2 MB evidence file, classified a FIFO as missing, and kept a failing case-variant label active. Changing evidence before recording bound the new bytes. No integrity mechanism links the record to what a human previously saw.
- The Issues-only round trip exercises request construction, encoding, parsing, preview and repeated apply through an in-memory HTTP opener. A lost-create-response fixture verifies one issue after replanning. A two-task probe changed the second task after the first write and observed a stop with only the first write committed. An unselected task contributed no preview entry.
- Synthetic Projects discovery rejected missing, duplicate and wrong-type fields. Existing tests cover public boards, archived items, unmapped options and a partial failure. A new test covers an unexpected mapped default and a separate approval. FakeGitHub deliberately bypasses the GraphQL transport in many tests. One older test merely checks for the archivedStates substring. Independent operation validation supplies separate schema evidence.
- Earlier tests that rejected a stale handoff before mutation did not exercise rollback after SQL changes. The demo checks a synthetic arithmetic result and supplies fictional reviewer labels. It cannot establish independent scientific review. Coverage percentages do not quantify security or live API behavior.
- Scanner and package checks used local tracked-file snapshots, full Git history, strict distribution validation and clean installs. Symlink-dependent tests may skip on platforms lacking that capability. Local runs reported no skips. No hosted account permissions or PyPI OIDC exchange were exercised.

## Hosted CI

At the exact original head, the push and PR runs each had six successful jobs and one cancelled macOS/Python 3.10 job. Both run conclusions were failure. The check annotations said the hosted runner could not be acquired after multiple attempts and identified macOS arm64 capacity constraints. No failed software assertion was reported in those jobs. Local 3.10.22 coverage does not turn a cancelled hosted job green. Check the audit PR's own head before accepting it. [Original push run](https://github.com/mahsagoli91/ai-research-orchestrator/actions/runs/47415625113) · [Original PR run](https://github.com/mahsagoli91/ai-research-orchestrator/actions/runs/47415640039)

On the first audit head `3249e0a`, Windows Python 3.12 exposed a cleanup problem in the newly added unsupported-database test. The fixture held a SQLite connection when its temporary directory was removed. The follow-up closes both fixture connections explicitly. This affected test cleanup. The production store already closes its own connections. [Failed Windows job](https://github.com/mahsagoli91/ai-research-orchestrator/actions/runs/47420032910/job/145345836359) · [Current audit checks](https://github.com/mahsagoli91/ai-research-orchestrator/pull/6/checks)
