# AI Research Orchestrator

[![Tests](https://github.com/mahsagoli91/ai-research-orchestrator/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/mahsagoli91/ai-research-orchestrator/actions/workflows/tests.yml) [![PyPI](https://img.shields.io/pypi/v/ai-research-orchestrator)](https://pypi.org/project/ai-research-orchestrator/) [![Python](https://img.shields.io/pypi/pyversions/ai-research-orchestrator)](https://pypi.org/project/ai-research-orchestrator/)

**Local-first coordination for research across humans and AI coding agents.**

Research projects span many sessions, tools and reviewers. When a session ends or reaches a usage limit, the next agent needs the exact task specification, current state and remaining work—not a vague chat summary. This toolkit provides a durable, versioned record of that workflow, independent of any model provider.

Version 0.2.0a1 is a development alpha. It includes a Python CLI, a transactional SQLite workspace, reusable agent instructions, an evidence review ledger (ResearchProof), and a heuristic publication privacy scanner. It does not autonomously invoke models, execute prompts, or prove mathematical claims. Optional GitHub Issues and Projects status export is available with explicit dry-run approval; see [GitHub synchronization](docs/github-sync.md).

## Install

Python 3.10+; no third-party runtime dependencies. The published v0.1.0 release was installed successfully in a fresh Mac virtual environment on December 4, 2026. For the released version, create and activate a virtual environment, then run:

```sh
python -m pip install ai-research-orchestrator==0.1.0
research --version
```

The GitHub integration described below belongs to the development version and is not in v0.1.0. To try the development code, clone the repository, switch to `feature/github-sync-v0.2` (or download that branch), and run the following in the checkout. The source checkout and source distribution both include the synthetic examples.

```sh
python -m venv .venv
# Activate the environment: source .venv/bin/activate (Unix/macOS)
# On Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install .
research --version
research --help
```

[PyPI release 0.1.0](https://pypi.org/project/ai-research-orchestrator/0.1.0/) is available; this development revision is not yet published. Building locally may require setuptools/wheel or access to obtain build dependencies. For development without installing, run `PYTHONPATH=src python -m research_orchestrator --help` on Unix/macOS (set `PYTHONPATH` appropriately on Windows).

## Five-minute example

Use the included fictional numerical research project. Run from the repository root in a shell, with the installed CLI. Create a new workspace (do not reuse the name if you already ran this example).

```sh
research --root demo-work init
research --root demo-work task create SUM-1 --title 'Check synthetic sum' --project 'Toy dataset' --objective 'Calculate 3+4+5' --acceptance 'Correct result and independent review'
research --root demo-work prompt save SUM-1 --file examples/prompt.txt --author planner
research --root demo-work task start SUM-1 --agent agent-a
research --root demo-work handoff save SUM-1 --file examples/handoff-waiting.json
research --root demo-work weekly-report
research --root demo-work resume SUM-1
research --root demo-work task start SUM-1 --agent agent-b
research --root demo-work handoff save SUM-1 --file examples/handoff-review.json
research --root demo-work resume SUM-1
```

The synthetic review handoff states that the sum is 12. **Check it yourself** before recording a decision. In a fresh demo, the review handoff has ID 2 (use the actual ID printed by `handoff save` if different). The identities below are fictional labels for demonstration, not authenticated people or independent AI reviews.

```sh
research --root demo-work verify SUM-1 --handoff-id 2 --reviewer demo-reviewer --decision pass --note 'Manually checked the fictional observations: 3+4+5=12.'
research --root demo-work approve SUM-1 --handoff-id 2 --researcher demo-researcher --note 'Accepted the synthetic exercise.'
research --root demo-work status
research --root demo-work history SUM-1
```

The task is now `approved`. This is a record of the supplied decisions, not automated mathematical validation. For an executable demonstration that creates its own temporary workspace and exercises both modules, run `python examples/demo.py` after installation.

## What the toolkit implements

| Command | Purpose |
|---|---|
| `init` | Create local `.research/state.sqlite3` and nested Git ignore file |
| `task create`, `task start` | Create a task with objective and acceptance criteria; assign a session |
| `prompt save` | Preserve exact UTF-8 prompt text and author in a new revision |
| `handoff save` | Record progress, repository metadata, blocker, next action and continuation prompt |
| `resume` | Retrieve current specification, last handoff and current review decisions |
| `verify` | Record a separate review of a specific handoff |
| `approve` | Record researcher approval only after current passing reviews and no unresolved negative reviews |
| `history` | Read prior prompts, handoffs, review decisions and state transitions |
| `status`, `weekly-report` | Track active, waiting, overdue, review and stale tasks |
| `github plan`, `github reconcile`, `github apply` | Inspect issue identities, resolve uncertain associations locally and approve selected status export |
| `proof` | Access bundled ResearchProof claim/evidence audit and review recording |
| `privacy-scan` | Flag likely secrets, local account details, private files and custom terms |

The `--root` global argument goes before the subcommand. `research proof` is an exception: it uses explicit ledger paths and must be the first subcommand. `status`, `resume`, `weekly-report`, and `privacy-scan` support `--format json` for other local tools. `history` emits JSON.

## Workflow

```mermaid
flowchart LR
    D[Draft] --> R[Ready: prompt saved]
    R --> I[Running: assigned agent]
    I --> W[Waiting: handoff saved]
    W --> I
    I --> V[Review: handoff saved]
    V --> A[Approved: researcher decision]
    V --> R
    A --> R
    W --> R
```

A running task cannot be reassigned or revised without a waiting or review handoff. New prompt revisions reopen tasks and invalidate the previous approval context. Reviews are keyed to a prompt revision and exact handoff ID. A reviewer label matching an implementing agent in that revision is rejected; the latest decision by each normalized reviewer label counts. These are workflow constraints, not identity authentication or a check that a reviewer actually performed an independent review.

For rework, save a new prompt revision (it may repeat the previous specification), then start a new session. Record the reason in the revised prompt. Use the same workspace directory across agents; the database is local and is not a distributed coordination system. Do not run overlapping edits against the same manuscript.

## Evidence verification with ResearchProof

The bundled module preserves its original `researchproof` command and is also available under `research proof`:

```sh
research proof audit examples/researchproof/claims.json
```

This example starts `unreviewed` (exit code 1). Review the three synthetic observations and record your own decision, then audit again:

```sh
research proof record examples/researchproof/claims.json C1 --reviewer demo-reviewer --kind human --decision pass --note 'Checked the sum of synthetic observations.'
research proof audit examples/researchproof/claims.json --require-human
```

Editing an evidence file invalidates matching review fingerprints. Evidence audits and task approvals are **separate gates**; the task approval command does not automatically audit a claim ledger. Run both checks before accepting a research deliverable. See [ResearchProof documentation](docs/researchproof.md).

## Privacy by default

- Core workflows use local storage only; no telemetry or automatic uploads. The optional GitHub adapter makes authenticated requests only when explicitly invoked, and exports opaque aliases and statuses rather than private research text.
- `.research/` stores sensitive prompts, handoffs and reviews. Initialization repairs missing or incomplete workspace ignore rules and warns if the local Git index already contains workspace payloads. Review that warning before committing.
- Never publish your actual workspace, manuscripts, research data, issue history, collaborator details or private prompts. Store protected institutional data only in approved systems.
- Scan a fresh public staging directory: `research privacy-scan ./staging`. Optionally provide a private denylist outside that directory using `--terms-file`.
- Findings give file locations and rule names, not matching text. Paths themselves may be sensitive. Binary files, symlinks and oversized files are flagged for manual review. Git history and listed skipped directories are outside the scanner's scope.
- This is a heuristic, not a guarantee of confidentiality or a substitute for established secret-scanning tools and manual review. See [security and privacy](docs/privacy.md).

## Documentation and development

- [Workflow and handoff reference](docs/workflow.md)
- [ResearchProof](docs/researchproof.md)
- [Optional GitHub integration](docs/github-sync.md)
- [Privacy and publication checklist](docs/privacy.md)
- [Agent protocol](AGENTS.md) and [templates](templates/)
- [Contribution guidelines](CONTRIBUTING.md), [roadmap](ROADMAP.md), [changelog](CHANGELOG.md)
- [Security reporting](SECURITY.md), [pilot feedback](docs/pilot-feedback.md), [release procedure](docs/publishing.md), [audit findings](docs/audit-v0.2.md)

Share reproducible, sanitized feedback through the [issue tracker](https://github.com/mahsagoli91/ai-research-orchestrator/issues). Do not post actual research prompts, evidence or private repository information.

```sh
python -m pip install -e .
python -m unittest discover -s tests -v
python examples/demo.py
```

MIT-licensed; see [LICENSE](LICENSE). This project is independent of Anthropic, OpenAI, Google and GitHub. No affiliations, endorsements, adoption metrics or third-party eligibility are claimed.
