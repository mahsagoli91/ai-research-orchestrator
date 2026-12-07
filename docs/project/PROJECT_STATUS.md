# Project Status

**Updated:** 2026-12-06  
**Project:** `mahsagoli91/ai-research-orchestrator`  
**Published PyPI Version:** `0.2.0` (`0.1.0` also published, MIT)  
**Latest Release Baseline (Published):** `0.2.0` (`6b6ec3f` / tag `v0.2.0`)  
**Active Development Branch:** `validation/v0.3-live-validation` (`0.3.0.dev0` live validation, fixes & operating guide)

## Branches and Tags

| Item | State | Reference | Notes |
|---|---|---|---|
| `main` | Published `v0.2.0` + merged PRs #13, #14, #16 | `cdbe1c2` | Includes autonomous scheduler, independent Codex audit fixes, reservations, recovery, token efficiency & Issue #8 gate; tag `v0.2.0` -> `6b6ec3f` |
| `validation/v0.3-live-validation` | Active live validation, fixes & docs PR -> `main` | PR -> `main` | Validates live `claude` + `codex` (`gpt-6.2-astra` `xhigh` math eval, `v0.2.0` migration, 4A–4D multi-agent runs), fixes Claude cache token accounting & reservation/reset early wake, and adds operating guide + validation report |
| `v0.2.0a1` tag | Preserved unpublished checkpoint | `8df3c2a` -> `ce85651` | Historical alpha checkpoint; never published to PyPI |
| `v0.2.0` tag & PyPI release | **Published on PyPI** | `38a92cd` -> `6b6ec3f` | Published via Trusted Publishing from `main` |

## Verified Checks (`0.3.0.dev0` + `v0.2.0` Baseline)

- **`v0.2.0` Release Baseline (Preserved):** `126/126` unit tests, disposable live GitHub Issues/Projects V2 verification, 7/7 hosted CI (`47689606120`), clean-room packaging (`twine check --strict`, SHA-256 `6229d7a...` wheel).
- **`0.3.0.dev0` Autonomous Execution Suite:** All unit/adapter/scheduler tests pass (including 16 Section-14 failure modes, `faulthandler` hang-freedom checks, regression guards for futile cooldown waits & frozen clocks, and `v0.1.0` SQLite backward compatibility).
- **Synthetic Cross-Border Nursing Pilot (`examples/nursing_pilot_demo.py`):** Completed 4-task DAG (`NURS-LIT`, `NURS-MODEL`, `NURS-POLICY`, `NURS-SIM`) with simulated usage-limit failover, parallel Git worktrees, cross-provider review, ResearchProof audit, and `$0.00` additional spend.
- **Bounded Live Multi-Agent & Migration Validation (`claude` + `codex` `gpt-6.2-astra`):** `agents doctor` verified local subscription auth with zero PII leaks; live `codex` (`gpt-6.2-astra` `xhigh`) passed math derivation & proof verification (`2/2`); isolated `v0.2.0` -> `v0.3.0.dev0` upgrade preserved `PRAGMA user_version=1`, history rows, and `claims.json` SHA-256; live `4A`–`4D` suite (`VAL-1`..`VAL-SUP`) verified delegated acceptance, `approve --proof-ledger`, manual reservations + crash recovery, `session_reused=1` (44.0% prompt-char compaction), and live AI supervisor triage at `$0.00` extra spend. See [validation-v0.3-live.md](../validation-v0.3-live.md) and [operating-guide.md](../operating-guide.md).

## Explicit Publication Boundaries

1. **`v0.2.0`:** Published on PyPI and preserved intact (`6b6ec3faf98c8cee97babce117a8d3ddf456b177`, tag `v0.2.0`); `v0.2.0a1` remains the unpublished historical alpha checkpoint.
2. **`0.3.0.dev0`:** Development branch/PR only; do NOT create a `v0.3.0` release tag or publish to PyPI until maintainer review confirms.
