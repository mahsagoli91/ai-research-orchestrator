# Release-Readiness & Security Audit — Autonomous Execution (`v0.3.0.dev0`)

**Date:** 2026-12-06  
**Branch:** `feature/reservations-token-efficiency-v0.3`  
**Scope:** Capability routing, math wait/resume, delegated acceptance, AI supervisor, `decisions` registry, manual reservations, automatic quota/auth recovery, token-efficient scheduling, optional `approve --proof-ledger` gate (Issue #8), independent Codex technical audit (`docs/audit-v0.3-independent-codex.md`), security/privacy review, clean-room packaging, and backward compatibility with `v0.1.0` / `v0.2.0`.

---

## 1. Executive Assessment

The autonomous capacity-aware multi-agent scheduler, strict capability enforcement, delegated acceptance framework, AI supervisor, manual reservation controls, automatic recovery telemetry, token-efficient session/precheck optimizations, and optional `approve --proof-ledger` gate (`v0.3.0.dev0`) pass all automated unit, integration, crash-recovery, parallel worktree conflict, synthetic nursing pilot, live OpenAI Codex independent technical audit remediations (11/11 fixed), privacy screening, and backward-compatibility gates on this branch.

**Publication Boundary Status:** Prepared cleanly as `0.3.0.dev0` for branch/PR verification and maintainer review. Released PyPI versions **`0.1.0` and `0.2.0`** (`6b6ec3f`, tag `v0.2.0`) remain intact (`v0.2.0a1` preserved as an unpublished historical alpha checkpoint), and **no PyPI publication or `v0.3.0` release tag** has been created.

---

## 2. Independent Technical & Security Review Findings

### Security, Billing & Privacy Controls Verified
1. **Zero Shell Injection:** All CLI and Git invocations in `adapters.py` and `isolation.py` use explicit argument lists (`shell=False`), passing Codex prompts via `stdin` and validating `task_id` (`^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$`) before constructing worktree directories, branch names, or snapshot filenames.
2. **Symlink & Lock Safety:** `scheduler.lock` and `workspace.lock` use `os.O_NOFOLLOW` where supported, verify `stat.S_ISREG` before locking with `fcntl.flock` (POSIX) or `msvcrt.locking` (Windows), and create log/snapshot directories (`0o700`) and files (`0o600`).
3. **Credential & PII Redaction:** `redact_sensitive()` strips API keys/tokens, private keys, email addresses, org IDs, and local `/Users/<account>` / `/home/<account>` / `C:\Users\<account>` paths from adapter diagnostics, attempt logs, error summaries, and CLI output. Verified live: `research agents doctor --format json` redacted personal account metadata emitted by `claude auth status`.
4. **Subscription-Only Fail-Closed Preflight:** `ExecutionPolicy` raises `ResearchError` on any attempt to combine `subscription_only=True` with non-zero spend caps or `allow_paid_fallback=True`. Conflicting API/cloud env vars block execution cleanly; `antigravity` and `gemini` adapters default to `enabled=False`.
5. **Conservative Crash & Handoff Invariants:** Invalid `<<<ARO_CHECKPOINT_JSON>>>` blocks (including truncated non-brace JSON) are rejected (`valid=0`), empty exit-0 runs are held back (`no_progress`), conflicting parallel branch modifications escalate to `needs_human_decision=1` without overwriting peer branches, and human `research approve` is never invoked autonomously.

### Known Limitations & Server-Side Caveats
1. **Server-Side Overage Toggles:** Neither `claude auth status` nor `codex login status` exposes whether account-level extra-usage credits are enabled on vendor billing portals. Users must disable extra credits on the vendor web dashboard for strict `$0` guarantees.
2. **Windows Process-Liveness Caveat:** Cross-platform `is_pid_alive` uses `OpenProcess` on Windows and `os.kill(pid, 0)` on POSIX; expired lease TTL (`lease_ttl_seconds`) still guarantees deterministic recovery regardless of OS PID reuse.
3. **Uninstalled Local CLIs (`agy`, `gemini`):** Because neither `agy` nor `gemini` is installed locally on the test host, their subprocess command execution paths were validated against unit tests and vendor docs while remaining disabled by default in `seed_default_agents`.

---

## 3. Verification Evidence Summary

| Gate / Check | Result | Notes |
|---|---|---|
| Simulated Unit & Scenario Suite (`tests/test_adapters.py`, `tests/test_scheduler.py`, legacy `tests/test_github_sync.py`, `tests/test_orchestrator.py`, `tests/test_researchproof.py`) | **PASSED** (`172/172` tests, `0` skips) | Covers capability routing, math wait/resume, AI supervision, 3-state acceptance, manual reservations, auto quota/auth recovery, token efficiency, Issue #8 proof gate, all 11 Codex audit remediations, and `v0.1.0`/`v0.2.0` SQLite compatibility (`PRAGMA user_version=1`) |
| Live OpenAI Codex Independent Audit (`docs/audit-v0.3-independent-codex.md`) | **REMEDIATED (`11/11`)** | Verified stdin prompt delivery, dual policy/agent paid opt-in, PEM/JSON log redaction, lease-before-worktree, non-Git serialization, bounded review/supervise retries, and `not_updated_after` cooldown guard |
| Synthetic Nursing Workforce Pilot (`examples/nursing_pilot_demo.py`) | **PASSED** | 4-task DAG (`NURS-LIT`, `NURS-MATH`, `NURS-POLICY`, `NURS-SIM`), simulated `USAGE_LIMIT` failover (`claude` -> `codex`), parallel Git worktrees, cross-provider review, ResearchProof ledger audit, `$0.00` extra spend |
| Live Local CLI Preflight (`research agents doctor --format json`) | **PASSED** | Verified live `claude 2.1.326` (`claude.ai` pro subscription) & `codex-cli 0.172.0` (ChatGPT login); zero PII/email/orgId leaks |
| Bounded Live E2E Smoke Run (tmp Git repo, `--subscription-only --max-attempts 1`) | **PASSED** (`30.76s` total AI time) | Live `claude` implemented `LIVE-1` (`11.93s`) on `aro/LIVE-1`; live `codex` independently reviewed read-only (`18.83s`, verdict `pass`); `workspace_uncommitted_changes=false`, `$0.00` extra spend |
| Privacy Screening (`research privacy-scan .`) | **PASSED** (`0` findings on `87` files) | Verified clean across source, tests, examples, and documentation after redaction hardening |
| Clean-Room Packaging (`python -m build`, `twine check --strict`, isolated wheel test) | **PASSED** (`172/172` tests in `python -I`) | Verified `ai_research_orchestrator-0.3.0.dev0-py3-none-any.whl` & sdist contents; `research --version == 0.3.0.dev0` |
| Hosted CI (Ubuntu / Windows / macOS × Python 3.10 / 3.12 + package) | Executing on PR branch -> `main` | 7/7 checks required before PR merge |

For full end-to-end live provider validation (`claude`, `codex` `gpt-6.2-astra` math qualification, `v0.2.0` -> `v0.3.0.dev0` upgrade, `session_reused=1`, manual reservations, AI supervisor triage, and token telemetry) and day-to-day commands, see [validation-v0.3-live.md](validation-v0.3-live.md) and [operating-guide.md](operating-guide.md).
