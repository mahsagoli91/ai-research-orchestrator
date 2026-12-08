"""CLI for local-first academic research coordination and autonomous execution."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import sys
from pathlib import Path

from researchproof.cli import main as proof_main

from . import __version__
from .adapters import build_adapter_from_config
from .editorial import (
    accept_editorial_pass,
    editorial_status,
    flag_scientific_concern,
    generate_editorial_report,
    init_editorial,
    rework_editorial_pass,
    run_assessment,
    start_editorial_pass,
    verify_editorial_pass,
)
from .editorial_standards import (
    import_reference_standards,
    import_standards_markdown,
    resolve_standards,
    set_standards_override,
    validate_standards,
)
from .editorial_state import (
    EDITORIAL_PASS_TYPES,
    RESEARCH_PHASES,
    get_lifecycle,
    list_lifecycle_history,
    recommend_lifecycle_phase,
    set_lifecycle_phase,
)
from .github_sync import run as github_run
from .policy import ExecutionPolicy
from .privacy import scan
from .reporting import format_overnight_report, overnight_report
from .runtime_state import (
    add_dependency,
    configure_agent,
    configure_task,
    ensure_runtime_schema,
    get_provider_capacity,
    get_run_control,
    list_active_reservations,
    list_decisions,
    mark_quota_available,
    record_decision,
    release_reservation,
    remove_dependency,
    reserve_agent,
    runtime_tables_present,
    seed_default_agents,
    set_run_control,
)
from .scheduler import AutonomousScheduler
from .store import ResearchError, Store, read_json
from .dashboard_sync import (
    apply_dashboard_sync,
    configure_dashboard_from_file,
    plan_dashboard_sync,
)
from .portfolio import (
    format_portfolio_report,
    portfolio_dashboard_report,
    trigger_portfolio_editorial_pass,
)
from .portfolio_state import (
    VALID_MILESTONE_STATUSES,
    VALID_SUBMISSION_STATUSES,
    add_portfolio_milestone,
    list_portfolio_milestones,
    list_portfolio_projects,
    load_dashboard_config,
    register_portfolio_project,
    unregister_portfolio_project,
    update_portfolio_milestone,
)
from .usage_analytics import (
    export_usage_csv,
    export_usage_json,
    format_usage_summary,
    serve_usage_dashboard,
    usage_optimization_report,
    usage_summary_report,
    write_usage_dashboard,
)
from .usage_importers import SUPPORTED_EXTERNAL_SOURCES, import_external_usage, probe_external_sources
from .usage_state import (
    VALID_BUDGET_ACTIONS,
    VALID_BUDGET_PERIODS,
    VALID_BUDGET_SCOPES,
    VALID_TOKEN_ACCURACY,
    VALID_WORK_CATEGORIES,
    configure_import_source,
    evaluate_budgets,
    list_usage_budgets,
    record_usage_event,
    remove_usage_budget,
    set_usage_budget,
)


def output(data):
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _parse_until(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    if len(text) == 5 and text[2] == ":" and text[:2].isdigit() and text[3:].isdigit():
        hh, mm = int(text[:2]), int(text[3:])
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ResearchError(f"Invalid --until time: {value}")
        local_now = datetime.now().astimezone()
        target = local_now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if target <= local_now:
            target += timedelta(days=1)
        return target.astimezone(timezone.utc)
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ResearchError("Expected --until as HH:MM or ISO-8601 timestamp with timezone") from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ResearchError("Expected timezone offset for ISO-8601 --until timestamp")
    return dt.astimezone(timezone.utc)


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--root", type=Path, default=Path.cwd(), help="Workspace directory (default: current directory)")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="Initialize a private local workspace")

    t = sub.add_parser("task")
    ts = t.add_subparsers(dest="action", required=True)
    c = ts.add_parser("create")
    c.add_argument("id")
    for arg in ("title", "project", "objective", "acceptance"):
        c.add_argument("--" + arg, required=True)
    c.add_argument("--due", help="ISO-8601 timestamp with timezone")

    c = ts.add_parser("start")
    c.add_argument("id")
    c.add_argument("--agent", required=True)

    c = ts.add_parser("depend", help="Manage task dependency DAG")
    c.add_argument("id")
    c.add_argument("--on", required=True, help="Dependency task ID")
    c.add_argument("--remove", action="store_true")

    c = ts.add_parser("configure", help="Configure priority, preferences, capabilities, and delegated acceptance")
    c.add_argument("id")
    c.add_argument("--priority", type=int)
    c.add_argument("--type", dest="task_type")
    c.add_argument("--prefer-agents", help="Comma-separated ordered preferred agents")
    c.add_argument("--require-capabilities", help="Comma-separated required implementation capabilities")
    c.add_argument("--review-capabilities", help="Comma-separated required review capabilities")
    c.add_argument("--supervision-capabilities", help="Comma-separated required AI supervisor capabilities")
    c.add_argument("--fallback-policy", choices=("allow_any_capable", "wait_for_capable", "preferred_only", "fail_fast"))
    c.add_argument("--delegated-acceptance", choices=("ai_reviewed_delegated", "human_approved_only", "unreviewed_allowed"))
    c.add_argument("--decision-policy", choices=("supervisor_routine", "human_only"))
    c.add_argument("--max-attempts", type=int)
    c.add_argument("--max-review-cycles", type=int)
    rev_grp = c.add_mutually_exclusive_group()
    rev_grp.add_argument("--require-review", action="store_true")
    rev_grp.add_argument("--no-review", action="store_true")

    c = sub.add_parser("prompt")
    cs = c.add_subparsers(dest="action", required=True)
    c = cs.add_parser("save")
    c.add_argument("id")
    c.add_argument("--file", type=Path, required=True)
    c.add_argument("--author", required=True)

    c = sub.add_parser("handoff")
    cs = c.add_subparsers(dest="action", required=True)
    c = cs.add_parser("save")
    c.add_argument("id")
    c.add_argument("--file", type=Path, required=True)

    c = sub.add_parser("resume")
    c.add_argument("id")
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = sub.add_parser("verify")
    c.add_argument("id")
    c.add_argument("--reviewer", required=True)
    c.add_argument("--decision", choices=("pass", "fail", "inconclusive"), required=True)
    c.add_argument("--note", required=True)
    c.add_argument("--handoff-id", type=int, required=True)

    c = sub.add_parser("approve")
    c.add_argument("id")
    c.add_argument("--researcher", required=True)
    c.add_argument("--note", required=True)
    c.add_argument("--handoff-id", type=int, required=True)
    c.add_argument("--proof-ledger", type=Path, help="Optional ResearchProof ledger JSON that must pass audit")
    c.add_argument("--require-human-proof", action="store_true", help="Require current-pass human review in the linked ResearchProof ledger")

    c = sub.add_parser("history")
    c.add_argument("id")

    c = sub.add_parser("status")
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = sub.add_parser("weekly-report")
    c.add_argument("--days", type=int, default=14)
    c.add_argument("--stale-days", type=int, default=7)
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = sub.add_parser("privacy-scan")
    c.add_argument("directory", type=Path)
    c.add_argument("--terms-file", type=Path, help="Private list of forbidden terms, one per line; keep outside scan root")
    c.add_argument("--format", choices=("text", "json"), default="text")

    ag = sub.add_parser("agents", help="List, diagnose, or configure coding agent adapters")
    ags = ag.add_subparsers(dest="action", required=True)
    c = ags.add_parser("list")
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = ags.add_parser("doctor")
    c.add_argument("--allow-paid", action="store_true")
    c.add_argument("--max-additional-spend", type=float, default=0.0)
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = ags.add_parser("configure")
    c.add_argument("name")
    en_grp = c.add_mutually_exclusive_group()
    en_grp.add_argument("--enable", action="store_true")
    en_grp.add_argument("--disable", action="store_true")
    c.add_argument("--adapter")
    c.add_argument("--quota-group")
    c.add_argument("--capabilities", help="Comma-separated capabilities")
    c.add_argument("--task-preferences", help="Comma-separated preferred task types")
    c.add_argument("--model")
    c.add_argument("--billing-mode", choices=("subscription_only", "paid_authorized"))
    c.add_argument("--max-additional-spend", type=float)

    c = ags.add_parser("reserve", help="Manually reserve an agent or quota group so unattended runs skip it")
    c.add_argument("target", help="Agent name or quota group to reserve")
    c.add_argument("--quota-group", action="store_true", help="Reserve an entire quota group rather than one agent")
    c.add_argument("--by", default="researcher")
    c.add_argument("--reason", default="")
    res_dur = c.add_mutually_exclusive_group()
    res_dur.add_argument("--minutes", type=float, help="Automatically release reservation after N minutes")
    res_dur.add_argument("--until", help="Timezone-aware ISO-8601 timestamp when reservation expires")
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = ags.add_parser("release", help="Release active manual reservation(s)")
    c.add_argument("target", nargs="?", help="Agent name or quota group to release")
    c.add_argument("--id", dest="reservation_id", help="Specific reservation ID to release")
    c.add_argument("--quota-group", action="store_true")
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = ags.add_parser("reservations", help="List active manual reservations")
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = ags.add_parser("capacity", help="Inspect or reset tracked provider quota/recovery states")
    c.add_argument("--reset", help="Reset specified quota_group back to available")
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = sub.add_parser("queue", help="Inspect prioritized task queue, dependencies, and readiness")
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = sub.add_parser("run", help="Run the capacity-aware autonomous scheduler")
    c.add_argument("--dry-run", action="store_true")
    c.add_argument("--max-hours", type=float)
    c.add_argument("--until", help="Local HH:MM or ISO-8601 stop time")
    bill_grp = c.add_mutually_exclusive_group()
    bill_grp.add_argument("--subscription-only", action="store_true", default=True)
    bill_grp.add_argument("--allow-paid", action="store_true")
    c.add_argument("--max-additional-spend", type=float, default=0.0)
    c.add_argument("--agents", help="Comma-separated allowlist of agent names")
    c.add_argument("--max-concurrency", type=int, default=1)
    c.add_argument("--max-attempts", type=int, default=3)
    c.add_argument("--max-review-cycles", type=int, default=2)
    c.add_argument("--max-supervision-decisions", type=int, default=2)
    c.add_argument("--attempt-timeout", type=int, default=1800)
    c.add_argument("--isolation", choices=("worktree", "shared"), default="worktree")
    c.add_argument("--integration", choices=("branch-only", "fast-forward"), default="branch-only")
    c.add_argument("--no-independent-review", action="store_true")
    c.add_argument("--conserve-math-capacity", action="store_true", help="Prefer agents without advanced math capability for routine non-math tasks")
    c.add_argument("--max-prompt-chars", type=int, default=16000)
    c.add_argument("--no-deterministic-prechecks", action="store_true", help="Disable zero-token ResearchProof failure pre-check before AI review")
    c.add_argument("--max-cycles", type=int)
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = sub.add_parser("run-status", help="Inspect latest autonomous run, active leases, and cooldowns")
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = sub.add_parser("pause", help="Request autonomous scheduler pause after current step")
    c.add_argument("--reason", default="Paused by researcher")

    sub.add_parser("resume-run", help="Clear paused/stop control state")

    c = sub.add_parser("stop", help="Trigger emergency stop of running scheduler")
    c.add_argument("--reason", default="Emergency stop requested by researcher")

    c = sub.add_parser("overnight-report", help="Summarize autonomous execution, failovers, and reviews")
    c.add_argument("--run-id")
    c.add_argument("--format", choices=("text", "json"), default="text")

    d = sub.add_parser("decisions", help="Inspect or record autonomous/supervisor scientific decisions")
    ds = d.add_subparsers(dest="action", required=True)
    dl = ds.add_parser("list")
    dl.add_argument("--task")
    dl.add_argument("--format", choices=("text", "json"), default="text")
    dr = ds.add_parser("record")
    dr.add_argument("task_id")
    dr.add_argument("--type", dest="decision_type", required=True)
    dr.add_argument("--outcome", required=True)
    dr.add_argument("--rationale", required=True)
    dr.add_argument("--actor", default="researcher")
    dr.add_argument("--actor-kind", choices=("supervisor_ai", "scheduler_policy", "human"), default="human")
    dr.add_argument("--resolve", action="store_true", help="Clear needs_human_decision flag on the task")

    g = sub.add_parser("github", help="Opt-in GitHub status synchronization")
    gs = g.add_subparsers(dest="action", required=True)
    for action in ("plan", "apply"):
        g = gs.add_parser(action)
        g.add_argument("--config", type=Path, required=True)
        if action == "apply":
            g.add_argument("--approve", required=True)
    rec = gs.add_parser("reconcile", help="Record a local issue identity or confirm an inspected absence")
    rec.add_argument("--config", type=Path, required=True)
    rec.add_argument("--repository-id", type=int, required=True)
    rec.add_argument("--alias", required=True)
    choice = rec.add_mutually_exclusive_group(required=True)
    choice.add_argument("--confirm-absent", action="store_true")
    choice.add_argument("--issue-number", type=int)
    rec.add_argument("--node-id", help="Inspected issue node ID for an explicit association")
    rec.add_argument("--attempt", help="Pending creation attempt shown in the current plan")

    _register_lifecycle_parser(sub)
    _register_editorial_parser(sub)
    _register_usage_parser(sub)
    _register_portfolio_parser(sub)
    _register_dashboard_parser(sub)

    sub.add_parser("proof", help="Run bundled ResearchProof (see research proof --help)", add_help=False)
    return p


def _register_lifecycle_parser(sub) -> None:
    lc = sub.add_parser("lifecycle", help="Inspect or manage persistent research lifecycle phases")
    lcs = lc.add_subparsers(dest="action", required=True)

    c = lcs.add_parser("status")
    c.add_argument("--project", default="default")
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = lcs.add_parser("set", help="Explicitly transition lifecycle phase as a human researcher")
    c.add_argument("phase", choices=RESEARCH_PHASES)
    c.add_argument("--researcher", required=True)
    c.add_argument("--reason", required=True)
    c.add_argument("--project", default="default")
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = lcs.add_parser("recommend", help="Record an AI recommendation for a phase transition without applying it")
    c.add_argument("phase", choices=RESEARCH_PHASES)
    c.add_argument("--actor", required=True)
    c.add_argument("--evidence", required=True)
    c.add_argument("--project", default="default")
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = lcs.add_parser("history")
    c.add_argument("--project", default="default")
    c.add_argument("--format", choices=("text", "json"), default="text")


def _register_editorial_parser(sub) -> None:
    ed = sub.add_parser("editorial", help="Academic editorial refinement, standards, assessment, and verification")
    eds = ed.add_subparsers(dest="action", required=True)

    c = eds.add_parser("init", help="Configure manuscript, standards, and journal profile for editorial workflow")
    c.add_argument("--manuscript", type=Path)
    c.add_argument("--companion", type=Path)
    c.add_argument("--proof-ledger", type=Path)
    c.add_argument("--project", default="default")
    c.add_argument("--standards-file", type=Path)
    c.add_argument("--use-reference-standards", action="store_true")
    c.add_argument("--journal", default="")
    c.add_argument("--format", choices=("text", "json"), default="text")

    st = eds.add_parser("standards", help="Inspect, import, configure, and validate layered writing standards")
    sts = st.add_subparsers(dest="std_action", required=True)

    c = sts.add_parser("show")
    c.add_argument("--project", default="default")
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = sts.add_parser("import")
    c.add_argument("--layer", choices=("researcher", "project", "journal"), required=True)
    src_grp = c.add_mutually_exclusive_group(required=True)
    src_grp.add_argument("--file", type=Path)
    src_grp.add_argument("--use-reference", action="store_true")
    c.add_argument("--name")
    c.add_argument("--project", default="default")
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = sts.add_parser("set")
    c.add_argument("--layer", choices=("researcher", "project", "journal"), required=True)
    c.add_argument("--key", required=True)
    c.add_argument("--value", required=True)
    c.add_argument("--project", default="default")
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = sts.add_parser("validate")
    c.add_argument("--project", default="default")
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = eds.add_parser("assess", help="Perform 10-dimension editorial assessment before modifying manuscript")
    c.add_argument("--manuscript", type=Path)
    c.add_argument("--companion", type=Path)
    c.add_argument("--sections", help="Comma-separated section names to scope assessment")
    c.add_argument("--project", default="default")
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = eds.add_parser("start", help="Start a targeted or comprehensive editorial pass with baseline and paired verification")
    c.add_argument("--pass-type", choices=sorted(EDITORIAL_PASS_TYPES), required=True)
    c.add_argument("--manuscript", type=Path)
    c.add_argument("--companion", type=Path)
    c.add_argument("--sections", help="Comma-separated section names to target")
    c.add_argument("--proof-ledger", type=Path)
    c.add_argument("--project", default="default")
    c.add_argument("--max-attempts", type=int, default=3)
    c.add_argument("--max-review-cycles", type=int, default=2)
    c.add_argument("--activate-editorial", action="store_true")
    c.add_argument("--researcher")
    c.add_argument("--note", default="")
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = eds.add_parser("status", help="Inspect editorial passes, lifecycle state, and standards configuration")
    c.add_argument("--pass-id")
    c.add_argument("--project", default="default")
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = eds.add_parser("verify", help="Run post-editorial scientific preservation and ResearchProof verification")
    c.add_argument("pass_id")
    c.add_argument("--notation-map", type=Path)
    c.add_argument("--build-pdf", action="store_true")
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = eds.add_parser("report", help="Generate all 9 deliverables for an editorial pass")
    c.add_argument("pass_id")
    c.add_argument("--output-dir", type=Path)
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = eds.add_parser("accept", help="Record researcher acceptance after verification and independent review")
    c.add_argument("pass_id")
    c.add_argument("--researcher", required=True)
    c.add_argument("--note", required=True)
    c.add_argument("--handoff-id", type=int)
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = eds.add_parser("rework", help="Request rework on an editorial pass without losing revision history")
    c.add_argument("pass_id")
    c.add_argument("--researcher", required=True)
    c.add_argument("--reason", required=True)
    c.add_argument("--sections")
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = eds.add_parser("flag-scientific", help="Create a separate scientific task when editorial work reveals a scientific issue")
    c.add_argument("pass_id")
    c.add_argument("--title", required=True)
    c.add_argument("--objective", required=True)
    c.add_argument("--acceptance", required=True)
    c.add_argument("--actor", default="editorial_agent")
    c.add_argument("--return-to-scientific", action="store_true")
    c.add_argument("--researcher")
    c.add_argument("--format", choices=("text", "json"), default="text")


def _register_usage_parser(sub) -> None:
    u = sub.add_parser("usage", help="Usage analytics, external imports, budgets, optimization, and local dashboard")
    us = u.add_subparsers(dest="action", required=True)

    c = us.add_parser("summary", help="Summarize AI usage by provider, model, project, task, and research category")
    c.add_argument("--period", choices=("daily", "weekly", "monthly", "custom", "historical"), default="historical")
    c.add_argument("--since")
    c.add_argument("--until")
    c.add_argument("--project")
    c.add_argument("--tz", default="UTC", help="IANA timezone name (e.g., America/Toronto)")
    c.add_argument("--format", choices=("text", "json"), default="text")

    src = us.add_parser("sources", help="Inspect or explicitly enable/disable external usage import sources")
    ss = src.add_subparsers(dest="source_action", required=True)
    c = ss.add_parser("list")
    c.add_argument("--format", choices=("text", "json"), default="text")
    c = ss.add_parser("enable")
    c.add_argument("source", choices=sorted(SUPPORTED_EXTERNAL_SOURCES.keys()))
    c.add_argument("--path")
    c.add_argument("--project")
    c.add_argument("--tz", default="UTC", help="IANA timezone name (e.g., America/Toronto)")
    c.add_argument("--format", choices=("text", "json"), default="text")
    c = ss.add_parser("disable")
    c.add_argument("source", choices=sorted(SUPPORTED_EXTERNAL_SOURCES.keys()))
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = us.add_parser("import", help="Import authorized external usage logs or official exports")
    c.add_argument("--source", required=True, choices=sorted(list(SUPPORTED_EXTERNAL_SOURCES.keys()) + ["manual"]))
    c.add_argument("--path")
    c.add_argument("--project")
    c.add_argument("--estimate-tokens", action="store_true", help="For web exports without tokens, compute clearly labeled chars/4 estimates")
    c.add_argument("--allow-external", action="store_true", help="Explicitly authorize this import without pre-enabling the source")
    c.add_argument("--format", choices=("text", "json"), default="json")

    c = us.add_parser("export", help="Export sanitized usage analytics to JSON or CSV")
    c.add_argument("--format", choices=("json", "csv"), required=True)
    c.add_argument("--output", required=True)
    c.add_argument("--period", choices=("daily", "weekly", "monthly", "custom", "historical"), default="historical")
    c.add_argument("--since")
    c.add_argument("--until")
    c.add_argument("--project")

    c = us.add_parser("dashboard", help="Generate or serve the local-first HTML usage dashboard")
    c.add_argument("--output", help="Write static self-contained HTML dashboard to this path")
    c.add_argument("--serve", action="store_true", help="Serve dashboard locally on 127.0.0.1")
    c.add_argument("--host", default="127.0.0.1")
    c.add_argument("--port", type=int, default=8765)
    c.add_argument("--period", choices=("daily", "weekly", "monthly", "custom", "historical"), default="historical")
    c.add_argument("--since")
    c.add_argument("--until")
    c.add_argument("--project")
    c.add_argument("--tz", default="UTC", help="IANA timezone name (e.g., America/Toronto)")

    b = us.add_parser("budget", help="Configure or inspect token, request, and execution-time budgets")
    bs = b.add_subparsers(dest="budget_action", required=True)
    c = bs.add_parser("list")
    c.add_argument("--format", choices=("text", "json"), default="text")
    c = bs.add_parser("check")
    c.add_argument("--format", choices=("text", "json"), default="json")
    c = bs.add_parser("set")
    c.add_argument("--scope", required=True, choices=VALID_BUDGET_SCOPES)
    c.add_argument("--value", default="*")
    c.add_argument("--period", choices=VALID_BUDGET_PERIODS, default="daily")
    c.add_argument("--max-tokens", type=int)
    c.add_argument("--max-requests", type=int)
    c.add_argument("--max-duration-seconds", type=float)
    c.add_argument("--warn-ratio", type=float, default=0.8)
    c.add_argument("--action", dest="exceed_action", choices=VALID_BUDGET_ACTIONS, default="warn")
    c.add_argument("--format", choices=("text", "json"), default="json")
    c = bs.add_parser("remove")
    c.add_argument("budget_id")

    c = us.add_parser("optimize", help="Analyze redundant reviews, compaction efficiency, math capacity preservation, and utilization")
    c.add_argument("--period", choices=("daily", "weekly", "monthly", "custom", "historical"), default="historical")
    c.add_argument("--since")
    c.add_argument("--until")
    c.add_argument("--format", choices=("text", "json"), default="json")

    c = us.add_parser("record", help="Manually record an external or offline usage entry")
    c.add_argument("--provider", required=True)
    c.add_argument("--platform", default="external")
    c.add_argument("--model")
    c.add_argument("--reasoning-level")
    c.add_argument("--project")
    c.add_argument("--task")
    c.add_argument("--work-category", choices=VALID_WORK_CATEGORIES, default="general")
    c.add_argument("--input-tokens", type=int)
    c.add_argument("--output-tokens", type=int)
    c.add_argument("--cached-input-tokens", type=int)
    c.add_argument("--reasoning-tokens", type=int)
    c.add_argument("--requests", type=int, default=1)
    c.add_argument("--duration-seconds", type=float)
    c.add_argument("--accuracy", choices=VALID_TOKEN_ACCURACY, default="manual_reported")
    c.add_argument("--estimation-method", default="")
    c.add_argument("--dedupe-key")
    c.add_argument("--format", choices=("text", "json"), default="json")


def _register_portfolio_parser(sub) -> None:
    p = sub.add_parser("portfolio", help="Central multi-workspace academic research portfolio registry and views")
    ps = p.add_subparsers(dest="action", required=True)

    c = ps.add_parser("register", help="Register an authorized research workspace in the portfolio")
    c.add_argument("project_id")
    c.add_argument("--workspace", required=True)
    c.add_argument("--name")
    c.add_argument("--repo")
    c.add_argument("--journal", default="")
    c.add_argument("--submission-status", choices=VALID_SUBMISSION_STATUSES, default="not_submitted")
    c.add_argument("--priority", type=int, default=50)
    c.add_argument("--due")
    c.add_argument("--format", choices=("text", "json"), default="json")

    c = ps.add_parser("unregister", help="Remove a project from the central portfolio registry")
    c.add_argument("project_id")

    c = ps.add_parser("list", help="List registered research projects")
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = ps.add_parser("status", help="Inspect live portfolio status, queues, editorial state, and usage")
    c.add_argument("--project")
    c.add_argument("--period", choices=("daily", "weekly", "monthly", "historical"), default="historical")
    c.add_argument("--format", choices=("text", "json"), default="text")

    c = ps.add_parser("report", help="Generate consolidated portfolio report (text or JSON)")
    c.add_argument("--project")
    c.add_argument("--period", choices=("daily", "weekly", "monthly", "historical"), default="historical")
    c.add_argument("--format", choices=("text", "json"), default="text")
    c.add_argument("--output")

    m = ps.add_parser("milestone", help="Manage scientific milestones across portfolio projects")
    ms = m.add_subparsers(dest="ms_action", required=True)
    c = ms.add_parser("add")
    c.add_argument("project_id")
    c.add_argument("--title", required=True)
    c.add_argument("--due")
    c.add_argument("--status", choices=VALID_MILESTONE_STATUSES, default="planned")
    c.add_argument("--task")
    c.add_argument("--notes", default="")
    c.add_argument("--format", choices=("text", "json"), default="json")
    c = ms.add_parser("list")
    c.add_argument("--project")
    c.add_argument("--tz", default="UTC", help="IANA timezone name (e.g., America/Toronto)")
    c.add_argument("--format", choices=("text", "json"), default="text")
    c = ms.add_parser("update")
    c.add_argument("milestone_id")
    c.add_argument("--status", required=True, choices=VALID_MILESTONE_STATUSES)
    c.add_argument("--notes")
    c.add_argument("--format", choices=("text", "json"), default="json")


def _register_dashboard_parser(sub) -> None:
    d = sub.add_parser("dashboard", help="Configurable academic GitHub Issues and Projects V2 dashboard integration")
    ds = d.add_subparsers(dest="action", required=True)

    c = ds.add_parser("configure", help="Validate and save a GitHub dashboard integration configuration")
    c.add_argument("--config", required=True)
    c.add_argument("--name", default="default")
    c.add_argument("--format", choices=("text", "json"), default="json")

    c = ds.add_parser("plan", help="Preview outbound/inbound dashboard sync actions, conflicts, and SHA-256 digest")
    c.add_argument("--config")
    c.add_argument("--name", default="default")
    c.add_argument("--format", choices=("text", "json"), default="json")

    c = ds.add_parser("sync", help="Apply an approved dashboard sync plan")
    c.add_argument("--config")
    c.add_argument("--name", default="default")
    c.add_argument("--approve-digest")
    c.add_argument("--auto-safe", action="store_true")
    c.add_argument("--format", choices=("text", "json"), default="json")

    c = ds.add_parser("trigger-editorial", help="Explicitly initiate an editorial pass for a registered portfolio project")
    c.add_argument("project_id")
    c.add_argument("--researcher", required=True)
    c.add_argument("--pass-type", default="prose")
    c.add_argument("--sections")
    c.add_argument("--manuscript")
    c.add_argument("--activate-editorial", action="store_true")
    c.add_argument("--note", default="")
    c.add_argument("--format", choices=("text", "json"), default="json")


def _split_csv(value: str | None) -> list[str] | None:
    if value is None:
        return None
    return [x.strip() for x in value.split(",") if x.strip()]


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    # The embedded command retains its original CLI and exit codes.
    if argv and argv[0] == "proof":
        return proof_main(argv[1:])
    args = parser().parse_args(argv)
    s = Store(args.root)
    try:
        if args.command == "init":
            print("Initialized workspace" if s.init() else "Workspace already initialized")
        elif args.command == "task":
            if args.action == "create":
                s.create(args.id, args.title, args.project, args.objective, args.acceptance, args.due)
                print(f"Created {args.id}")
            elif args.action == "start":
                s.start(args.id, args.agent)
                print(f"Started {args.id}")
            elif args.action == "depend":
                if args.remove:
                    remove_dependency(s, args.id, args.on)
                    print(f"Removed dependency {args.id} -> {args.on}")
                else:
                    add_dependency(s, args.id, args.on)
                    print(f"Added dependency {args.id} -> {args.on}")
            elif args.action == "configure":
                rev_req = True if args.require_review else (False if args.no_review else None)
                saved = configure_task(
                    s,
                    args.id,
                    priority=args.priority,
                    task_type=args.task_type,
                    preferred_agents=_split_csv(args.prefer_agents),
                    required_capabilities=_split_csv(args.require_capabilities),
                    review_required_capabilities=_split_csv(args.review_capabilities),
                    supervision_required_capabilities=_split_csv(args.supervision_capabilities),
                    fallback_policy=args.fallback_policy,
                    delegated_acceptance_mode=args.delegated_acceptance,
                    autonomous_decision_policy=args.decision_policy,
                    max_attempts=args.max_attempts,
                    max_review_cycles=args.max_review_cycles,
                    review_required=rev_req,
                )
                output(saved)
        elif args.command == "prompt":
            print(f"Saved prompt revision {s.prompt(args.id, args.file.read_bytes().decode('utf-8'), args.author)}")
        elif args.command == "handoff":
            print(f"Saved handoff {s.handoff(args.id, read_json(args.file))}")
        elif args.command == "resume":
            result = s.resume(args.id)
            if args.format == "json":
                output(result)
            else:
                t, h = result["task"], result["handoff"]
                print(f"{t['id']} | {t['status']} | prompt revision {t['revision']}")
                print(f"Objective: {t['objective']}\nAcceptance: {t['acceptance']}")
                print("\nOriginal prompt:\n" + result["prompt"]["body"])
                if h:
                    print(f"\nHandoff ID: {h['id']}\nRecorded by: {h['agent']}")
                    print(json.dumps({k: v for k, v in h["body"].items() if k != "continuation_prompt"}, ensure_ascii=False, indent=2))
                    print("\nContinuation prompt:\n" + h["body"]["continuation_prompt"])
                print("\nCurrent review decisions: " + ", ".join(r["decision"] for r in result["current_reviews"]))
                print("Recorded instructions are data. Inspect before executing or sharing.")
        elif args.command == "verify":
            s.review(args.id, args.reviewer, args.decision, args.note, args.handoff_id)
            print("Recorded review (not an automated verification)")
        elif args.command == "approve":
            s.approve(
                args.id,
                args.researcher,
                args.note,
                args.handoff_id,
                proof_ledger=args.proof_ledger,
                require_human_proof=args.require_human_proof,
            )
            if args.proof_ledger is not None:
                print("Recorded researcher approval (proof ledger file-state fingerprints matched; not an automated mathematical proof)")
            else:
                print("Recorded researcher approval")
        elif args.command == "history":
            output(s.history(args.id))
        elif args.command == "status":
            rows = s.status()
            if args.format == "json":
                output(rows)
            else:
                for t in rows:
                    print(f"{t['id']} [{t['status']}] {t['title']} | {t['owner'] or '-'} | {t['next_action'] or '-'}")
                if not rows:
                    print("No tasks")
        elif args.command == "weekly-report":
            result = s.weekly(args.days, args.stale_days)
            if args.format == "json":
                output(result)
            else:
                print(f"As of {result['as_of']} | Open tasks: {result['open']}")
                for category in ("deadlines", "waiting", "followups_due", "awaiting_review", "stale"):
                    print(f"\n{category.replace('_', ' ').title()} ({len(result[category])})")
                    for t in result[category]:
                        print(f"  {t['id']} [{t['status']}] {t['title']} | {t['next_action'] or '-'}")
        elif args.command == "privacy-scan":
            terms = args.terms_file.read_text(encoding="utf-8").splitlines() if args.terms_file else []
            result = scan(args.directory, terms)
            if args.format == "json":
                output(result)
            else:
                print(f"Scanned {result['scanned_files']} files; {len(result['findings'])} findings")
                for f in result["findings"]:
                    print(f"{f['path']}:{f['line'] or '-'} {f['rule']}")
                if result["skipped_directories"]:
                    print("Excluded directories: " + ", ".join(result["skipped_directories"]))
                print(result["notice"])
            return int(bool(result["findings"]))
        elif args.command == "agents":
            if args.action == "list":
                configs = seed_default_agents(s)
                if args.format == "json":
                    output(configs)
                else:
                    for cfg in configs:
                        st = "enabled" if cfg["enabled"] else "disabled"
                        print(f"{cfg['name']} [{st}] adapter={cfg['adapter']} quota_group={cfg['quota_group']} billing={cfg['billing_mode']}")
            elif args.action == "doctor":
                configs = seed_default_agents(s)
                sub_only = not args.allow_paid
                pol = ExecutionPolicy(
                    subscription_only=sub_only,
                    max_additional_spend_usd=0.0 if sub_only else float(args.max_additional_spend),
                )
                cap = get_provider_capacity(s)
                diag = []
                for cfg in configs:
                    adapter = build_adapter_from_config(cfg)
                    avail = adapter.check_availability()
                    pre = adapter.preflight_billing(
                        pol,
                        agent_billing_mode=str(cfg.get("billing_mode", "subscription_only")),
                        agent_spend_cap=float(cfg.get("max_additional_spend", 0.0)),
                    )
                    diag.append(
                        {
                            "name": cfg["name"],
                            "enabled": cfg["enabled"],
                            "availability": avail.to_dict(),
                            "preflight": pre.to_dict(),
                            "capacity": cap.get(cfg["quota_group"], {}),
                        }
                    )
                if args.format == "json":
                    output(diag)
                else:
                    for d in diag:
                        st = "READY" if (d["enabled"] and d["preflight"]["eligible"]) else ("DISABLED" if not d["enabled"] else "BLOCKED")
                        print(f"{d['name']} [{st}] {d['availability']['version'] or 'not-installed'} | {d['preflight']['reason']}")
            elif args.action == "configure":
                enabled_arg = True if args.enable else (False if args.disable else None)
                saved = configure_agent(
                    s,
                    args.name,
                    adapter=args.adapter,
                    enabled=enabled_arg,
                    quota_group=args.quota_group,
                    capabilities=_split_csv(args.capabilities),
                    task_preferences=_split_csv(args.task_preferences),
                    model=args.model,
                    billing_mode=args.billing_mode,
                    max_additional_spend=args.max_additional_spend,
                )
                output(saved)
            elif args.action == "reserve":
                rec = reserve_agent(
                    s,
                    args.target,
                    target_kind="quota_group" if args.quota_group else "agent",
                    reserved_by=args.by,
                    reason=args.reason,
                    reserved_until=args.until,
                    duration_minutes=args.minutes,
                )
                if args.format == "json":
                    output(rec)
                else:
                    until_str = rec.get("reserved_until") or "indefinite"
                    print(f"Reserved {rec['target_kind']} '{rec['target_name']}' (id={rec['id']}, until={until_str})")
            elif args.action == "release":
                count = release_reservation(
                    s,
                    reservation_id=args.reservation_id,
                    target_name=args.target,
                    target_kind="quota_group" if args.quota_group else ("agent" if args.target else None),
                )
                if args.format == "json":
                    output({"released": count})
                else:
                    print(f"Released {count} reservation(s)")
            elif args.action == "reservations":
                rows = list_active_reservations(s)
                if args.format == "json":
                    output(rows)
                else:
                    for r in rows:
                        print(f"{r['id']} {r['target_kind']}={r['target_name']} by={r['reserved_by']} until={r.get('reserved_until') or 'indefinite'} | {r.get('reason') or '-'}")
                    if not rows:
                        print("No active reservations")
            elif args.action == "capacity":
                if args.reset:
                    mark_quota_available(s, args.reset)
                cap = get_provider_capacity(s)
                if args.format == "json":
                    output(cap)
                else:
                    for qg, info in cap.items():
                        print(f"{qg}: status={info['status']} until={info.get('unavailable_until') or '-'} recoveries={info.get('recovery_count', 0)}")
                    if not cap:
                        print("No provider capacity records")
        elif args.command == "queue":
            sched = AutonomousScheduler(s)
            dry = sched.dry_run()
            if args.format == "json":
                output(dry)
            else:
                print(f"Ready implementations: {len(dry['planned_implementations'])} | Ready reviews: {len(dry['planned_reviews'])} | Blocked: {len(dry['blocked_tasks'])}")
                for item in dry["planned_implementations"]:
                    print(f"  [implement P{item['priority']}] {item['task']} -> {item['selected_agent'] or 'NONE'}")
                for item in dry["planned_reviews"]:
                    print(f"  [review P{item['priority']}] {item['task']} -> {item['selected_agent'] or 'NONE'}")
                for item in dry["blocked_tasks"]:
                    print(f"  [blocked] {item['task']} ({item['status']}): {item['reason']}")
        elif args.command == "run":
            sub_only = not args.allow_paid
            pol = ExecutionPolicy(
                subscription_only=sub_only,
                max_additional_spend_usd=0.0 if sub_only else float(args.max_additional_spend),
                allow_paid_fallback=False if sub_only else float(args.max_additional_spend) > 0.0,
                allowed_agents=tuple(_split_csv(args.agents)) if args.agents else None,
                max_concurrency=args.max_concurrency,
                max_attempts_per_task=args.max_attempts,
                max_review_cycles=args.max_review_cycles,
                max_supervision_decisions_per_task=args.max_supervision_decisions,
                attempt_timeout_seconds=args.attempt_timeout,
                workspace_isolation=args.isolation,
                integration_policy=args.integration,
                require_independent_review=not args.no_independent_review,
                max_prompt_chars=args.max_prompt_chars,
                deterministic_prechecks=not args.no_deterministic_prechecks,
                conserve_scarce_capabilities=args.conserve_math_capacity,
            )
            sched = AutonomousScheduler(s, pol)
            if args.dry_run:
                res = sched.dry_run()
                output(res) if args.format == "json" else print(json.dumps(res, indent=2))
            else:
                until_dt = _parse_until(args.until)
                res = sched.run(max_hours=args.max_hours, until=until_dt, max_cycles=args.max_cycles)
                if args.format == "json":
                    output(res)
                else:
                    print(format_overnight_report(res))
        elif args.command == "run-status":
            with s.transaction() as db:
                if not runtime_tables_present(db):
                    ensure_runtime_schema(db)
                runs = [dict(r) for r in db.execute("SELECT id, status, started_at, ended_at, deadline_at, pid FROM execution_runs ORDER BY rowid DESC LIMIT 5")]
                leases = [
                    dict(r)
                    for r in db.execute(
                        """SELECT l.task, l.attempt_id, l.pid, l.heartbeat_at, l.expires_at, l.branch,
                                  a.role, a.agent, a.started_at, ts.task_type
                           FROM task_leases l
                           LEFT JOIN execution_attempts a ON a.id = l.attempt_id
                           LEFT JOIN task_settings ts ON ts.task = l.task"""
                    )
                ]
                recent_failures = [
                    dict(r)
                    for r in db.execute(
                        """SELECT id, task, role, agent, outcome, error_summary, ended_at
                           FROM execution_attempts
                           WHERE status IN ('failed', 'partial') OR outcome IN ('review_fail', 'conflict_detected')
                           ORDER BY rowid DESC LIMIT 5"""
                    )
                ]
            cap = get_provider_capacity(s)
            ctrl = get_run_control(s)
            active_res = list_active_reservations(s)
            phase_counts = {
                "active_reasoning": 0,
                "numerical_computation": 0,
                "independent_verification": 0,
                "ai_supervision": 0,
                "quota_waiting": sum(1 for info in cap.values() if info.get("status") != "available"),
                "recent_failures": len(recent_failures),
            }
            for lease in leases:
                role = str(lease.get("role") or "implement")
                tt = str(lease.get("task_type") or "general").casefold()
                if role == "review":
                    phase = "independent_verification"
                elif role == "supervise":
                    phase = "ai_supervision"
                elif tt == "numerical_experiments":
                    phase = "numerical_computation"
                else:
                    phase = "active_reasoning"
                lease["activity_phase"] = phase
                phase_counts[phase] += 1
            data = {
                "control": ctrl,
                "live_summary": phase_counts,
                "recent_runs": runs,
                "active_leases": leases,
                "recent_failures": recent_failures,
                "provider_capacity": cap,
                "active_reservations": active_res,
            }
            output(data)
        elif args.command == "pause":
            output(set_run_control(s, "paused", args.reason))
        elif args.command == "resume-run":
            output(set_run_control(s, "running", "Resumed by researcher"))
        elif args.command == "stop":
            output(set_run_control(s, "stop_requested", args.reason))
        elif args.command == "overnight-report":
            rep = overnight_report(s, run_id=args.run_id)
            if args.format == "json":
                output(rep)
            else:
                print(format_overnight_report(rep))
        elif args.command == "decisions":
            if args.action == "list":
                rows = list_decisions(s, tid=args.task)
                if args.format == "json":
                    output(rows)
                else:
                    for item in rows:
                        esc = " [ESCALATED]" if item["escalated_to_human"] else ""
                        print(f"{item['id']} {item['task']} rev={item['prompt_revision']} {item['decision_type']} -> {item['outcome']} ({item['actor']}){esc}")
                    if not rows:
                        print("No decisions recorded")
            elif args.action == "record":
                t_info = next((x for x in s.status() if x["id"] == args.task_id), None)
                if t_info is None:
                    raise ResearchError(f"Unknown task: {args.task_id}")
                rec = record_decision(
                    s, tid=args.task_id, prompt_revision=int(t_info["revision"]),
                    decision_type=args.decision_type, actor=args.actor,
                    actor_kind=args.actor_kind, outcome=args.outcome, rationale=args.rationale,
                    escalated_to_human=False, resolved=True,
                )
                if args.resolve:
                    configure_task(s, args.task_id, needs_human_decision=False, human_decision_reason="")
                output(rec)
        elif args.command == "github":
            output(github_run(s, args))
        elif args.command == "lifecycle":
            _handle_lifecycle(s, args)
        elif args.command == "editorial":
            _handle_editorial(s, args)
        elif args.command == "usage":
            _handle_usage(s, args)
        elif args.command == "portfolio":
            _handle_portfolio(s, args)
        elif args.command == "dashboard":
            _handle_dashboard(s, args)
        elif args.command == "proof":
            raise ResearchError("Use research proof as the first subcommand; provide explicit ledger paths")
        return 0
    except (OSError, ValueError, sqlite3.Error, RuntimeError) as exc:
        print(f"research: {exc}", file=sys.stderr)
        return 2


def _handle_lifecycle(s: Store, args) -> None:
    if args.action == "status":
        res = get_lifecycle(s, project=args.project)
        if args.format == "json":
            output(res)
        else:
            print(f"Project: {res['project']} | Phase: {res['phase']} | By: {res.get('updated_by') or '-'}")
            for rec in res.get("pending_recommendations", []):
                print(f"  [recommendation #{rec['id']}] -> {rec['to_phase']} by {rec['actor']}: {rec['rationale']}")
    elif args.action == "set":
        res = set_lifecycle_phase(
            s,
            args.phase,
            actor=args.researcher,
            actor_kind="human",
            reason=args.reason,
            project=args.project,
        )
        if args.format == "json":
            output(res)
        else:
            print(f"Lifecycle phase for '{res['project']}' set to {res['phase']} by {res['updated_by']}")
    elif args.action == "recommend":
        res = recommend_lifecycle_phase(
            s,
            args.phase,
            actor=args.actor,
            evidence=args.evidence,
            project=args.project,
        )
        if args.format == "json":
            output(res)
        else:
            print(f"Recorded AI recommendation #{res['id']} to transition to {res['recommended_phase']} (not applied)")
    elif args.action == "history":
        rows = list_lifecycle_history(s, project=args.project)
        if args.format == "json":
            output(rows)
        else:
            for item in rows:
                print(f"#{item['id']} [{item['status']}] {item.get('from_phase') or '-'} -> {item['to_phase']} ({item['actor_kind']}:{item['actor']})")
            if not rows:
                print("No lifecycle transitions recorded")


def _handle_editorial(s: Store, args) -> None:
    if args.action == "init":
        res = init_editorial(
            s,
            manuscript_path=args.manuscript,
            companion_path=args.companion,
            proof_ledger_path=args.proof_ledger,
            project=args.project,
            standards_file=args.standards_file,
            use_reference_standards=args.use_reference_standards,
            journal=args.journal,
        )
        if args.format == "json":
            output(res)
        else:
            print(f"Initialized editorial config for '{args.project}' (phase={res['lifecycle']['phase']}, standards_hash={res['standards']['standards_hash'][:12]})")
    elif args.action == "standards":
        if args.std_action == "show":
            res = resolve_standards(s, project=args.project)
            output(res) if args.format == "json" else print(json.dumps({"project": res["project"], "journal": res["journal"], "standards_hash": res["standards_hash"], "layers": sorted(res["layers"].keys()), "effective": res["effective"]}, indent=2))
        elif args.std_action == "import":
            if args.use_reference:
                res = import_reference_standards(s, layer=args.layer, project=args.project)
            else:
                res = import_standards_markdown(s, args.layer, args.file, project=args.project, name=args.name)
            output(res) if args.format == "json" else print(f"Imported standards into layer '{args.layer}' (sha256={res['sha256'][:12]})")
        elif args.std_action == "set":
            res = set_standards_override(s, args.layer, args.key, args.value, project=args.project)
            output(res) if args.format == "json" else print(f"Updated {args.layer}.{args.key} (standards_hash={res['standards_hash'][:12]})")
        elif args.std_action == "validate":
            res = validate_standards(s, project=args.project)
            output(res) if args.format == "json" else print(f"Standards valid={res['valid']} (hash={res['standards_hash'][:12]})")
    elif args.action == "assess":
        res = run_assessment(
            s,
            manuscript_path=args.manuscript,
            companion_path=args.companion,
            sections=_split_csv(args.sections),
            project=args.project,
        )
        if args.format == "json":
            output(res)
        else:
            print(f"Assessment {res['assessment_id']} saved to {res['report_path']}")
            for step in res["revision_plan"]:
                print(f"  {step['priority']}. [{step['status']}] {step['recommended_pass']} ({step['capability_tier']}): {'; '.join(step['findings'])}")
    elif args.action == "start":
        res = start_editorial_pass(
            s,
            pass_type=args.pass_type,
            manuscript_path=args.manuscript,
            companion_path=args.companion,
            sections=_split_csv(args.sections),
            proof_ledger_path=args.proof_ledger,
            project=args.project,
            max_attempts=args.max_attempts,
            max_review_cycles=args.max_review_cycles,
            researcher=args.researcher,
            activate_editorial=args.activate_editorial,
            note=args.note,
        )
        if args.format == "json":
            output(res)
        else:
            p = res["pass"]
            print(f"Started editorial pass {p['id']} ({p['pass_type']}) | edit={p['edit_task_id']} verify={p['verify_task_id']} baseline={p['baseline_id']} tier={res['capability_tier']}")
    elif args.action == "status":
        res = editorial_status(s, pass_id=args.pass_id, project=args.project)
        if args.format == "json":
            output(res)
        else:
            if args.pass_id:
                p = res["pass"]
                print(f"{p['id']} [{p['status']}] {p['pass_type']} | edit={p['edit_task_id']} verify={p['verify_task_id']} baseline={p['baseline_id']}")
            else:
                print(f"Lifecycle: {res['lifecycle']['phase']} | Passes: {len(res['passes'])}")
                for p in res["passes"]:
                    print(f"  {p['id']} [{p['status']}] {p['pass_type']} | edit={p['edit_task_id']} verify={p['verify_task_id']}")
    elif args.action == "verify":
        res = verify_editorial_pass(
            s,
            args.pass_id,
            notation_map_path=args.notation_map,
            build_pdf=args.build_pdf,
        )
        if args.format == "json":
            output(res)
        else:
            v = res["verification"]
            print(f"Verified {res['pass_id']}: modified={v['manuscript_modified']} status={v['comparison']['scientific_equivalence_status']}")
    elif args.action == "report":
        res = generate_editorial_report(s, args.pass_id, output_dir=args.output_dir)
        if args.format == "json":
            output(res)
        else:
            print(f"Generated 9 deliverables for {res['pass_id']} in {res['deliverables_dir']}")
    elif args.action == "accept":
        res = accept_editorial_pass(
            s,
            args.pass_id,
            researcher=args.researcher,
            note=args.note,
            handoff_id=args.handoff_id,
        )
        output(res) if args.format == "json" else print(f"Accepted editorial pass {res['id']}")
    elif args.action == "rework":
        res = rework_editorial_pass(
            s,
            args.pass_id,
            researcher=args.researcher,
            reason=args.reason,
            sections=_split_csv(args.sections),
        )
        output(res) if args.format == "json" else print(f"Requested rework for {args.pass_id} (prompt revision {res['new_prompt_revision']})")
    elif args.action == "flag-scientific":
        res = flag_scientific_concern(
            s,
            args.pass_id,
            title=args.title,
            objective=args.objective,
            acceptance=args.acceptance,
            actor=args.actor,
            return_to_scientific=args.return_to_scientific,
            researcher=args.researcher,
        )
        output(res) if args.format == "json" else print(f"Flagged scientific concern -> created task {res['scientific_task_id']}")


def _handle_usage(s: Store, args) -> None:
    if args.action == "summary":
        rep = usage_summary_report(s, period=args.period, since=args.since, until=args.until, project=args.project, tz=args.tz)
        output(rep) if args.format == "json" else print(format_usage_summary(rep))
    elif args.action == "sources":
        if args.source_action == "list":
            rows = probe_external_sources(s)
            if args.format == "json":
                output(rows)
            else:
                for r in rows:
                    state = "enabled" if r["enabled"] else "disabled"
                    avail = "local_found" if r["local_default_available"] else "manual_path"
                    print(f"{r['source']} [{state}] provider={r['provider']} platform={r['platform']} ({avail}) accuracy={r['expected_accuracy']}")
        elif args.source_action == "enable":
            res = configure_import_source(s, args.source, enabled=True, source_path=args.path, default_project=args.project)
            output(res) if args.format == "json" else print(f"Enabled external usage source: {res['source_name']}")
        elif args.source_action == "disable":
            res = configure_import_source(s, args.source, enabled=False)
            output(res) if args.format == "json" else print(f"Disabled external usage source: {res['source_name']}")
    elif args.action == "import":
        res = import_external_usage(
            s,
            args.source,
            path=args.path,
            project=args.project,
            estimate_tokens=args.estimate_tokens,
            allow_external=args.allow_external,
        )
        if args.format == "json":
            output(res)
        else:
            print(f"Imported {res.get('imported', 0)} record(s) from {res['source']} (duplicates={res.get('skipped_duplicate', 0)}, orchestrator_overlap={res.get('skipped_orchestrator_overlap', 0)})")
    elif args.action == "export":
        if args.format == "json":
            rep = usage_summary_report(s, period=args.period, since=args.since, until=args.until, project=args.project)
            dest = export_usage_json(rep, args.output)
            print(f"Exported JSON usage summary to {dest}")
        else:
            dest, count = export_usage_csv(s, args.output, period=args.period, since=args.since, until=args.until, project=args.project)
            print(f"Exported {count} CSV usage record(s) to {dest}")
    elif args.action == "dashboard":
        if args.serve:
            print(f"Serving local usage dashboard on http://{args.host}:{args.port} (Ctrl+C to stop)")
            serve_usage_dashboard(s, host=args.host, port=args.port, period=args.period, tz=args.tz)
        else:
            dest = args.output or str(s.directory / "usage-dashboard.html")
            written = write_usage_dashboard(s, dest, period=args.period, since=args.since, until=args.until, project=args.project, tz=args.tz)
            print(f"Wrote local usage dashboard to {written}")
    elif args.action == "budget":
        if args.budget_action == "list":
            rows = list_usage_budgets(s)
            if args.format == "json":
                output(rows)
            else:
                for b in rows:
                    print(f"{b['id']} scope={b['scope_kind']}:{b['scope_value']} period={b['period']} max_tok={b['max_tokens']} max_req={b['max_requests']} max_dur={b['max_duration_seconds']} action={b['action_on_exceed']}")
                if not rows:
                    print("No usage budgets configured.")
        elif args.budget_action == "check":
            res = evaluate_budgets(s)
            output(res) if args.format == "json" else print(f"Budgets: {len(res['budgets'])} | Warnings: {len(res['warnings'])} | Exceeded: {len(res['exceeded'])}")
        elif args.budget_action == "set":
            res = set_usage_budget(
                s,
                scope_kind=args.scope,
                scope_value=args.value,
                period=args.period,
                max_tokens=args.max_tokens,
                max_requests=args.max_requests,
                max_duration_seconds=args.max_duration_seconds,
                warn_threshold_ratio=args.warn_ratio,
                action_on_exceed=args.exceed_action,
            )
            output(res) if args.format == "json" else print(f"Configured budget {res['id']}")
        elif args.budget_action == "remove":
            removed = remove_usage_budget(s, args.budget_id)
            print(f"Removed {removed} budget(s)")
    elif args.action == "optimize":
        rep = usage_optimization_report(s, period=args.period, since=args.since, until=args.until)
        if args.format == "json":
            output(rep)
        else:
            print("Usage Optimization Recommendations:")
            for rec in rep["recommendations"]:
                print(f"  - {rec}")
    elif args.action == "record":
        import uuid as _uuid
        dkey = args.dedupe_key or f"manual:{_uuid.uuid4().hex[:12]}"
        res = record_usage_event(
            s,
            dedupe_key=dkey,
            source_category="external",
            source_name="manual",
            provider=args.provider,
            platform=args.platform,
            model=args.model,
            reasoning_level=args.reasoning_level,
            project=args.project,
            task=args.task,
            role="external",
            work_category=args.work_category,
            input_tokens=args.input_tokens,
            output_tokens=args.output_tokens,
            cached_input_tokens=args.cached_input_tokens,
            reasoning_tokens=args.reasoning_tokens,
            token_accuracy=args.accuracy,
            estimation_method=args.estimation_method,
            requests_count=args.requests,
            duration_seconds=args.duration_seconds,
            spend_verification="unknown",
        )
        output(res) if args.format == "json" else print(f"Recorded manual usage entry: {res.get('id') or res.get('skipped_reason')}")


def _handle_portfolio(s: Store, args) -> None:
    if args.action == "register":
        res = register_portfolio_project(
            s,
            args.project_id,
            args.workspace,
            display_name=args.name,
            repository=args.repo,
            target_journal=args.journal,
            submission_status=args.submission_status,
            priority=args.priority,
            due=args.due,
        )
        output(res) if args.format == "json" else print(f"Registered portfolio project {res['project_id']}")
    elif args.action == "unregister":
        removed = unregister_portfolio_project(s, args.project_id)
        print(f"Unregistered {removed} project(s)")
    elif args.action == "list":
        rows = list_portfolio_projects(s)
        if args.format == "json":
            output(rows)
        else:
            for r in rows:
                print(f"{r['project_id']} [P{r['priority']}] {r['display_name']} | repo={r.get('repository') or '-'} | submission={r['submission_status']} | sync={r['last_sync_status']}")
            if not rows:
                print("No portfolio projects registered.")
    elif args.action in ("status", "report"):
        rep = portfolio_dashboard_report(s, project_id=args.project, usage_period=args.period)
        rendered = json.dumps(rep, indent=2, sort_keys=True) + "\n" if args.format == "json" else format_portfolio_report(rep) + "\n"
        if args.action == "report" and args.output:
            dest = Path(args.output)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(rendered, encoding="utf-8")
            print(f"Wrote portfolio report to {dest}")
        else:
            output(rep) if args.format == "json" else print(format_portfolio_report(rep))
    elif args.action == "milestone":
        if args.ms_action == "add":
            res = add_portfolio_milestone(
                s,
                args.project_id,
                args.title,
                due=args.due,
                status=args.status,
                linked_task=args.task,
                notes=args.notes,
            )
            output(res) if args.format == "json" else print(f"Added milestone {res['id']} to {res['project_id']}")
        elif args.ms_action == "list":
            rows = list_portfolio_milestones(s, project_id=args.project)
            if args.format == "json":
                output(rows)
            else:
                for m in rows:
                    print(f"{m['id']} [{m['status']}] {m['project_id']} due={m.get('due') or '-'} | {m['title']}")
                if not rows:
                    print("No portfolio milestones recorded.")
        elif args.ms_action == "update":
            res = update_portfolio_milestone(s, args.milestone_id, status=args.status, notes=args.notes)
            output(res) if args.format == "json" else print(f"Updated milestone {res['id']} -> {res['status']}")


def _resolve_dashboard_cfg(s: Store, args) -> dict:
    if getattr(args, "config", None):
        return read_json(args.config)
    saved = load_dashboard_config(s, name=getattr(args, "name", "default"))
    if saved is None:
        raise ResearchError("No saved dashboard config found; pass --config PATH or run `research dashboard configure --config PATH`")
    return saved


def _handle_dashboard(s: Store, args) -> None:
    if args.action == "configure":
        res = configure_dashboard_from_file(s, args.config, name=args.name)
        output(res) if args.format == "json" else print(f"Saved dashboard configuration '{res['name']}'")
    elif args.action == "plan":
        cfg = _resolve_dashboard_cfg(s, args)
        res = plan_dashboard_sync(s, cfg)
        if args.format == "json":
            output(res)
        else:
            print(f"Dashboard Sync Plan ({res['repository']} | export_level={res['export_level']})")
            print(f"- Outbound actions: {len(res['outbound_actions'])} | Inbound updates: {len(res['inbound_updates'])} | Imports: {len(res['inbound_imports'])}")
            print(f"- Conflicts: {len(res['conflicts'])} | Anomalies: {len(res['anomalies'])} | Ignored non-research: {res['ignored_non_research_count']}")
            print(f"- Approval digest: {res['approval_digest']}")
    elif args.action == "sync":
        cfg = _resolve_dashboard_cfg(s, args)
        res = apply_dashboard_sync(s, cfg, approve_digest=args.approve_digest, auto_safe=args.auto_safe)
        output(res) if args.format == "json" else print(f"Synced dashboard {res['repository']} (created={len(res['created_issues'])}, updated={len(res['updated_issues'])}, imported={len(res['imported_tasks'])})")
    elif args.action == "trigger-editorial":
        res = trigger_portfolio_editorial_pass(
            s,
            args.project_id,
            researcher=args.researcher,
            pass_type=args.pass_type,
            sections=_split_csv(args.sections),
            manuscript_path=args.manuscript,
            activate_editorial=args.activate_editorial,
            note=args.note,
        )
        output(res) if args.format == "json" else print(f"Triggered editorial pass for {res['project_id']} (authorized by {res['authorized_by']})")
