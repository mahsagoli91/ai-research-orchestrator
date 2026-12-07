# Task Tracker

## Completed (`v0.1.0` & `v0.2.0` Preserved History)
- [x] `v0.1.0` core workflow, ResearchProof, and `privacy-scan` published (`995cb35`).
- [x] `v0.2.0` GitHub status sync, audit A01–A13 (PR #6), onboarding docs (PR #11), live disposable GitHub verification (PR #5), `0.2.0` PyPI release (`6b6ec3f` / `v0.2.0`), and autonomous scheduler PR #13 (`1636622`).

## Completed (`v0.3.0.dev0` Milestones A–G)
- [x] Milestone A: Provider compatibility matrix ([docs/provider-compatibility.md](../provider-compatibility.md)).
- [x] Milestone B–C: Adapters (`claude`, `codex`, disabled-by-default `antigravity`/`gemini`, `simulated`), subscription-only policy, redaction, shared quota cooldowns, and failover.
- [x] Milestone D–E: Dependency DAG, priorities, leases/heartbeats, crash recovery, machine-vs-AI checkpoints, Git worktree isolation, conflict detection, independent review loop, `overnight-report`, and CLI subcommands.
- [x] Hang root-cause investigation & fix: eliminated futile cooldown waiting on review-blocked tasks, added interruptible waiting + frozen-clock guard, scoped failure tracking to active prompt revision, and bounded all test clocks/cycles.
- [x] Milestone F: Synthetic cross-border nursing workforce pilot (`examples/nursing_pilot_demo.py`).
- [x] Bounded live `claude` + `codex` subscription smoke test (`$0.00` extra spend, zero PII leaks).
- [x] Milestone G docs, independent readiness audit ([docs/audit-v0.3-readiness.md](../audit-v0.3-readiness.md)), privacy scan, packaging check, and PR CI verification.

## Completed (`0.3.0.dev0` Capability Routing, AI Supervision & Independent Codex Audit)
- [x] Strict minimum capability requirements across `implement`, `review`, and `supervise`, `fallback_policy`, and math waiting/resumption across windows & restarts.
- [x] Explicit three-state delegated acceptance (`ai_reviewed`, `delegated_accepted`, `human_approved`), bounded AI supervisor (`supervision.py`), and `decisions` registry + CLI (`research decisions list|record`).
- [x] Local Gemini & Antigravity CLI/billing verification (kept disabled by default; documented in `docs/provider-compatibility.md`).
- [x] Independent read-only OpenAI Codex technical audit (`docs/audit-v0.3-independent-codex.md`) with all 11 findings remediated and tested (merged in PR #14 `b4963c9`).

## Completed (`0.3.0.dev0` Reservations, Quota Recovery, Token Efficiency & Issue #8)
- [x] Manual agent & quota-group reservations (`agent_reservations` table, `research agents reserve|release|reservations`, timed waiting & auto-expiry).
- [x] Automatic quota/auth recovery (`auth_required` zero-token preflight recovery, `recovery_count`, `last_recovered_at`, `agents capacity --reset`).
- [x] Token-efficient orchestration (compact session resume delta prompts, O(1) rework history stripping, bounded `machine_evidence`, `--conserve-math-capacity`, deterministic zero-token ResearchProof failure precheck, reported token telemetry).
- [x] Optional `--proof-ledger` / `--require-human-proof` gate on `research approve` (Issue #8).

## Completed (`v0.3.0.dev0` Live Validation & Operating Docs)
- [x] Live provider/billing preflight, Codex `gpt-6.2-astra` (`xhigh`) math/verification evaluation, isolated `v0.2.0` migration validation, and live multi-agent scenarios (`4A`–`4D`, `$0.00` extra spend).
- [x] Fixed live defects: Anthropic `cache_creation_input_tokens` + `cache_read_input_tokens` accounting in `adapters.py`, and TOCTOU-safe early wake on reservation release / quota reset in `scheduler.py`.
- [x] Published [docs/operating-guide.md](../operating-guide.md) and [docs/validation-v0.3-live.md](../validation-v0.3-live.md).

## Left to Contributors / External PRs
- [ ] Issue #7 (`research doctor`) and Issue #9 / PR #15 (reproducible computational experiment example): intentionally left to external contributors per maintainer instruction.

## Pending Owner Actions (Publication Boundaries Preserved)
- [ ] (`v0.3.0` release): Not requested yet; review `0.3.0.dev0` before tagging or publishing any `0.3.x` release to PyPI.
