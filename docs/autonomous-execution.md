# Autonomous Capacity-Aware Multi-Agent Execution (`v0.3.0.dev0`)

`ai-research-orchestrator` coordinates unattended research and software engineering runs across locally installed coding-agent CLIs (`claude`, `codex`, and guarded opt-in adapters) without requiring any external cloud scheduler or third-party runtime dependencies.

> [!IMPORTANT]
> **Subscription-Only Default:** Autonomous execution enforces `subscription_only=True` and `max_additional_spend_usd=0.0` by default. It refuses execution if conflicting API/cloud billing environment variables are detected or if subscription billing cannot be verified with sufficient confidence.

---

## 1. Quick Start for Unattended Runs

```sh
# 1. Inspect installed agent binaries, auth preflight, and shared quota groups
research --root ./my-research agents doctor

# 2. Configure task priorities, strict capabilities, fallback/delegation policies, and DAGs (optional)
research --root ./my-research task configure MATH-1 --priority 85 --type advanced_mathematical_reasoning --required-caps advanced_mathematical_reasoning --fallback wait_for_capable --delegated-acceptance human_approved_only
research --root ./my-research task configure MODEL-2 --priority 80 --type mathematical_analysis --prefer-agents claude,codex --depend-on MATH-1

# 3. Inspect ready work, preflight gates, and planned assignments (zero side effects)
research --root ./my-research run --dry-run

# 4. Run unattended overnight (e.g., max 8 hours or until 08:00 local time)
caffeinate -i research --root ./my-research run --max-hours 8 --until 08:00 --subscription-only

# 5. Review the morning report and approve independently verified deliverables
research --root ./my-research overnight-report
research --root ./my-research approve LIT-1 --researcher <name> --handoff-id <id> --note "Checked derivations"
```

---

## 2. Keeping macOS Awake Safely (`caffeinate`)

On macOS laptops and desktops, system idle sleep suspends background subprocesses and network connections even while wall-clock deadlines keep advancing:

- Wrap bounded unattended runs with macOS's built-in `caffeinate -i` utility so the system stays awake while the `research run` process is active, and resumes normal sleep policies automatically once `research run` finishes or hits `--max-hours` / `--until`:
  ```sh
  caffeinate -is research --root ./my-research run --max-hours 8 --until 08:00 --subscription-only
  ```
- Avoid disabling OS sleep globally (`pmset`) so you cannot accidentally leave the machine awake indefinitely after a run stops or encounters `waiting_capacity`.
- Use `--max-hours` or `--until HH:MM` on every unattended invocation so the execution window terminates deterministically.

---

## 3. Subscription-Only Safeguards & Provider Caveats

See [the Provider Compatibility Matrix](provider-compatibility.md) for the full 16-dimension analysis of **Claude Code**, **OpenAI Codex**, **Google Antigravity (`agy`)**, and **Gemini CLI**.

Key enforcement rules:

1. **Conflicting environment variable & dual-key paid opt-in rejection:** Before invoking an agent under `--subscription-only`, preflight checks ensure provider API/cloud variables (`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `CLAUDE_CODE_USE_BEDROCK`, `CLAUDE_CODE_USE_VERTEX`, `OPENAI_API_KEY`, `CODEX_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `GOOGLE_CLOUD_PROJECT`, etc.) are unset. Even under `--allow-paid <cap>`, an agent whose registry entry sets `billing_mode="subscription_only"` or `spend_cap_usd=0.0` is refused fail-closed.
2. **Forbidden flags & stdin prompts:** The scheduler never passes `claude --bare` (which drops OAuth subscription auth), `--dangerously-skip-permissions`, or `codex --dangerously-bypass-approvals-and-sandbox`. All adapters pass prompts via `stdin` (never argv).
3. **Server-side overage warning (Important):** Local CLIs (`claude auth status`, `codex login status`) cannot inspect whether server-side **extra-usage / Usage Credits** are toggled on in your web billing portal. Ensure server-side extra credits are disabled in your Claude/OpenAI billing settings before running unattended loops if zero overage billing is mandatory.
4. **Disabled-by-default providers:** `antigravity` (`agy`) and `gemini` ship disabled (`enabled=0`) because their local binaries are absent and safe `useAiCredits: false` / subscription billing preflights cannot be verified locally; do not enable them without verified subscription-only billing guarantees.
5. **Privacy redaction:** `claude auth status` outputs personal account metadata and local home directories. All account identifiers, emails, org IDs, tokens, multiline PEM private key bodies, JSON-quoted secret fields, and local user paths are stripped before persisting logs or diagnostics.

---

## 3.5 Strict Capabilities, Delegated Acceptance & AI Supervision

- **Strict Role Capability Eligibility:** Tasks enforce minimum required capabilities across `implement`, `review`, and `supervise` roles (e.g., `advanced_mathematical_reasoning` tasks default to requiring `advanced_mathematical_reasoning`, verified for `claude` and withheld from `codex` by default). Under `fallback_policy=wait_for_capable`, tasks wait automatically across cooldown windows and scheduler restarts—with preserved checkpoints—rather than degrading to an insufficiently capable agent.
- **Three-State Verification & Delegated Acceptance:** Downstream DAG dependencies and morning reports explicitly distinguish:
  1. **AI-reviewed** (`review` verdict `pass` by an independent verifier),
  2. **Delegated-accepted** (automatically eligible under `ai_reviewed_delegated` when unblocked by `human_only` policies so downstream dependent tasks proceed unattended), and
  3. **Human-approved** (`research approve`, strictly reserved for researchers and required for `human_approved_only` tasks).
- **Bounded AI Supervisor & Decision Registry:** Routine inconclusive-review triage or high-rigor delegated-acceptance checks invoke a read-only third-party AI supervisor (`supervision.py`, bounded by `--max-supervision-decisions`) and record structured rationales in the `decisions` table (`research decisions list|record`). Human-only triggers (Git conflicts, safety/billing ambiguity, exhausted budgets, `human_only` policies) escalate immediately with `needs_human_decision=1`.
- **Manual Agent Reservations & Automatic Recovery:** Reserve an agent or quota group manually for interactive sessions (`research agents reserve <target> --minutes N`), release anytime (`research agents release <target>`), or reset tracked recovery state (`research agents capacity --reset <qg>`). Expired cooldowns recover automatically with telemetry (`recovery_count`, `last_recovered_at`), and `auth_required` groups recover automatically without AI token spend once preflight succeeds again.
- **Token-Efficient Orchestration:** Same-agent session resumption uses compact delta prompts (`compact_session_resume=True`), large `machine_evidence` objects and prompt bodies are bounded (`--max-prompt-chars`), multi-cycle rework strips prior rework blocks to remain O(1), `--conserve-math-capacity` preserves math-capable capacity on non-math tasks, and deterministic ResearchProof failure/missing-evidence pre-checks short-circuit before invoking AI reviewers.

---

## 4. Failover, Checkpoints, and Crash Recovery

- **Shared Quota Groups:** Usage limits place the provider's entire shared `quota_group` (e.g., `anthropic-claude-subscription` or `openai-chatgpt-subscription`) into cooldown using documented reset timestamps when parseable, or bounded exponential backoff otherwise.
- **Work Preservation & Transfer:** Partial committed and uncommitted files in a task's Git worktree (plus `.research/snapshots/<task>-<attempt>.patch`) are preserved and referenced cleanly in the continuation prompt sent to the fallback agent.
- **Machine-Observed vs. AI-Reported Evidence:** Every checkpoint stores Git file lists/commits/hashes under `machine_evidence` separately from optional `ai_report` JSON (`<<<ARO_CHECKPOINT_JSON>>>...`). Malformed checkpoints are rejected (`valid=0`) and never promote a task to `review`.
- **Stale Lease & Crash Recovery:** Each active worker maintains a lease in `task_leases` with periodic heartbeats. On startup, the scheduler reconciles expired leases or dead worker PIDs conservatively into a `crash_recovery` checkpoint without launching duplicate conflicting runs.

---

## 5. Parallel Worktree Isolation & Independent Verification

- **Git Worktree Isolation (default):** When running in a Git repository (`--isolation worktree`), each task executes in `.research/worktrees/<task_id>` on branch `aro/<task_id>`. Primary branches remain untouched under the default `--integration branch-only` policy.
- **Conflict Safety:** Before finalizing a review handoff, the scheduler checks peer task branches and target-branch mergeability (`git merge-tree`). Overlapping files or merge conflicts are flagged under `needs_human_decision=1` and never auto-overwritten.
- **Independent Verification Queue:** Finished implementations automatically queue a read-only verification attempt preferring a **different provider/agent** (`plan` mode for Claude, `read-only` sandbox for Codex), also auditing any present `ResearchProof` ledger (`claims.json`, `proof.json`, `*.proof.json`). Verifier `fail` results trigger a bounded rework prompt revision (`--max-review-cycles`); `inconclusive` results escalate to human review; **human `research approve` always remains required**.

---

## 6. CLI Command Reference

| Command | Purpose |
|---|---|
| `research agents list` | List configured agents, quota groups, capabilities, and enabled status |
| `research agents doctor` | Run binary availability and billing-mode preflight diagnostics |
| `research agents configure <name>` | Enable/disable an agent, set quota group, preferences, or model |
| `research agents reserve\|release\|reservations\|capacity` | Reserve agents/quota groups manually, release reservations, inspect/reset recovery state |
| `research task depend <id> --on <dep>` | Add or `--remove` a cycle-checked dependency edge |
| `research task configure <id>` | Set priority, task type, required capabilities (`implement`/`review`/`supervise`), `fallback_policy`, `delegated_acceptance_mode`, `decision_policy`, preferences, caps |
| `research decisions list\|record` | Inspect or log structured scheduler, AI-supervisor, and researcher decisions |
| `research queue` | Show dependency-ready tasks, blocked tasks, and planned agent choices |
| `research run` | Start unattended execution (`--dry-run`, `--max-hours`, `--until`, `--agents`, `--max-concurrency`, `--max-supervision-decisions`, `--conserve-math-capacity`, `--max-prompt-chars`, `--no-deterministic-prechecks`, `--isolation`, `--integration`) |
| `research run-status` | Show active run, active task leases, control state, and quota cooldowns |
| `research pause` / `resume-run` / `stop` | Pause, resume, or trigger emergency stop of a running scheduler |
| `research overnight-report` | Print concise human or `--format json` report of progress, switches, files, and spending uncertainty |

See also the [Practical Operating Guide](operating-guide.md) and [Live Validation Report](validation-v0.3-live.md).
