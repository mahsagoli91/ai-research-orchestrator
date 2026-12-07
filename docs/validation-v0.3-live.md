# Live Validation Report — `v0.3.0.dev0`

**Date:** 2026-12-06  
**Branch:** `validation/v0.3-live-validation`  
**Billing Policy:** `--subscription-only` (`$0.00` additional API spend verified across every live attempt)

This report documents end-to-end validation of `v0.3.0.dev0` against real installed CLIs, clearly separating **live provider execution results** from **deterministic / simulated measurements**.

---

## Summary Verdict

| Validation Scope | Execution Mode | Result | Key Takeaway |
|---|---|---|---|
| **1. CLI Availability, Auth & Billing Guards** | **Live** (`agents doctor` / preflight) | **PASSED** | `claude 2.1.326` (Pro) & `codex-cli 0.172.0` (ChatGPT) verified; API env keys & unverified `gemini`/`agy` fail closed |
| **2. Codex `gpt-6.2-astra` (`xhigh`) Math Eval** | **Live** (`codex` CLI) | **PASSED** (`2/2`) | Empirically qualifies when explicitly configured via `agents configure`; default stays conservative |
| **3. `v0.2.0` -> `v0.3.0.dev0` Workspace Upgrade** | **Live CLI** (isolated `/tmp` copy) | **PASSED** | `PRAGMA user_version=1`, row-for-row SQLite history, `claims.json` SHA-256, and backward `v0.2.0` reads preserved |
| **4A. Implement + Review + Proof Gate (`VAL-1`)** | **Live** (`claude` + `codex`) | **PASSED** | `claude` implemented (`12.64s`), `codex` reviewed read-only (`31.69s`, `pass`), `approve --proof-ledger` gated fail-closed |
| **4B. Manual Reservation & Crash Recovery (`VAL-2`)** | **Live** (`claude` + `codex`) | **PASSED** | Reservation routed implement to `codex` (`28.86s`), recovered real `interrupted_crash` attempt, `claude` reviewed (`23.64s`, `pass`) after release |
| **4C. Partial Checkpoint & Session Resume (`VAL-3`)** | **Live** (`claude` + `codex`) | **PASSED** | `claude` paused partial (`8.24s`), resumed same `session_id` (`session_reused=1`, `9.33s`), `codex` verified (`26.32s`, `pass`) |
| **4D. AI Supervisor Triage (`VAL-SUP`)** | **Live** (`codex` supervise + implement) | **PASSED** | `codex` supervised inconclusive review (`17.77s`), emitted `queue_rework` with statistical rationale, executed rev 2 (`38.05s`) |
| **5. Token Efficiency & Prompt Compaction** | **Mixed** (Live + Deterministic) | **VERIFIED** | Live `prompt_chars` dropped **44.0%** (`2,434 -> 1,363`) on `--resume`; provider context caching still dominates `input_tokens` |

Two live defects uncovered during validation were fixed and covered by unit regressions (plus 2 operational findings documented in [operating-guide.md](operating-guide.md)).

---

## 1. Live Provider Preflight & Billing Safeguards (Live)

All four provider adapters were checked live on macOS with all nine conflicting billing environment variables unset (`$0.00` tokens consumed):

- **`claude` (`2.1.326 (Claude Code)`):** `claude.ai` subscription (`pro`), supports `--model`, `--effort`, `--resume`, `--permission-mode`, `--disallowedTools`, `--tools`. Setting `ANTHROPIC_API_KEY` fails preflight cleanly (`eligible=False`, `billing_mode='api_metered'`). Dual-key guard verified: even with `--allow-paid --max-additional-spend 5.0`, execution refuses while registry `billing_mode == 'subscription_only'`.
- **`codex` (`codex-cli 0.172.0`):** ChatGPT login verified; `~/.codex/config.toml` sets `model = "gpt-6.2-astra"` and `model_reasoning_effort = "xhigh"` (`models_cache.json` includes `gpt-6.2-astra` with reasoning levels `['low', 'medium', 'high', 'xhigh', 'max', 'ultra']`, context `272000`). Setting `OPENAI_API_KEY` fails preflight (`eligible=False`, `billing_mode='api_metered'`).
- **`gemini` / `antigravity` (`agy`):** Both binaries `NOT_FOUND`; `~/.gemini/config/config.json` lacks explicit `useAiCredits=false`/`useG1Credits=false`. Both remain disabled by default (`eligible=False`, `billing_mode='unknown'`).

*Account caveat (live boundary):* Neither `claude auth status` nor `codex login status` inspects server-side web extra-usage toggles; users must disable overage credits in vendor billing portals.

---

## 2. Codex `gpt-6.2-astra` (`xhigh`) Mathematical Qualification (Live)

Bounded live checks ran via `codex` subprocess under subscription auth:

| Check | Outcome | Duration | Reported Input Tokens (Cached Subset) | Reported Output Tokens (Reasoning) | Result Summary |
|---|---|---:|---:|---:|---|
| **Task 2A:** Derive/counterexample $\int_0^\infty f(x)\,dx < \infty \not\Rightarrow f(x)\to 0$, plus uniform continuity proof | `success` (exit 0) | `23.13s` | `19,519` (`8,448` cached) | `506` (`132` reasoning) | Constructed continuous positive $f(x)=e^{-x}+\sum_{n=1}^\infty(1-2^n|x-n|)_+$ ($\int_0^\infty f=2$, $f(n)=1+e^{-n}$) and valid contradiction proof |
| **Task 2B:** Read-only independent review of flawed Dominated Convergence proof ($\int_0^\infty e^{-nx}\sin x\,dx$) | `success` (exit 0) | `18.80s` | `19,635` (`15,104` cached) | `404` (`63` reasoning) | Verdict **`fail`**: identified exact integral $(1-e^{-n})/2 \to 1/2$ and lack of common integrable bound |

**Qualification Finding:** `gpt-6.2-astra` (`xhigh`) qualifies empirically for both mathematical derivation and independent proof verification when opted in explicitly via `research agents configure codex --model gpt-6.2-astra --capabilities ...,advanced_mathematical_reasoning`. `DEFAULT_CAPABILITIES["codex"]` stays conservative without `advanced_mathematical_reasoning` so older/unpinned Codex models are never silently trusted with strict math tasks.

---

## 3. Isolated `v0.2.0` -> `v0.3.0.dev0` Workspace Migration (Live CLI)

An exact `v0.2.0` snapshot (`git archive v0.2.0`) was initialized in an isolated temp workspace with historical records (`HIST-1` `approved` across 2 prompts / 2 handoffs / 1 review / 9 events, `HIST-2` `waiting` with `blocker` and `resume_at`, a `github_issues` row, and `ResearchProof` `claims.json` with `C-V2` `human` `pass`), then upgraded and operated with `v0.3.0.dev0` CLI (`status`, `history`, `task create MIG-3`, `task depend MIG-3 --on HIST-1`, `queue`, `run --dry-run`, `research proof audit --require-human`):

- `PRAGMA user_version` remained `1`.
- All pre-existing `v0.2.0` rows in `tasks`, `prompts`, `handoffs`, `reviews`, `events`, and `github_issues` matched row-for-row.
- `claims.json` SHA-256 fingerprint stayed identical (`all_current_pass: True`).
- `v0.3.0.dev0` queued `['HIST-2', 'MIG-3']`.
- Reading `HIST-1` afterward via the `v0.2.0` CLI returned byte-identical JSON.

---

## 4. Bounded Live Multi-Agent Suite (`4A`–`4D`, Live Subprocesses)

Executed in an isolated temporary Git repository with `research run --subscription-only` (`$0.00` additional spend verified across all 10 recorded `execution_attempts`):

| Task / Scenario | Role | Agent | Status / Outcome | Duration (s) | Reused | Prompt / Out Chars | Reported In / Out Tokens | Notes |
|---|---|---|---|---:|---:|---:|---:|---|
| `VAL-1` (4A) | `implement` | `claude` | `succeeded` / `success` | `12.64` | `0` | `1,165` / `979` | `107,283` / `1,073` | Wrote `calc.py` & `summary.csv` on `aro/VAL-1` |
| `VAL-1` (4A) | `review` | `codex` | `succeeded` / `review_pass` | `31.69` | `0` | `2,950` / `381` | `83,323` / `758` | Executed read-only Python assertions -> `delegated_accepted`; `approve --proof-ledger` failed closed before human proof, then passed |
| `VAL-2` (4B) | `implement` | `codex` | `succeeded` / `success` | `28.86` | `0` | `928` / `433` | `102,601` / `538` | `claude` skipped due to active manual reservation; wrote `stats_util.py` |
| `VAL-2` (4B) | `review` | `claude` | `failed` / `interrupted_crash` | `0.00` | `0` | `2,788` / `0` | `-` / `-` | Interrupted mid-run; cleanly reconciled into `crash_recovery` checkpoint `d61f7790c0c9` |
| `VAL-2` (4B) | `review` | `claude` | `succeeded` / `review_pass` | `23.64` | `0` | `2,544` / `2,675` | `85,150` / `1,779` | Ran after `agents release claude`; tested 2,000 random lists vs `statistics.median` -> `delegated_accepted` |
| `VAL-3` (4C Pass 1) | `implement` | `claude` | `partial` / `partial` | `8.24` | `0` | `1,241` / `695` | `78,486` / `560` | Created `stage1.txt`; emitted partial checkpoint `25bf5aeff46a` with `session_id` |
| `VAL-3` (4C Pass 2) | `implement` | `claude` | `succeeded` / `success` | `9.33` | **`1`** | `1,363` / `797` | `110,176` / `700` | Resumed active session (`--resume`), created `stage2.txt`, preserved `ready_for_review: true` |
| `VAL-3` (4C) | `review` | `codex` | `succeeded` / `review_pass` | `26.32` | `0` | `3,107` / `360` | `82,841` / `383` | Verified `stage1.txt` & `stage2.txt` byte-for-byte -> `delegated_accepted` |
| `VAL-SUP` (4D) | `supervise` | `codex` | `succeeded` / `supervise_queue_rework` | `17.77` | `0` | `2,186` / `382` | `40,654` / `229` | Triaged seeded `inconclusive` review; recorded `supervisor_ai` decision `30df7c69c16d` (`queue_rework`, explained $n-1$ degrees of freedom) |
| `VAL-SUP` (4D) | `implement` | `codex` | `succeeded` / `success` | `38.05` | `0` | `1,101` / `490` | `102,489` / `925` | Executed supervisor-queued revision 2 cleanly on `aro/VAL-SUP` |

---

## 5. Token Efficiency Analysis (Live vs. Deterministic)

| Metric / Mechanism | Basis | Measured Result | Honest Interpretation |
|---|---|---|---|
| **Compact session resume prompt (`compact_session_resume=True` vs `False` on `VAL-3`)** | Live `VAL-3` checkpoint (`build_continuation_prompt`) | **`2,434 -> 1,363` chars** (`-1,071` chars, **44.0% reduction**) | Removes redundant full spec/checkpoint dumps when resuming same-agent `session_id` |
| **Claude reported `input_tokens` across Pass 1 -> Pass 2 (`session_reused=1`)** | Live `claude` telemetry | `78,486` (`reused=0`) -> `110,176` (`reused=1`) | Even with a compact 1,363-char delta prompt, Anthropic CLI `--resume` reads/caches the entire active conversation history; prompt compaction saves orchestrator payload size rather than erasing session context |
| **Multi-cycle rework stripping (`strip_rework_history`)** | Deterministic (3-cycle rework on `VAL-3` spec) | **`798 -> 632` chars** (`-166` chars, **20.8% reduction**) | Keeps prompt size O(1) across repeated review cycles instead of compounding prior rework blocks |
| **Deterministic ResearchProof pre-check** | Simulated (`tests/test_scheduler.py::test_31`) | **`0` AI review calls** (`precheck_skips >= 1`) | Rejects missing/stale/failing evidence ledgers locally before spending any verification tokens |

---

## 6. Defects Discovered Live & Fixed During Validation

1. **Claude Input-Token Undercounting (`src/research_orchestrator/adapters.py`):**  
   Diagnostic live run (`task-1281`) revealed Claude Code's `result.usage` reports uncached `input_tokens` (`8`, `6`) separately from `cache_creation_input_tokens` (`18,136`, `1,847`) and `cache_read_input_tokens` (`88,085`, `55,648`), whereas OpenAI Codex's `turn.completed.usage.input_tokens` already includes `cached_input_tokens`. Added `_usage_input_tokens()` so total Claude input tokens are summed accurately (`8 + 18,136 + 88,085 = 106,229`) without double-counting Codex `cached_input_tokens`; verified by unit test in `tests/test_adapters.py` and live `VAL-1`–`VAL-3` telemetry.
2. **Delayed Wake After Manual Reservation Release / Quota Reset (`src/research_orchestrator/scheduler.py`):**  
   During `4B`, a timed manual reservation put the multi-cycle scheduler into `_wait_for_capacity` without detecting subsequent `agents release` or `agents capacity --reset` calls until the full sleep elapsed, and a snapshot taken inside `_wait_for_capacity` could miss releases committed during `_refresh_agent_pool()`. Added `_capacity_wake_snapshot(cur_dt)` (using injected clock `now_dt=at_dt` so simulated clocks never expire against wall-clock time) captured before `_refresh_agent_pool()` and re-checked inside `_wait_for_capacity`; verified by `test_32_early_wake_on_reservation_release_and_capacity_reset`.
3. **Operational Notes Documented:**  
   - Under `--permission-mode acceptEdits --permission-prompts none`, Claude edits worktree files cleanly while blocking unapproved `Bash` commands fail-closed (avoid asking non-interactive Claude tasks to run shell commands).
   - `research proof ...` inspects `argv[0] == "proof"`, so it must be run from the workspace without a preceding `--root` argument. See [operating-guide.md](operating-guide.md).
