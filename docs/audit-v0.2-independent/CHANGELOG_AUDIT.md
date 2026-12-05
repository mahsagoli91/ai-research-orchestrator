# Audit changes

Implementation commit `7d63402576d8fb68a4a54190935748154a9eb9c2` is based directly on PR #5. No package version, runtime dependency, SQLite schema version or ResearchProof JSON schema changed.

| Files | Change and compatibility |
|---|---|
| .github/workflows/publish.yml, docs/publishing.md | Upgrade PyPA action, require reviewed_commit at dispatch, compare both archive identities and CLI version, verify downloaded hashes. Existing release operators must supply a reviewed SHA. |
| src/research_orchestrator/store.py, tests/test_orchestrator.py | Transactional schema installation recovers an empty reservation, preserves an unknown populated database, repairs a missing ignore file and checks SQLite companion paths. Ordinary schema-1 workspaces continue to open. Out-of-range report dates use exit 2. |
| src/researchproof/cli.py, tests/test_researchproof.py, docs/researchproof.md | Serialize cooperating writers, reject a stale snapshot and preserve memory/disk after a write error. The transient sibling lock does not change ledger JSON. Previously accepted nonportable evidence names or two names for a single file require correction and fresh review. |
| src/research_orchestrator/github_sync.py, tests/test_github_sync.py, docs/github-sync.md | Recheck the local config, reject incomplete remote snapshots, verify issue write responses and rediscover duplicates. Added memberships preview as add_and_set. A different newly observed default requires another approval. Tools parsing the preview must accept the new action string and regenerate old approvals. |
| src/research_orchestrator/privacy.py, .gitignore, tests/test_orchestrator.py, docs/privacy.md | Flag SQLite companions and sensitive filenames, redact matching paths in reports and add common ignore patterns. Existing consumers can receive redacted locations or additional findings. |
| README.md, docs/audit-v0.2-independent/ | Identify the development branch and examples distribution. Add scoped evidence, decision, outstanding gates and disposable test protocol. |

The expanded suite adds 22 test methods. It also supplies representative title/body fields in the existing pagination fixture. Compare the [findings register](FINDINGS_REGISTER.md) with the [test report](TEST_REPORT.md) for the distinction between corrected behavior, control checks and documented limitations.


## Revision 2 — durable issue association

The follow-up to `72bbb05` adds `github_state.py` for workspace locking and one optional SQLite table. The adapter and CLI use three persisted phases: ready after an operator confirms absence, pending before sending a create, and bound after identity verification. A fresh preview exposes adoption of uniquely identified legacy issues. Existing schemas, config files and remote issue/project payloads remain compatible. Old approval digests must be regenerated. First-time or unidentifiable legacy aliases now require local reconciliation. The new regression fixtures use separate processes, independent workspaces and mocked HTTP failures.


## Revision 3 — workspace ignore protection

A13 repairs incomplete workspace ignore coverage during `init`, keeping existing rules and task data. The CLI warns if the containing Git worktree already indexes payloads under the selected workspace. Its index check does not list filenames or modify Git state. Database schema, package version and runtime Python dependencies are unchanged.
