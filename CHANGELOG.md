# Changelog

## 0.3.0.dev0 — Unreleased (Autonomous Capacity-Aware Execution & AI Supervision)

- **Autonomous Capacity-Aware Scheduler (`scheduler.py`, `runtime_state.py`):** Deterministic Python scheduler using additive SQLite tables (`agent_configs`, `provider_capacity`, `task_dependencies`, `task_settings`, `execution_runs`, `execution_attempts`, `task_leases`, `checkpoints`, `run_controls`, `decisions`) while preserving `PRAGMA user_version=1` compatibility with `v0.1.0` and `v0.2.0` workspaces. Enforces strict role capability requirements (`advanced_mathematical_reasoning`, `supervision`, etc.), `fallback_policy` rules, cross-window checkpoint preservation & resumption, and `run-status` / `pause` / `resume-run` / `stop` controls.
- **Delegated Acceptance & AI Supervisor (`supervision.py`, `reporting.py`, `cli.py`):** Explicitly separates **AI-reviewed**, **delegated-accepted**, and **human-approved** research deliverables while keeping human `research approve` strictly under researcher control. Adds bounded read-only AI supervision (`decisions` table, `research decisions list|record`), third-agent conflict resolution guardrails, and overnight reporting of waiting math tasks and autonomous decisions.
- **Agent Adapters & Security Hardening (`adapters.py`, `policy.py`, `isolation.py`, `checkpoint.py`):** Verified `ClaudeCodeAdapter` (`stdin` prompt delivery, `rate_limit_event.resetsAt` parsing) and `CodexAdapter` with subscription-only fail-closed preflight, conflicting API env-var rejection, dual policy/agent paid-mode gating, multiline PEM + JSON secret log redaction, Windows child-tree kill, thread-fed `stdin`, and non-Git parallel fallback locking; guarded `AntigravityAdapter` and `GeminiCLIAdapter` remain disabled by default.
- **Independent Audit, Docs & Synthetic Pilot:** Remediated all 11 findings from a live read-only OpenAI Codex technical audit ([docs/audit-v0.3-independent-codex.md](docs/audit-v0.3-independent-codex.md)), updated [Provider compatibility](docs/provider-compatibility.md), [Autonomous execution](docs/autonomous-execution.md), and [examples/nursing_pilot_demo.py](examples/nursing_pilot_demo.py), and verified lossless upgrade from `v0.2.0` workspaces.
- **Manual Agent Reservations, Automatic Quota/Auth Recovery & Token Efficiency:** Added `agent_reservations` table and `research agents reserve|release|reservations|capacity` commands (timed reservations support bounded waits and auto-expiration; indefinite reservations never trigger empty sleeps), automatic recovery telemetry (`recovery_count`, `last_recovered_at`) including zero-token `auth_required` preflight recovery, compact delta resumption on `session_id` reuse, O(1) rework prompt stripping, `machine_evidence` / prompt size bounds (`--max-prompt-chars`), `--conserve-math-capacity`, zero-token ResearchProof failure pre-checks, provider-reported token telemetry, and optional `--proof-ledger` / `--require-human-proof` gate on `research approve` (Issue #8).
- **Reproducible experiment example (`examples/synthetic_experiment/`):** A stdlib-only, seeded Monte Carlo whose artefacts are byte-deterministic, with a schema-1 `claims.json` ledger (recorded ai + simulated-human reviews), a producer→reviewer handoff, and a smoke test that re-runs the script, audits the ledger with `--require-human`, and checks that a changed artefact flips the claims to `stale`. `examples/` documentation now ships in the source distribution.


## 0.2.0 — 2026-12-06 (Published on PyPI)

- Optional one-way status export to explicitly allowed GitHub repositories and ProjectV2 boards.
- Dry-run approval digest, conflict checks, opaque task aliases and mocked API/HTTP/GraphQL tests.
- Durable local GitHub issue identity binding (`github_issues` table), explicit `github reconcile` command, pending creation tracking, and same-workspace OS locking (`github-sync.lock`).
- No automatic issue closure, PR merges or private research text export.
- Audit hardening (A01–A13):
  - Pin patched `pypa/gh-action-pypi-publish` (`v1.14.3`), require reviewed commit SHA at publish dispatch, and verify distribution identities and SHA-256 checksums across build and publish jobs.
  - Recheck local config/status and remote repository/project state during `apply`; refuse unexpected project defaults, incomplete inventories, internal visibility, redirects, and oversized responses.
  - Protect ResearchProof ledgers with an exclusive writer lock, stale-snapshot rejection, nonportable evidence filename rejection, and physical file identity deduplication.
  - Harden workspace initialization (`init`) to recover empty SQLite reservations, preserve existing `.gitignore` bytes while ensuring catch-all coverage before DB creation, and warn (without leaking filenames) if Git already indexes `.research/` payloads.
  - Redact sensitive filenames in `privacy-scan`, flag SQLite companion files, and validate `weekly-report` date ranges cleanly.
- Documentation & onboarding: added 5-minute researcher quick start, multi-agent onboarding guide, troubleshooting & recovery guide (incorporating live GitHub API read-after-write and default board-workflow observations), architecture overview, and `examples/multi_agent_research_demo.py`.
- SPDX license metadata, source distribution examples/docs, build and installed-wheel checks, `v0.1.0` backward-compatibility verification, live disposable GitHub integration verification, and a manually triggered Trusted Publishing workflow.
- *(Note: `v0.2.0a1` was preserved as an unpublished historical alpha checkpoint tag prior to finalizing `0.2.0`.)*


## 0.1.0 — initial alpha
- Local SQLite task state, exact prompt revisions, structured interrupted-session handoffs, and explicit review/approval workflow.
- Status, weekly reports, JSON history, and local privacy screening.
- ResearchProof 0.1.0 bundled with its original CLI and regression tests.
- Synthetic examples, agent instructions, documentation, and CI test configuration.
