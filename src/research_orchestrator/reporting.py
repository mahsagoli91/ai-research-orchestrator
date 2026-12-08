"""Concise unattended/overnight reporting without fabricating quotas or results."""
from __future__ import annotations

import json
from typing import Any

from .isolation import inspect_workspace
from .policy import is_non_schedulable_task_type, redact_sensitive
from .runtime_state import (
    ensure_runtime_schema,
    get_provider_capacity,
    get_task_settings_map,
    list_active_reservations,
    list_decisions,
    runtime_tables_present,
)
from .store import Store


def overnight_report(
    store: Store,
    *,
    run_id: str | None = None,
    now_dt=None,
) -> dict[str, Any]:
    """Summarize execution attempts, failovers, reviews, changes, and spending uncertainties."""
    tasks = store.status()
    task_map = {t["id"]: t for t in tasks}

    with store.transaction() as db:
        if not runtime_tables_present(db):
            ensure_runtime_schema(db)
        if run_id is None:
            run_row = db.execute("SELECT * FROM execution_runs ORDER BY rowid DESC LIMIT 1").fetchone()
            run_id = run_row["id"] if run_row else None
        else:
            run_row = db.execute("SELECT * FROM execution_runs WHERE id=?", (run_id,)).fetchone()
        run_info = dict(run_row) if run_row else None

        if run_id:
            attempts = [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM execution_attempts WHERE run_id=? ORDER BY rowid", (run_id,)
                ).fetchall()
            ]
        else:
            attempts = []

        checkpoints = [
            dict(r)
            for r in db.execute(
                "SELECT task, attempt_id, agent, source, valid, machine_evidence_json, created FROM checkpoints ORDER BY rowid"
            ).fetchall()
        ]
        events = [
            dict(r)
            for r in db.execute("SELECT task, action, detail, created FROM events ORDER BY id").fetchall()
        ]

    settings_map = get_task_settings_map(store)
    capacity = get_provider_capacity(store, now_dt=now_dt)
    active_reservations = list_active_reservations(store, now_dt=now_dt)

    attempted_ids = sorted({a["task"] for a in attempts})
    time_per_agent: dict[str, float] = {}
    agent_switches: list[dict[str, Any]] = []
    usage_limit_interruptions: list[dict[str, Any]] = []
    failed_attempts: list[dict[str, Any]] = []
    changed_files: set[str] = set()
    branches: set[str] = set()
    commits: set[str] = set()
    conflicts: list[dict[str, Any]] = []
    total_additional_spend = 0.0
    billing_uncertainties: list[str] = []
    prompt_chars_total = 0
    output_chars_total = 0
    in_tok_total = 0
    out_tok_total = 0
    saw_in_tok = False
    saw_out_tok = False
    session_resumes_reused = 0
    det_short_circuits = 0

    last_agent_by_task: dict[str, str] = {}
    attempt_ids_in_run = {a["id"] for a in attempts}

    for a in attempts:
        ag = a["agent"]
        time_per_agent[ag] = round(time_per_agent.get(ag, 0.0) + float(a.get("duration_seconds") or 0.0), 3)
        total_additional_spend += float(a.get("estimated_additional_spend") or 0.0)
        prompt_chars_total += int(a.get("prompt_chars") or 0)
        output_chars_total += int(a.get("output_chars") or 0)
        if a.get("input_tokens") is not None:
            in_tok_total += int(a["input_tokens"])
            saw_in_tok = True
        if a.get("output_tokens") is not None:
            out_tok_total += int(a["output_tokens"])
            saw_out_tok = True
        if a.get("session_reused"):
            session_resumes_reused += 1
        if a.get("outcome") == "deterministic_precheck_fail":
            det_short_circuits += 1
        if a.get("branch"):
            branches.add(a["branch"])
        if a.get("end_commit"):
            commits.add(a["end_commit"])
        if a["role"] == "implement":
            prev = last_agent_by_task.get(a["task"])
            if prev and prev != ag:
                agent_switches.append({"task": a["task"], "from": prev, "to": ag, "attempt_id": a["id"]})
            last_agent_by_task[a["task"]] = ag
        if a.get("outcome") == "usage_limit":
            usage_limit_interruptions.append({"task": a["task"], "agent": ag, "quota_group": a["quota_group"], "attempt_id": a["id"]})
        if a["status"] != "succeeded":
            failed_attempts.append(
                {
                    "attempt_id": a["id"],
                    "task": a["task"],
                    "role": a["role"],
                    "agent": ag,
                    "outcome": a.get("outcome") or a["status"],
                    "error": redact_sensitive(a.get("error_summary", "")),
                }
            )
        if a["agent"] in ("claude", "codex"):
            note = (
                f"{a['agent']}: CLI subscription login verified locally, but server-side extra-usage credits cannot be verified without account dashboard inspection."
            )
            if note not in billing_uncertainties:
                billing_uncertainties.append(note)

    for cp in checkpoints:
        if run_id and cp["attempt_id"] not in attempt_ids_in_run and cp["source"] != "crash_recovery":
            continue
        me = json.loads(cp["machine_evidence_json"])
        for f in me.get("all_changed_files", []):
            changed_files.add(f)
        cc = me.get("conflict_check")
        if isinstance(cc, dict) and cc.get("has_conflicts"):
            conflicts.append({"task": cp["task"], "conflicts": cc})

    scientific_tasks = [
        t for t in tasks
        if not is_non_schedulable_task_type(settings_map.get(t["id"], {}).get("task_type"))
    ]
    awaiting_review = [t["id"] for t in scientific_tasks if t["status"] == "review"]
    ai_reviewed = sorted(
        t["id"]
        for t in scientific_tasks
        if t["status"] in ("review", "approved")
        and t.get("review_decisions")
        and all(d == "pass" for d in t["review_decisions"])
    )
    delegated_accepted = sorted(
        t["id"]
        for t in scientific_tasks
        if t["status"] == "review"
        and settings_map.get(t["id"], {}).get("delegated_accepted")
        and settings_map.get(t["id"], {}).get("delegated_accepted_handoff_id") == t.get("handoff_id")
    )
    human_approved = sorted(t["id"] for t in scientific_tasks if t["status"] == "approved")
    completed_verified = sorted(set(human_approved) | set(ai_reviewed))
    decisions_rows = list_decisions(store)
    if run_id:
        run_decisions = [d for d in decisions_rows if d.get("run_id") in (run_id, None)]
    else:
        run_decisions = decisions_rows
    needing_human = [
        {"task": tid, "reason": cfg["human_decision_reason"]}
        for tid, cfg in sorted(settings_map.items())
        if cfg.get("needs_human_decision")
    ]
    waiting_capable = sorted(
        t["id"]
        for t in scientific_tasks
        if t["status"] in ("ready", "waiting")
        and settings_map.get(t["id"], {}).get("fallback_policy") == "wait_for_capable"
    )
    recovery_actions = [
        {"task": e["task"], "action": e["action"], "created": e["created"]}
        for e in events
        if e["action"] in ("crash_recovered", "orphaned_task_recovered")
    ]

    verification_results = []
    for t in tasks:
        if t["id"] in attempted_ids or t["review_decisions"]:
            verification_results.append({"task": t["id"], "status": t["status"], "review_decisions": t["review_decisions"]})

    known_resets = {
        qg: {"status": info["status"], "unavailable_until": info["unavailable_until"] or "unknown"}
        for qg, info in sorted(capacity.items())
        if info["status"] != "available"
    }

    next_actions: list[str] = []
    for item in needing_human:
        next_actions.append(f"Inspect {item['task']} requiring human decision: {item['reason']}")
    for tid in awaiting_review:
        t = task_map[tid]
        decs = t.get("review_decisions") or []
        if decs and all(d == "pass" for d in decs) and t.get("handoff_id") is not None:
            next_actions.append(
                f"Review deliverables for {tid} and approve: research approve {tid} --researcher <name> --handoff-id {t['handoff_id']} --note \"Verified\""
            )
        elif not decs:
            next_actions.append(f"Run independent verification for {tid} (awaiting review)")
    if not next_actions:
        next_actions.append("Inspect `research status` and queue additional tasks if needed.")

    recovered_groups = {
        qg: {"recovery_count": int(info.get("recovery_count") or 0), "last_recovered_at": info.get("last_recovered_at")}
        for qg, info in sorted(capacity.items())
        if int(info.get("recovery_count") or 0) > 0
    }
    quota_recoveries_total = sum(v["recovery_count"] for v in recovered_groups.values())

    ws_status = inspect_workspace(store.root)
    return {
        "run_id": run_id,
        "run": {k: v for k, v in run_info.items() if k in ("id", "status", "started_at", "ended_at", "deadline_at")} if run_info else None,
        "tasks_attempted": attempted_ids,
        "tasks_completed_or_verified": completed_verified,
        "tasks_ai_reviewed": ai_reviewed,
        "tasks_delegated_accepted": delegated_accepted,
        "tasks_human_approved": human_approved,
        "tasks_waiting_for_capable_capacity": waiting_capable,
        "tasks_awaiting_review": sorted(awaiting_review),
        "tasks_requiring_human_decision": needing_human,
        "autonomous_decisions": run_decisions,
        "active_reservations": active_reservations,
        "quota_recoveries": {"total": quota_recoveries_total, "quota_groups": recovered_groups},
        "token_efficiency": {
            "prompt_chars_total": prompt_chars_total,
            "output_chars_total": output_chars_total,
            "reported_input_tokens": in_tok_total if saw_in_tok else None,
            "reported_output_tokens": out_tok_total if saw_out_tok else None,
            "session_resumes_reused": session_resumes_reused,
            "deterministic_precheck_short_circuits": det_short_circuits,
        },
        "time_spent_seconds_per_agent": time_per_agent,
        "agent_switches": agent_switches,
        "usage_limit_interruptions": usage_limit_interruptions,
        "known_capacity_resets": known_resets,
        "failed_attempts": failed_attempts,
        "recovery_actions": recovery_actions,
        "verification_results": verification_results,
        "changed_files": sorted(changed_files),
        "branches": sorted(branches),
        "commits": sorted(commits),
        "outstanding_conflicts": conflicts,
        "workspace_uncommitted_changes": ws_status.get("has_uncommitted", False),
        "estimated_additional_spend_usd": round(total_additional_spend, 4),
        "billing_uncertainties": billing_uncertainties,
        "quota_visibility_note": "Remaining provider subscription quota counts are not reported because local CLIs do not reliably expose exact remaining capacity.",
        "recommended_next_actions": next_actions,
    }


def format_overnight_report(report: dict[str, Any]) -> str:
    te = report.get("token_efficiency", {})
    tok_note = (
        f"in={te['reported_input_tokens']}/out={te['reported_output_tokens']}"
        if te.get("reported_input_tokens") is not None or te.get("reported_output_tokens") is not None
        else "unreported"
    )
    lines = [
        f"Overnight Execution Report (run_id: {report.get('run_id') or 'none'})",
        f"- Attempted tasks ({len(report['tasks_attempted'])}): {', '.join(report['tasks_attempted']) or 'none'}",
        f"- AI-reviewed ({len(report.get('tasks_ai_reviewed', []))}): {', '.join(report.get('tasks_ai_reviewed', [])) or 'none'} | Delegated-accepted ({len(report.get('tasks_delegated_accepted', []))}): {', '.join(report.get('tasks_delegated_accepted', [])) or 'none'} | Human-approved ({len(report.get('tasks_human_approved', []))}): {', '.join(report.get('tasks_human_approved', [])) or 'none'}",
        f"- Awaiting review ({len(report['tasks_awaiting_review'])}): {', '.join(report['tasks_awaiting_review']) or 'none'}",
        f"- Autonomous decisions ({len(report.get('autonomous_decisions', []))}) | Needs human decision ({len(report['tasks_requiring_human_decision'])})",
        f"- Reservations ({len(report.get('active_reservations', []))}) | Quota recoveries: {report.get('quota_recoveries', {}).get('total', 0)}",
        f"- Token efficiency: prompt_chars={te.get('prompt_chars_total', 0)}, output_chars={te.get('output_chars_total', 0)}, session_resumes={te.get('session_resumes_reused', 0)}, precheck_skips={te.get('deterministic_precheck_short_circuits', 0)}, tokens={tok_note}",
        f"- Time per agent (s): {json.dumps(report['time_spent_seconds_per_agent'])}",
        f"- Agent switches: {len(report['agent_switches'])} | Usage-limit interruptions: {len(report['usage_limit_interruptions'])}",
        f"- Failed attempts: {len(report['failed_attempts'])} | Recovery actions: {len(report['recovery_actions'])}",
        f"- Changed files ({len(report['changed_files'])}): {', '.join(report['changed_files'][:15]) or 'none'}",
        f"- Branches: {', '.join(report['branches']) or 'none'} | Outstanding conflicts: {len(report['outstanding_conflicts'])}",
        f"- Estimated additional spend: ${report['estimated_additional_spend_usd']:.2f}",
        f"- Note: {report['quota_visibility_note']}",
    ]
    if report["recommended_next_actions"]:
        lines.append("\nRecommended Next Actions:")
        for act in report["recommended_next_actions"]:
            lines.append(f"  - {act}")
    return "\n".join(lines)
