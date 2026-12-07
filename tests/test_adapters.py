"""Unit tests for agent adapters, billing preflight, redaction, and classifiers."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from research_orchestrator.adapters import (
    AgentRunRequest,
    AntigravityAdapter,
    ClaudeCodeAdapter,
    CodexAdapter,
    ExecutionOutcome,
    GeminiCLIAdapter,
    _extract_reset_at_from_events,
    _extract_usage_from_events,
    classify_output,
    parse_reset_time,
    run_streaming_subprocess,
)
from research_orchestrator.checkpoint import (
    build_continuation_prompt,
    compact_machine_evidence,
    compact_text,
    parse_and_validate_ai_checkpoint,
    parse_review_verdict,
    strip_rework_history,
)
from research_orchestrator.policy import ExecutionPolicy, detect_conflicting_env, redact_sensitive
from research_orchestrator.store import ResearchError
from research_orchestrator.supervision import build_supervision_prompt, is_human_only_escalation, parse_supervisor_decision


class PolicyAndRedactionTests(unittest.TestCase):
    def test_subscription_only_enforces_zero_spend(self):
        pol = ExecutionPolicy()
        self.assertTrue(pol.subscription_only)
        self.assertEqual(pol.max_additional_spend_usd, 0.0)
        self.assertFalse(pol.allow_paid_fallback)

        with self.assertRaises(ResearchError):
            ExecutionPolicy(subscription_only=True, max_additional_spend_usd=5.0)
        with self.assertRaises(ResearchError):
            ExecutionPolicy(subscription_only=True, allow_paid_fallback=True)

    def test_redact_sensitive_strips_credentials_emails_orgs_and_paths(self):
        fake_email = "author" + "@" + "example.invalid"
        fake_path = "/" + "Users" + "/sampleperson/research"
        fake_tok = "sk-ant-" + "abcdefghijklmnop12345"
        sample = json.dumps({
            "email": fake_email,
            "orgId": "org-uuid-12345",
            "path": fake_path,
            "api_key": fake_tok,
        })
        red = redact_sensitive(sample)
        self.assertNotIn(fake_email, red)
        self.assertNotIn("org-uuid-12345", red)
        self.assertNotIn("sampleperson", red)
        self.assertNotIn(fake_tok, red)
        self.assertIn("[REDACTED-EMAIL]", red)
        self.assertIn("[REDACTED-ORG]", red)
        self.assertIn("[REDACTED-TOKEN]", red)

    def test_detect_conflicting_env(self):
        env = {"ANTHROPIC_API_KEY": "sk-test-value", "OPENAI_API_KEY": ""}
        self.assertEqual(detect_conflicting_env("claude", env), ("ANTHROPIC_API_KEY",))
        self.assertEqual(detect_conflicting_env("codex", env), ())


class ClassificationAndResetTests(unittest.TestCase):
    def test_parse_reset_time_formats(self):
        now_dt = datetime(2026, 12, 6, 15, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(
            parse_reset_time("You hit your limit · resets 2026-12-06T20:00:00Z", now_dt),
            "2026-12-06T20:00:00+00:00",
        )
        self.assertEqual(
            parse_reset_time("Retry-After: 180", now_dt),
            "2026-12-06T15:03:00+00:00",
        )
        self.assertEqual(
            parse_reset_time("Available again resets in 2 hours 30 minutes", now_dt),
            "2026-12-06T17:30:00+00:00",
        )
        self.assertEqual(
            parse_reset_time("You've hit your session limit · resets 5pm (UTC)", now_dt),
            "2026-12-06T17:00:00+00:00",
        )
        self.assertIsNone(parse_reset_time("Please try again later", now_dt))

    def test_conservative_classification_not_every_error_is_usage_limit(self):
        self.assertEqual(
            classify_output(provider="claude", exit_code=1, stdout="", stderr="fatal: syntax error in test.py"),
            ExecutionOutcome.UNKNOWN_FAILURE,
        )
        self.assertEqual(
            classify_output(provider="codex", exit_code=1, stdout="", stderr="Connection reset by peer ECONNRESET"),
            ExecutionOutcome.NETWORK_UNAVAILABLE,
        )
        self.assertEqual(
            classify_output(provider="claude", exit_code=1, stdout="", stderr="Please run claude auth login (401 unauthorized)"),
            ExecutionOutcome.AUTH_REQUIRED,
        )
        self.assertEqual(
            classify_output(provider="claude", exit_code=1, stdout="", stderr="529 overloaded_error upstream"),
            ExecutionOutcome.TEMP_SERVICE_ERROR,
        )
        self.assertEqual(
            classify_output(provider="codex", exit_code=1, stdout="", stderr="insufficient_quota / credit_balance_exhausted"),
            ExecutionOutcome.SPEND_AUTH_REQUIRED,
        )
        # Gemini documented exit codes
        self.assertEqual(classify_output(provider="gemini", exit_code=42, stdout="", stderr=""), ExecutionOutcome.INVALID_TASK)
        self.assertEqual(classify_output(provider="gemini", exit_code=53, stdout="", stderr=""), ExecutionOutcome.USAGE_LIMIT)

    def test_exit_zero_with_error_event_never_treated_as_success(self):
        events = [{"type": "result", "status": "error", "is_error": True, "error": {"type": "rate_limit_error", "message": "Session limit reached"}}]
        outcome = classify_output(provider="claude", exit_code=0, stdout="", stderr="", events=events)
        self.assertEqual(outcome, ExecutionOutcome.USAGE_LIMIT)

    def test_codex_transient_reconnecting_error_event_ignored_on_exit_zero(self):
        events = [{"type": "error", "message": "Reconnecting... 1/5"}, {"type": "turn.completed"}]
        self.assertEqual(classify_output(provider="codex", exit_code=0, stdout="", stderr="", events=events), ExecutionOutcome.SUCCESS)


class AdapterPreflightAndCommandTests(unittest.TestCase):
    def test_claude_preflight_rejects_conflicting_api_env_and_redacts_identity(self):
        adapter = ClaudeCodeAdapter()
        fake_payload = json.dumps({
            "loggedIn": True,
            "authMethod": "claude.ai",
            "apiProvider": "firstParty",
            "subscriptionType": "pro",
            "email": "private" + "@" + "example.invalid",
            "orgId": "secret-org-123",
        })
        with patch.object(ClaudeCodeAdapter, "_binary", return_value="/usr/bin/claude"):
            with patch("research_orchestrator.adapters._run_probe", side_effect=[(0, "2.1.326", ""), (0, fake_payload, ""), (0, "2.1.326", "")]):
                with patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}, clear=False):
                    ok = adapter.preflight_billing(ExecutionPolicy(subscription_only=True))
                    self.assertTrue(ok.eligible)
                    self.assertEqual(ok.billing_mode, "subscription")
                    self.assertNotIn("secret-org-123", json.dumps(ok.to_dict()))
                    self.assertNotIn("example.invalid", json.dumps(ok.to_dict()))

                with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-override"}, clear=False):
                    blocked = adapter.preflight_billing(ExecutionPolicy(subscription_only=True))
                    self.assertFalse(blocked.eligible)
                    self.assertIn("ANTHROPIC_API_KEY", blocked.reason)

    def test_claude_and_codex_commands_never_include_unsafe_bypass_or_bare_flags(self):
        claude = ClaudeCodeAdapter()
        req = AgentRunRequest(attempt_id="a1", task_id="T1", prompt="Analyze convergence", cwd=Path("."), role="review", session_id="sess-1")
        cmd_c = claude.build_command("/usr/bin/claude", req)
        self.assertNotIn("--bare", cmd_c)
        self.assertNotIn("--dangerously-skip-permissions", cmd_c)
        self.assertNotIn(req.prompt, cmd_c)
        self.assertIn("plan", cmd_c)
        self.assertIn("--disallowedTools", cmd_c)
        self.assertIn("--resume", cmd_c)

        req_sup = AgentRunRequest(attempt_id="a1b", task_id="T1", prompt="Triage", cwd=Path("."), role="supervise")
        cmd_c_sup = claude.build_command("/usr/bin/claude", req_sup)
        self.assertIn("plan", cmd_c_sup)
        self.assertIn("--disallowedTools", cmd_c_sup)

        codex = CodexAdapter()
        cmd_x_impl = codex.build_command("/usr/bin/codex", AgentRunRequest(attempt_id="a2", task_id="T1", prompt="Implement", cwd=Path("."), role="implement"))
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", cmd_x_impl)
        self.assertIn("workspace-write", cmd_x_impl)
        cmd_x_rev = codex.build_command("/usr/bin/codex", req)
        self.assertEqual(cmd_x_rev[:4], ["/usr/bin/codex", "exec", "resume", "sess-1"])
        cmd_x_sup = codex.build_command("/usr/bin/codex", req_sup)
        self.assertIn("read-only", cmd_x_sup)

    def test_antigravity_and_gemini_default_disabled_and_refuse_uncertain_billing(self):
        agy = AntigravityAdapter()
        gem = GeminiCLIAdapter()
        self.assertFalse(agy.enabled_by_default)
        self.assertFalse(gem.enabled_by_default)
        with patch.object(GeminiCLIAdapter, "_binary", return_value="/usr/bin/gemini"):
            with patch("research_orchestrator.adapters._run_probe", return_value=(0, "1.0.0", "")):
                pre = gem.preflight_billing(ExecutionPolicy(subscription_only=True))
                self.assertFalse(pre.eligible)
                self.assertTrue(pre.requires_interactive_auth)

    def test_paid_preflight_requires_both_policy_and_agent_opt_in(self):
        paid_policy = ExecutionPolicy(subscription_only=False, max_additional_spend_usd=5.0, allow_paid_fallback=True)
        with patch.object(ClaudeCodeAdapter, "_binary", return_value="/usr/bin/claude"), \
             patch.object(CodexAdapter, "_binary", return_value="/usr/bin/codex"), \
             patch.object(AntigravityAdapter, "_binary", return_value="/usr/bin/agy"), \
             patch.object(AntigravityAdapter, "_inspect_credit_settings", return_value=(None, "unverified")), \
             patch.object(GeminiCLIAdapter, "_binary", return_value="/usr/bin/gemini"):
            with patch("research_orchestrator.adapters._run_probe", return_value=(0, json.dumps({"loggedIn": True, "authMethod": "apiKey"}), "")):
                claude = ClaudeCodeAdapter()
                self.assertFalse(claude.preflight_billing(paid_policy, agent_billing_mode="subscription_only", agent_spend_cap=5.0).eligible)
                self.assertFalse(claude.preflight_billing(paid_policy, agent_billing_mode="paid_authorized", agent_spend_cap=0.0).eligible)
                ok_c = claude.preflight_billing(paid_policy, agent_billing_mode="paid_authorized", agent_spend_cap=2.0)
                self.assertTrue(ok_c.eligible)
                self.assertEqual(ok_c.billing_mode, "paid_authorized")

            with patch("research_orchestrator.adapters._run_probe", return_value=(0, "Logged in using API key", "")):
                codex = CodexAdapter()
                self.assertFalse(codex.preflight_billing(paid_policy, agent_billing_mode="subscription_only", agent_spend_cap=5.0).eligible)
                self.assertFalse(codex.preflight_billing(paid_policy, agent_billing_mode="paid_authorized", agent_spend_cap=0.0).eligible)
                ok_x = codex.preflight_billing(paid_policy, agent_billing_mode="paid_authorized", agent_spend_cap=2.0)
                self.assertTrue(ok_x.eligible)

            with patch("research_orchestrator.adapters._run_probe", return_value=(0, "1.0.0", "")):
                agy = AntigravityAdapter()
                self.assertFalse(agy.preflight_billing(paid_policy, agent_billing_mode="subscription_only", agent_spend_cap=5.0).eligible)
                self.assertFalse(agy.preflight_billing(paid_policy, agent_billing_mode="paid_authorized", agent_spend_cap=0.0).eligible)
                self.assertTrue(agy.preflight_billing(paid_policy, agent_billing_mode="paid_authorized", agent_spend_cap=2.0).eligible)

                gem = GeminiCLIAdapter()
                self.assertFalse(gem.preflight_billing(paid_policy, agent_billing_mode="subscription_only", agent_spend_cap=5.0).eligible)
                self.assertFalse(gem.preflight_billing(paid_policy, agent_billing_mode="paid_authorized", agent_spend_cap=0.0).eligible)
                self.assertTrue(gem.preflight_billing(paid_policy, agent_billing_mode="paid_authorized", agent_spend_cap=2.0).eligible)

    def test_claude_rate_limit_event_resets_at_and_streaming_redaction_and_large_stdin(self):
        iso = _extract_reset_at_from_events([
            {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 1796594400}},
        ])
        self.assertEqual(iso, datetime.fromtimestamp(1796594400, tz=timezone.utc).isoformat(timespec="seconds"))

        large_prompt = "X" * 140_000
        py_code = (
            "import sys\n"
            "data = sys.stdin.read()\n"
            "hdr = '-----BEGIN ' + 'PRIVATE KEY-----'\n"
            "ftr = '-----END ' + 'PRIVATE KEY-----'\n"
            "sys.stdout.write(hdr + '\\nTOPSECRETKEYBODY999\\n' + ftr + '\\n')\n"
            "sys.stdout.write('{\"client_secret\": \"supersecret1234\"}\\n')\n"
            "sys.stdout.write(f'len={len(data)}\\n')\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "attempt.log"
            res = run_streaming_subprocess(
                [sys.executable, "-c", py_code],
                cwd=Path(tmp),
                stdin_text=large_prompt,
                timeout_seconds=15,
                log_path=log_file,
            )
            self.assertEqual(res["exit_code"], 0)
            self.assertIn("len=140000", res["stdout"])
            log_text = log_file.read_text(encoding="utf-8")
            self.assertNotIn("TOPSECRETKEYBODY999", log_text)
            self.assertNotIn("supersecret1234", log_text)
            self.assertIn("[REDACTED-PRIVATE-KEY-BODY]", log_text)
            self.assertIn("[REDACTED]", log_text)


class CheckpointAndReviewParsingTests(unittest.TestCase):
    def test_invalid_checkpoint_rejected(self):
        ok, payload, err = parse_and_validate_ai_checkpoint("<<<ARO_CHECKPOINT_JSON>>>\n{bad json\n<<<END_ARO_CHECKPOINT_JSON>>>")
        self.assertFalse(ok)
        self.assertIn("Invalid checkpoint JSON", err)

        ok2, payload2, err2 = parse_and_validate_ai_checkpoint(
            '<<<ARO_CHECKPOINT_JSON>>>\n{"completed_actions": "should-be-list"}\n<<<END_ARO_CHECKPOINT_JSON>>>'
        )
        self.assertFalse(ok2)
        self.assertIn("list of strings", err2)

    def test_ambiguous_review_and_null_json_fields_fail_closed(self):
        dec, _ = parse_review_verdict("Everything looks interesting maybe?")
        self.assertEqual(dec, "inconclusive")
        dec_null, note_null = parse_review_verdict(
            '<<<ARO_REVIEW_JSON>>>\n{"decision": null, "note": null}\n<<<END_ARO_REVIEW_JSON>>>'
        )
        self.assertEqual(dec_null, "inconclusive")
        self.assertIsInstance(note_null, str)

    def test_supervisor_parser_fails_closed_and_guardrails(self):
        out, _ = parse_supervisor_decision("No structured block", ("queue_rework", "escalate_human"))
        self.assertEqual(out, "escalate_human")
        out_null, rat_null = parse_supervisor_decision(
            '<<<ARO_SUPERVISION_JSON>>>\n{"outcome": null, "rationale": null}\n<<<END_ARO_SUPERVISION_JSON>>>',
            ("queue_rework", "escalate_human"),
        )
        self.assertEqual(out_null, "escalate_human")
        self.assertIn("non-string", rat_null.lower())
        out2, _ = parse_supervisor_decision(
            '<<<ARO_SUPERVISION_JSON>>>\n{"outcome":"accept_delegated","rationale":"not allowed"}\n<<<END_ARO_SUPERVISION_JSON>>>',
            ("queue_rework", "escalate_human"),
        )
        self.assertEqual(out2, "escalate_human")
        out3, rat3 = parse_supervisor_decision(
            '<<<ARO_SUPERVISION_JSON>>>\n{"outcome":"queue_rework","rationale":"Check boundary case"}\n<<<END_ARO_SUPERVISION_JSON>>>',
            ("queue_rework", "escalate_human"),
        )
        self.assertEqual(out3, "queue_rework")
        self.assertIn("boundary", rat3.lower())
        self.assertTrue(is_human_only_escalation("conflict_detected"))
        self.assertFalse(is_human_only_escalation("review_inconclusive_triage"))
        prompt = build_supervision_prompt(
            trigger="review_inconclusive_triage",
            task={"id": "T1", "revision": 1, "objective": "Obj", "acceptance": "Acc"},
            prompt_body="Do work",
            handoff=None,
            reviews=[],
            machine_evidence={"files": []},
            allowed_outcomes=("queue_rework", "escalate_human"),
        )
        self.assertIn("AI SUPERVISOR DECISION REQUEST", prompt)

    def test_usage_token_extraction_and_token_efficient_prompt_compaction(self):
        self.assertEqual(_extract_usage_from_events([{"type": "init"}]), (None, None))
        in_c, out_c = _extract_usage_from_events([
            {"type": "assistant", "message": {"usage": {"input_tokens": 120, "output_tokens": 30}}},
            {"type": "result", "usage": {"input_tokens": 450, "output_tokens": 85}},
        ])
        self.assertEqual((in_c, out_c), (450, 85))
        in_cached_c, out_cached_c = _extract_usage_from_events([
            {
                "type": "result",
                "usage": {
                    "input_tokens": 8,
                    "cache_creation_input_tokens": 18136,
                    "cache_read_input_tokens": 88085,
                    "output_tokens": 1200,
                },
            },
        ])
        self.assertEqual((in_cached_c, out_cached_c), (106229, 1200))
        in_x, out_x = _extract_usage_from_events([
            {
                "type": "turn.completed",
                "usage": {"input_tokens": 19519, "cached_input_tokens": 8448, "output_tokens": 506},
            },
        ])
        self.assertEqual((in_x, out_x), (19519, 506))

        long_txt = ("HEADER " * 50) + ("MIDDLE " * 500) + ("FOOTER " * 50)
        compacted = compact_text(long_txt, 1000)
        self.assertLessEqual(len(compacted), 1000)
        self.assertIn("truncated", compacted)

        big_me = compact_machine_evidence({
            "all_changed_files": [f"file_{i}.py" for i in range(60)],
            "file_hashes": {f"file_{i}.py": "abc" * 20 for i in range(60)},
        })
        self.assertEqual(len(big_me["all_changed_files"]), 31)
        self.assertEqual(big_me["file_hashes_count"], 60)
        self.assertNotIn("file_hashes", big_me)

        stacked = "Original spec body.\n\n[Rework cycle 1/2 triggered by independent verifier codex]:\nFix bug"
        self.assertEqual(strip_rework_history(stacked), "Original spec body.")

        full_prompt = build_continuation_prompt(
            task={"id": "T1", "title": "Title", "revision": 1, "objective": "Obj", "acceptance": "Acc"},
            prompt_body="VERY LONG SPECIFICATION " * 100,
            last_handoff=None,
            last_checkpoint={"machine_evidence": big_me, "ai_report": {"completed_actions": ["a"]}},
            reviews=[],
            compact_session_resume=False,
        )
        delta_prompt = build_continuation_prompt(
            task={"id": "T1", "title": "Title", "revision": 1, "objective": "Obj", "acceptance": "Acc"},
            prompt_body="VERY LONG SPECIFICATION " * 100,
            last_handoff=None,
            last_checkpoint={"machine_evidence": big_me, "ai_report": {"completed_actions": ["a"]}},
            reviews=[],
            compact_session_resume=True,
        )
        self.assertIn("RESUME ACTIVE SESSION", delta_prompt)
        self.assertLess(len(delta_prompt), len(full_prompt))


if __name__ == "__main__":
    unittest.main()
