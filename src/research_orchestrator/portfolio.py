"""Cross-workspace academic portfolio aggregation, views, reports, and editorial triggers.

Each registered research workspace retains its own authoritative SQLite store,
scientific records, and independent verification history. Portfolio views
clearly distinguish AI-reviewed, delegated-accepted, and human-approved work
and never display misleading scientific completion percentages.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Mapping

from .editorial import start_editorial_pass
from .editorial_state import (
    editorial_tables_present,
    get_editorial_config,
    get_lifecycle,
    list_editorial_passes,
)
from .policy import is_non_schedulable_task_type, redact_sensitive
from .portfolio_state import (
    get_portfolio_project,
    list_portfolio_milestones,
    list_portfolio_projects,
)
from .runtime_state import (
    get_provider_capacity,
    get_task_dependencies,
    get_task_settings_map,
    list_active_reservations,
    list_agent_configs,
    runtime_tables_present,
)
from .store import ResearchError, Store, identity
from .usage_analytics import QUOTA_CAPACITY_DISCLAIMER, usage_summary_report


NO_SCIENTIFIC_PERCENTAGE_NOTE = (
    "Scientific completion percentages are intentionally omitted because task counts do not "
    "measure scientific validity, proof soundness, or publication readiness."
)
APPROVAL_DISTINCTION_NOTE = (
    "AI-reviewed, delegated-accepted, and human-approved tasks are tracked separately. "
    "Only explicit researcher approval constitutes scientific acceptance."
)


def _agent_meets_caps(agent_cfg: Mapping[str, Any], required_caps: list[str]) -> bool:
    if not required_caps:
        return True
    have = {str(c).casefold() for c in agent_cfg.get("capabilities", [])}
    return all(str(c).casefold() in have for c in required_caps)


def inspect_registered_project(
    proj: Mapping[str, Any],
    *,
    now_dt: datetime | None = None,
    usage_period: str = "historical",
) -> dict[str, Any]:
    """Read live status, editorial state, verification queues, and usage from one workspace."""
    pid = str(proj["project_id"])
    ws_path = Path(str(proj["workspace_path"]))
    if not ws_path.is_dir() or not (ws_path / ".research" / "state.sqlite3").is_file():
        return {
            "project_id": pid,
            "display_name": proj["display_name"],
            "repository": proj.get("repository"),
            "workspace_accessible": False,
            "error": "Registered workspace is missing or uninitialized",
            "lifecycle_phase": "unknown",
            "target_journal": proj.get("target_journal", ""),
            "submission_status": proj.get("submission_status", "not_submitted"),
            "priority": proj.get("priority", 50),
            "due": proj.get("due"),
            "last_sync_at": proj.get("last_sync_at"),
            "last_sync_status": proj.get("last_sync_status", "never"),
        }

    ws_store = Store(ws_path)
    tasks = ws_store.status()

    with ws_store.transaction() as db:
        has_runtime = runtime_tables_present(db)
        has_editorial = editorial_tables_present(db)

    settings_map = get_task_settings_map(ws_store) if has_runtime else {}
    deps = get_task_dependencies(ws_store) if has_runtime else {}
    capacity = get_provider_capacity(ws_store, now_dt=now_dt) if has_runtime else {}
    reservations = list_active_reservations(ws_store, now_dt=now_dt) if has_runtime else []
    agents = list_agent_configs(ws_store) if has_runtime else []

    lifecycle = get_lifecycle(ws_store, project="default") if has_editorial else {"phase": "scientific_development", "pending_recommendations": []}
    ed_cfg = get_editorial_config(ws_store, project="default") if has_editorial else None
    ed_passes = list_editorial_passes(ws_store) if has_editorial else []

    usage = usage_summary_report(ws_store, period=usage_period, now_dt=now_dt)

    # Classify tasks rigorously
    active_ai: list[dict[str, Any]] = []
    completed_tasks: list[dict[str, Any]] = []
    ai_reviewed: list[dict[str, Any]] = []
    delegated_accepted: list[dict[str, Any]] = []
    human_approved: list[dict[str, Any]] = []
    waiting_quota: list[dict[str, Any]] = []
    blocked_capability: list[dict[str, Any]] = []
    decisions_needed: list[dict[str, Any]] = []
    approval_queue: list[dict[str, Any]] = []
    deadlines: list[dict[str, Any]] = []

    enabled_agents = [a for a in agents if a.get("enabled")]
    cooled_qgs = {qg for qg, info in capacity.items() if info.get("status") != "available"}
    reserved_agents = {identity(r["target_name"]) for r in reservations if r.get("target_kind") == "agent"}
    reserved_qgs = {str(r["target_name"]) for r in reservations if r.get("target_kind") == "quota_group"}

    management_records = 0
    scientific_total = 0
    for t in tasks:
        tid = t["id"]
        st = t["status"]
        cfg = settings_map.get(tid, {})
        if is_non_schedulable_task_type(cfg.get("task_type")):
            management_records += 1
            continue
        scientific_total += 1
        revs = t.get("review_decisions") or []
        is_ai_passed = bool(revs) and all(d == "pass" for d in revs)
        is_delegated = bool(
            st == "review"
            and cfg.get("delegated_accepted")
            and cfg.get("delegated_accepted_handoff_id") == t.get("handoff_id")
        )
        base_item = {
            "project_id": pid,
            "task_id": tid,
            "title": t["title"],
            "status": st,
            "priority": int(cfg.get("priority", 50)),
            "due": t.get("due"),
            "handoff_id": t.get("handoff_id"),
            "review_decisions": revs,
        }

        if t.get("due") and st != "approved":
            deadlines.append({"project_id": pid, "kind": "task", "id": tid, "title": t["title"], "due": t["due"], "status": st})

        if st == "running":
            active_ai.append(base_item)
        if st in ("review", "approved"):
            completed_tasks.append(base_item)
        if st == "approved":
            human_approved.append(base_item)
        else:
            if is_delegated:
                delegated_accepted.append({**base_item, "delegated_by": cfg.get("delegated_accepted_by", "")})
            elif is_ai_passed and st == "review":
                ai_reviewed.append(base_item)
            if is_ai_passed and st == "review":
                approval_queue.append(
                    {
                        **base_item,
                        "kind": "task_approval",
                        "delegated_accepted": is_delegated,
                        "verification_state": "delegated_accepted_awaiting_human" if is_delegated else "ai_reviewed_awaiting_human",
                    }
                )

        if cfg.get("needs_human_decision"):
            decisions_needed.append(
                {
                    "project_id": pid,
                    "kind": "task_decision",
                    "task_id": tid,
                    "reason": cfg.get("human_decision_reason", ""),
                }
            )

        if st in ("ready", "waiting"):
            req_caps = list(cfg.get("required_capabilities") or [])
            capable_enabled = [a for a in enabled_agents if _agent_meets_caps(a, req_caps)]
            if enabled_agents and not capable_enabled:
                blocked_capability.append(
                    {**base_item, "required_capabilities": req_caps, "reason": "no_enabled_agent_meets_capabilities"}
                )
            elif capable_enabled:
                available_capable = [
                    a for a in capable_enabled
                    if a["quota_group"] not in cooled_qgs
                    and a["quota_group"] not in reserved_qgs
                    and identity(a["name"]) not in reserved_agents
                ]
                if not available_capable:
                    waiting_quota.append(
                        {
                            **base_item,
                            "blocked_quota_groups": sorted({a["quota_group"] for a in capable_enabled}),
                            "reason": "waiting_for_quota_or_reservation",
                        }
                    )

    for rec in lifecycle.get("pending_recommendations", []):
        decisions_needed.append(
            {
                "project_id": pid,
                "kind": "lifecycle_transition_recommendation",
                "recommendation_id": rec.get("id"),
                "to_phase": rec.get("to_phase"),
                "actor": rec.get("actor"),
                "reason": rec.get("rationale", ""),
            }
        )

    # Editorial views (B6 & B7)
    ed_ready: list[dict[str, Any]] = []
    ed_in_progress: list[dict[str, Any]] = []
    ed_awaiting_verify: list[dict[str, Any]] = []
    ed_awaiting_accept: list[dict[str, Any]] = []

    active_pass_states = {"draft", "assessed", "revising", "rework_requested"}
    verify_pass_states = {"revised", "awaiting_verification"}
    for ep in ed_passes:
        ep_item = {
            "project_id": pid,
            "pass_id": ep["id"],
            "mode": ep.get("mode"),
            "status": ep.get("status"),
            "manuscript_path": ep.get("manuscript_path"),
            "task_id": ep.get("task_id"),
            "verification_status": ep.get("verification_status"),
            "updated": ep.get("updated"),
        }
        st_ep = str(ep.get("status") or "")
        if st_ep in active_pass_states:
            ed_in_progress.append(ep_item)
        elif st_ep in verify_pass_states:
            ed_awaiting_verify.append(ep_item)
        elif st_ep == "verified":
            ed_awaiting_accept.append(ep_item)
            approval_queue.append(
                {
                    "project_id": pid,
                    "kind": "editorial_acceptance",
                    "pass_id": ep["id"],
                    "task_id": ep.get("task_id"),
                    "verification_state": "editorial_verified_awaiting_researcher",
                }
            )
        if ep.get("remaining_author_decisions"):
            decisions_needed.append(
                {
                    "project_id": pid,
                    "kind": "editorial_author_decisions",
                    "pass_id": ep["id"],
                    "reason": f"{len(ep['remaining_author_decisions'])} remaining author decision(s)",
                }
            )

    phase = str(lifecycle.get("phase") or "scientific_development")
    if phase in ("scientific_verification", "editorial_refinement") and not ed_in_progress and not ed_awaiting_verify:
        ed_ready.append(
            {
                "project_id": pid,
                "display_name": proj["display_name"],
                "lifecycle_phase": phase,
                "manuscript_path": ed_cfg.get("manuscript_path") if isinstance(ed_cfg, dict) else None,
                "target_journal": proj.get("target_journal") or (ed_cfg.get("target_journal") if isinstance(ed_cfg, dict) else ""),
            }
        )

    return {
        "project_id": pid,
        "display_name": proj["display_name"],
        "repository": proj.get("repository"),
        "workspace_accessible": True,
        "lifecycle_phase": phase,
        "target_journal": proj.get("target_journal", ""),
        "submission_status": proj.get("submission_status", "not_submitted"),
        "priority": int(proj.get("priority", 50)),
        "due": proj.get("due"),
        "last_sync_at": proj.get("last_sync_at"),
        "last_sync_status": proj.get("last_sync_status", "never"),
        "task_counts": {
            "total": scientific_total,
            "management_records": management_records,
            "active_ai": len(active_ai),
            "completed_or_in_review": len(completed_tasks),
            "ai_reviewed": len(ai_reviewed),
            "delegated_accepted": len(delegated_accepted),
            "human_approved": len(human_approved),
            "waiting_quota": len(waiting_quota),
            "blocked_capability": len(blocked_capability),
            "dependencies_count": sum(len(v) for v in deps.values()),
        },
        "active_ai_tasks": active_ai,
        "completed_ai_tasks": completed_tasks,
        "ai_reviewed_tasks": ai_reviewed,
        "delegated_accepted_tasks": delegated_accepted,
        "human_approved_tasks": human_approved,
        "tasks_waiting_quota": waiting_quota,
        "tasks_blocked_capability": blocked_capability,
        "researcher_decisions_required": decisions_needed,
        "approval_queue": approval_queue,
        "deadlines": deadlines,
        "editorial": {
            "ready_for_editorial": ed_ready,
            "in_progress": ed_in_progress,
            "awaiting_verification": ed_awaiting_verify,
            "awaiting_acceptance": ed_awaiting_accept,
            "total_passes": len(ed_passes),
        },
        "usage_summary": {
            "requests_count": usage["totals"]["requests_count"],
            "measured_or_reported_total_tokens": usage["totals"]["measured_or_reported_total_tokens"],
            "uncached_input_tokens": usage["totals"].get("uncached_input_tokens"),
            "cached_input_tokens": usage["totals"].get("cached_input_tokens"),
            "output_tokens": usage["totals"].get("output_tokens"),
            "locally_estimated_tokens": usage["totals"]["locally_estimated_tokens"],
            "accuracy_breakdown": usage["totals"]["accuracy_breakdown"],
            "spend_status": usage["totals"]["spend_status"],
            "verified_additional_spend_usd": usage["totals"]["verified_additional_spend_usd"],
        },
    }


def _merge_usage_summaries(ws_u: dict[str, Any], hub_bucket: Mapping[str, Any]) -> dict[str, Any]:
    """Merge hub-attributed external usage for a project into its workspace usage summary."""
    def _sum_opt(a: int | None, b: int | None) -> int | None:
        if a is None and b is None:
            return None
        return int(a or 0) + int(b or 0)

    ws_acc = ws_u.get("accuracy_breakdown") or {}
    merged_methods = sorted(
        set(ws_acc.get("estimation_methods") or []) | set(hub_bucket.get("estimation_methods") or [])
    )
    ws_spend = ws_u.get("verified_additional_spend_usd")
    hub_spend = hub_bucket.get("verified_additional_spend_usd")
    if ws_u.get("spend_status") == "verified" and hub_bucket.get("spend_status") == "verified":
        spend_status = "verified"
        verified_spend = round(float(ws_spend or 0.0) + float(hub_spend or 0.0), 4)
    elif ws_u.get("requests_count", 0) == 0 and hub_bucket.get("spend_status") == "verified":
        spend_status = "verified"
        verified_spend = hub_spend
    elif int(hub_bucket.get("requests_count") or 0) == 0 and ws_u.get("spend_status") == "verified":
        spend_status = "verified"
        verified_spend = ws_spend
    else:
        spend_status = "unknown"
        verified_spend = None

    return {
        "requests_count": int(ws_u.get("requests_count") or 0) + int(hub_bucket.get("requests_count") or 0),
        "measured_or_reported_total_tokens": _sum_opt(
            ws_u.get("measured_or_reported_total_tokens"),
            hub_bucket.get("measured_or_reported_total_tokens"),
        ),
        "uncached_input_tokens": _sum_opt(
            ws_u.get("uncached_input_tokens"),
            hub_bucket.get("uncached_input_tokens"),
        ),
        "cached_input_tokens": _sum_opt(
            ws_u.get("cached_input_tokens"),
            hub_bucket.get("cached_input_tokens"),
        ),
        "output_tokens": _sum_opt(
            ws_u.get("output_tokens"),
            hub_bucket.get("output_tokens"),
        ),
        "locally_estimated_tokens": _sum_opt(
            ws_u.get("locally_estimated_tokens"),
            hub_bucket.get("locally_estimated_tokens"),
        ),
        "accuracy_breakdown": {
            "provider_measured": int(ws_acc.get("provider_measured") or 0) + int(hub_bucket.get("provider_measured_records") or 0),
            "locally_estimated": int(ws_acc.get("locally_estimated") or 0) + int(hub_bucket.get("locally_estimated_records") or 0),
            "manual_reported": int(ws_acc.get("manual_reported") or 0) + int(hub_bucket.get("manual_reported_records") or 0),
            "unavailable": int(ws_acc.get("unavailable") or 0) + int(hub_bucket.get("unavailable_token_records") or 0),
            "estimation_methods": merged_methods,
        },
        "spend_status": spend_status,
        "verified_additional_spend_usd": verified_spend,
    }


def portfolio_dashboard_report(
    store: Store,
    *,
    project_id: str | None = None,
    usage_period: str = "historical",
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    """Generate the consolidated multi-workspace academic portfolio dashboard report."""
    projects = [get_portfolio_project(store, project_id)] if project_id else list_portfolio_projects(store)
    milestones = list_portfolio_milestones(store, project_id=project_id)

    inspected = [inspect_registered_project(p, now_dt=now_dt, usage_period=usage_period) for p in projects]
    hub_usage = usage_summary_report(store, period=usage_period, now_dt=now_dt)
    hub_by_project = hub_usage.get("by_project") or {}
    hub_root_resolved = store.root.resolve()
    ws_path_by_pid = {str(p["project_id"]): Path(str(p["workspace_path"])).resolve() for p in projects}

    by_phase: dict[str, list[dict[str, Any]]] = {}
    active_ai: list[dict[str, Any]] = []
    completed_ai: list[dict[str, Any]] = []
    ai_reviewed: list[dict[str, Any]] = []
    delegated_accepted: list[dict[str, Any]] = []
    human_approved: list[dict[str, Any]] = []
    waiting_quota: list[dict[str, Any]] = []
    blocked_capability: list[dict[str, Any]] = []
    decisions_needed: list[dict[str, Any]] = []
    approval_queue: list[dict[str, Any]] = []
    ed_ready: list[dict[str, Any]] = []
    ed_in_progress: list[dict[str, Any]] = []
    ed_awaiting_verify: list[dict[str, Any]] = []
    upcoming_items: list[dict[str, Any]] = []

    total_reqs = 0
    total_measured = 0
    saw_measured = False
    total_estimated = 0
    saw_estimated = False
    usage_by_project: dict[str, dict[str, Any]] = {}

    for p in inspected:
        phase = p.get("lifecycle_phase", "unknown")
        by_phase.setdefault(phase, []).append(
            {
                "project_id": p["project_id"],
                "display_name": p["display_name"],
                "priority": p.get("priority", 50),
                "target_journal": p.get("target_journal", ""),
                "submission_status": p.get("submission_status", "not_submitted"),
                "workspace_accessible": p.get("workspace_accessible", False),
            }
        )
        if p.get("due"):
            upcoming_items.append(
                {"project_id": p["project_id"], "kind": "project_deadline", "id": p["project_id"], "title": p["display_name"], "due": p["due"], "status": phase}
            )
        if not p.get("workspace_accessible"):
            continue
        active_ai.extend(p["active_ai_tasks"])
        completed_ai.extend(p["completed_ai_tasks"])
        ai_reviewed.extend(p["ai_reviewed_tasks"])
        delegated_accepted.extend(p["delegated_accepted_tasks"])
        human_approved.extend(p["human_approved_tasks"])
        waiting_quota.extend(p["tasks_waiting_quota"])
        blocked_capability.extend(p["tasks_blocked_capability"])
        decisions_needed.extend(p["researcher_decisions_required"])
        approval_queue.extend(p["approval_queue"])
        upcoming_items.extend(p["deadlines"])
        ed_ready.extend(p["editorial"]["ready_for_editorial"])
        ed_in_progress.extend(p["editorial"]["in_progress"])
        ed_awaiting_verify.extend(p["editorial"]["awaiting_verification"])

        u = p["usage_summary"]
        pid = p["project_id"]
        if ws_path_by_pid.get(pid) != hub_root_resolved and pid in hub_by_project:
            u = _merge_usage_summaries(u, hub_by_project[pid])
            p["usage_summary"] = u
        usage_by_project[pid] = u
        total_reqs += int(u.get("requests_count") or 0)
        if u.get("measured_or_reported_total_tokens") is not None:
            total_measured += int(u["measured_or_reported_total_tokens"])
            saw_measured = True
        if u.get("locally_estimated_tokens") is not None:
            total_estimated += int(u["locally_estimated_tokens"])
            saw_estimated = True

    for ms in milestones:
        if ms["status"] not in ("achieved", "deferred"):
            upcoming_items.append(
                {
                    "project_id": ms["project_id"],
                    "kind": "milestone",
                    "id": ms["id"],
                    "title": ms["title"],
                    "due": ms.get("due"),
                    "status": ms["status"],
                }
            )
    upcoming_items.sort(key=lambda x: (x.get("due") or "9999", x["project_id"], x["id"]))

    return {
        "generated_at": (now_dt or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds"),
        "projects_count": len(inspected),
        "projects": inspected,
        "projects_by_lifecycle_phase": dict(sorted(by_phase.items())),
        "active_ai_tasks": active_ai,
        "completed_ai_tasks": completed_ai,
        "work_acceptance_breakdown": {
            "ai_reviewed_only": ai_reviewed,
            "delegated_accepted": delegated_accepted,
            "human_approved": human_approved,
        },
        "tasks_waiting_for_quota_recovery": waiting_quota,
        "tasks_blocked_by_insufficient_capabilities": blocked_capability,
        "researcher_decisions_required": decisions_needed,
        "upcoming_milestones_and_deadlines": upcoming_items,
        "editorial_queues": {
            "manuscripts_ready_for_editorial": ed_ready,
            "editorial_in_progress": ed_in_progress,
            "manuscripts_awaiting_verification": ed_awaiting_verify,
        },
        "researcher_approval_queue": approval_queue,
        "portfolio_usage": {
            "period": usage_period,
            "total_requests": total_reqs,
            "total_measured_or_reported_tokens": total_measured if saw_measured else None,
            "total_locally_estimated_tokens": total_estimated if saw_estimated else None,
            "by_project": usage_by_project,
            "quota_capacity_disclaimer": QUOTA_CAPACITY_DISCLAIMER,
        },
        "governance_notes": [
            APPROVAL_DISTINCTION_NOTE,
            NO_SCIENTIFIC_PERCENTAGE_NOTE,
        ],
    }


def format_portfolio_report(report: Mapping[str, Any]) -> str:
    wb = report["work_acceptance_breakdown"]
    eq = report["editorial_queues"]
    pu = report["portfolio_usage"]
    lines = [
        f"Academic Research Portfolio Report ({report['projects_count']} project(s))",
        f"- Active AI tasks: {len(report['active_ai_tasks'])} | Completed/in-review tasks: {len(report['completed_ai_tasks'])}",
        f"- Acceptance distinction: AI-reviewed={len(wb['ai_reviewed_only'])}, Delegated-accepted={len(wb['delegated_accepted'])}, Human-approved={len(wb['human_approved'])}",
        f"- Waiting for quota recovery: {len(report['tasks_waiting_for_quota_recovery'])} | Blocked by capabilities: {len(report['tasks_blocked_by_insufficient_capabilities'])}",
        f"- Researcher decisions required: {len(report['researcher_decisions_required'])} | Researcher approval queue: {len(report['researcher_approval_queue'])}",
        f"- Editorial queues: ready={len(eq['manuscripts_ready_for_editorial'])}, in_progress={len(eq['editorial_in_progress'])}, awaiting_verification={len(eq['manuscripts_awaiting_verification'])}",
        f"- Portfolio AI usage ({pu['period']}): requests={pu['total_requests']}, measured_tokens={pu['total_measured_or_reported_tokens']}, estimated_tokens={pu['total_locally_estimated_tokens']}",
    ]
    if report["projects_by_lifecycle_phase"]:
        lines.append("\nProjects by Lifecycle Phase:")
        for phase, items in report["projects_by_lifecycle_phase"].items():
            names = ", ".join(f"{x['project_id']} (P{x['priority']})" for x in items)
            lines.append(f"  - {phase}: {names}")
    if report["upcoming_milestones_and_deadlines"]:
        lines.append("\nUpcoming Milestones & Deadlines:")
        for item in report["upcoming_milestones_and_deadlines"][:15]:
            lines.append(f"  - [{item['due'] or 'no-due'}] {item['project_id']} ({item['kind']}): {item['title']} [{item['status']}]")
    lines.append(f"\nNote: {NO_SCIENTIFIC_PERCENTAGE_NOTE}")
    return "\n".join(lines)


def trigger_portfolio_editorial_pass(
    store: Store,
    project_id: str,
    *,
    researcher: str,
    pass_type: str = "prose",
    sections: list[str] | None = None,
    manuscript_path: str | None = None,
    activate_editorial: bool = False,
    note: str = "",
) -> dict[str, Any]:
    """Explicitly authorized researcher action to initiate an editorial pass in a registered workspace.

    Delegates directly to `start_editorial_pass` inside the project's authoritative workspace,
    enforcing all human-gated lifecycle transitions and scientific approval safeguards.
    """
    if not str(researcher or "").strip():
        raise ResearchError("Explicit researcher identity is required to initiate an editorial pass")
    proj = get_portfolio_project(store, project_id)
    ws_path = Path(str(proj["workspace_path"]))
    if not ws_path.is_dir() or not (ws_path / ".research" / "state.sqlite3").is_file():
        raise ResearchError(f"Registered workspace for '{project_id}' is not accessible")
    ws_store = Store(ws_path)
    result = start_editorial_pass(
        ws_store,
        pass_type=pass_type,
        manuscript_path=manuscript_path,
        sections=sections,
        project="default",
        researcher=researcher,
        activate_editorial=activate_editorial,
        note=note,
    )
    return {
        "project_id": project_id,
        "authorized_by": researcher,
        "editorial_pass": result,
    }
