"""Deterministic capacity-aware autonomous multi-agent scheduler."""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import signal
import sys
import threading
import time
from typing import Any, Callable, Mapping
import uuid

from researchproof.cli import LedgerError, audit as proof_audit, load as proof_load

from .adapters import (
    AgentAdapter,
    AgentRunRequest,
    AgentRunResult,
    ExecutionOutcome,
    build_adapter_from_config,
    detect_deterministic_blocker,
)
from .checkpoint import (
    build_continuation_prompt,
    build_verification_prompt,
    parse_and_validate_ai_checkpoint,
    parse_review_verdict,
    strip_rework_history,
)
from .isolation import (
    commit_worktree_for_review,
    detect_branch_conflicts,
    ensure_checkpoint_dir,
    hash_workspace_files,
    head_commit,
    inspect_workspace,
    integrate_task_branch,
    is_ancestor,
    is_git_repo,
    prepare_task_workspace,
    preserve_uncommitted_snapshot,
    workspace_lock,
)
from .policy import (
    CAPABILITY_ADVANCED_MATH,
    CAPABILITY_SUPERVISION,
    is_non_schedulable_task_type,
    ExecutionPolicy,
    redact_sensitive,
)
from .reporting import overnight_report
from .runtime_state import (
    acquire_lease,
    clear_delegated_acceptance,
    configure_task,
    count_task_attempts,
    create_execution_run,
    ensure_runtime_schema,
    finish_execution_run,
    get_provider_capacity,
    get_run_control,
    get_task_dependencies,
    get_task_settings_map,
    increment_review_cycle,
    increment_supervision_count,
    iso_utc,
    list_active_reservations,
    list_agent_configs,
    list_decisions,
    mark_quota_available,
    mark_quota_unavailable,
    parse_iso,
    record_attempt_finish,
    record_attempt_start,
    record_decision,
    record_delegated_acceptance,
    recover_stale_state,
    release_lease,
    renew_lease,
    save_checkpoint,
    scheduler_lock,
    seed_default_agents,
    set_run_control,
)
from .store import ResearchError, Store, identity, now
from .supervision import (
    build_supervision_prompt,
    is_human_only_escalation,
    parse_supervisor_decision,
)


from .usage_state import evaluate_budgets, infer_work_category, sanitize_project_label


def _result_usage_kwargs(result: AgentRunResult, *, context_compacted: bool = False) -> dict[str, Any]:
    return {
        "input_tokens": result.input_tokens,
        "output_tokens": result.output_tokens,
        "cached_input_tokens": getattr(result, "cached_input_tokens", None),
        "reasoning_tokens": getattr(result, "reasoning_tokens", None),
        "provider_total_tokens": getattr(result, "provider_total_tokens", None),
        "model": getattr(result, "model", None),
        "reasoning_level": getattr(result, "reasoning_level", None),
        "context_compacted": context_compacted,
    }


def _inspect_proof_ledgers(directory: Path) -> str | None:
    """Check any standard ResearchProof ledger files present in directory (never modifies them)."""
    candidates = [directory / "claims.json", directory / "proof.json"]
    candidates.extend(sorted(directory.glob("*.proof.json")))
    seen: set[Path] = set()
    summaries: list[str] = []
    for path in candidates:
        resolved = path.resolve()
        if resolved in seen or not path.is_file():
            continue
        seen.add(resolved)
        try:
            res = proof_audit(path, proof_load(path))
            claims = res.get("claims", [])
            counts: dict[str, int] = {}
            for cl in claims:
                st = str(cl.get("status", "unknown"))
                counts[st] = counts.get(st, 0) + 1
            summaries.append(f"{path.name}: all_current_pass={bool(res.get('all_current_pass'))} counts={json.dumps(counts, sort_keys=True)}")
        except (LedgerError, OSError, json.JSONDecodeError) as exc:
            summaries.append(f"{path.name}: audit error ({redact_sensitive(str(exc))})")
    return "\n".join(summaries) if summaries else None


def _deterministic_proof_failure(directory: Path) -> str | None:
    """Return a concise failure reason if a ResearchProof ledger is broken or has failing claims."""
    candidates = [directory / "claims.json", directory / "proof.json"]
    candidates.extend(sorted(directory.glob("*.proof.json")))
    seen: set[Path] = set()
    for path in candidates:
        resolved = path.resolve()
        if resolved in seen or not path.is_file():
            continue
        seen.add(resolved)
        try:
            res = proof_audit(path, proof_load(path))
        except (LedgerError, OSError, json.JSONDecodeError) as exc:
            return f"Deterministic ResearchProof pre-check failed on {path.name}: {redact_sensitive(str(exc))}"
        failed_ids = [str(cl.get("id", "?")) for cl in res.get("claims", []) if cl.get("status") in ("failed", "missing")]
        if failed_ids:
            return f"Deterministic ResearchProof pre-check failed on {path.name}: failed claim(s) {', '.join(failed_ids)}"
    return None


class AutonomousScheduler:
    """Deterministic Python scheduler independent of any LLM."""

    def __init__(
        self,
        store: Store,
        policy: ExecutionPolicy | None = None,
        *,
        adapter_overrides: Mapping[str, AgentAdapter] | None = None,
        clock: Callable[[], datetime] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        install_signals: bool = True,
        poll_during_wait: bool | None = None,
    ) -> None:
        self.store = store
        self.policy = policy or ExecutionPolicy()
        self.adapter_overrides = dict(adapter_overrides or {})
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.sleep_fn = sleep_fn or time.sleep
        self.install_signals = install_signals
        self.poll_during_wait = (self.sleep_fn is time.sleep) if poll_during_wait is None else bool(poll_during_wait)
        self.cancel_event = threading.Event()
        self._db_write_lock = threading.RLock()
        self._last_budget_eval: dict[str, Any] = {"budgets": [], "warnings": [], "exceeded": []}
        self._run_started_at: str | None = None

    def _adapter_for(self, cfg: Mapping[str, Any]) -> AgentAdapter:
        return build_adapter_from_config(cfg, overrides=self.adapter_overrides)

    def _is_agent_allowed(self, cfg: Mapping[str, Any]) -> bool:
        if not cfg.get("enabled"):
            return False
        if self.policy.allowed_agents is not None:
            allowed = {identity(a) for a in self.policy.allowed_agents}
            if identity(str(cfg["name"])) not in allowed:
                return False
        return True

    def _refresh_agent_pool(
        self,
        *,
        now_dt: datetime,
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        configs = seed_default_agents(self.store)
        capacity = get_provider_capacity(self.store, now_dt=now_dt)
        reservations = list_active_reservations(self.store, now_dt=now_dt)
        budget_eval = evaluate_budgets(self.store, now_dt=now_dt, run_started_at=self._run_started_at)
        self._last_budget_eval = budget_eval
        exceeded_pause = [b for b in budget_eval.get("exceeded", []) if b.get("action_on_exceed") == "pause_non_critical"]
        ws_project = sanitize_project_label(self.store.root.name)
        reserved_agents = {identity(r["target_name"]): r for r in reservations if r["target_kind"] == "agent"}
        reserved_qgroups = {str(r["target_name"]): r for r in reservations if r["target_kind"] == "quota_group"}
        eligible: list[dict[str, Any]] = []
        blocked: dict[str, dict[str, Any]] = {}

        for cfg in configs:
            name = cfg["name"]
            if not cfg["enabled"]:
                blocked[name] = {"reason": "disabled_in_config"}
                continue
            if self.policy.allowed_agents is not None and identity(name) not in {identity(x) for x in self.policy.allowed_agents}:
                blocked[name] = {"reason": "excluded_by_run_policy"}
                continue
            budget_hit = None
            for b in exceeded_pause:
                sk, sv = b["scope_kind"], b["scope_value"]
                if (
                    sk == "global"
                    or (sk == "agent" and identity(sv) == identity(name))
                    or (sk == "quota_group" and sv == cfg["quota_group"])
                    or (sk == "project" and sv == ws_project)
                ):
                    budget_hit = b
                    break
            if budget_hit is not None:
                blocked[name] = {
                    "reason": "budget_exceeded",
                    "budget_id": budget_hit["id"],
                    "quota_group": cfg["quota_group"],
                    "detail": f"Usage budget '{budget_hit['id']}' exceeded (action=pause_non_critical); capability requirements are preserved.",
                }
                continue
            res = reserved_agents.get(identity(name)) or reserved_qgroups.get(str(cfg["quota_group"]))
            if res is not None:
                blocked[name] = {
                    "reason": "reserved_manual",
                    "quota_group": cfg["quota_group"],
                    "reservation_id": res["id"],
                    "reserved_by": res["reserved_by"],
                    "unavailable_until": res.get("reserved_until"),
                    "detail": res.get("reason") or f"Manually reserved by {res['reserved_by']}",
                }
                continue
            cap_info = capacity.get(cfg["quota_group"], {"status": "available"})
            adapter = self._adapter_for(cfg)
            preflight = None
            if cap_info["status"] == "auth_required":
                if adapter.adapter_type != "simulated" or getattr(adapter, "_preflight_handler", None) is not None:
                    preflight = adapter.preflight_billing(
                        self.policy,
                        agent_billing_mode=str(cfg.get("billing_mode", "subscription_only")),
                        agent_spend_cap=float(cfg.get("max_additional_spend", 0.0)),
                    )
                    if preflight.eligible:
                        mark_quota_available(self.store, cfg["quota_group"], now_dt=now_dt)
                    else:
                        blocked[name] = {
                            "reason": "quota_group_auth_required",
                            "quota_group": cfg["quota_group"],
                            "unavailable_until": cap_info.get("unavailable_until"),
                            "detail": preflight.reason or cap_info.get("reason", ""),
                        }
                        continue
                else:
                    blocked[name] = {
                        "reason": "quota_group_auth_required",
                        "quota_group": cfg["quota_group"],
                        "unavailable_until": cap_info.get("unavailable_until"),
                        "detail": cap_info.get("reason", ""),
                    }
                    continue
            elif cap_info["status"] != "available":
                blocked[name] = {
                    "reason": f"quota_group_{cap_info['status']}",
                    "quota_group": cfg["quota_group"],
                    "unavailable_until": cap_info.get("unavailable_until"),
                    "detail": cap_info.get("reason", ""),
                }
                continue
            if preflight is None:
                preflight = adapter.preflight_billing(
                    self.policy,
                    agent_billing_mode=str(cfg.get("billing_mode", "subscription_only")),
                    agent_spend_cap=float(cfg.get("max_additional_spend", 0.0)),
                )
            if not preflight.eligible:
                blocked[name] = {
                    "reason": "preflight_rejected",
                    "billing_mode": preflight.billing_mode,
                    "requires_interactive_auth": preflight.requires_interactive_auth,
                    "detail": preflight.reason,
                }
                continue
            eligible.append({**cfg, "_adapter": adapter, "_preflight": preflight})

        return eligible, blocked

    def _can_isolate_worktrees(self) -> bool:
        return (
            self.policy.workspace_isolation == "worktree"
            and is_git_repo(self.store.root)
            and head_commit(self.store.root) is not None
        )

    def _effective_timeout_seconds(self, deadline_dt: datetime | None, task_type: str | None = None) -> int:
        base = int(self.policy.timeout_for_task_type(task_type))
        if deadline_dt is None:
            return base
        remaining = int((deadline_dt - self.clock()).total_seconds())
        return max(1, min(base, remaining))

    def _default_task_settings(self) -> dict[str, Any]:
        return {
            "priority": 50,
            "task_type": "general",
            "preferred_agents": [],
            "required_capabilities": [],
            "review_required_capabilities": [],
            "supervision_required_capabilities": [],
            "fallback_policy": "allow_any_capable",
            "delegated_acceptance_mode": "ai_reviewed_delegated",
            "delegated_accepted": False,
            "delegated_accepted_handoff_id": None,
            "autonomous_decision_policy": "supervisor_routine",
            "supervision_decisions_count": 0,
            "max_attempts": self.policy.max_attempts_per_task,
            "review_required": self.policy.require_independent_review,
            "review_cycles": 0,
            "max_review_cycles": self.policy.max_review_cycles,
            "needs_human_decision": False,
            "human_decision_reason": "",
        }

    def _required_capabilities_for(self, role: str, task_cfg: Mapping[str, Any]) -> list[str]:
        if role == "implement":
            caps = [str(c).strip().casefold() for c in task_cfg.get("required_capabilities", []) if str(c).strip()]
            tt = str(task_cfg.get("task_type", "")).strip().casefold()
            if tt == CAPABILITY_ADVANCED_MATH and CAPABILITY_ADVANCED_MATH not in caps:
                caps.append(CAPABILITY_ADVANCED_MATH)
            return caps
        if role == "review":
            return [str(c).strip().casefold() for c in task_cfg.get("review_required_capabilities", []) if str(c).strip()]
        if role == "supervise":
            caps = [str(c).strip().casefold() for c in task_cfg.get("supervision_required_capabilities", []) if str(c).strip()]
            return caps or [CAPABILITY_SUPERVISION]
        return []

    def _agent_meets_role_requirements(
        self,
        role: str,
        agent_cfg: Mapping[str, Any],
        task_cfg: Mapping[str, Any],
        *,
        excluded_identities: set[str] | frozenset[str] = frozenset(),
    ) -> bool:
        name = identity(str(agent_cfg["name"]))
        if name in excluded_identities:
            return False
        agent_caps = {str(c).strip().casefold() for c in agent_cfg.get("capabilities", [])}
        req_caps = self._required_capabilities_for(role, task_cfg)
        if not all(cap in agent_caps for cap in req_caps):
            return False
        if role == "implement":
            fallback = str(task_cfg.get("fallback_policy", "allow_any_capable"))
            preferred = [identity(a) for a in task_cfg.get("preferred_agents", [])]
            if fallback == "preferred_only" and name not in preferred:
                return False
        return True

    def _is_dependency_satisfied(
        self,
        dep_task: dict[str, Any],
        dep_settings: dict[str, Any],
    ) -> bool:
        if dep_settings.get("needs_human_decision"):
            return False
        mode = str(dep_settings.get("delegated_acceptance_mode", "ai_reviewed_delegated"))
        if dep_task["status"] == "approved":
            return True
        if mode == "human_approved_only":
            return False
        if dep_task["status"] == "review":
            if mode == "unreviewed_allowed" and (not dep_settings.get("review_required", True) or not self.policy.require_independent_review):
                return True
            decs = dep_task.get("review_decisions") or []
            passed_review = bool(decs) and all(d == "pass" for d in decs)
            if not passed_review and dep_settings.get("review_required", True) and self.policy.require_independent_review:
                return False
            if mode == "ai_reviewed_delegated":
                return (
                    bool(dep_settings.get("delegated_accepted"))
                    and dep_settings.get("delegated_accepted_handoff_id") == dep_task.get("handoff_id")
                )
            return mode == "unreviewed_allowed"
        return False

    def _collect_work_queue(self, now_dt: datetime) -> dict[str, Any]:
        tasks = self.store.status()
        task_map = {t["id"]: t for t in tasks}
        deps = get_task_dependencies(self.store)
        settings_map = get_task_settings_map(self.store)

        ready_impl: list[tuple[int, str, dict[str, Any], dict[str, Any]]] = []
        ready_review: list[tuple[int, str, dict[str, Any], dict[str, Any]]] = []
        ready_supervise: list[tuple[int, str, dict[str, Any], dict[str, Any], str]] = []
        blocked_tasks: list[dict[str, Any]] = []

        open_scientific = 0
        for t in tasks:
            tid = t["id"]
            st = t["status"]
            cfg = settings_map.get(tid, self._default_task_settings())
            if is_non_schedulable_task_type(cfg.get("task_type")):
                continue
            if st == "approved":
                continue
            open_scientific += 1
            if st == "draft" or t["revision"] < 1:
                blocked_tasks.append({"task": tid, "status": st, "reason": "needs_initial_prompt"})
                continue
            if cfg.get("needs_human_decision"):
                blocked_tasks.append({"task": tid, "status": st, "reason": "needs_human_decision", "detail": cfg.get("human_decision_reason", "")})
                continue

            if st in ("ready", "waiting"):
                unmet = [
                    d for d in deps.get(tid, [])
                    if d not in task_map or not self._is_dependency_satisfied(
                        task_map[d],
                        settings_map.get(d, self._default_task_settings()),
                    )
                ]
                if unmet:
                    blocked_tasks.append({"task": tid, "status": st, "reason": "unmet_dependencies", "depends_on": unmet})
                    continue
                used_attempts = count_task_attempts(self.store, tid, t["revision"], role="implement")
                max_att = min(int(cfg["max_attempts"]), self.policy.max_attempts_per_task)
                if used_attempts >= max_att:
                    blocked_tasks.append({"task": tid, "status": st, "reason": "attempt_budget_exhausted"})
                    continue
                if str(cfg.get("fallback_policy", "allow_any_capable")) == "fail_fast" and used_attempts > 0:
                    blocked_tasks.append({"task": tid, "status": st, "reason": "fail_fast_stopped"})
                    continue
                ready_impl.append((int(cfg["priority"]), tid, t, cfg))

            elif st == "review":
                review_req = bool(cfg.get("review_required", True)) and self.policy.require_independent_review
                decs = t.get("review_decisions") or []
                sup_count = int(cfg.get("supervision_decisions_count", 0))
                sup_policy = str(cfg.get("autonomous_decision_policy", "supervisor_routine"))
                used_rev = count_task_attempts(self.store, tid, t["revision"], role="review")
                used_sup = count_task_attempts(self.store, tid, t["revision"], role="supervise")
                if review_req and not decs:
                    if used_rev >= self.policy.max_attempts_per_task:
                        blocked_tasks.append({"task": tid, "status": st, "reason": "review_attempt_budget_exhausted"})
                    else:
                        ready_review.append((int(cfg["priority"]) + 10, tid, t, cfg))
                elif (
                    "inconclusive" in decs
                    and sup_policy == "supervisor_routine"
                    and sup_count < self.policy.max_supervision_decisions_per_task
                ):
                    if used_sup >= self.policy.max_attempts_per_task:
                        blocked_tasks.append({"task": tid, "status": st, "reason": "supervision_attempt_budget_exhausted"})
                    else:
                        ready_supervise.append((int(cfg["priority"]) + 15, tid, t, cfg, "review_inconclusive_triage"))
                elif (
                    decs
                    and all(d == "pass" for d in decs)
                    and str(cfg.get("delegated_acceptance_mode", "ai_reviewed_delegated")) == "ai_reviewed_delegated"
                    and not (cfg.get("delegated_accepted") and cfg.get("delegated_accepted_handoff_id") == t.get("handoff_id"))
                    and cfg.get("supervision_required_capabilities")
                    and sup_policy == "supervisor_routine"
                    and sup_count < self.policy.max_supervision_decisions_per_task
                ):
                    if used_sup >= self.policy.max_attempts_per_task:
                        blocked_tasks.append({"task": tid, "status": st, "reason": "supervision_attempt_budget_exhausted"})
                    else:
                        ready_supervise.append((int(cfg["priority"]) + 15, tid, t, cfg, "delegated_acceptance"))

        ready_impl.sort(key=lambda item: (-item[0], item[1]))
        ready_review.sort(key=lambda item: (-item[0], item[1]))
        ready_supervise.sort(key=lambda item: (-item[0], item[1]))
        return {
            "ready_implement": ready_impl,
            "ready_review": ready_review,
            "ready_supervise": ready_supervise,
            "blocked": blocked_tasks,
            "total_open": open_scientific,
        }

    def _select_agent_for_implement(
        self,
        task_cfg: dict[str, Any],
        eligible_agents: list[dict[str, Any]],
        last_failed_agent: str | None = None,
    ) -> dict[str, Any] | None:
        capable = [ag for ag in eligible_agents if self._agent_meets_role_requirements("implement", ag, task_cfg)]
        if not capable:
            return None
        # Enforce task_type pause_non_critical and block_low_priority budgets without ever relaxing capability requirements.
        prio = int(task_cfg.get("priority", 50))
        work_cat = infer_work_category("implement", str(task_cfg.get("task_type", "general")))
        ws_project = sanitize_project_label(self.store.root.name)
        for b in self._last_budget_eval.get("exceeded", []):
            if b.get("action_on_exceed") == "pause_non_critical" and b.get("scope_kind") == "task_type" and b.get("scope_value") == work_cat:
                return None
        if prio < 50:
            low_prio_blocks = [
                b for b in self._last_budget_eval.get("exceeded", [])
                if b.get("action_on_exceed") == "block_low_priority"
            ]
            if low_prio_blocks:
                filtered = []
                for ag in capable:
                    blocked_by_b = False
                    for b in low_prio_blocks:
                        sk, sv = b["scope_kind"], b["scope_value"]
                        if (
                            sk == "global"
                            or (sk == "agent" and identity(sv) == identity(ag["name"]))
                            or (sk == "quota_group" and sv == ag["quota_group"])
                            or (sk == "project" and sv == ws_project)
                            or (sk == "task_type" and sv == work_cat)
                        ):
                            blocked_by_b = True
                            break
                    if not blocked_by_b:
                        filtered.append(ag)
                capable = filtered
                if not capable:
                    return None
        preferred = [identity(a) for a in task_cfg.get("preferred_agents", [])]
        req_caps = set(self._required_capabilities_for("implement", task_cfg))
        conserve_math = (
            self.policy.conserve_scarce_capabilities
            and CAPABILITY_ADVANCED_MATH not in req_caps
            and not preferred
        )
        task_type = str(task_cfg.get("task_type", "general")).casefold()

        def score(ag: dict[str, Any]) -> tuple[int, int, int, int, int, int, str]:
            name = identity(ag["name"])
            caps_cf = [c.casefold() for c in ag.get("capabilities", [])]
            not_last_failed = 1 if (last_failed_agent is None or name != identity(last_failed_agent)) else 0
            in_task_pref = 1 if name in preferred else 0
            conserve_bonus = 1 if (conserve_math and CAPABILITY_ADVANCED_MATH not in caps_cf) else 0
            in_agent_pref = 1 if task_type in [p.casefold() for p in ag.get("task_preferences", [])] else 0
            in_caps = 1 if task_type in caps_cf else 0
            pref_order = -preferred.index(name) if name in preferred else 0
            return (not_last_failed, in_task_pref, conserve_bonus, in_agent_pref, in_caps, pref_order, name)

        ranked = sorted(capable, key=lambda ag: (-score(ag)[0], -score(ag)[1], -score(ag)[2], -score(ag)[3], -score(ag)[4], -score(ag)[5], ag["name"]))
        return ranked[0]

    def _select_agent_for_supervise(
        self,
        tid: str,
        prompt_revision: int,
        task_cfg: dict[str, Any],
        eligible_agents: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        with self.store.transaction() as db:
            impl_agents = {
                identity(r[0])
                for r in db.execute(
                    "SELECT agent FROM handoffs WHERE task=? AND revision=?", (tid, prompt_revision)
                ).fetchall()
            }
            rev_agents = {
                identity(r[0])
                for r in db.execute(
                    "SELECT reviewer FROM reviews WHERE task=? AND revision=?", (tid, prompt_revision)
                ).fetchall()
            }
        capable = [ag for ag in eligible_agents if self._agent_meets_role_requirements("supervise", ag, task_cfg)]
        if not capable:
            return None
        capable.sort(
            key=lambda ag: (
                0 if identity(ag["name"]) not in (impl_agents | rev_agents) else 1,
                0 if "supervision" in [p.casefold() for p in ag.get("task_preferences", [])] else 1,
                0 if CAPABILITY_SUPERVISION in [c.casefold() for c in ag.get("capabilities", [])] else 1,
                ag["name"],
            )
        )
        return capable[0]

    def _cooldown_wait_candidates(
        self,
        queue: dict[str, Any],
        blocked_agents: Mapping[str, Mapping[str, Any]],
        cur_dt: datetime,
    ) -> list[datetime]:
        """Return cooldown wake times ONLY for agents meeting capability + independence rules."""
        cooled = {
            identity(name): parse_iso(str(info.get("unavailable_until")))
            for name, info in blocked_agents.items()
            if info.get("reason") in ("quota_group_cooldown", "reserved_manual") and info.get("unavailable_until")
        }
        cooled = {name: dt for name, dt in cooled.items() if dt is not None and dt > cur_dt}
        if not cooled:
            return []

        cfg_map = {identity(c["name"]): c for c in list_agent_configs(self.store)}
        wake_times: list[datetime] = []

        for _prio, _tid, _t, tcfg in queue["ready_implement"]:
            for name, dt in cooled.items():
                ag_cfg = cfg_map.get(name)
                if ag_cfg and self._agent_meets_role_requirements("implement", ag_cfg, tcfg):
                    wake_times.append(dt)

        with self.store.transaction() as db:
            for _prio, tid, t, tcfg in queue["ready_review"]:
                impl_agents = {
                    identity(r[0])
                    for r in db.execute(
                        "SELECT agent FROM handoffs WHERE task=? AND revision=?", (tid, t["revision"])
                    ).fetchall()
                }
                for name, dt in cooled.items():
                    ag_cfg = cfg_map.get(name)
                    if ag_cfg and self._agent_meets_role_requirements("review", ag_cfg, tcfg, excluded_identities=impl_agents):
                        wake_times.append(dt)

        for _prio, _tid, _t, tcfg, _trig in queue.get("ready_supervise", ()):
            for name, dt in cooled.items():
                ag_cfg = cfg_map.get(name)
                if ag_cfg and self._agent_meets_role_requirements("supervise", ag_cfg, tcfg):
                    wake_times.append(dt)

        return wake_times

    def _capacity_wake_snapshot(
        self, at_dt: datetime
    ) -> tuple[tuple[str, ...], tuple[tuple[str, str, str | None], ...]]:
        """Capture sorted active reservation IDs and provider capacity states for wake detection."""
        res_ids = tuple(
            sorted(str(r["id"]) for r in list_active_reservations(self.store, now_dt=at_dt))
        )
        cap_rows = tuple(
            sorted(
                (str(c["quota_group"]), str(c["status"]), c.get("unavailable_until"))
                for c in get_provider_capacity(self.store, now_dt=at_dt).values()
            )
        )
        return res_ids, cap_rows

    def _wait_for_capacity(
        self,
        next_wake: datetime,
        cur_dt: datetime,
        deadline_dt: datetime | None,
        *,
        expected_snap: tuple[tuple[str, ...], tuple[tuple[str, str, str | None], ...]] | None = None,
    ) -> tuple[bool, str | None, str | None]:
        """Wait boundedly until capacity resets; return (continue_loop, exit_status, stop_reason)."""
        if deadline_dt is not None and next_wake >= deadline_dt:
            return False, "waiting_capacity", "all_agents_unavailable_beyond_window"
        wait_seconds = min(
            max(0.1, (next_wake - cur_dt).total_seconds()),
            float(self.policy.backoff_max_seconds),
        )
        if deadline_dt is not None:
            remaining = (deadline_dt - cur_dt).total_seconds()
            if remaining <= 0:
                return False, "window_expired", "execution_window_elapsed"
            wait_seconds = min(wait_seconds, remaining)

        if self.poll_during_wait:
            initial_snap = expected_snap if expected_snap is not None else self._capacity_wake_snapshot(cur_dt)
            slept = 0.0
            while slept < wait_seconds:
                if self.cancel_event.is_set():
                    return False, "stopped", "stop_requested"
                ctrl = get_run_control(self.store)
                if ctrl["state"] == "stop_requested":
                    return False, "stopped", ctrl.get("reason") or "stop_requested"
                now_real = self.clock()
                if deadline_dt is not None and now_real >= deadline_dt:
                    return False, "window_expired", "execution_window_elapsed"
                if self._capacity_wake_snapshot(now_real) != initial_snap:
                    return True, None, None
                step = min(1.0, wait_seconds - slept)
                self.sleep_fn(step)
                slept += step
            return True, None, None

        before = self.clock()
        self.sleep_fn(wait_seconds)
        after = self.clock()
        if after <= before:
            return False, "waiting_capacity", "clock_not_advancing_during_wait"
        return True, None, None

    def _select_agent_for_review(
        self,
        tid: str,
        prompt_revision: int,
        eligible_agents: list[dict[str, Any]],
        task_cfg: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if not eligible_agents:
            return None
        tcfg = task_cfg or self._default_task_settings()
        with self.store.transaction() as db:
            impl_agents = {
                identity(r[0])
                for r in db.execute(
                    "SELECT agent FROM handoffs WHERE task=? AND revision=?", (tid, prompt_revision)
                ).fetchall()
            }
            impl_qgroups = {
                r[0]
                for r in db.execute(
                    "SELECT quota_group FROM execution_attempts WHERE task=? AND prompt_revision=? AND role='implement'",
                    (tid, prompt_revision),
                ).fetchall()
            }
        # Strictly exclude implementing agents AND enforce review capability requirements.
        candidates = [
            ag for ag in eligible_agents
            if self._agent_meets_role_requirements("review", ag, tcfg, excluded_identities=impl_agents)
        ]
        if not candidates:
            return None
        candidates.sort(
            key=lambda ag: (
                0 if ag["quota_group"] not in impl_qgroups else 1,
                0 if "verification" in [p.casefold() for p in ag.get("task_preferences", [])] else 1,
                ag["name"],
            )
        )
        return candidates[0]

    def dry_run(self) -> dict[str, Any]:
        """Inspect readiness, preflight billing checks, capacity, and planned assignments."""
        now_dt = self.clock()
        eligible, blocked_agents = self._refresh_agent_pool(now_dt=now_dt)
        queue = self._collect_work_queue(now_dt)

        planned_impl = []
        for prio, tid, t, cfg in queue["ready_implement"]:
            chosen = self._select_agent_for_implement(cfg, eligible)
            planned_impl.append(
                {
                    "task": tid,
                    "role": "implement",
                    "priority": prio,
                    "selected_agent": chosen["name"] if chosen else None,
                    "selected_quota_group": chosen["quota_group"] if chosen else None,
                }
            )
        planned_rev = []
        for prio, tid, t, cfg in queue["ready_review"]:
            chosen = self._select_agent_for_review(tid, t["revision"], eligible, cfg)
            planned_rev.append(
                {
                    "task": tid,
                    "role": "review",
                    "priority": prio,
                    "selected_agent": chosen["name"] if chosen else None,
                    "reason_if_none": None if chosen else "No independent verifier meeting required capabilities is currently eligible",
                }
            )
        planned_sup = []
        for prio, tid, t, cfg, trig in queue.get("ready_supervise", ()):
            chosen = self._select_agent_for_supervise(tid, t["revision"], cfg, eligible)
            planned_sup.append(
                {
                    "task": tid,
                    "role": "supervise",
                    "trigger": trig,
                    "priority": prio,
                    "selected_agent": chosen["name"] if chosen else None,
                }
            )
        return {
            "dry_run": True,
            "policy": self.policy.to_dict(),
            "eligible_agents": [
                {
                    "name": ag["name"],
                    "quota_group": ag["quota_group"],
                    "capabilities": list(ag.get("capabilities", [])),
                    "billing_mode": ag["_preflight"].billing_mode,
                    "uncertainties": list(ag["_preflight"].uncertainties),
                }
                for ag in eligible
            ],
            "blocked_agents": blocked_agents,
            "planned_implementations": planned_impl,
            "planned_reviews": planned_rev,
            "planned_supervisions": planned_sup,
            "blocked_tasks": queue["blocked"],
            "budget_status": self._last_budget_eval,
        }

    def _run_implement_attempt(
        self,
        run_id: str,
        task: dict[str, Any],
        task_cfg: dict[str, Any],
        agent_cfg: dict[str, Any],
        *,
        shared_dir_lock_active: bool = False,
        deadline_dt: datetime | None = None,
    ) -> dict[str, Any]:
        tid = task["id"]
        agent_name = agent_cfg["name"]
        adapter: AgentAdapter = agent_cfg["_adapter"]
        attempt_id = uuid.uuid4().hex[:12]
        worker_id = f"worker-{threading.get_ident()}"
        log_rel = Path(".research") / "logs" / f"attempt-{attempt_id}.log"
        log_abs = self.store.root / log_rel

        wt_hint = str(self.store.root / ".research" / "worktrees" / tid) if self._can_isolate_worktrees() else str(self.store.root)
        branch_hint = f"aro/{tid}" if self._can_isolate_worktrees() else None
        with self._db_write_lock:
            leased = acquire_lease(
                self.store,
                tid,
                run_id,
                attempt_id,
                worker_id,
                ttl_seconds=self.policy.lease_ttl_seconds,
                worktree_path=wt_hint,
                branch=branch_hint,
                now_dt=self.clock(),
            )
            if not leased:
                return {"task": tid, "outcome": "lease_busy", "agent": agent_name}
            try:
                deps_map = get_task_dependencies(self.store)
                dep_branches = [f"aro/{d}" for d in deps_map.get(tid, [])]
                prep = prepare_task_workspace(
                    self.store.root,
                    tid,
                    isolation_mode=self.policy.workspace_isolation,
                    dependency_branches=dep_branches,
                )
                baseline_hashes = None if prep.is_git else hash_workspace_files(prep.working_dir)
                # Transition store task status -> running cleanly if not already running by same agent.
                resume_ctx = self.store.resume(tid)
                if resume_ctx["task"]["status"] in ("ready", "waiting"):
                    self.store.start(tid, agent_name)
                elif resume_ctx["task"]["status"] == "running" and identity(resume_ctx["task"]["owner"] or "") != identity(agent_name):
                    release_lease(self.store, tid, attempt_id)
                    return {"task": tid, "outcome": "owner_conflict", "agent": agent_name}
                last_cp = None
                with self.store.transaction() as db:
                    row = db.execute(
                        "SELECT * FROM checkpoints WHERE task=? AND valid=1 ORDER BY rowid DESC LIMIT 1",
                        (tid,),
                    ).fetchone()
                    if row:
                        last_cp = {
                            **dict(row),
                            "machine_evidence": json.loads(row["machine_evidence_json"]),
                            "ai_report": json.loads(row["ai_report_json"]),
                        }
                prev_session = None
                if last_cp and last_cp.get("agent") == agent_name:
                    prev_session = last_cp.get("session_id")
                prompt_text = build_continuation_prompt(
                    task=resume_ctx["task"],
                    prompt_body=resume_ctx["prompt"]["body"],
                    last_handoff=resume_ctx["handoff"],
                    last_checkpoint=last_cp,
                    reviews=resume_ctx["current_reviews"],
                    compact_session_resume=bool(prev_session),
                    max_prompt_chars=self.policy.max_prompt_chars,
                )
                record_attempt_start(
                    self.store,
                    attempt_id=attempt_id,
                    run_id=run_id,
                    tid=tid,
                    prompt_revision=task["revision"],
                    role="implement",
                    agent=agent_name,
                    quota_group=agent_cfg["quota_group"],
                    start_commit=prep.start_commit,
                    branch=prep.branch,
                    worktree_path=str(prep.working_dir),
                    billing_mode=agent_cfg["_preflight"].billing_mode,
                    log_path=log_rel.as_posix(),
                    prompt_chars=len(prompt_text),
                    session_reused=bool(prev_session),
                )
            except Exception:
                release_lease(self.store, tid, attempt_id)
                raise

        hb_stop = threading.Event()

        def _heartbeat() -> None:
            while not hb_stop.wait(self.policy.heartbeat_interval_seconds):
                with self._db_write_lock:
                    renew_lease(
                        self.store, tid, attempt_id,
                        ttl_seconds=self.policy.lease_ttl_seconds, now_dt=self.clock(),
                    )

        hb_thread = threading.Thread(target=_heartbeat, daemon=True)
        hb_thread.start()

        attempt_started_iso = iso_utc(self.clock())
        ckpt_dir = ensure_checkpoint_dir(self.store.root)
        req = AgentRunRequest(
            attempt_id=attempt_id,
            task_id=tid,
            prompt=prompt_text,
            cwd=prep.working_dir,
            role="implement",
            session_id=prev_session,
            model=agent_cfg.get("model"),
            timeout_seconds=self._effective_timeout_seconds(deadline_dt, task_cfg.get("task_type")),
            log_path=log_abs,
            policy=self.policy,
            extra_writable_dirs=(ckpt_dir,),
            extra_env={
                "CKPT_DIR": str(ckpt_dir),
                "CKPT_EVERY": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
                "MPLBACKEND": "Agg",
            },
            agent_billing_mode=str(agent_cfg.get("billing_mode", "subscription_only")),
            agent_spend_cap=float(agent_cfg.get("max_additional_spend", 0.0)),
        )

        try:
            result = adapter.execute(req, cancel_event=self.cancel_event)
        finally:
            hb_stop.set()
            hb_thread.join(timeout=2)

        obs = inspect_workspace(
            prep.working_dir,
            start_commit=prep.start_commit,
            baseline_hashes=baseline_hashes,
        )
        cp_valid, ai_report, cp_err = parse_and_validate_ai_checkpoint(result.final_output)
        end_commit = obs.get("head_commit")

        with self._db_write_lock:
            try:
                if result.outcome == ExecutionOutcome.USAGE_LIMIT:
                    snap_rel = preserve_uncommitted_snapshot(self.store.root, prep.working_dir, tid, attempt_id)
                    if snap_rel:
                        obs["preserved_snapshot"] = snap_rel
                    mark_quota_unavailable(
                        self.store,
                        agent_cfg["quota_group"],
                        result.error_message or "Usage limit reached",
                        unavailable_until=result.reset_at,
                        error_class="usage_limit",
                        backoff_base=self.policy.backoff_base_seconds,
                        backoff_max=self.policy.backoff_max_seconds,
                        now_dt=self.clock(),
                    )
                    cont = build_continuation_prompt(
                        task=resume_ctx["task"],
                        prompt_body=resume_ctx["prompt"]["body"],
                        last_handoff=resume_ctx["handoff"],
                        last_checkpoint={"machine_evidence": obs, "ai_report": ai_report if cp_valid else {}},
                        reviews=resume_ctx["current_reviews"],
                    )
                    save_checkpoint(
                        self.store, tid=tid, attempt_id=attempt_id, prompt_revision=task["revision"],
                        agent=agent_name, session_id=result.session_id, source="usage_limit_failover",
                        valid=cp_valid, machine_evidence=obs, ai_report=ai_report, continuation_prompt=cont,
                    )
                    handoff_payload = {
                        "agent": agent_name,
                        "status": "waiting",
                        "prompt_revision": task["revision"],
                        "last_action": f"Agent {agent_name} reached usage limit; checkpoint and artifacts preserved.",
                        "remaining_work": ", ".join(ai_report.get("remaining_work", [])) or "Transfer to next available agent and complete task deliverables.",
                        "continuation_prompt": cont,
                        "expected_deliverables": task["acceptance"],
                        "next_action": "Transfer task to next eligible agent after usage limit",
                        "blocker": f"Usage limit reached on quota group {agent_cfg['quota_group']}",
                        **({"resume_at": result.reset_at} if result.reset_at else {}),
                        **({"branch": prep.branch} if prep.branch else {}),
                        "working_directory": str(prep.working_dir),
                    }
                    hid = self.store.handoff(tid, handoff_payload)
                    record_attempt_finish(
                        self.store, attempt_id=attempt_id, status="failed", outcome=result.outcome.value,
                        exit_code=result.exit_code, duration_seconds=result.duration_seconds,
                        session_id=result.session_id, end_commit=end_commit,
                        estimated_additional_spend=result.estimated_additional_spend_usd,
                        error_summary=result.error_message, review_handoff_id=hid,
                        output_chars=len(result.final_output),
                        **_result_usage_kwargs(result),
                    )
                    return {"task": tid, "outcome": result.outcome.value, "agent": agent_name, "failover": True}

                if result.outcome in (
                    ExecutionOutcome.AUTH_REQUIRED,
                    ExecutionOutcome.SPEND_AUTH_REQUIRED,
                    ExecutionOutcome.TEMP_SERVICE_ERROR,
                    ExecutionOutcome.NETWORK_UNAVAILABLE,
                    ExecutionOutcome.TIMEOUT,
                    ExecutionOutcome.PERMISSION_REQUIRED,
                    ExecutionOutcome.INVALID_TASK,
                    ExecutionOutcome.UNKNOWN_FAILURE,
                ):
                    snap_rel = preserve_uncommitted_snapshot(self.store.root, prep.working_dir, tid, attempt_id)
                    if snap_rel:
                        obs["preserved_snapshot"] = snap_rel
                    if result.outcome == ExecutionOutcome.AUTH_REQUIRED:
                        mark_quota_unavailable(
                            self.store, agent_cfg["quota_group"], result.error_message or "Auth required",
                            unavailable_until=None, error_class="auth_required", now_dt=self.clock(),
                        )
                    elif result.outcome == ExecutionOutcome.SPEND_AUTH_REQUIRED:
                        mark_quota_unavailable(
                            self.store, agent_cfg["quota_group"], result.error_message or "Spend authorization required",
                            unavailable_until=None, error_class="auth_required", now_dt=self.clock(),
                        )
                    elif result.outcome in (ExecutionOutcome.TEMP_SERVICE_ERROR, ExecutionOutcome.NETWORK_UNAVAILABLE):
                        mark_quota_unavailable(
                            self.store, agent_cfg["quota_group"], result.error_message or result.outcome.value,
                            unavailable_until=None, error_class=result.outcome.value,
                            backoff_base=min(60, self.policy.backoff_base_seconds),
                            backoff_max=self.policy.backoff_max_seconds,
                            now_dt=self.clock(),
                        )
                    cont = build_continuation_prompt(
                        task=resume_ctx["task"],
                        prompt_body=resume_ctx["prompt"]["body"],
                        last_handoff=resume_ctx["handoff"],
                        last_checkpoint={"machine_evidence": obs, "ai_report": ai_report if cp_valid else {}},
                        reviews=resume_ctx["current_reviews"],
                    )
                    save_checkpoint(
                        self.store, tid=tid, attempt_id=attempt_id, prompt_revision=task["revision"],
                        agent=agent_name, session_id=result.session_id, source="failure_recovery",
                        valid=cp_valid, machine_evidence=obs, ai_report=ai_report, continuation_prompt=cont,
                    )
                    hid = self.store.handoff(
                        tid,
                        {
                            "agent": agent_name,
                            "status": "waiting",
                            "prompt_revision": task["revision"],
                            "last_action": f"Attempt ended with {result.outcome.value}; preserved state.",
                            "remaining_work": "Retry or transfer to another eligible agent.",
                            "continuation_prompt": cont,
                            "expected_deliverables": task["acceptance"],
                            "next_action": f"Recover from {result.outcome.value}",
                            "blocker": redact_sensitive(result.error_message) or result.outcome.value,
                            **({"branch": prep.branch} if prep.branch else {}),
                            "working_directory": str(prep.working_dir),
                        },
                    )
                    record_attempt_finish(
                        self.store, attempt_id=attempt_id, status="failed", outcome=result.outcome.value,
                        exit_code=result.exit_code, duration_seconds=result.duration_seconds,
                        session_id=result.session_id, end_commit=end_commit,
                        estimated_additional_spend=result.estimated_additional_spend_usd,
                        error_summary=result.error_message, review_handoff_id=hid,
                        output_chars=len(result.final_output),
                        **_result_usage_kwargs(result),
                    )
                    if result.outcome == ExecutionOutcome.PERMISSION_REQUIRED:
                        configure_task(
                            self.store, tid, needs_human_decision=True,
                            human_decision_reason=f"Deterministic permission/sandbox failure halted retries: {redact_sensitive(result.error_message)[:240]}",
                        )
                        record_decision(
                            self.store, tid=tid, run_id=run_id, prompt_revision=task["revision"],
                            decision_type="failure_escalation", actor="scheduler-policy", actor_kind="scheduler_policy",
                            outcome="escalate_human", rationale=f"Deterministic permission/sandbox failure ({result.outcome.value}); halted blind retries.",
                            escalated_to_human=True, resolved=False, now_dt=self.clock(),
                        )
                    elif str(task_cfg.get("fallback_policy", "allow_any_capable")) == "fail_fast":
                        configure_task(
                            self.store, tid, needs_human_decision=True,
                            human_decision_reason=f"fail_fast policy halted task after {result.outcome.value}: {redact_sensitive(result.error_message)[:200]}",
                        )
                        record_decision(
                            self.store, tid=tid, run_id=run_id, prompt_revision=task["revision"],
                            decision_type="failure_escalation", actor="scheduler-policy", actor_kind="scheduler_policy",
                            outcome="escalate_human", rationale=f"fail_fast triggered after {result.outcome.value}",
                            escalated_to_human=True, resolved=False, now_dt=self.clock(),
                        )
                    return {"task": tid, "outcome": result.outcome.value, "agent": agent_name}

                # Outcome is SUCCESS — apply strict non-trivial validation!
                mark_quota_available(
                    self.store,
                    agent_cfg["quota_group"],
                    now_dt=self.clock(),
                    not_updated_after=attempt_started_iso,
                )
                no_progress = (
                    not obs["all_changed_files"]
                    and not result.final_output.strip()
                    and result.events_count == 0
                )
                partial_only = ai_report.get("ready_for_review") is False
                if not cp_valid or no_progress or partial_only:
                    reason = (
                        cp_err if not cp_valid
                        else ("Agent returned exit 0 with empty output and no file changes" if no_progress else "Agent checkpoint indicates partial work remaining")
                    )
                    snap_rel = preserve_uncommitted_snapshot(self.store.root, prep.working_dir, tid, attempt_id)
                    if snap_rel:
                        obs["preserved_snapshot"] = snap_rel
                    cont = build_continuation_prompt(
                        task=resume_ctx["task"],
                        prompt_body=resume_ctx["prompt"]["body"],
                        last_handoff=resume_ctx["handoff"],
                        last_checkpoint=last_cp,
                        reviews=resume_ctx["current_reviews"],
                    )
                    save_checkpoint(
                        self.store, tid=tid, attempt_id=attempt_id, prompt_revision=task["revision"],
                        agent=agent_name, session_id=result.session_id,
                        source="invalid_checkpoint" if not cp_valid else "partial_progress",
                        valid=cp_valid, machine_evidence=obs, ai_report=ai_report, continuation_prompt=cont,
                    )
                    hid = self.store.handoff(
                        tid,
                        {
                            "agent": agent_name,
                            "status": "waiting",
                            "prompt_revision": task["revision"],
                            "last_action": f"Attempt completed with conservative hold: {reason}",
                            "remaining_work": ", ".join(ai_report.get("remaining_work", [])) or "Complete implementation and emit valid review deliverable.",
                            "continuation_prompt": cont,
                            "expected_deliverables": task["acceptance"],
                            "next_action": "Continue implementation cleanly",
                            "blocker": reason,
                            **({"branch": prep.branch} if prep.branch else {}),
                            "working_directory": str(prep.working_dir),
                        },
                    )
                    record_attempt_finish(
                        self.store, attempt_id=attempt_id,
                        status="failed" if not cp_valid or no_progress else "partial",
                        outcome="invalid_checkpoint" if not cp_valid else ("no_progress" if no_progress else "partial"),
                        exit_code=result.exit_code, duration_seconds=result.duration_seconds,
                        session_id=result.session_id, end_commit=end_commit,
                        estimated_additional_spend=result.estimated_additional_spend_usd,
                        error_summary=reason, review_handoff_id=hid,
                        output_chars=len(result.final_output),
                        **_result_usage_kwargs(result),
                    )
                    blocker_text = "\n".join(
                        [
                            result.final_output,
                            json.dumps(ai_report, ensure_ascii=False),
                        ]
                    )
                    det_blocker = detect_deterministic_blocker(blocker_text)
                    if det_blocker:
                        configure_task(
                            self.store, tid, needs_human_decision=True,
                            human_decision_reason=f"Deterministic permission/environment blocker detected ('{det_blocker}'); halted blind retries.",
                        )
                        record_decision(
                            self.store, tid=tid, run_id=run_id, prompt_revision=task["revision"],
                            decision_type="failure_escalation", actor="scheduler-policy", actor_kind="scheduler_policy",
                            outcome="escalate_human",
                            rationale=f"Deterministic permission/environment blocker detected ('{det_blocker}') in partial checkpoint; halted retries.",
                            escalated_to_human=True, resolved=False, now_dt=self.clock(),
                        )
                    return {"task": tid, "outcome": "partial_or_invalid", "agent": agent_name}

                # Clean deliverables on isolated branch and check for conflicts.
                if prep.isolated and prep.is_git:
                    end_commit = commit_worktree_for_review(prep.working_dir, tid, agent_name)
                    obs = inspect_workspace(prep.working_dir, start_commit=prep.start_commit)
                    other_files: dict[str, list[str]] = {}
                    for other_t in self.store.status():
                        if other_t["id"] != tid and other_t["status"] in ("running", "waiting", "review") and prep.base_branch:
                            other_branch = f"aro/{other_t['id']}"
                            if prep.branch and is_ancestor(self.store.root, other_branch, prep.branch):
                                continue
                            from .isolation import pair_overlapping_files
                            ov = pair_overlapping_files(self.store.root, prep.branch or "", other_branch)
                            if ov:
                                other_files[other_t["id"]] = ov
                    conflict_info = detect_branch_conflicts(
                        self.store.root, prep.branch or "", prep.base_branch or "", other_active_files=other_files,
                    )
                    obs["conflict_check"] = conflict_info
                    if conflict_info["has_conflicts"]:
                        cont = build_continuation_prompt(
                            task=resume_ctx["task"],
                            prompt_body=resume_ctx["prompt"]["body"],
                            last_handoff=resume_ctx["handoff"],
                            last_checkpoint={"machine_evidence": obs, "ai_report": ai_report},
                            reviews=resume_ctx["current_reviews"],
                        )
                        save_checkpoint(
                            self.store, tid=tid, attempt_id=attempt_id, prompt_revision=task["revision"],
                            agent=agent_name, session_id=result.session_id, source="conflict_detected",
                            valid=True, machine_evidence=obs, ai_report=ai_report, continuation_prompt=cont,
                        )
                        configure_task(
                            self.store, tid,
                            needs_human_decision=True,
                            human_decision_reason="Conflicting file modifications or Git merge conflict detected; manual review required before overwrite.",
                        )
                        hid = self.store.handoff(
                            tid,
                            {
                                "agent": agent_name,
                                "status": "waiting",
                                "prompt_revision": task["revision"],
                                "last_action": f"Preserved changes on {prep.branch}; conflict detected against target/peer branches.",
                                "remaining_work": "Human decision required to resolve overlapping modifications.",
                                "continuation_prompt": cont,
                                "expected_deliverables": task["acceptance"],
                                "next_action": "Inspect conflict report and resolve manually",
                                "blocker": json.dumps(conflict_info, ensure_ascii=False),
                                **({"branch": prep.branch} if prep.branch else {}),
                                "working_directory": str(prep.working_dir),
                            },
                        )
                        record_attempt_finish(
                            self.store, attempt_id=attempt_id, status="succeeded_with_conflict", outcome="conflict_detected",
                            exit_code=result.exit_code, duration_seconds=result.duration_seconds,
                            session_id=result.session_id, end_commit=end_commit,
                            estimated_additional_spend=result.estimated_additional_spend_usd,
                            error_summary="File overlap or merge conflict detected", review_handoff_id=hid,
                            output_chars=len(result.final_output),
                            input_tokens=result.input_tokens, output_tokens=result.output_tokens,
                        )
                        return {"task": tid, "outcome": "conflict_detected", "agent": agent_name, "conflicts": conflict_info}

                # Ready for independent verification (or branch preservation if no review needed).
                save_checkpoint(
                    self.store, tid=tid, attempt_id=attempt_id, prompt_revision=task["revision"],
                    agent=agent_name, session_id=result.session_id, source="implementation_complete",
                    valid=True, machine_evidence=obs, ai_report=ai_report,
                    continuation_prompt=f"Inspect deliverables on branch {prep.branch or 'working tree'} for revision {task['revision']}.",
                )
                handoff_body = {
                    "agent": agent_name,
                    "status": "review",
                    "prompt_revision": task["revision"],
                    "last_action": result.summary or f"Completed implementation by {agent_name}",
                    "remaining_work": "Independent verification required prior to researcher approval.",
                    "continuation_prompt": f"Verify deliverables for {tid} (revision {task['revision']}) against acceptance criteria.",
                    "expected_deliverables": task["acceptance"],
                    "next_action": "Run independent verification",
                    "uncommitted_changes": "none",
                    "working_directory": str(prep.working_dir),
                }
                if prep.branch:
                    handoff_body["branch"] = prep.branch
                if prep.start_commit:
                    handoff_body["base_commit"] = prep.start_commit
                if end_commit:
                    handoff_body["commit"] = end_commit
                if obs["all_changed_files"]:
                    handoff_body["outputs"] = ", ".join(obs["all_changed_files"][:20])
                hid = self.store.handoff(tid, handoff_body)
                record_attempt_finish(
                    self.store, attempt_id=attempt_id, status="succeeded", outcome=ExecutionOutcome.SUCCESS.value,
                    exit_code=result.exit_code, duration_seconds=result.duration_seconds,
                    session_id=result.session_id, end_commit=end_commit,
                    estimated_additional_spend=result.estimated_additional_spend_usd,
                    review_handoff_id=hid,
                    output_chars=len(result.final_output),
                    input_tokens=result.input_tokens, output_tokens=result.output_tokens,
                )
                return {"task": tid, "outcome": "ready_for_review", "agent": agent_name, "handoff_id": hid}
            finally:
                release_lease(self.store, tid, attempt_id)

    def _run_review_attempt(
        self,
        run_id: str,
        task: dict[str, Any],
        task_cfg: dict[str, Any],
        verifier_cfg: dict[str, Any],
        *,
        deadline_dt: datetime | None = None,
    ) -> dict[str, Any]:
        tid = task["id"]
        verifier_name = verifier_cfg["name"]
        adapter: AgentAdapter = verifier_cfg["_adapter"]
        attempt_id = uuid.uuid4().hex[:12]
        worker_id = f"verifier-{threading.get_ident()}"
        log_rel = Path(".research") / "logs" / f"attempt-{attempt_id}.log"
        log_abs = self.store.root / log_rel

        wt_hint = str(self.store.root / ".research" / "worktrees" / tid) if self._can_isolate_worktrees() else str(self.store.root)
        branch_hint = f"aro/{tid}" if self._can_isolate_worktrees() else None
        with self._db_write_lock:
            if not acquire_lease(
                self.store, tid, run_id, attempt_id, worker_id,
                ttl_seconds=self.policy.lease_ttl_seconds,
                worktree_path=wt_hint, branch=branch_hint, now_dt=self.clock(),
            ):
                return {"task": tid, "outcome": "lease_busy", "agent": verifier_name}
            try:
                prep = prepare_task_workspace(self.store.root, tid, isolation_mode=self.policy.workspace_isolation)
                resume_ctx = self.store.resume(tid)
                handoff = resume_ctx["handoff"]
                if handoff is None or resume_ctx["task"]["status"] != "review":
                    release_lease(self.store, tid, attempt_id)
                    return {"task": tid, "outcome": "not_in_review", "agent": verifier_name}
                with self.store.transaction() as db:
                    row = db.execute(
                        "SELECT * FROM checkpoints WHERE task=? AND valid=1 ORDER BY rowid DESC LIMIT 1", (tid,)
                    ).fetchone()
                    machine_evidence = json.loads(row["machine_evidence_json"]) if row else inspect_workspace(prep.working_dir)
                proof_note = _inspect_proof_ledgers(prep.working_dir)
                det_fail = _deterministic_proof_failure(prep.working_dir) if self.policy.deterministic_prechecks else None
                if det_fail:
                    record_attempt_start(
                        self.store, attempt_id=attempt_id, run_id=run_id, tid=tid,
                        prompt_revision=task["revision"], role="review", agent="deterministic-precheck",
                        quota_group="local-deterministic", start_commit=prep.start_commit,
                        branch=prep.branch, worktree_path=str(prep.working_dir),
                        billing_mode="none", log_path=None, prompt_chars=0,
                    )
                    self.store.review(tid, "deterministic-precheck", "fail", det_fail, handoff["id"])
                    record_attempt_finish(
                        self.store, attempt_id=attempt_id, status="succeeded", outcome="deterministic_precheck_fail",
                        exit_code=0, duration_seconds=0.0, end_commit=prep.start_commit,
                        review_handoff_id=handoff["id"], error_summary=det_fail,
                    )
                    clear_delegated_acceptance(self.store, tid)
                    cycle = increment_review_cycle(self.store, tid)
                    max_cycles = min(int(task_cfg.get("max_review_cycles", 2)), self.policy.max_review_cycles)
                    if cycle <= max_cycles:
                        base_prompt = strip_rework_history(resume_ctx["prompt"]["body"])
                        rework_prompt = (
                            f"{base_prompt}\n\n"
                            f"[Rework cycle {cycle}/{max_cycles} triggered by independent verifier deterministic-precheck]:\n{det_fail}"
                        )
                        new_rev = self.store.prompt(tid, rework_prompt, "scheduler-precheck")
                        record_decision(
                            self.store, tid=tid, run_id=run_id, prompt_revision=task["revision"],
                            decision_type="review_rework", actor="deterministic-precheck",
                            actor_kind="scheduler_policy", outcome="queue_rework",
                            rationale=f"Zero-token ResearchProof pre-check failed (cycle {cycle}/{max_cycles}): {det_fail}",
                            now_dt=self.clock(),
                        )
                        release_lease(self.store, tid, attempt_id)
                        return {"task": tid, "outcome": "deterministic_precheck_fail", "agent": "deterministic-precheck", "new_revision": new_rev}
                    configure_task(
                        self.store, tid, needs_human_decision=True,
                        human_decision_reason=f"Deterministic pre-check failed and rework limit ({max_cycles}) exhausted: {det_fail}",
                    )
                    record_decision(
                        self.store, tid=tid, run_id=run_id, prompt_revision=task["revision"],
                        decision_type="review_rework", actor="deterministic-precheck",
                        actor_kind="scheduler_policy", outcome="escalate_human",
                        rationale=f"Zero-token pre-check rework limit ({max_cycles}) exhausted: {det_fail}",
                        escalated_to_human=True, resolved=False, now_dt=self.clock(),
                    )
                    release_lease(self.store, tid, attempt_id)
                    return {"task": tid, "outcome": "human_decision_needed", "agent": "deterministic-precheck"}

                prompt_text = build_verification_prompt(
                    task=resume_ctx["task"], prompt_body=resume_ctx["prompt"]["body"],
                    handoff=handoff, machine_evidence=machine_evidence, proof_note=proof_note,
                    max_prompt_chars=self.policy.max_prompt_chars,
                )
                record_attempt_start(
                    self.store, attempt_id=attempt_id, run_id=run_id, tid=tid,
                    prompt_revision=task["revision"], role="review", agent=verifier_name,
                    quota_group=verifier_cfg["quota_group"], start_commit=prep.start_commit,
                    branch=prep.branch, worktree_path=str(prep.working_dir),
                    billing_mode=verifier_cfg["_preflight"].billing_mode, log_path=log_rel.as_posix(),
                    prompt_chars=len(prompt_text),
                )
            except Exception:
                release_lease(self.store, tid, attempt_id)
                raise

        attempt_started_iso = iso_utc(self.clock())
        req = AgentRunRequest(
            attempt_id=attempt_id, task_id=tid, prompt=prompt_text, cwd=prep.working_dir,
            role="review", model=verifier_cfg.get("model"),
            timeout_seconds=self._effective_timeout_seconds(deadline_dt),
            log_path=log_abs, policy=self.policy,
            agent_billing_mode=str(verifier_cfg.get("billing_mode", "subscription_only")),
            agent_spend_cap=float(verifier_cfg.get("max_additional_spend", 0.0)),
        )
        result = adapter.execute(req, cancel_event=self.cancel_event)

        with self._db_write_lock:
            try:
                if result.outcome != ExecutionOutcome.SUCCESS:
                    if result.outcome == ExecutionOutcome.USAGE_LIMIT:
                        mark_quota_unavailable(
                            self.store, verifier_cfg["quota_group"], result.error_message or "Usage limit",
                            unavailable_until=result.reset_at, error_class="usage_limit",
                            backoff_base=self.policy.backoff_base_seconds,
                            backoff_max=self.policy.backoff_max_seconds,
                            now_dt=self.clock(),
                        )
                    record_attempt_finish(
                        self.store, attempt_id=attempt_id, status="failed", outcome=result.outcome.value,
                        exit_code=result.exit_code, duration_seconds=result.duration_seconds,
                        session_id=result.session_id, error_summary=result.error_message,
                        output_chars=len(result.final_output),
                        **_result_usage_kwargs(result),
                    )
                    if count_task_attempts(self.store, tid, task["revision"], role="review") >= self.policy.max_attempts_per_task:
                        configure_task(
                            self.store, tid, needs_human_decision=True,
                            human_decision_reason=f"Review attempts exhausted ({self.policy.max_attempts_per_task}): {result.outcome.value}",
                        )
                        record_decision(
                            self.store, tid=tid, run_id=run_id, prompt_revision=task["revision"],
                            decision_type="review_failure_escalation", actor="scheduler-policy",
                            actor_kind="scheduler_policy", outcome="escalate_human",
                            rationale=f"Review attempt budget exhausted after {result.outcome.value}",
                            escalated_to_human=True, resolved=False, now_dt=self.clock(),
                        )
                    return {"task": tid, "outcome": f"review_{result.outcome.value}", "agent": verifier_name}

                mark_quota_available(
                    self.store,
                    verifier_cfg["quota_group"],
                    now_dt=self.clock(),
                    not_updated_after=attempt_started_iso,
                )
                decision, note = parse_review_verdict(result.final_output)
                self.store.review(tid, verifier_name, decision, note, handoff["id"])
                record_attempt_finish(
                    self.store, attempt_id=attempt_id, status="succeeded", outcome=f"review_{decision}",
                    exit_code=result.exit_code, duration_seconds=result.duration_seconds,
                    session_id=result.session_id, end_commit=prep.start_commit, review_handoff_id=handoff["id"],
                    output_chars=len(result.final_output),
                    input_tokens=result.input_tokens, output_tokens=result.output_tokens,
                )

                if decision == "pass":
                    if prep.isolated and prep.branch and prep.base_branch:
                        integrate_task_branch(
                            self.store.root, prep.branch, prep.base_branch,
                            policy=self.policy.integration_policy,
                        )
                    dam = str(task_cfg.get("delegated_acceptance_mode", "ai_reviewed_delegated"))
                    sup_policy = str(task_cfg.get("autonomous_decision_policy", "supervisor_routine"))
                    sup_count = int(task_cfg.get("supervision_decisions_count", 0))
                    if (
                        dam == "ai_reviewed_delegated"
                        and sup_policy != "human_only"
                        and not task_cfg.get("supervision_required_capabilities")
                    ):
                        record_delegated_acceptance(
                            self.store, tid, actor="scheduler-policy", handoff_id=handoff["id"],
                            note=f"Independent verification passed by {verifier_name}: {note}",
                            now_dt=self.clock(),
                        )
                        record_decision(
                            self.store, tid=tid, run_id=run_id, prompt_revision=task["revision"],
                            decision_type="delegated_acceptance", actor="scheduler-policy",
                            actor_kind="scheduler_policy", outcome="delegated_accepted",
                            rationale=f"Independent review passed ({verifier_name}); marked delegated-accepted without human approval.",
                            evidence={"handoff_id": handoff["id"], "verifier": verifier_name},
                            now_dt=self.clock(),
                        )
                    elif dam == "human_approved_only" or sup_policy == "human_only":
                        record_decision(
                            self.store, tid=tid, run_id=run_id, prompt_revision=task["revision"],
                            decision_type="delegated_acceptance", actor="scheduler-policy",
                            actor_kind="scheduler_policy", outcome="awaiting_human_approval",
                            rationale=f"Independent review passed, but policy requires explicit human approval (mode={dam}, policy={sup_policy}).",
                            evidence={"handoff_id": handoff["id"], "verifier": verifier_name},
                            escalated_to_human=True, resolved=False, now_dt=self.clock(),
                        )
                    elif (
                        dam == "ai_reviewed_delegated"
                        and task_cfg.get("supervision_required_capabilities")
                        and sup_count >= self.policy.max_supervision_decisions_per_task
                    ):
                        configure_task(
                            self.store, tid, needs_human_decision=True,
                            human_decision_reason=f"Supervision budget exhausted ({sup_count}/{self.policy.max_supervision_decisions_per_task}) before delegated acceptance",
                        )
                        record_decision(
                            self.store, tid=tid, run_id=run_id, prompt_revision=task["revision"],
                            decision_type="delegated_acceptance", actor="scheduler-policy",
                            actor_kind="scheduler_policy", outcome="awaiting_human_approval",
                            rationale="Independent review passed, but supervision decision limit exhausted; human approval required.",
                            evidence={"handoff_id": handoff["id"], "verifier": verifier_name},
                            escalated_to_human=True, resolved=False, now_dt=self.clock(),
                        )
                    return {"task": tid, "outcome": "verified_pass", "agent": verifier_name}

                if decision == "fail":
                    clear_delegated_acceptance(self.store, tid)
                    det_review_blocker = detect_deterministic_blocker(note)
                    if det_review_blocker:
                        configure_task(
                            self.store, tid, needs_human_decision=True,
                            human_decision_reason=f"Review failed due to deterministic permission/environment blocker ('{det_review_blocker}'): {note[:240]}",
                        )
                        record_decision(
                            self.store, tid=tid, run_id=run_id, prompt_revision=task["revision"],
                            decision_type="review_rework", actor="scheduler-policy",
                            actor_kind="scheduler_policy", outcome="escalate_human",
                            rationale=f"Deterministic environment/permission blocker ('{det_review_blocker}') reported by verifier; halted blind rework: {note}",
                            escalated_to_human=True, resolved=False, now_dt=self.clock(),
                        )
                        return {"task": tid, "outcome": "human_decision_needed", "agent": verifier_name}
                    cycle = increment_review_cycle(self.store, tid)
                    max_cycles = min(int(task_cfg.get("max_review_cycles", 2)), self.policy.max_review_cycles)
                    if cycle <= max_cycles:
                        base_prompt = strip_rework_history(resume_ctx["prompt"]["body"])
                        rework_prompt = (
                            f"{base_prompt}\n\n"
                            f"[Rework cycle {cycle}/{max_cycles} triggered by independent verifier {verifier_name}]:\n{note}"
                        )
                        new_rev = self.store.prompt(tid, rework_prompt, f"scheduler-rework:{verifier_name}")
                        record_decision(
                            self.store, tid=tid, run_id=run_id, prompt_revision=task["revision"],
                            decision_type="review_rework", actor="scheduler-policy",
                            actor_kind="scheduler_policy", outcome="queue_rework",
                            rationale=f"Queued bounded rework cycle {cycle}/{max_cycles}: {note}",
                            now_dt=self.clock(),
                        )
                        return {"task": tid, "outcome": "rework_queued", "agent": verifier_name, "new_revision": new_rev}
                    configure_task(
                        self.store, tid, needs_human_decision=True,
                        human_decision_reason=f"Review failed and rework limit ({max_cycles}) exhausted: {note}",
                    )
                    record_decision(
                        self.store, tid=tid, run_id=run_id, prompt_revision=task["revision"],
                        decision_type="review_rework", actor="scheduler-policy",
                        actor_kind="scheduler_policy", outcome="escalate_human",
                        rationale=f"Rework limit ({max_cycles}) exhausted: {note}",
                        escalated_to_human=True, resolved=False, now_dt=self.clock(),
                    )
                    return {"task": tid, "outcome": "human_decision_needed", "agent": verifier_name}

                # Inconclusive review: triage via AI supervisor if permitted & within budget.
                sup_policy = str(task_cfg.get("autonomous_decision_policy", "supervisor_routine"))
                sup_count = int(task_cfg.get("supervision_decisions_count", 0))
                if sup_policy == "supervisor_routine" and sup_count < self.policy.max_supervision_decisions_per_task:
                    return {"task": tid, "outcome": "pending_supervision_triage", "agent": verifier_name}

                configure_task(
                    self.store, tid, needs_human_decision=True,
                    human_decision_reason=f"Independent review was inconclusive ({verifier_name}): {note}",
                )
                record_decision(
                    self.store, tid=tid, run_id=run_id, prompt_revision=task["revision"],
                    decision_type="review_inconclusive_triage", actor="scheduler-policy",
                    actor_kind="scheduler_policy", outcome="escalate_human",
                    rationale=f"Inconclusive review escalated ({sup_policy}, count={sup_count}): {note}",
                    escalated_to_human=True, resolved=False, now_dt=self.clock(),
                )
                return {"task": tid, "outcome": "review_inconclusive", "agent": verifier_name}
            finally:
                release_lease(self.store, tid, attempt_id)

    def _run_supervise_attempt(
        self,
        run_id: str,
        task: dict[str, Any],
        task_cfg: dict[str, Any],
        supervisor_cfg: dict[str, Any],
        trigger: str,
        *,
        deadline_dt: datetime | None = None,
    ) -> dict[str, Any]:
        tid = task["id"]
        sup_name = supervisor_cfg["name"]
        adapter: AgentAdapter = supervisor_cfg["_adapter"]
        attempt_id = uuid.uuid4().hex[:12]
        worker_id = f"supervisor-{threading.get_ident()}"
        log_rel = Path(".research") / "logs" / f"attempt-{attempt_id}.log"
        log_abs = self.store.root / log_rel

        sup_policy = str(task_cfg.get("autonomous_decision_policy", "supervisor_routine"))
        sup_count = int(task_cfg.get("supervision_decisions_count", 0))
        if is_human_only_escalation(trigger) or sup_policy == "human_only" or sup_count >= self.policy.max_supervision_decisions_per_task:
            with self._db_write_lock:
                configure_task(
                    self.store, tid, needs_human_decision=True,
                    human_decision_reason=f"Supervision escalated to human (trigger={trigger}, policy={sup_policy}, count={sup_count})",
                )
                record_decision(
                    self.store, tid=tid, run_id=run_id, prompt_revision=task["revision"],
                    decision_type=trigger, actor="scheduler-policy", actor_kind="scheduler_policy",
                    outcome="escalate_human", rationale="Guardrail or decision limit requires human decision",
                    escalated_to_human=True, resolved=False, now_dt=self.clock(),
                )
            return {"task": tid, "outcome": "escalate_human"}

        allowed_outcomes = ("accept_delegated", "queue_rework", "escalate_human") if trigger == "delegated_acceptance" else ("queue_rework", "escalate_human")

        wt_hint = str(self.store.root / ".research" / "worktrees" / tid) if self._can_isolate_worktrees() else str(self.store.root)
        branch_hint = f"aro/{tid}" if self._can_isolate_worktrees() else None
        with self._db_write_lock:
            if not acquire_lease(
                self.store, tid, run_id, attempt_id, worker_id,
                ttl_seconds=self.policy.lease_ttl_seconds,
                worktree_path=wt_hint, branch=branch_hint, now_dt=self.clock(),
            ):
                return {"task": tid, "outcome": "lease_busy", "agent": sup_name}
            try:
                prep = prepare_task_workspace(self.store.root, tid, isolation_mode=self.policy.workspace_isolation)
                resume_ctx = self.store.resume(tid)
                handoff = resume_ctx["handoff"]
                with self.store.transaction() as db:
                    row = db.execute(
                        "SELECT * FROM checkpoints WHERE task=? AND valid=1 ORDER BY rowid DESC LIMIT 1", (tid,)
                    ).fetchone()
                    machine_evidence = json.loads(row["machine_evidence_json"]) if row else inspect_workspace(prep.working_dir)
                proof_note = _inspect_proof_ledgers(prep.working_dir)
                prompt_text = build_supervision_prompt(
                    trigger=trigger, task=resume_ctx["task"], prompt_body=resume_ctx["prompt"]["body"],
                    handoff=handoff, reviews=resume_ctx["current_reviews"],
                    machine_evidence=machine_evidence, allowed_outcomes=allowed_outcomes, proof_note=proof_note,
                    max_prompt_chars=min(self.policy.max_prompt_chars, 14000),
                )
                record_attempt_start(
                    self.store, attempt_id=attempt_id, run_id=run_id, tid=tid,
                    prompt_revision=task["revision"], role="supervise", agent=sup_name,
                    quota_group=supervisor_cfg["quota_group"], start_commit=prep.start_commit,
                    branch=prep.branch, worktree_path=str(prep.working_dir),
                    billing_mode=supervisor_cfg["_preflight"].billing_mode, log_path=log_rel.as_posix(),
                    prompt_chars=len(prompt_text),
                )
            except Exception:
                release_lease(self.store, tid, attempt_id)
                raise

        attempt_started_iso = iso_utc(self.clock())
        # Invoke supervisor strictly in read-only ("review") sandbox mode.
        req = AgentRunRequest(
            attempt_id=attempt_id, task_id=tid, prompt=prompt_text, cwd=prep.working_dir,
            role="review", model=supervisor_cfg.get("model"),
            timeout_seconds=self._effective_timeout_seconds(deadline_dt),
            log_path=log_abs, policy=self.policy,
            agent_billing_mode=str(supervisor_cfg.get("billing_mode", "subscription_only")),
            agent_spend_cap=float(supervisor_cfg.get("max_additional_spend", 0.0)),
        )
        result = adapter.execute(req, cancel_event=self.cancel_event)

        with self._db_write_lock:
            try:
                if result.outcome != ExecutionOutcome.SUCCESS:
                    if result.outcome == ExecutionOutcome.USAGE_LIMIT:
                        mark_quota_unavailable(
                            self.store, supervisor_cfg["quota_group"], result.error_message or "Usage limit",
                            unavailable_until=result.reset_at, error_class="usage_limit",
                            backoff_base=self.policy.backoff_base_seconds,
                            backoff_max=self.policy.backoff_max_seconds,
                            now_dt=self.clock(),
                        )
                    record_attempt_finish(
                        self.store, attempt_id=attempt_id, status="failed", outcome=result.outcome.value,
                        exit_code=result.exit_code, duration_seconds=result.duration_seconds,
                        session_id=result.session_id, error_summary=result.error_message,
                        output_chars=len(result.final_output),
                        **_result_usage_kwargs(result),
                    )
                    if count_task_attempts(self.store, tid, task["revision"], role="supervise") >= self.policy.max_attempts_per_task:
                        configure_task(
                            self.store, tid, needs_human_decision=True,
                            human_decision_reason=f"Supervision attempts exhausted ({self.policy.max_attempts_per_task}): {result.outcome.value}",
                        )
                        record_decision(
                            self.store, tid=tid, run_id=run_id, prompt_revision=task["revision"],
                            decision_type="supervise_failure_escalation", actor="scheduler-policy",
                            actor_kind="scheduler_policy", outcome="escalate_human",
                            rationale=f"Supervision attempt budget exhausted after {result.outcome.value}",
                            escalated_to_human=True, resolved=False, now_dt=self.clock(),
                        )
                    return {"task": tid, "outcome": f"supervise_{result.outcome.value}", "agent": sup_name}

                mark_quota_available(
                    self.store,
                    supervisor_cfg["quota_group"],
                    now_dt=self.clock(),
                    not_updated_after=attempt_started_iso,
                )
                outcome, rationale = parse_supervisor_decision(result.final_output, allowed_outcomes)
                count = increment_supervision_count(self.store, tid)
                record_attempt_finish(
                    self.store, attempt_id=attempt_id, status="succeeded", outcome=f"supervise_{outcome}",
                    exit_code=result.exit_code, duration_seconds=result.duration_seconds,
                    session_id=result.session_id, end_commit=prep.start_commit,
                    review_handoff_id=handoff["id"] if handoff else None,
                    output_chars=len(result.final_output),
                    input_tokens=result.input_tokens, output_tokens=result.output_tokens,
                )

                if outcome == "accept_delegated" and handoff is not None:
                    record_delegated_acceptance(
                        self.store, tid, actor=sup_name, handoff_id=handoff["id"],
                        note=rationale, now_dt=self.clock(),
                    )
                    record_decision(
                        self.store, tid=tid, run_id=run_id, prompt_revision=task["revision"],
                        decision_type=trigger, actor=sup_name, actor_kind="supervisor_ai",
                        outcome="delegated_accepted", rationale=rationale,
                        evidence={"handoff_id": handoff["id"]}, now_dt=self.clock(),
                    )
                    return {"task": tid, "outcome": "delegated_accepted", "agent": sup_name}

                if outcome == "queue_rework":
                    max_sup = self.policy.max_supervision_decisions_per_task
                    clear_delegated_acceptance(self.store, tid)
                    if count <= max_sup:
                        base_prompt = strip_rework_history(resume_ctx["prompt"]["body"])
                        rework_prompt = (
                            f"{base_prompt}\n\n"
                            f"[AI Supervisor rework decision ({count}/{max_sup}) by {sup_name}]:\n{rationale}"
                        )
                        new_rev = self.store.prompt(tid, rework_prompt, f"supervisor-ai:{sup_name}")
                        record_decision(
                            self.store, tid=tid, run_id=run_id, prompt_revision=task["revision"],
                            decision_type=trigger, actor=sup_name, actor_kind="supervisor_ai",
                            outcome="queue_rework", rationale=rationale,
                            evidence={"new_revision": new_rev}, now_dt=self.clock(),
                        )
                        return {"task": tid, "outcome": "supervise_rework_queued", "agent": sup_name, "new_revision": new_rev}

                configure_task(
                    self.store, tid, needs_human_decision=True,
                    human_decision_reason=f"Supervisor decision ({sup_name}): {rationale}",
                )
                record_decision(
                    self.store, tid=tid, run_id=run_id, prompt_revision=task["revision"],
                    decision_type=trigger, actor=sup_name, actor_kind="supervisor_ai",
                    outcome="escalate_human", rationale=rationale,
                    escalated_to_human=True, resolved=False, now_dt=self.clock(),
                )
                return {"task": tid, "outcome": "escalate_human", "agent": sup_name}
            finally:
                release_lease(self.store, tid, attempt_id)

    def run(
        self,
        *,
        max_hours: float | None = None,
        until: datetime | None = None,
        max_cycles: int | None = None,
    ) -> dict[str, Any]:
        """Execute eligible autonomous work deterministically within time and budget bounds."""
        start_dt = self.clock()
        self._run_started_at = iso_utc(start_dt)
        deadlines: list[datetime] = []
        if max_hours is not None:
            deadlines.append(start_dt + timedelta(hours=max_hours))
        if until is not None:
            deadlines.append(until.astimezone(timezone.utc))
        deadline_dt = min(deadlines) if deadlines else None
        deadline_iso = iso_utc(deadline_dt) if deadline_dt else None

        with scheduler_lock(self.store):
            seed_default_agents(self.store)
            recover_stale_state(
                self.store,
                now_dt=start_dt,
                workspace_inspector=lambda wt, tid: inspect_workspace(Path(wt) if wt else self.store.root),
            )
            set_run_control(self.store, "running", "Started autonomous run")
            run_id = create_execution_run(self.store, self.policy, deadline_iso)

            old_sigint = old_sigterm = None
            if self.install_signals and threading.current_thread() is threading.main_thread():
                def _handle_signal(signum: int, _frame: Any) -> None:
                    self.cancel_event.set()
                    try:
                        set_run_control(self.store, "stop_requested", f"Signal {signum}")
                    except Exception:
                        pass

                old_sigint = signal.getsignal(signal.SIGINT)
                old_sigterm = signal.getsignal(signal.SIGTERM)
                signal.signal(signal.SIGINT, _handle_signal)
                signal.signal(signal.SIGTERM, _handle_signal)

            exit_status = "completed"
            stop_reason = "no_remaining_actionable_work"
            wait_cycles = 0
            cycle = 0

            try:
                while True:
                    cycle += 1
                    if max_cycles is not None and cycle > max_cycles:
                        stop_reason = "max_cycles_reached"
                        break
                    cur_dt = self.clock()
                    if deadline_dt is not None and cur_dt >= deadline_dt:
                        exit_status = "window_expired"
                        stop_reason = "execution_window_elapsed"
                        break

                    ctrl = get_run_control(self.store)
                    if ctrl["state"] == "stop_requested" or self.cancel_event.is_set():
                        exit_status = "stopped"
                        stop_reason = ctrl.get("reason") or "stop_requested"
                        break
                    if ctrl["state"] == "paused":
                        wait_cycles += 1
                        if wait_cycles > self.policy.max_wait_cycles:
                            exit_status = "paused"
                            stop_reason = "paused_timeout"
                            break
                        self.sleep_fn(1.0)
                        continue

                    pool_wake_snap = self._capacity_wake_snapshot(cur_dt)
                    eligible, blocked_agents = self._refresh_agent_pool(now_dt=cur_dt)
                    queue = self._collect_work_queue(cur_dt)

                    if not queue["ready_implement"] and not queue["ready_review"] and not queue.get("ready_supervise"):
                        stop_reason = "no_ready_tasks"
                        break

                    # Build up to max_concurrency independent jobs for this wave.
                    jobs: list[tuple[str, dict[str, Any], dict[str, Any], dict[str, Any], str | None]] = []
                    busy_tasks: set[str] = set()

                    for _prio, tid, t, cfg, trig in queue.get("ready_supervise", ()):
                        if len(jobs) >= self.policy.max_concurrency:
                            break
                        supervisor = self._select_agent_for_supervise(tid, t["revision"], cfg, eligible)
                        if supervisor is not None and tid not in busy_tasks:
                            jobs.append(("supervise", t, cfg, supervisor, trig))
                            busy_tasks.add(tid)

                    for _prio, tid, t, cfg in queue["ready_review"]:
                        if len(jobs) >= self.policy.max_concurrency:
                            break
                        verifier = self._select_agent_for_review(tid, t["revision"], eligible, cfg)
                        if verifier is not None and tid not in busy_tasks:
                            jobs.append(("review", t, cfg, verifier, None))
                            busy_tasks.add(tid)

                    with self.store.transaction() as db:
                        last_failed_rows = {
                            (r["task"], r["prompt_revision"]): r["agent"]
                            for r in db.execute(
                                "SELECT task, prompt_revision, agent FROM execution_attempts "
                                "WHERE role='implement' AND status NOT IN ('succeeded', 'partial') ORDER BY rowid ASC"
                            ).fetchall()
                        }

                    can_isolate = self._can_isolate_worktrees()
                    for _prio, tid, t, cfg in queue["ready_implement"]:
                        if len(jobs) >= self.policy.max_concurrency:
                            break
                        if not can_isolate and any(j[0] == "implement" for j in jobs):
                            # Never run multiple file-modifying jobs concurrently without isolated git worktrees.
                            break
                        ag = self._select_agent_for_implement(cfg, eligible, last_failed_agent=last_failed_rows.get((tid, t["revision"])))
                        if ag is not None and tid not in busy_tasks:
                            jobs.append(("implement", t, cfg, ag, None))
                            busy_tasks.add(tid)

                    if not jobs:
                        # Wait only if a cooled-down agent meets capability + independence rules for pending work.
                        cooldown_times = self._cooldown_wait_candidates(queue, blocked_agents, cur_dt)
                        if cooldown_times and wait_cycles < self.policy.max_wait_cycles:
                            wait_cycles += 1
                            cont_loop, wait_exit, wait_reason = self._wait_for_capacity(
                                min(cooldown_times), cur_dt, deadline_dt, expected_snap=pool_wake_snap
                            )
                            if cont_loop:
                                continue
                            exit_status = wait_exit or "waiting_capacity"
                            stop_reason = wait_reason or "waiting_for_capable_capacity"
                            break
                        if cooldown_times:
                            exit_status = "waiting_capacity"
                            stop_reason = "max_wait_cycles_reached"
                        else:
                            exit_status = "blocked"
                            stop_reason = "no_eligible_agent_for_pending_work"
                        break

                    wait_cycles = 0

                    def _dispatch(job: tuple[str, dict[str, Any], dict[str, Any], dict[str, Any], str | None], *, shared_lock: bool = False) -> dict[str, Any]:
                        kind, jt, jcfg, jag, jtrig = job
                        if kind == "implement":
                            return self._run_implement_attempt(
                                run_id, jt, jcfg, jag, shared_dir_lock_active=shared_lock, deadline_dt=deadline_dt
                            )
                        if kind == "review":
                            return self._run_review_attempt(run_id, jt, jcfg, jag, deadline_dt=deadline_dt)
                        return self._run_supervise_attempt(
                            run_id, jt, jcfg, jag, jtrig or "delegated_acceptance", deadline_dt=deadline_dt
                        )

                    def _await_futures(futures: set[Future[Any]]) -> None:
                        while futures:
                            done, futures = wait(futures, timeout=0.25, return_when=FIRST_COMPLETED)
                            for fut in done:
                                fut.result()
                            if futures:
                                with self._db_write_lock:
                                    ctrl_now = get_run_control(self.store)
                                if ctrl_now["state"] == "stop_requested" or (deadline_dt is not None and self.clock() >= deadline_dt):
                                    self.cancel_event.set()

                    has_impl = any(j[0] == "implement" for j in jobs)
                    if not can_isolate and has_impl:
                        def _run_locked_wave() -> list[dict[str, Any]]:
                            with workspace_lock(self.store.root):
                                return [_dispatch(job, shared_lock=True) for job in jobs]

                        with ThreadPoolExecutor(max_workers=1) as pool:
                            _await_futures({pool.submit(_run_locked_wave)})
                    else:
                        with ThreadPoolExecutor(max_workers=min(len(jobs), self.policy.max_concurrency)) as pool:
                            _await_futures({pool.submit(_dispatch, job) for job in jobs})

                report = overnight_report(self.store, run_id=run_id, now_dt=self.clock())
                finish_execution_run(
                    self.store, run_id, exit_status,
                    {"stop_reason": stop_reason, "tasks_attempted": report["tasks_attempted"]},
                )
                return {**report, "run_status": exit_status, "stop_reason": stop_reason}
            finally:
                if old_sigint is not None:
                    signal.signal(signal.SIGINT, old_sigint)
                if old_sigterm is not None:
                    signal.signal(signal.SIGTERM, old_sigterm)
