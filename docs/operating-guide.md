# Practical Operating Guide — Unattended Multi-Agent Research (`v0.3.0.dev0`)

This guide gives exact commands and operational safeguards for safely starting, monitoring, pausing, and resuming unattended overnight research workflows with **0 additional API spend** (`--subscription-only`).

> [!IMPORTANT]
> **Subscription-Only & Server-Side Overages:** `--subscription-only` (default) enforces `allow_paid_fallback=False` and `max_additional_spend_usd=0.0`, failing closed if API/cloud billing environment variables (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, etc.) are set. However, local CLIs (`claude auth status`, `codex login status`) cannot inspect web-portal **extra-usage / Usage Credits** toggles. Disable server-side extra credits in your Claude/OpenAI account settings if strict `$0.00` billing caps are required.

---

## 1. Pre-Run Preflight Checklist

Run from the repository or research workspace directory (replace `./my-research` with your workspace path):

```sh
# 1. Clear any conflicting API/cloud billing env vars in your shell before unattended runs
unset ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN CLAUDE_CODE_USE_BEDROCK CLAUDE_CODE_USE_VERTEX
unset OPENAI_API_KEY CODEX_API_KEY GEMINI_API_KEY GOOGLE_API_KEY GOOGLE_CLOUD_PROJECT

# 2. Inspect agent binaries, subscription auth status, and billing uncertainties
research --root ./my-research agents doctor --format json

# 3. Inspect configured agents, quota groups, and capabilities
research --root ./my-research agents list
```

**Expected healthy defaults on macOS/Linux:**
- `claude` and `codex` enabled (`subscription_only` registry defaults); `gemini` and `antigravity` disabled by default unless locally installed with verified non-credit billing config.
- `agents doctor` redacts email addresses, organization IDs, credentials, and home paths before persisting or printing output.

---

## 2. Safely Migrating an Existing `v0.2.0` Workspace

`v0.3.0.dev0` uses additive schema migration while keeping `PRAGMA user_version = 1` intact (`v0.2.0` history remains readable):

```sh
# 1. Back up your workspace first (git clone/cp -R or archive outside Git)
cp -a ./my-research ./my-research-backup-v020

# 2. Verify historical tasks, prompts, handoffs, reviews, and GitHub mappings cleanly
research --root ./my-research status
research --root ./my-research history <TASK_ID>

# 3. Verify any existing ResearchProof ledger (note: `proof` must be the FIRST subcommand)
(cd ./my-research && research proof audit claims.json --require-human)
```

> [!NOTE]
> **CLI Subcommand Rule for `proof`:** Unlike other subcommands, `research proof ...` forwards directly to the bundled `researchproof` CLI only when `proof` is `argv[0]`. Do **not** pass `--root <dir> proof ...`; instead `cd` into the workspace (or pass the path to `claims.json`) and start the invocation with `research proof ...`.

---

## 3. Agent & Task Configuration

### Explicit Opt-In for Codex Math Reasoning (`gpt-6.2-astra`)

Generic Codex configs withhold `advanced_mathematical_reasoning` by default. If your Codex installation defaults to an audited frontier model such as `gpt-6.2-astra` with `xhigh` reasoning (empirically validated in [validation-v0.3-live.md](validation-v0.3-live.md)), opt it in explicitly and conserve scarce math capacity on routine work:

```sh
# Opt Codex + gpt-6.2-astra into advanced math routing and independent verification
research --root ./my-research agents configure codex \
  --model gpt-6.2-astra \
  --capabilities code_edit,research_synthesis,literature_analysis,verification,supervision,advanced_mathematical_reasoning

# Configure a high-rigor derivation task (waits for capable math capacity rather than degrading)
research --root ./my-research task configure MATH-1 \
  --priority 90 \
  --type advanced_mathematical_reasoning \
  --require-capabilities advanced_mathematical_reasoning \
  --fallback-policy wait_for_capable \
  --delegated-acceptance human_approved_only

# Configure downstream dependent work
research --root ./my-research task depend PAPER-2 --on MATH-1
```

### Non-Interactive Permission Behavior

- **Claude Code (`--permission-mode acceptEdits --permission-prompts none`):** Can read, write, and edit workspace files cleanly inside Git worktrees without blocking on interactive prompts, while unapproved `Bash` commands are **blocked fail-closed** by the permission boundary. Write task prompts for non-interactive runs to modify files/data directly via file tools, or rely on independent verification (e.g., Codex read-only checks) rather than expecting Claude to spawn unapproved interactive shells.
- **OpenAI Codex (`-s workspace-write` implementer / `-s read-only` reviewer):** Executes bounded read-only checks (including `python3 -c` test snippets on committed worktree files) during verification inside `-s read-only`.

---

## 4. Starting an Unattended Overnight Run

Always dry-run first to inspect dependency readiness, agent selection, and preflights with zero side effects:

```sh
research --root ./my-research queue
research --root ./my-research run --dry-run
```

Start a bounded run on macOS wrapped with `caffeinate -is` (keeps system awake only while `research run` runs; `--max-hours` or `--until` guarantees bounded termination):

```sh
caffeinate -is research --root ./my-research run \
  --subscription-only \
  --agents claude,codex \
  --conserve-math-capacity \
  --max-hours 8 \
  --until 08:00 \
  --attempt-timeout 1800 \
  --isolation worktree \
  --integration branch-only \
  --format json
```

Useful flags:
- `--conserve-math-capacity`: Prefers agents without `advanced_mathematical_reasoning` on routine non-math tasks.
- `--isolation worktree --integration branch-only`: Keeps `main` untouched while writing task branches `aro/<task_id>`. Use `--integration fast-forward` only when sequential tasks must inherit each other's committed files on the primary branch.
- `--max-cycles N`: Useful for bounded smoke runs (`1`-`3` cycles). Note that if all pending work is waiting on a timed cooldown/reservation during multi-cycle runs, the scheduler waits up to `--attempt-timeout` / backoff bounds unless interrupted or stopped.

---

## 5. Monitoring Live Progress

Run these read-only inspection commands from another terminal while an overnight run is active:

```sh
# Active run status, leases, control state, and quota cooldowns
research --root ./my-research run-status --format json

# Ready / blocked DAG queue and planned agent choices
research --root ./my-research queue

# Autonomous scheduler, AI-supervisor, and human-escalation decisions
research --root ./my-research decisions list

# Morning / live summary report (hours/minutes elapsed, switches, tokens, spend=$0.00)
research --root ./my-research overnight-report
```

---

## 6. Manual Reservations, Quota Resets, Pausing, and Resuming

Reserve an agent or shared quota group whenever you use Claude Code or Codex interactively so unattended loops skip it:

```sh
# Reserve Claude for a 45-minute interactive IDE session
research --root ./my-research agents reserve claude --minutes 45 --reason "Interactive paper editing"

# List active manual reservations
research --root ./my-research agents reservations

# Release early (a waiting scheduler wakes up automatically within ~1 second)
research --root ./my-research agents release claude

# Inspect or manually clear tracked quota cooldowns (also wakes a waiting scheduler within ~1s)
research --root ./my-research agents capacity
research --root ./my-research agents capacity --reset anthropic-claude-subscription
```

Gracefully pause, resume, or stop a running scheduler:

```sh
# Pause after the current active attempt finishes
research --root ./my-research pause --reason "Inspecting interim results"

# Resume after pausing or stopping
research --root ./my-research resume-run

# Cancel active worker subprocesses and exit cleanly (re-run `resume-run` before next `run`)
research --root ./my-research stop --reason "Stopping overnight batch early"
```

After any interruption (`stop`, machine reboot, or CLI crash), simply run `research --root ./my-research resume-run` and start `research run ...` again: `recover_stale_state` automatically converts stale worker leases into `crash_recovery` checkpoints and resumes preserved worktree commits/sessions.

---

## 7. Independent Review, Delegated Acceptance, and Human Approval

`delegated_accepted` allows non-critical downstream DAG tasks to continue unattended overnight after an independent AI review `pass`, but **human researcher sign-off (`research approve`) is never executed automatically**.

In the morning:

```sh
# 1. Inspect branches, changed files, and AI review notes
research --root ./my-research overnight-report
research --root ./my-research history <TASK_ID>

# 2. Record human claim verification in ResearchProof (`proof` must be first argument)
(cd ./my-research && research proof record claims.json <CLAIM_ID> \
  --reviewer <your-name> --kind human --decision pass \
  --note "Checked script outputs and equations")

# 3. Record authoritative researcher approval enforced against the proof ledger
research --root ./my-research approve <TASK_ID> \
  --researcher <your-name> \
  --handoff-id <HANDOFF_ID> \
  --proof-ledger ./my-research/claims.json \
  --require-human-proof \
  --note "Verified deliverables and ResearchProof ledger"
```
