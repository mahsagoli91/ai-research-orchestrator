# Changelog

## 0.2.0a1 (development)

- Optional one-way status export to explicitly allowed GitHub repositories and ProjectV2 boards.
- Dry-run approval digest, conflict checks, opaque task aliases and mocked API tests.
- No automatic issue closure, PR merges or private research text export.
- Audit hardening: recheck local/remote status during apply; refuse unmapped project automation values; restrict export reads to ID/status; screen PyPI credentials.
- SPDX license metadata, source distribution examples/docs, build and installed-wheel checks, and a manually triggered Trusted Publishing workflow.


## 0.1.0 — initial alpha
- Local SQLite task state, exact prompt revisions, structured interrupted-session handoffs, and explicit review/approval workflow.
- Status, weekly reports, JSON history, and local privacy screening.
- ResearchProof 0.1.0 bundled with its original CLI and regression tests.
- Synthetic examples, agent instructions, documentation, and CI test configuration.
