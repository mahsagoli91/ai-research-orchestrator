"""Comprehensive deterministic scheduler tests covering all 16 Section-14 scenarios."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest

from research_orchestrator.adapters import AgentRunRequest, AgentRunResult, ExecutionOutcome, SimulatedAdapter
from research_orchestrator.cli import main as cli_main
from research_orchestrator.isolation import prepare_task_workspace
from research_orchestrator.policy import BillingPreflightResult, ExecutionPolicy
from research_orchestrator.reporting import overnight_report
from research_orchestrator.runtime_state import (
    acquire_lease,
    add_dependency,
    configure_agent,
    configure_task,
    create_execution_run,
    get_provider_capacity,
    get_task_settings_map,
    iso_utc,
    list_active_reservations,
    list_decisions,
    mark_quota_available,
    mark_quota_unavailable,
    record_attempt_start,
    recover_stale_state,
    release_reservation,
    reserve_agent,
    set_run_control,
)
from research_orchestrator.scheduler import AutonomousScheduler
from research_orchestrator.store import SCHEMA, ResearchError, Store
from researchproof.cli import audit as proof_audit, load as proof_load


def _init_git_repo(root: Path) -> None:
    subprocess.run(["git", "init"], cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    subprocess.run(["git", "config", "user.name", "Test Researcher"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "tester" + "@" + "example.invalid"], cwd=root, check=True)
    (root / "README.md").write_text("Synthetic workspace\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-m", "initial commit"], cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)


def _seed_task(store: Store, tid: str, title: str = "Task", prompt_text: str = "Complete task deliverable.") -> None:
    store.create(tid, title, "Pilot", f"Objective for {tid}", f"Deliver artifact for {tid}")
    with store.transaction() as db:
        pass
    pfile = store.root / f".tmp-{tid}.txt"
    pfile.write_text(prompt_text, encoding="utf-8")
    store.prompt(tid, pfile.read_text(encoding="utf-8"), "researcher")
    pfile.unlink()


class SimulatedClock:
    def __init__(self, start: datetime | None = None, *, advance: bool = True) -> None:
        self.now = start or datetime(2026, 12, 6, 22, 0, 0, tzinfo=timezone.utc)
        self.advance = advance
        self.sleep_calls: list[float] = []

    def __call__(self) -> datetime:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleep_calls.append(float(seconds))
        if self.advance:
            self.now += timedelta(seconds=seconds)


class SchedulerScenarioTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        _init_git_repo(self.root)
        self.store = Store(self.root)
        self.store.init()
        configure_agent(self.store, "claude", enabled=True, quota_group="qg-claude", task_preferences=["mathematical_analysis", "verification"])
        configure_agent(self.store, "codex", enabled=True, quota_group="qg-codex", task_preferences=["software_implementation", "verification"])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_scheduler(
        self,
        policy: ExecutionPolicy | None = None,
        *,
        adapters: dict[str, SimulatedAdapter],
        clock: SimulatedClock | None = None,
    ) -> AutonomousScheduler:
        clk = clock or SimulatedClock()
        return AutonomousScheduler(
            self.store,
            policy or ExecutionPolicy(),
            adapter_overrides=adapters,
            clock=clk,
            sleep_fn=clk.sleep,
            install_signals=False,
        )

    # 1. Successful execution + 15. Independent review failure & pass + bounded rework
    def test_01_successful_execution_and_cross_provider_review(self):
        _seed_task(self.store, "T1", "Retention theorem")
        configure_task(self.store, "T1", preferred_agents=["claude"])

        def claude_fn(req: AgentRunRequest) -> AgentRunResult:
            (req.cwd / "model.txt").write_text("verified derivation\n", encoding="utf-8")
            return AgentRunResult(
                outcome=ExecutionOutcome.SUCCESS, exit_code=0, session_id="c-1",
                summary="Wrote model.txt",
                final_output='<<<ARO_CHECKPOINT_JSON>>>\n{"completed_actions":["Wrote model.txt"],"ready_for_review":true}\n<<<END_ARO_CHECKPOINT_JSON>>>',
            )

        def codex_fn(req: AgentRunRequest) -> AgentRunResult:
            self.assertEqual(req.role, "review")
            return AgentRunResult(
                outcome=ExecutionOutcome.SUCCESS, exit_code=0, session_id="x-1",
                final_output='<<<ARO_REVIEW_JSON>>>\n{"decision":"pass","note":"Independent check passed"}\n<<<END_ARO_REVIEW_JSON>>>',
            )

        sched = self._make_scheduler(
            ExecutionPolicy(max_concurrency=1),
            adapters={"claude": SimulatedAdapter("claude", quota_group="qg-claude", handler=claude_fn),
                      "codex": SimulatedAdapter("codex", quota_group="qg-codex", handler=codex_fn)},
        )
        rep = sched.run(max_cycles=25)
        self.assertEqual(rep["run_status"], "completed")
        self.assertEqual(rep["tasks_completed_or_verified"], ["T1"])
        st = {t["id"]: t for t in self.store.status()}
        self.assertEqual(st["T1"]["status"], "review")
        self.assertEqual(st["T1"]["review_decisions"], ["pass"])
        # Final scientific approval remains under human control: NOT approved autonomously.
        self.assertNotEqual(st["T1"]["status"], "approved")

    # 2. Usage-limit exhaustion + automatic failover + 5. Partial outputs preserved
    def test_02_usage_limit_failover_preserves_partial_outputs(self):
        _seed_task(self.store, "T1", "Estimation pipeline")
        configure_task(self.store, "T1", preferred_agents=["claude"])

        def claude_hits_limit(req: AgentRunRequest) -> AgentRunResult:
            (req.cwd / "partial_step1.py").write_text("STEP_1 = 'done'\n", encoding="utf-8")
            return AgentRunResult(
                outcome=ExecutionOutcome.USAGE_LIMIT, exit_code=1, session_id="c-lim",
                reset_at="2026-12-07T03:00:00+00:00",
                error_message="You've hit your session limit · resets 2026-12-07T03:00:00Z",
            )

        def codex_resumes_and_verifies(req: AgentRunRequest) -> AgentRunResult:
            if req.role == "implement":
                # Verify partial file from Claude is present in the isolated worktree!
                self.assertTrue((req.cwd / "partial_step1.py").is_file())
                self.assertIn("usage limit", req.prompt.casefold())
                (req.cwd / "final_step2.py").write_text("STEP_2 = 'done'\n", encoding="utf-8")
                return AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, session_id="x-2", final_output="Done")
            return AgentRunResult(
                outcome=ExecutionOutcome.SUCCESS, exit_code=0,
                final_output='<<<ARO_REVIEW_JSON>>>\n{"decision":"inconclusive","note":"Waiting human final check"}\n<<<END_ARO_REVIEW_JSON>>>',
            )

        clock = SimulatedClock(datetime(2026, 1, 15, 12, 0, 0, tzinfo=timezone.utc))
        sched = self._make_scheduler(
            ExecutionPolicy(max_concurrency=1),
            adapters={"claude": SimulatedAdapter("claude", quota_group="qg-claude", handler=claude_hits_limit),
                      "codex": SimulatedAdapter("codex", quota_group="qg-codex", handler=codex_resumes_and_verifies)},
            clock=clock,
        )
        rep = sched.run(max_cycles=25)
        self.assertEqual(rep["run_status"], "blocked")
        self.assertEqual(rep["stop_reason"], "no_eligible_agent_for_pending_work")
        self.assertEqual(clock.sleep_calls, [])
        self.assertEqual(len(rep["usage_limit_interruptions"]), 1)
        self.assertEqual(len(rep["agent_switches"]), 1)
        self.assertEqual(rep["agent_switches"][0]["from"], "claude")
        self.assertEqual(rep["agent_switches"][0]["to"], "codex")
        self.assertIn("partial_step1.py", rep["changed_files"])
        self.assertIn("final_step2.py", rep["changed_files"])

    # 3. Abrupt process termination + 10. Stale task leases + 13. Scheduler crash recovery
    def test_03_crash_and_stale_lease_recovery(self):
        _seed_task(self.store, "T1", "Long proof")
        self.store.start("T1", "claude")
        run_id = create_execution_run(self.store, ExecutionPolicy(), None)
        record_attempt_start(
            self.store, attempt_id="att-dead", run_id=run_id, tid="T1", prompt_revision=1,
            role="implement", agent="claude", quota_group="qg-claude",
            start_commit=None, branch="aro/T1", worktree_path=str(self.root), billing_mode="subscription", log_path=None,
        )
        # Insert an expired lease from a nonexistent PID to simulate abrupt worker/scheduler crash.
        acquire_lease(
            self.store, "T1", run_id, "att-dead", "dead-worker",
            ttl_seconds=10, worktree_path=str(self.root), branch="aro/T1",
            now_dt=datetime(2020, 1, 1, tzinfo=timezone.utc),
        )
        with self.store.transaction() as db:
            db.execute("UPDATE task_leases SET pid=? WHERE task='T1'", (999999,))
            db.execute("UPDATE execution_runs SET pid=? WHERE id=?", (999999, run_id))

        recovered = recover_stale_state(self.store)
        self.assertTrue(any(a["type"] == "recovered_stale_lease" for a in recovered))
        t = self.store.status()[0]
        self.assertEqual(t["status"], "waiting")
        self.assertIn("crash-recovery", t["next_action"].lower())

        # Ensure scheduler picks it up cleanly after recovery without launching duplicates.
        configure_agent(self.store, "verifier", enabled=True, quota_group="qg-verifier", task_preferences=["verification"])

        def codex_finish(req: AgentRunRequest) -> AgentRunResult:
            if req.role == "implement":
                (req.cwd / "recovered.txt").write_text("ok\n", encoding="utf-8")
                return AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output="Finished cleanly")
            return AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output='<<<ARO_REVIEW_JSON>>>\n{"decision":"pass","note":"ok"}\n<<<END_ARO_REVIEW_JSON>>>')

        sched = self._make_scheduler(
            ExecutionPolicy(),
            adapters={
                "claude": SimulatedAdapter("claude", quota_group="qg-claude", handler=codex_finish),
                "codex": SimulatedAdapter("codex", quota_group="qg-codex", handler=codex_finish),
                "verifier": SimulatedAdapter("verifier", quota_group="qg-verifier", handler=codex_finish),
            },
        )
        rep = sched.run(max_cycles=25)
        self.assertGreaterEqual(len(rep["recovery_actions"]), 1)
        self.assertEqual(rep["tasks_completed_or_verified"], ["T1"])

    # 4. Invalid checkpoints
    def test_04_invalid_checkpoint_does_not_promote_to_review(self):
        _seed_task(self.store, "T1", "Bad checkpoint task")
        configure_task(self.store, "T1", max_attempts=1)

        def bad_cp(req: AgentRunRequest) -> AgentRunResult:
            (req.cwd / "out.txt").write_text("data\n", encoding="utf-8")
            return AgentRunResult(
                outcome=ExecutionOutcome.SUCCESS, exit_code=0,
                final_output="<<<ARO_CHECKPOINT_JSON>>>\n{not_valid_json}\n<<<END_ARO_CHECKPOINT_JSON>>>",
            )

        sched = self._make_scheduler(
            ExecutionPolicy(max_attempts_per_task=1),
            adapters={"claude": SimulatedAdapter("claude", quota_group="qg-claude", handler=bad_cp),
                      "codex": SimulatedAdapter("codex", quota_group="qg-codex", handler=bad_cp)},
        )
        rep = sched.run(max_cycles=25)
        self.assertEqual(self.store.status()[0]["status"], "waiting")
        self.assertEqual(rep["failed_attempts"][0]["outcome"], "invalid_checkpoint")

    # 6. Temporary network failure & 7. Authentication failure & 9. Paid fallback refusal
    def test_06_07_09_network_auth_and_paid_fallback_refusal(self):
        _seed_task(self.store, "T1", "Resilience test")
        configure_task(self.store, "T1", preferred_agents=["claude"])

        claude_sim = SimulatedAdapter(
            "claude", quota_group="qg-claude",
            handler=lambda req: AgentRunResult(outcome=ExecutionOutcome.NETWORK_UNAVAILABLE, exit_code=1, error_message="ECONNRESET"),
        )
        codex_paid_blocked = SimulatedAdapter(
            "codex", quota_group="qg-codex",
            preflight_handler=lambda pol: BillingPreflightResult(
                eligible=False, billing_mode="api_metered", confidence="high",
                reason="OPENAI_API_KEY set; refused under subscription-only policy",
            ),
        )
        # Verify dry-run blocks paid fallback and identifies preflight rejection.
        sched = self._make_scheduler(
            ExecutionPolicy(subscription_only=True),
            adapters={"claude": claude_sim, "codex": codex_paid_blocked},
        )
        dry = sched.dry_run()
        self.assertIn("codex", dry["blocked_agents"])
        self.assertEqual(dry["blocked_agents"]["codex"]["reason"], "preflight_rejected")

        # Now run: claude hits NETWORK_UNAVAILABLE -> cooldown, while codex is blocked for paid API.
        rep = sched.run(max_cycles=1)
        self.assertEqual(rep["failed_attempts"][0]["outcome"], "network_unavailable")

        # Test AUTH_REQUIRED marks quota group auth_required (non-expiring until re-authenticated).
        _seed_task(self.store, "T2", "Auth check")
        sched2 = self._make_scheduler(
            ExecutionPolicy(subscription_only=True, max_wait_cycles=1),
            adapters={
                "claude": SimulatedAdapter("claude", quota_group="qg-claude", handler=lambda req: AgentRunResult(outcome=ExecutionOutcome.AUTH_REQUIRED, exit_code=1, error_message="401 unauthorized")),
                "codex": codex_paid_blocked,
            },
        )
        # Reset T1 cooldown from earlier subtest cleanly.
        with self.store.transaction() as db:
            db.execute("UPDATE provider_capacity SET status='available', unavailable_until=NULL")
        sched2.run(max_cycles=5)
        cap = get_provider_capacity(self.store)
        self.assertEqual(cap["qg-claude"]["status"], "auth_required")

    # 8. Shared provider quotas
    def test_08_shared_quota_group_cools_down_all_siblings(self):
        configure_agent(self.store, "antigravity", enabled=True, quota_group="qg-shared-google")
        configure_agent(self.store, "gemini", enabled=True, quota_group="qg-shared-google")
        _seed_task(self.store, "T1", "Shared quota task")
        configure_task(self.store, "T1", preferred_agents=["antigravity"])

        clock = SimulatedClock(datetime(2026, 1, 15, 12, 0, 0, tzinfo=timezone.utc))
        sched = AutonomousScheduler(
            self.store,
            ExecutionPolicy(allowed_agents=("antigravity", "gemini", "codex"), max_wait_cycles=0),
            adapter_overrides={
                "antigravity": SimulatedAdapter(
                    "antigravity", quota_group="qg-shared-google",
                    handler=lambda req: AgentRunResult(outcome=ExecutionOutcome.USAGE_LIMIT, exit_code=1, error_message="quota exceeded"),
                ),
                "gemini": SimulatedAdapter("gemini", quota_group="qg-shared-google"),
                "codex": SimulatedAdapter(
                    "codex", quota_group="qg-codex",
                    handler=lambda req: AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output="done")
                    if req.role == "implement"
                    else AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output='<<<ARO_REVIEW_JSON>>>\n{"decision":"pass","note":"verified"}\n<<<END_ARO_REVIEW_JSON>>>'),
                ),
            },
            clock=clock,
            sleep_fn=clock.sleep,
            install_signals=False,
        )
        rep = sched.run(max_cycles=25)
        # Because antigravity and gemini share `qg-shared-google`, gemini is skipped cleanly and codex takes over!
        self.assertEqual(rep["agent_switches"], [{"task": "T1", "from": "antigravity", "to": "codex", "attempt_id": rep["agent_switches"][0]["attempt_id"]}])
        cap = get_provider_capacity(self.store, now_dt=clock())
        self.assertEqual(cap["qg-shared-google"]["status"], "cooldown")

    # 11. Concurrent workers & 12. Conflicting file modifications
    def test_11_12_parallel_worktrees_and_conflict_detection(self):
        _seed_task(self.store, "T1", "Parallel proof 1")
        _seed_task(self.store, "T2", "Parallel manuscript 2")

        def shared_conflict_writer(req: AgentRunRequest) -> AgentRunResult:
            if req.role == "implement":
                # Both tasks edit the same file `shared_proof.tex` on independent branches!
                (req.cwd / "shared_proof.tex").write_text(f"Version by {req.task_id}\n", encoding="utf-8")
                return AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output="Wrote proof")
            return AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output='<<<ARO_REVIEW_JSON>>>\n{"decision":"pass","note":"ok"}\n<<<END_ARO_REVIEW_JSON>>>')

        sched = self._make_scheduler(
            ExecutionPolicy(max_concurrency=2, workspace_isolation="worktree"),
            adapters={
                "claude": SimulatedAdapter("claude", quota_group="qg-claude", handler=shared_conflict_writer),
                "codex": SimulatedAdapter("codex", quota_group="qg-codex", handler=shared_conflict_writer),
            },
        )
        rep = sched.run(max_cycles=25)
        # At least one branch flags conflict against peer branch without overwriting either!
        self.assertTrue(rep["outstanding_conflicts"] or rep["tasks_requiring_human_decision"])
        # Primary branch remains untouched!
        self.assertFalse((self.root / "shared_proof.tex").exists())

    # 14. Capacity recovery + 16. All agents unavailable waiting state
    def test_14_16_all_agents_unavailable_waits_and_recovers(self):
        _seed_task(self.store, "T1", "Wait and recover")
        clock = SimulatedClock(datetime(2026, 1, 15, 12, 0, 0, tzinfo=timezone.utc))
        # Pre-populate both quota groups in cooldown until 5 minutes from now.
        mark_quota_unavailable(
            self.store, "qg-claude", "limit",
            unavailable_until=(clock() + timedelta(minutes=5)).isoformat(),
            error_class="usage_limit", now_dt=clock(),
        )
        mark_quota_unavailable(
            self.store, "qg-codex", "limit",
            unavailable_until=(clock() + timedelta(minutes=5)).isoformat(),
            error_class="usage_limit", now_dt=clock(),
        )

        # Case A: Window too short (1 minute < 5 minutes) -> exits cleanly in waiting_capacity without tight polling.
        sched_short = AutonomousScheduler(
            self.store,
            ExecutionPolicy(max_wait_cycles=3),
            adapter_overrides={"claude": SimulatedAdapter("claude", quota_group="qg-claude"),
                               "codex": SimulatedAdapter("codex", quota_group="qg-codex")},
            clock=clock, sleep_fn=clock.sleep, install_signals=False,
        )
        rep_short = sched_short.run(max_hours=1 / 60)
        self.assertEqual(rep_short["run_status"], "waiting_capacity")

        # Case B: Longer window (1 hour) -> sleeps cleanly until cooldown expires, recovers capacity, and completes!
        def ok_impl(req: AgentRunRequest) -> AgentRunResult:
            if req.role == "implement":
                (req.cwd / "after_cooldown.txt").write_text("recovered\n", encoding="utf-8")
                return AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output="done")
            return AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output='<<<ARO_REVIEW_JSON>>>\n{"decision":"pass","note":"ok"}\n<<<END_ARO_REVIEW_JSON>>>')

        sched_long = AutonomousScheduler(
            self.store,
            ExecutionPolicy(max_wait_cycles=5),
            adapter_overrides={"claude": SimulatedAdapter("claude", quota_group="qg-claude", handler=ok_impl),
                               "codex": SimulatedAdapter("codex", quota_group="qg-codex", handler=ok_impl)},
            clock=clock, sleep_fn=clock.sleep, install_signals=False,
        )
        rep_long = sched_long.run(max_hours=1.0)
        self.assertEqual(rep_long["run_status"], "completed")
        self.assertEqual(rep_long["tasks_completed_or_verified"], ["T1"])

    # 15. Independent review failure -> bounded rework loop
    def test_15_review_fail_triggers_bounded_rework_and_passes(self):
        _seed_task(self.store, "T1", "Derivation needing revision")
        configure_task(self.store, "T1", preferred_agents=["claude"], max_review_cycles=2)
        calls = {"impl": 0, "rev": 0}

        def claude_impl(req: AgentRunRequest) -> AgentRunResult:
            calls["impl"] += 1
            (req.cwd / "derivation.txt").write_text(f"attempt {calls['impl']}\n", encoding="utf-8")
            return AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output=f"Attempt {calls['impl']}")

        def codex_rev(req: AgentRunRequest) -> AgentRunResult:
            calls["rev"] += 1
            if calls["rev"] == 1:
                return AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output='<<<ARO_REVIEW_JSON>>>\n{"decision":"fail","note":"Missing boundary condition check"}\n<<<END_ARO_REVIEW_JSON>>>')
            return AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output='<<<ARO_REVIEW_JSON>>>\n{"decision":"pass","note":"Boundary condition verified"}\n<<<END_ARO_REVIEW_JSON>>>')

        sched = self._make_scheduler(
            ExecutionPolicy(max_review_cycles=2),
            adapters={"claude": SimulatedAdapter("claude", quota_group="qg-claude", handler=claude_impl),
                      "codex": SimulatedAdapter("codex", quota_group="qg-codex", handler=codex_rev)},
        )
        rep = sched.run(max_cycles=25)
        self.assertEqual(calls["impl"], 2)
        self.assertEqual(calls["rev"], 2)
        self.assertEqual(rep["tasks_completed_or_verified"], ["T1"])

    def test_dependency_dag_and_backward_compatibility_with_v010_workspace(self):
        with tempfile.TemporaryDirectory() as v1_tmp:
            v1_root = Path(v1_tmp)
            db_dir = v1_root / ".research"
            db_dir.mkdir()
            db_path = db_dir / "state.sqlite3"
            conn = sqlite3.connect(db_path)
            try:
                conn.executescript(SCHEMA)
                conn.execute(
                    "INSERT INTO tasks VALUES('V1','Legacy Task','Proj','Obj','Acc',NULL,'ready',1,NULL,NULL,'2026-01-01T00:00:00+00:00')"
                )
                conn.execute("INSERT INTO prompts VALUES('V1',1,'Legacy prompt','author','2026-01-01T00:00:00+00:00')")
                conn.commit()
            finally:
                conn.close()
            v1_store = Store(v1_root)
            self.assertEqual(v1_store.status()[0]["id"], "V1")
            # Running scheduler queue/report upgrades additively without breaking user_version=1.
            rep = overnight_report(v1_store)
            self.assertEqual(rep["tasks_awaiting_review"], [])
            conn = sqlite3.connect(db_path)
            try:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
            finally:
                conn.close()

        # CLI commands & DAG cycle rejection check
        _seed_task(self.store, "A", "First")
        _seed_task(self.store, "B", "Second")
        self.assertEqual(cli_main(["--root", str(self.root), "task", "depend", "B", "--on", "A"]), 0)
        # Adding A -> B creates cycle -> CLI returns exit 2
        self.assertEqual(cli_main(["--root", str(self.root), "task", "depend", "A", "--on", "B"]), 2)
        self.assertEqual(cli_main(["--root", str(self.root), "agents", "list"]), 0)
        self.assertEqual(cli_main(["--root", str(self.root), "queue"]), 0)
        self.assertEqual(cli_main(["--root", str(self.root), "run", "--dry-run", "--format", "json"]), 0)
        self.assertEqual(cli_main(["--root", str(self.root), "run-status"]), 0)
        self.assertEqual(cli_main(["--root", str(self.root), "pause"]), 0)
        self.assertEqual(cli_main(["--root", str(self.root), "resume-run"]), 0)
        self.assertEqual(cli_main(["--root", str(self.root), "stop"]), 0)
        self.assertEqual(cli_main(["--root", str(self.root), "overnight-report"]), 0)

    def test_regression_futile_cooldown_wait_and_frozen_clock_guard(self):
        # Regression 1: Task already in review with all cooled-down agents in handoffs -> zero sleep.
        _seed_task(self.store, "T1", "Already touched by cooled agent")
        self.store.start("T1", "claude")
        self.store.handoff(
            "T1",
            {
                "agent": "claude",
                "status": "waiting",
                "prompt_revision": 1,
                "last_action": "hit limit",
                "remaining_work": "finish",
                "continuation_prompt": "resume",
                "expected_deliverables": "done",
                "next_action": "resume",
                "blocker": "usage limit",
            },
        )
        self.store.start("T1", "codex")
        self.store.handoff(
            "T1",
            {
                "agent": "codex",
                "status": "review",
                "prompt_revision": 1,
                "last_action": "finished",
                "remaining_work": "verify",
                "continuation_prompt": "verify",
                "expected_deliverables": "done",
                "next_action": "verify",
                "uncommitted_changes": "none",
            },
        )
        clock1 = SimulatedClock()
        mark_quota_unavailable(
            self.store, "qg-claude", "limit",
            unavailable_until=(clock1() + timedelta(hours=5)).isoformat(),
            error_class="usage_limit", now_dt=clock1(),
        )
        sched1 = self._make_scheduler(
            ExecutionPolicy(max_wait_cycles=5),
            adapters={
                "claude": SimulatedAdapter("claude", quota_group="qg-claude"),
                "codex": SimulatedAdapter("codex", quota_group="qg-codex"),
            },
            clock=clock1,
        )
        rep1 = sched1.run(max_cycles=10)
        self.assertEqual(rep1["run_status"], "blocked")
        self.assertEqual(rep1["stop_reason"], "no_eligible_agent_for_pending_work")
        self.assertEqual(clock1.sleep_calls, [])

        # Regression 2: Ready task waiting on cooldown with frozen clock exits cleanly after 1 sleep check.
        _seed_task(self.store, "T2", "Ready task with frozen clock")
        frozen = SimulatedClock(advance=False)
        for qg in ("qg-claude", "qg-codex"):
            mark_quota_unavailable(
                self.store, qg, "limit",
                unavailable_until=(frozen() + timedelta(minutes=10)).isoformat(),
                error_class="usage_limit", now_dt=frozen(),
            )
        sched2 = self._make_scheduler(
            ExecutionPolicy(max_wait_cycles=10),
            adapters={
                "claude": SimulatedAdapter("claude", quota_group="qg-claude"),
                "codex": SimulatedAdapter("codex", quota_group="qg-codex"),
            },
            clock=frozen,
        )
        rep2 = sched2.run(max_cycles=10)
        self.assertEqual(rep2["run_status"], "waiting_capacity")
        self.assertEqual(rep2["stop_reason"], "clock_not_advancing_during_wait")
        self.assertEqual(len(frozen.sleep_calls), 1)

    def test_nursing_pilot_demo_runs(self):
        import importlib.util
        pilot_path = Path(__file__).resolve().parents[1] / "examples" / "nursing_pilot_demo.py"
        spec = importlib.util.spec_from_file_location("nursing_pilot_demo", pilot_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        rep = mod.run_pilot()
        self.assertEqual(rep["run_status"], "completed")
        self.assertEqual(
            sorted(rep["tasks_ai_reviewed"]),
            ["NURS-LIT", "NURS-MATH", "NURS-POLICY", "NURS-SIM"],
        )
        self.assertEqual(sorted(rep["tasks_delegated_accepted"]), ["NURS-LIT", "NURS-MATH", "NURS-POLICY"])
        self.assertEqual(rep["tasks_human_approved"], [])
        self.assertIn("claims.json", rep["changed_files"])
        self.assertIn("results/sensitivity_summary.csv", rep["changed_files"])

    def test_17_strict_math_capability_waits_across_windows_and_resumes(self):
        _seed_task(self.store, "MATH-1", "Fixed-point uniqueness theorem")
        _seed_task(self.store, "IMPL-1", "Helper script")
        configure_task(self.store, "MATH-1", task_type="advanced_mathematical_reasoning", priority=90)
        configure_task(self.store, "IMPL-1", task_type="software_implementation", priority=50)

        clock = SimulatedClock(datetime(2026, 2, 1, 0, 0, 0, tzinfo=timezone.utc))
        mark_quota_unavailable(
            self.store, "qg-claude", "limit",
            unavailable_until=(clock() + timedelta(minutes=10)).isoformat(),
            error_class="usage_limit", now_dt=clock(),
        )

        def claude_fn(req: AgentRunRequest) -> AgentRunResult:
            (req.cwd / "theorem.txt").write_text("QED\n", encoding="utf-8")
            return AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, session_id="cl-m", final_output="Proved")

        def codex_fn(req: AgentRunRequest) -> AgentRunResult:
            if req.role == "review":
                return AgentRunResult(
                    outcome=ExecutionOutcome.SUCCESS, exit_code=0, session_id="cx-rev",
                    final_output='<<<ARO_REVIEW_JSON>>>\n{"decision":"pass","note":"Checked"}\n<<<END_ARO_REVIEW_JSON>>>',
                )
            (req.cwd / "helper.py").write_text("x=1\n", encoding="utf-8")
            return AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, session_id="cx-imp", final_output="Implemented")

        claude_adapter = SimulatedAdapter("claude", quota_group="qg-claude", handler=claude_fn)
        codex_adapter = SimulatedAdapter("codex", quota_group="qg-codex", handler=codex_fn)
        verifier_adapter = SimulatedAdapter(
            "verifier", quota_group="qg-ver",
            handler=lambda req: AgentRunResult(
                outcome=ExecutionOutcome.SUCCESS, exit_code=0,
                final_output='<<<ARO_REVIEW_JSON>>>\n{"decision":"pass","note":"Independent check ok"}\n<<<END_ARO_REVIEW_JSON>>>',
            ),
        )
        configure_agent(self.store, "verifier", adapter="codex", enabled=True, quota_group="qg-ver")

        sched1 = self._make_scheduler(
            ExecutionPolicy(max_concurrency=1),
            adapters={"claude": claude_adapter, "codex": codex_adapter, "verifier": verifier_adapter},
            clock=clock,
        )
        rep1 = sched1.run(max_hours=2 / 60, max_cycles=20)
        self.assertEqual(rep1["run_status"], "waiting_capacity")
        self.assertFalse(any(call.task_id == "MATH-1" and call.role == "implement" for call in codex_adapter.calls))
        self.assertEqual(rep1["tasks_waiting_for_capable_capacity"], ["MATH-1"])

        clock.sleep(660)
        sched2 = self._make_scheduler(
            ExecutionPolicy(max_concurrency=1),
            adapters={"claude": claude_adapter, "codex": codex_adapter, "verifier": verifier_adapter},
            clock=clock,
        )
        rep2 = sched2.run(max_hours=1.0, max_cycles=20)
        self.assertEqual(rep2["run_status"], "completed")
        self.assertIn("MATH-1", rep2["tasks_delegated_accepted"])
        self.assertEqual(rep2["tasks_human_approved"], [])
        self.assertEqual([t["status"] for t in self.store.status() if t["id"] == "MATH-1"][0], "review")

    def test_18_capability_aware_cooldown_filter_prevents_futile_wait(self):
        _seed_task(self.store, "MATH-ONLY", "Needs math capability")
        configure_task(self.store, "MATH-ONLY", task_type="advanced_mathematical_reasoning")
        clock = SimulatedClock(datetime(2026, 2, 1, 0, 0, 0, tzinfo=timezone.utc))
        mark_quota_unavailable(self.store, "qg-claude", "relogin", unavailable_until=None, error_class="auth_required", now_dt=clock())
        mark_quota_unavailable(
            self.store, "qg-codex", "limit",
            unavailable_until=(clock() + timedelta(hours=1)).isoformat(),
            error_class="usage_limit", now_dt=clock(),
        )
        sched = self._make_scheduler(
            ExecutionPolicy(max_wait_cycles=5),
            adapters={"claude": SimulatedAdapter("claude", quota_group="qg-claude"),
                      "codex": SimulatedAdapter("codex", quota_group="qg-codex")},
            clock=clock,
        )
        rep = sched.run(max_cycles=10)
        self.assertEqual(rep["run_status"], "blocked")
        self.assertEqual(clock.sleep_calls, [])

    def test_19_preferred_only_and_fail_fast_policies(self):
        _seed_task(self.store, "PREF-1", "Preferred agent only")
        configure_task(self.store, "PREF-1", preferred_agents=["claude"], fallback_policy="preferred_only")
        clock = SimulatedClock(datetime(2026, 2, 1, 0, 0, 0, tzinfo=timezone.utc))
        mark_quota_unavailable(self.store, "qg-claude", "auth", unavailable_until=None, error_class="auth_required", now_dt=clock())
        codex_adapter = SimulatedAdapter("codex", quota_group="qg-codex")
        sched = self._make_scheduler(
            ExecutionPolicy(),
            adapters={"claude": SimulatedAdapter("claude", quota_group="qg-claude"), "codex": codex_adapter},
            clock=clock,
        )
        rep = sched.run(max_cycles=10)
        self.assertEqual(rep["run_status"], "blocked")
        self.assertEqual(codex_adapter.calls, [])

        with self.store.transaction() as db:
            db.execute("UPDATE provider_capacity SET status='available'")
        _seed_task(self.store, "FF-1", "Fail fast check")
        configure_task(self.store, "FF-1", preferred_agents=["codex"], fallback_policy="fail_fast")
        codex_fail = SimulatedAdapter(
            "codex", quota_group="qg-codex",
            handler=lambda req: AgentRunResult(outcome=ExecutionOutcome.UNKNOWN_FAILURE, exit_code=1, error_message="boom"),
        )
        sched2 = self._make_scheduler(
            ExecutionPolicy(allowed_agents=("codex",)),
            adapters={"claude": SimulatedAdapter("claude", quota_group="qg-claude"), "codex": codex_fail},
            clock=clock,
        )
        sched2.run(max_cycles=10)
        self.assertTrue(get_task_settings_map(self.store)["FF-1"]["needs_human_decision"])
        self.assertEqual(len(codex_fail.calls), 1)

    def test_20_delegated_acceptance_three_states_and_human_only_dependency(self):
        _seed_task(self.store, "UP", "Human-gated upstream")
        _seed_task(self.store, "DOWN", "Blocked downstream")
        add_dependency(self.store, "DOWN", "UP")
        configure_task(self.store, "UP", preferred_agents=["claude"], delegated_acceptance_mode="human_approved_only")

        def impl_ok(req: AgentRunRequest) -> AgentRunResult:
            (req.cwd / f"{req.task_id}.txt").write_text("ok\n", encoding="utf-8")
            return AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output="Done")

        adapters = {
            "claude": SimulatedAdapter("claude", quota_group="qg-claude", handler=impl_ok),
            "codex": SimulatedAdapter(
                "codex", quota_group="qg-codex",
                handler=lambda req: AgentRunResult(
                    outcome=ExecutionOutcome.SUCCESS, exit_code=0,
                    final_output='<<<ARO_REVIEW_JSON>>>\n{"decision":"pass","note":"Independent check ok"}\n<<<END_ARO_REVIEW_JSON>>>',
                ),
            ),
        }
        sched = self._make_scheduler(ExecutionPolicy(), adapters=adapters)
        rep1 = sched.run(max_cycles=20)
        self.assertEqual(rep1["tasks_ai_reviewed"], ["UP"])
        self.assertEqual(rep1["tasks_delegated_accepted"], [])
        self.assertEqual(rep1["tasks_human_approved"], [])
        self.assertEqual({t["id"]: t["status"] for t in self.store.status()}["DOWN"], "ready")

        up_hid = [t["handoff_id"] for t in self.store.status() if t["id"] == "UP"][0]
        self.store.approve("UP", "pi-researcher", "Verified upstream", up_hid)
        rep2 = sched.run(max_cycles=20)
        self.assertIn("UP", rep2["tasks_human_approved"])
        self.assertIn("DOWN", rep2["tasks_delegated_accepted"])
        self.assertEqual({t["id"]: t["status"] for t in self.store.status()}["DOWN"], "review")

    def test_21_ai_supervisor_inconclusive_triage_and_cli_decisions(self):
        configure_agent(self.store, "supervisor", adapter="codex", enabled=True, quota_group="qg-sup")
        _seed_task(self.store, "SUP-1", "Ambiguous numerical convergence")
        configure_task(self.store, "SUP-1", preferred_agents=["claude"], autonomous_decision_policy="supervisor_routine")

        state = {"rev_count": 0}

        def claude_fn(req: AgentRunRequest) -> AgentRunResult:
            (req.cwd / "conv.txt").write_text(f"run rev {req.prompt[:10]}\n", encoding="utf-8")
            return AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output="Computed")

        def codex_fn(req: AgentRunRequest) -> AgentRunResult:
            state["rev_count"] += 1
            if state["rev_count"] == 1:
                return AgentRunResult(
                    outcome=ExecutionOutcome.SUCCESS, exit_code=0,
                    final_output='<<<ARO_REVIEW_JSON>>>\n{"decision":"inconclusive","note":"Grid tolerance unclear"}\n<<<END_ARO_REVIEW_JSON>>>',
                )
            return AgentRunResult(
                outcome=ExecutionOutcome.SUCCESS, exit_code=0,
                final_output='<<<ARO_REVIEW_JSON>>>\n{"decision":"pass","note":"Reworked tolerance passes"}\n<<<END_ARO_REVIEW_JSON>>>',
            )

        def supervisor_fn(req: AgentRunRequest) -> AgentRunResult:
            if "AI SUPERVISOR DECISION REQUEST" in req.prompt:
                return AgentRunResult(
                    outcome=ExecutionOutcome.SUCCESS, exit_code=0,
                    final_output='<<<ARO_SUPERVISION_JSON>>>\n{"outcome":"queue_rework","rationale":"Clarify 1e-6 stopping tolerance in script"}\n<<<END_ARO_SUPERVISION_JSON>>>',
                )
            return AgentRunResult(
                outcome=ExecutionOutcome.SUCCESS, exit_code=0,
                final_output='<<<ARO_REVIEW_JSON>>>\n{"decision":"pass","note":"ok"}\n<<<END_ARO_REVIEW_JSON>>>',
            )

        sched = self._make_scheduler(
            ExecutionPolicy(max_supervision_decisions_per_task=2),
            adapters={
                "claude": SimulatedAdapter("claude", quota_group="qg-claude", handler=claude_fn),
                "codex": SimulatedAdapter("codex", quota_group="qg-codex", handler=codex_fn),
                "supervisor": SimulatedAdapter("supervisor", quota_group="qg-sup", handler=supervisor_fn),
            },
        )
        rep = sched.run(max_cycles=30)
        self.assertEqual(rep["tasks_delegated_accepted"], ["SUP-1"])
        decs = list_decisions(self.store, tid="SUP-1")
        self.assertTrue(any(d["actor_kind"] == "supervisor_ai" and d["outcome"] == "queue_rework" for d in decs))
        self.assertEqual(cli_main(["--root", str(self.root), "decisions", "list", "--task", "SUP-1"]), 0)
        self.assertEqual(
            cli_main(["--root", str(self.root), "decisions", "record", "SUP-1", "--type", "manual_note", "--outcome", "noted", "--rationale", "PI checked"]),
            0,
        )

    def test_22_v020_workspace_upgrade_preserves_all_history_and_researchproof(self):
        with tempfile.TemporaryDirectory() as v2_tmp:
            v2_root = Path(v2_tmp)
            _init_git_repo(v2_root)
            res_dir = v2_root / ".research"
            res_dir.mkdir(mode=0o700)
            (res_dir / ".gitignore").write_text("*\n", encoding="utf-8")
            db_path = res_dir / "state.sqlite3"
            conn = sqlite3.connect(db_path)
            try:
                conn.executescript(SCHEMA)
                conn.execute("""
                    CREATE TABLE github_issues(
                        repo_id INTEGER NOT NULL, alias TEXT NOT NULL, phase TEXT NOT NULL,
                        attempt TEXT, number INTEGER, node_id TEXT,
                        PRIMARY KEY(repo_id, alias), UNIQUE(repo_id, number), UNIQUE(repo_id, node_id),
                        CHECK ((phase IN ('ready','pending') AND attempt IS NOT NULL AND number IS NULL AND node_id IS NULL)
                            OR (phase='bound' AND attempt IS NULL AND number IS NOT NULL AND number>0 AND node_id IS NOT NULL)))
                """)
                conn.execute("INSERT INTO tasks VALUES('LEGACY-1','Prior v0.2 Task','Proj','Obj','Acc',NULL,'approved',1,1,'agent-a','2026-12-05T00:00:00+00:00')")
                conn.execute("INSERT INTO prompts VALUES('LEGACY-1',1,'Legacy v0.2 specification','researcher','2026-12-05T00:00:00+00:00')")
                conn.execute("INSERT INTO handoffs VALUES(1,'LEGACY-1',1,'agent-a',?, '2026-12-05T01:00:00+00:00')", (
                    json.dumps({"agent": "agent-a", "status": "review", "prompt_revision": 1, "last_action": "done", "remaining_work": "none", "continuation_prompt": "verify", "expected_deliverables": "all", "next_action": "approve", "uncommitted_changes": "none"}),
                ))
                conn.execute("INSERT INTO reviews VALUES(1,'LEGACY-1',1,1,'reviewer-b','pass','verified in v0.2','2026-12-05T02:00:00+00:00')")
                conn.execute("INSERT INTO events VALUES(1,'LEGACY-1','approved','{}','2026-12-05T03:00:00+00:00')")
                conn.execute("INSERT INTO github_issues VALUES(123,'alias-legacy','bound',NULL,7,'I_kwDO123')")
                conn.commit()
            finally:
                conn.close()

            ev_file = v2_root / "evidence.csv"
            ev_file.write_text("x\n1\n", encoding="utf-8")
            ledger_file = v2_root / "claims.json"
            ledger_file.write_text(json.dumps({"schema": 1, "claims": [{"id": "C-V2", "statement": "Legacy claim", "evidence": ["evidence.csv"], "reviews": []}]}), encoding="utf-8")
            subprocess.run(["git", "add", "evidence.csv", "claims.json"], cwd=v2_root, check=True)
            subprocess.run(["git", "commit", "-m", "v0.2 artifacts"], cwd=v2_root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)

            v2_store = Store(v2_root)
            configure_agent(v2_store, "claude", enabled=True, quota_group="qg-claude")
            configure_agent(v2_store, "codex", enabled=True, quota_group="qg-codex")
            _seed_task(v2_store, "NEW-V3", "Followup after v0.2 task")
            add_dependency(v2_store, "NEW-V3", "LEGACY-1")

            def v3_impl(r: AgentRunRequest) -> AgentRunResult:
                (r.cwd / "new.txt").write_text("v3\n", encoding="utf-8")
                return AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output="done")

            sched = AutonomousScheduler(
                v2_store,
                ExecutionPolicy(),
                adapter_overrides={
                    "claude": SimulatedAdapter("claude", quota_group="qg-claude", handler=v3_impl),
                    "codex": SimulatedAdapter("codex", quota_group="qg-codex", handler=lambda r: AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output='<<<ARO_REVIEW_JSON>>>\n{"decision":"pass","note":"ok"}\n<<<END_ARO_REVIEW_JSON>>>')),
                },
                clock=SimulatedClock(),
                install_signals=False,
            )
            rep = sched.run(max_cycles=20)
            self.assertEqual(rep["tasks_delegated_accepted"], ["NEW-V3"])
            hist = v2_store.history("LEGACY-1")
            self.assertEqual(hist["prompts"][0]["body"], "Legacy v0.2 specification")
            self.assertEqual(hist["reviews"][0]["decision"], "pass")
            conn = sqlite3.connect(db_path)
            try:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
                self.assertEqual(conn.execute("SELECT number FROM github_issues WHERE alias='alias-legacy'").fetchone()[0], 7)
            finally:
                conn.close()
            self.assertEqual(proof_audit(ledger_file, proof_load(ledger_file))["claims"][0]["status"], "unreviewed")

    def test_23_human_only_policy_blocks_delegated_acceptance(self):
        root = Path(tempfile.mkdtemp(prefix="aro_t23_"))
        _init_git_repo(root)
        store = Store(root)
        store.init()
        configure_agent(store, "claude", enabled=True, quota_group="qg-claude")
        configure_agent(store, "codex", enabled=True, quota_group="qg-codex")
        _seed_task(store, "H-ONLY", "Human-gated decision task")
        configure_task(store, "H-ONLY", preferred_agents=["claude"], autonomous_decision_policy="human_only")

        def impl_ok(r: AgentRunRequest) -> AgentRunResult:
            (r.cwd / "honly.txt").write_text("ok\n", encoding="utf-8")
            return AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output="done")

        sched = AutonomousScheduler(
            store,
            ExecutionPolicy(),
            adapter_overrides={
                "claude": SimulatedAdapter("claude", quota_group="qg-claude", handler=impl_ok),
                "codex": SimulatedAdapter("codex", quota_group="qg-codex", handler=lambda r: AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output='<<<ARO_REVIEW_JSON>>>\n{"decision":"pass","note":"verified"}\n<<<END_ARO_REVIEW_JSON>>>')),
            },
            clock=SimulatedClock(),
            install_signals=False,
        )
        rep = sched.run(max_cycles=10)
        self.assertEqual(rep["tasks_ai_reviewed"], ["H-ONLY"])
        self.assertEqual(rep["tasks_delegated_accepted"], [])
        self.assertFalse(get_task_settings_map(store)["H-ONLY"]["delegated_accepted"])
        decs = list_decisions(store, tid="H-ONLY")
        self.assertTrue(any(d["outcome"] == "awaiting_human_approval" for d in decs))

    def test_24_failed_review_budget_exhausted_escalates_without_looping(self):
        root = Path(tempfile.mkdtemp(prefix="aro_t24_"))
        _init_git_repo(root)
        store = Store(root)
        store.init()
        configure_agent(store, "claude", enabled=True, quota_group="qg-claude")
        configure_agent(store, "codex", enabled=True, quota_group="qg-codex")
        _seed_task(store, "REV-BOUND", "Bounded review failure")
        configure_task(store, "REV-BOUND", preferred_agents=["claude"])
        rev_calls = 0

        def impl_ok(r: AgentRunRequest) -> AgentRunResult:
            (r.cwd / "rb.txt").write_text("ok\n", encoding="utf-8")
            return AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output="done")

        def rev_fail(r: AgentRunRequest) -> AgentRunResult:
            nonlocal rev_calls
            rev_calls += 1
            return AgentRunResult(outcome=ExecutionOutcome.UNKNOWN_FAILURE, exit_code=1, error_message="broken verifier")

        sched = AutonomousScheduler(
            store,
            ExecutionPolicy(max_attempts_per_task=2),
            adapter_overrides={
                "claude": SimulatedAdapter("claude", quota_group="qg-claude", handler=impl_ok),
                "codex": SimulatedAdapter("codex", quota_group="qg-codex", handler=rev_fail),
            },
            clock=SimulatedClock(),
            install_signals=False,
        )
        rep = sched.run(max_cycles=15)
        self.assertEqual(rev_calls, 2)
        self.assertTrue(any(item["task"] == "REV-BOUND" for item in rep["tasks_requiring_human_decision"]))
        decs = list_decisions(store, tid="REV-BOUND")
        self.assertTrue(any(d["decision_type"] == "review_failure_escalation" and d["escalated_to_human"] for d in decs))

    def test_25_mark_quota_available_preserves_newer_cooldown(self):
        root = Path(tempfile.mkdtemp(prefix="aro_t25_"))
        store = Store(root)
        store.init()
        t_start = datetime(2026, 12, 6, 22, 0, 0, tzinfo=timezone.utc)
        t_cooldown = t_start + timedelta(seconds=10)
        mark_quota_unavailable(store, "qg-race", "Concurrent limit", unavailable_until=iso_utc(t_cooldown + timedelta(minutes=30)), error_class="usage_limit", now_dt=t_cooldown)
        # Older successful attempt finishes: must NOT wipe newer cooldown recorded after t_start.
        mark_quota_available(store, "qg-race", now_dt=t_cooldown + timedelta(seconds=1), not_updated_after=iso_utc(t_start))
        cap = get_provider_capacity(store, now_dt=t_cooldown + timedelta(seconds=1))
        self.assertEqual(cap["qg-race"]["status"], "cooldown")
        # A subsequent attempt starting after t_cooldown clears it cleanly.
        mark_quota_available(store, "qg-race", now_dt=t_cooldown + timedelta(seconds=5), not_updated_after=iso_utc(t_cooldown + timedelta(seconds=5)))
        cap2 = get_provider_capacity(store, now_dt=t_cooldown + timedelta(seconds=5))
        self.assertEqual(cap2["qg-race"]["status"], "available")

    def test_26_prepare_task_workspace_refuses_to_delete_unexpected_directory(self):
        root = Path(tempfile.mkdtemp(prefix="aro_t26_"))
        _init_git_repo(root)
        Store(root).init()
        wt_dir = root / ".research" / "worktrees" / "WT-SAFE"
        wt_dir.mkdir(parents=True)
        marker = wt_dir / "keep.txt"
        marker.write_text("preserve me", encoding="utf-8")
        with self.assertRaises(ResearchError):
            prepare_task_workspace(root, "WT-SAFE", isolation_mode="worktree")
        self.assertTrue(marker.exists())

    def test_27_non_git_workspace_serializes_implement_even_under_worktree_policy(self):
        root = Path(tempfile.mkdtemp(prefix="aro_t27_"))
        store = Store(root)
        store.init()
        configure_agent(store, "claude", enabled=True, quota_group="qg-claude")
        configure_agent(store, "codex", enabled=True, quota_group="qg-codex")
        _seed_task(store, "NG-1", "Non-git task 1")
        _seed_task(store, "NG-2", "Non-git task 2")
        configure_task(store, "NG-1", preferred_agents=["claude"])
        configure_task(store, "NG-2", preferred_agents=["codex"])

        lock = threading.Lock()
        active = 0
        max_active = 0

        def impl_track(r: AgentRunRequest) -> AgentRunResult:
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            try:
                (r.cwd / f"{r.task_id}.txt").write_text("ok\n", encoding="utf-8")
            finally:
                with lock:
                    active -= 1
            return AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output="done")

        sched = AutonomousScheduler(
            store,
            ExecutionPolicy(workspace_isolation="worktree", max_concurrency=2, require_independent_review=False),
            adapter_overrides={
                "claude": SimulatedAdapter("claude", quota_group="qg-claude", handler=impl_track),
                "codex": SimulatedAdapter("codex", quota_group="qg-codex", handler=impl_track),
            },
            clock=SimulatedClock(),
            install_signals=False,
        )
        rep = sched.run(max_cycles=10)
        self.assertEqual(max_active, 1)
        self.assertEqual(sorted(rep["tasks_awaiting_review"]), ["NG-1", "NG-2"])

    def test_28_mid_attempt_stop_requested_cancels_active_worker(self):
        root = Path(tempfile.mkdtemp(prefix="aro_t28_"))
        _init_git_repo(root)
        store = Store(root)
        store.init()
        configure_agent(store, "claude", enabled=True, quota_group="qg-claude")
        _seed_task(store, "STOP-MID", "Interruptible task")
        configure_task(store, "STOP-MID", preferred_agents=["claude"])

        entered = threading.Event()
        cancelled_seen = threading.Event()

        class CancellableSim(SimulatedAdapter):
            def execute(self, request: AgentRunRequest, *, cancel_event=None, on_event=None) -> AgentRunResult:
                entered.set()
                if cancel_event is not None and cancel_event.wait(timeout=3.0):
                    cancelled_seen.set()
                return AgentRunResult(outcome=ExecutionOutcome.TIMEOUT, exit_code=None, error_message="cancelled by stop_requested")

        sched = AutonomousScheduler(
            store,
            ExecutionPolicy(attempt_timeout_seconds=10),
            adapter_overrides={"claude": CancellableSim("claude", quota_group="qg-claude")},
            clock=SimulatedClock(),
            install_signals=False,
        )

        def _trigger_stop() -> None:
            if entered.wait(timeout=2.0):
                set_run_control(store, "stop_requested", "Emergency stop in test")

        stopper = threading.Thread(target=_trigger_stop, daemon=True)
        stopper.start()
        rep = sched.run(max_cycles=10)
        stopper.join(timeout=2.0)
        self.assertTrue(cancelled_seen.is_set())
        self.assertEqual(rep["run_status"], "stopped")

    def test_29_manual_agent_and_quota_group_reservations_cli_and_timed_resume(self):
        root = Path(tempfile.mkdtemp(prefix="aro_t29_"))
        _init_git_repo(root)
        store = Store(root)
        store.init()
        configure_agent(store, "claude", enabled=True, quota_group="qg-claude", capabilities=["mathematical_analysis", "advanced_mathematical_reasoning", "verification", "supervision"])
        configure_agent(store, "codex", enabled=True, quota_group="qg-codex", capabilities=["software_implementation", "mathematical_analysis", "verification", "supervision"])
        _seed_task(store, "GEN-1", "General task")
        configure_task(store, "GEN-1", task_type="mathematical_analysis")

        # Indefinite manual reservation on claude routes task cleanly to codex without waiting.
        r1 = reserve_agent(store, "claude", reserved_by="pi", reason="Interactive IDE session")
        self.assertEqual(len(list_active_reservations(store)), 1)

        seen_agents: list[str] = []

        def ok_handler(agent_nm: str):
            def _fn(r: AgentRunRequest) -> AgentRunResult:
                seen_agents.append(agent_nm)
                (r.cwd / f"{r.task_id}.txt").write_text("ok\n", encoding="utf-8")
                return AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output="done")
            return _fn

        clock = SimulatedClock()
        sched = AutonomousScheduler(
            store,
            ExecutionPolicy(require_independent_review=False, max_wait_cycles=3),
            adapter_overrides={
                "claude": SimulatedAdapter("claude", quota_group="qg-claude", handler=ok_handler("claude")),
                "codex": SimulatedAdapter("codex", quota_group="qg-codex", handler=ok_handler("codex")),
            },
            clock=clock,
            sleep_fn=clock.sleep,
            install_signals=False,
        )
        rep = sched.run(max_cycles=10)
        self.assertEqual(seen_agents, ["codex"])
        self.assertEqual(len(rep["active_reservations"]), 1)
        self.assertEqual(release_reservation(store, reservation_id=r1["id"]), 1)

        # Now test timed reservation blocking an advanced math task -> waits and resumes on expiry!
        _seed_task(store, "MATH-RES", "Math task needing claude")
        configure_task(store, "MATH-RES", task_type="advanced_mathematical_reasoning", fallback_policy="wait_for_capable")
        reserve_agent(store, "qg-claude", target_kind="quota_group", reserved_by="pi", reason="Workshop", duration_minutes=15, now_dt=clock.now)
        math_seen: list[str] = []
        sched2 = AutonomousScheduler(
            store,
            ExecutionPolicy(require_independent_review=False, max_wait_cycles=5),
            adapter_overrides={
                "claude": SimulatedAdapter("claude", quota_group="qg-claude", handler=lambda r: (math_seen.append("claude"), (r.cwd / "m.txt").write_text("ok\n", encoding="utf-8"), AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output="done"))[-1]),
                "codex": SimulatedAdapter("codex", quota_group="qg-codex"),
            },
            clock=clock,
            sleep_fn=clock.sleep,
            install_signals=False,
        )
        rep2 = sched2.run(max_cycles=10)
        self.assertEqual(math_seen, ["claude"])
        self.assertTrue(any(s > 0 for s in clock.sleep_calls))
        self.assertEqual(rep2["active_reservations"], [])

        # CLI smoke check for agents reserve / reservations / release / capacity
        self.assertEqual(cli_main(["--root", str(root), "agents", "reserve", "codex", "--minutes", "5", "--reason", "Local"]), 0)
        self.assertEqual(cli_main(["--root", str(root), "agents", "reservations"]), 0)
        self.assertEqual(cli_main(["--root", str(root), "agents", "release", "codex"]), 0)
        self.assertEqual(cli_main(["--root", str(root), "agents", "capacity", "--reset", "qg-claude"]), 0)

    def test_30_automatic_quota_and_auth_recovery_telemetry(self):
        root = Path(tempfile.mkdtemp(prefix="aro_t30_"))
        _init_git_repo(root)
        store = Store(root)
        store.init()
        configure_agent(store, "claude", enabled=True, quota_group="qg-claude")
        _seed_task(store, "REC-1", "Auth recovery task")
        configure_task(store, "REC-1", preferred_agents=["claude"])

        clock = SimulatedClock()
        mark_quota_unavailable(store, "qg-claude", "Session expired", unavailable_until=None, error_class="auth_required", now_dt=clock.now)
        # Preflight reports eligible=True -> scheduler recovers qg-claude automatically in _refresh_agent_pool!
        sched = AutonomousScheduler(
            store,
            ExecutionPolicy(require_independent_review=False),
            adapter_overrides={
                "claude": SimulatedAdapter(
                    "claude",
                    quota_group="qg-claude",
                    preflight_handler=lambda pol: BillingPreflightResult(
                        eligible=True, billing_mode="subscription", confidence="high", reason="Re-authenticated"
                    ),
                    handler=lambda r: ((r.cwd / "rec.txt").write_text("ok\n", encoding="utf-8"), AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output="done"))[-1],
                ),
            },
            clock=clock,
            install_signals=False,
        )
        rep = sched.run(max_cycles=10)
        self.assertIn("REC-1", rep["tasks_attempted"])
        self.assertEqual(rep["quota_recoveries"]["total"], 1)
        self.assertIsNotNone(rep["quota_recoveries"]["quota_groups"]["qg-claude"]["last_recovered_at"])

    def test_31_token_efficient_conserve_math_session_resume_and_deterministic_precheck(self):
        root = Path(tempfile.mkdtemp(prefix="aro_t31_"))
        _init_git_repo(root)
        store = Store(root)
        store.init()
        configure_agent(store, "claude", enabled=True, quota_group="qg-claude", capabilities=["mathematical_analysis", "advanced_mathematical_reasoning", "verification", "supervision"])
        configure_agent(store, "codex", enabled=True, quota_group="qg-codex", capabilities=["software_implementation", "mathematical_analysis", "verification", "supervision"])

        # 1. With conserve_scarce_capabilities=True and no preferred_agents, general math task routes to codex instead of claude!
        _seed_task(store, "CON-1", "General numerical check", prompt_text="Run check. " + ("DETAILS " * 200))
        configure_task(store, "CON-1", task_type="mathematical_analysis")

        prompts_seen: list[str] = []
        session_resumes: list[str | None] = []
        rev_ai_calls = 0
        calls_by_task: dict[str, int] = {}

        def codex_impl(r: AgentRunRequest) -> AgentRunResult:
            prompts_seen.append(r.prompt)
            session_resumes.append(r.session_id)
            calls_by_task[r.task_id] = calls_by_task.get(r.task_id, 0) + 1
            if calls_by_task[r.task_id] == 1:
                return AgentRunResult(
                    outcome=ExecutionOutcome.SUCCESS, exit_code=0, session_id="sess-x-1",
                    final_output='<<<ARO_CHECKPOINT_JSON>>>\n{"completed_actions": ["step1"], "remaining_work": ["step2"], "ready_for_review": false}\n<<<END_ARO_CHECKPOINT_JSON>>>',
                    input_tokens=500, output_tokens=80,
                )
            (r.cwd / "out.csv").write_text("x\n1\n", encoding="utf-8")
            (r.cwd / "claims.json").write_text(
                json.dumps({
                    "schema": 1,
                    "claims": [{
                        "id": "C1", "statement": "Bad evidence", "evidence": ["missing_file.csv"], "reviews": [],
                    }],
                }),
                encoding="utf-8",
            )
            return AgentRunResult(
                outcome=ExecutionOutcome.SUCCESS, exit_code=0, session_id="sess-x-1",
                final_output="done", input_tokens=200, output_tokens=50,
            )

        def claude_rev(r: AgentRunRequest) -> AgentRunResult:
            nonlocal rev_ai_calls
            rev_ai_calls += 1
            return AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output='<<<ARO_REVIEW_JSON>>>\n{"decision":"pass","note":"ok"}\n<<<END_ARO_REVIEW_JSON>>>')

        sched = AutonomousScheduler(
            store,
            ExecutionPolicy(conserve_scarce_capabilities=True, deterministic_prechecks=True, max_review_cycles=1),
            adapter_overrides={
                "claude": SimulatedAdapter("claude", quota_group="qg-claude", handler=claude_rev),
                "codex": SimulatedAdapter("codex", quota_group="qg-codex", handler=codex_impl),
            },
            clock=SimulatedClock(),
            install_signals=False,
        )
        rep = sched.run(max_cycles=10)
        # Codex handled implementation (conserving claude), second impl reused sess-x-1 with compact delta prompt!
        self.assertEqual(session_resumes[:2], [None, "sess-x-1"])
        self.assertIn("RESUME ACTIVE SESSION", prompts_seen[1])
        self.assertLess(len(prompts_seen[1]), len(prompts_seen[0]))
        # Missing evidence in claims.json triggered deterministic pre-check fail without invoking Claude reviewer!
        self.assertEqual(rev_ai_calls, 0)
        self.assertGreaterEqual(rep["token_efficiency"]["session_resumes_reused"], 1)
        self.assertGreaterEqual(rep["token_efficiency"]["deterministic_precheck_short_circuits"], 1)
        self.assertEqual(rep["token_efficiency"]["reported_input_tokens"], 900)
        self.assertEqual(rep["token_efficiency"]["reported_output_tokens"], 180)

    def test_32_early_wake_on_reservation_release_and_capacity_reset(self):
        root = Path(tempfile.mkdtemp(prefix="aro_t32_"))
        _init_git_repo(root)
        store = Store(root)
        store.init()
        configure_agent(store, "claude", enabled=True, quota_group="qg-claude")
        _seed_task(store, "WAKE-1", "Wake on manual release")
        configure_task(store, "WAKE-1", preferred_agents=["claude"], fallback_policy="preferred_only")

        clock = SimulatedClock()
        reserve_agent(
            store,
            "claude",
            reserved_by="pi",
            reason="Short interactive hold",
            duration_minutes=30,
            now_dt=clock.now,
        )
        seen: list[str] = []

        def ok_claude(r: AgentRunRequest) -> AgentRunResult:
            seen.append("claude")
            (r.cwd / "w.txt").write_text("ok\n", encoding="utf-8")
            return AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output="done")

        released = {"done": False}

        def sleep_and_release(seconds: float) -> None:
            clock.sleep(seconds)
            if not released["done"]:
                released["done"] = True
                release_reservation(store, target_name="claude", now_dt=clock.now)

        sched = AutonomousScheduler(
            store,
            ExecutionPolicy(
                allowed_agents=("claude",),
                require_independent_review=False,
                max_wait_cycles=3,
                backoff_base_seconds=1,
                backoff_max_seconds=15,
            ),
            adapter_overrides={"claude": SimulatedAdapter("claude", quota_group="qg-claude", handler=ok_claude)},
            clock=clock,
            sleep_fn=sleep_and_release,
            install_signals=False,
            poll_during_wait=True,
        )

        rep = sched.run(max_cycles=10)
        self.assertEqual(seen, ["claude"])
        self.assertEqual(rep["run_status"], "completed")
        # Woke early after 1 polling slice (1.0s) instead of waiting the full 15s cap / 30m reservation.
        self.assertEqual(len(clock.sleep_calls), 1)
        self.assertLessEqual(sum(clock.sleep_calls), 1.0)

        # Also verify _wait_for_capacity wakes immediately when quota_group capacity is manually reset.
        cur = clock.now
        mark_quota_unavailable(
            store,
            "qg-claude",
            "Paused quota",
            unavailable_until=iso_utc(cur + timedelta(minutes=20)),
            error_class="usage_limit",
            now_dt=cur,
        )
        clock.sleep_calls.clear()
        reset_done = {"done": False}

        def sleep_and_reset(seconds: float) -> None:
            clock.sleep(seconds)
            if not reset_done["done"]:
                reset_done["done"] = True
                mark_quota_available(store, "qg-claude", now_dt=clock.now)

        sched.sleep_fn = sleep_and_reset
        cont, status, reason = sched._wait_for_capacity(cur + timedelta(minutes=20), cur, None)
        self.assertEqual((cont, status, reason), (True, None, None))
        self.assertEqual(len(clock.sleep_calls), 1)
        self.assertLessEqual(sum(clock.sleep_calls), 1.0)

    def test_34_dependent_task_worktree_inherits_predecessor_branch_without_touching_main(self) -> None:
        """In branch-only worktree mode, dependent tasks inherit predecessor aro/<dep> commits while main stays untouched."""
        from research_orchestrator.isolation import commit_worktree_for_review, head_commit, prepare_task_workspace

        root = self.root
        main_before = head_commit(root)

        # Predecessor tasks A and B commit deliverables on their isolated branches without touching main.
        prep_a = prepare_task_workspace(root, "A", isolation_mode="worktree")
        (prep_a.working_dir / "deliverable_a.txt").write_text("from A\n", encoding="utf-8")
        commit_worktree_for_review(prep_a.working_dir, "A", "claude")

        prep_b = prepare_task_workspace(root, "B", isolation_mode="worktree")
        (prep_b.working_dir / "deliverable_b.txt").write_text("from B\n", encoding="utf-8")
        commit_worktree_for_review(prep_b.working_dir, "B", "codex")

        # Dependent task C inherits both aro/A and aro/B inside its own isolated worktree.
        prep_c = prepare_task_workspace(root, "C", isolation_mode="worktree", dependency_branches=["aro/A", "aro/B"])
        self.assertEqual((prep_c.working_dir / "deliverable_a.txt").read_text(encoding="utf-8"), "from A\n")
        self.assertEqual((prep_c.working_dir / "deliverable_b.txt").read_text(encoding="utf-8"), "from B\n")

        # Multi-level dependency: D depends on C and inherits both A and B transitively.
        (prep_c.working_dir / "deliverable_c.txt").write_text("from C\n", encoding="utf-8")
        commit_worktree_for_review(prep_c.working_dir, "C", "claude")
        prep_d = prepare_task_workspace(root, "D", isolation_mode="worktree", dependency_branches=["aro/C"])
        self.assertEqual((prep_d.working_dir / "deliverable_a.txt").read_text(encoding="utf-8"), "from A\n")
        self.assertEqual((prep_d.working_dir / "deliverable_c.txt").read_text(encoding="utf-8"), "from C\n")

        # Resumed task D picks up an updated verified revision on predecessor aro/A cleanly.
        (prep_a.working_dir / "deliverable_a_v2.txt").write_text("from A v2\n", encoding="utf-8")
        commit_worktree_for_review(prep_a.working_dir, "A", "claude")
        prep_d_resumed = prepare_task_workspace(root, "D", isolation_mode="worktree", dependency_branches=["aro/A", "aro/C"])
        self.assertEqual((prep_d_resumed.working_dir / "deliverable_a_v2.txt").read_text(encoding="utf-8"), "from A v2\n")

        # Authoritative main branch must remain completely untouched.
        self.assertEqual(head_commit(root), main_before)
        self.assertFalse((root / "deliverable_a.txt").exists())
        self.assertFalse((root / "deliverable_b.txt").exists())

    def test_35_deterministic_permission_blocker_escalates_without_blind_retries(self) -> None:
        """Deterministic permission/sandbox blockers must escalate immediately without burning retries or rework cycles."""
        _seed_task(self.store, "PERM-1", "Blocked by session permissions")
        _seed_task(self.store, "PERM-2", "Blocked by CKPT_DIR write denial in review")
        calls: dict[str, int] = {"PERM-1": 0, "PERM-2": 0, "PERM-2-rev": 0}

        def claude_fn(req: AgentRunRequest) -> AgentRunResult:
            if req.role == "implement" and req.task_id == "PERM-1":
                calls["PERM-1"] += 1
                return AgentRunResult(
                    outcome=ExecutionOutcome.SUCCESS,
                    exit_code=0,
                    final_output='CHECKPOINT_JSON: {"completed_actions":["Wrote file"],"remaining_work":["Run check: blocked by session permissions"],"ready_for_review":false}',
                )
            if req.role == "review" and req.task_id == "PERM-2":
                calls["PERM-2-rev"] += 1
                return AgentRunResult(
                    outcome=ExecutionOutcome.SUCCESS,
                    exit_code=0,
                    final_output='<<<ARO_REVIEW_JSON>>>{"decision":"fail","note":"Production solve was blocked by a denied write to CKPT_DIR."}<<<END_ARO_REVIEW_JSON>>>',
                )
            return AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output='<<<ARO_REVIEW_JSON>>>{"decision":"pass","note":"ok"}<<<END_ARO_REVIEW_JSON>>>')

        def codex_fn(req: AgentRunRequest) -> AgentRunResult:
            if req.task_id == "PERM-2":
                calls["PERM-2"] += 1
                (req.cwd / "runner.py").write_text("print('runner')\n", encoding="utf-8")
                return AgentRunResult(
                    outcome=ExecutionOutcome.SUCCESS,
                    exit_code=0,
                    final_output='{"completed_actions":["Wrote runner"],"remaining_work":[],"ready_for_review":true}',
                )
            return AgentRunResult(outcome=ExecutionOutcome.SUCCESS, exit_code=0, final_output="VERDICT: pass\nSUMMARY: ok")

        configure_task(self.store, "PERM-1", preferred_agents=["claude"], max_attempts=3)
        configure_task(self.store, "PERM-2", preferred_agents=["codex"], max_attempts=3, max_review_cycles=2)

        sched = self._make_scheduler(
            ExecutionPolicy(max_attempts_per_task=3, max_review_cycles=2),
            adapters={
                "claude": SimulatedAdapter("claude", quota_group="qg-claude", handler=claude_fn),
                "codex": SimulatedAdapter("codex", quota_group="qg-codex", handler=codex_fn),
            },
        )
        sched.run(max_cycles=10)
        # Neither task should waste a second attempt or rework cycle on the unchanged deterministic blocker.
        self.assertEqual(calls["PERM-1"], 1)
        self.assertEqual(calls["PERM-2"], 1)
        self.assertEqual(calls["PERM-2-rev"], 1)
        smap = get_task_settings_map(self.store)
        self.assertTrue(smap["PERM-1"]["needs_human_decision"])
        self.assertTrue(smap["PERM-2"]["needs_human_decision"])

    def test_36_complex_timeout_persistent_checkpoint_and_scoped_adapter_flags(self) -> None:
        """Verify complex task timeouts, persistent checkpoint dir, and narrowly scoped Claude/Codex CLI flags."""
        from research_orchestrator.adapters import ClaudeCodeAdapter, CodexAdapter
        from research_orchestrator.isolation import ensure_checkpoint_dir

        pol = ExecutionPolicy(attempt_timeout_seconds=1800, complex_attempt_timeout_seconds=3600)
        self.assertEqual(pol.timeout_for_task_type("general"), 1800)
        self.assertEqual(pol.timeout_for_task_type("mathematical_analysis"), 3600)
        self.assertEqual(pol.timeout_for_task_type("numerical_experiments"), 3600)

        ckpt = ensure_checkpoint_dir(self.root)
        self.assertTrue(ckpt.is_dir())
        self.assertEqual(ckpt, (self.root / ".research" / "checkpoints").resolve())

        req_impl = AgentRunRequest(
            attempt_id="a1", task_id="T1", prompt="p", cwd=self.root, role="implement",
            extra_writable_dirs=(ckpt,),
        )
        claude_cmd = ClaudeCodeAdapter("claude").build_command("/usr/bin/claude", req_impl)
        self.assertIn("--allowedTools", claude_cmd)
        self.assertIn("--add-dir", claude_cmd)
        self.assertIn(str(ckpt), claude_cmd)
        self.assertNotIn("--dangerously-skip-permissions", claude_cmd)

        codex_cmd = CodexAdapter("codex").build_command("/usr/bin/codex", req_impl)
        self.assertIn("--add-dir", codex_cmd)
        self.assertIn(str(ckpt), codex_cmd)
        self.assertIn("workspace-write", codex_cmd)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", codex_cmd)


if __name__ == "__main__":
    unittest.main()
