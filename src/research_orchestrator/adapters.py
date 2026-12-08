"""Agent adapters, preflight billing verification, streaming runner, and classifiers."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
import json
import os
from pathlib import Path
import queue
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from typing import Any, Callable, Mapping

from .policy import BillingPreflightResult, ExecutionPolicy, detect_conflicting_env, redact_sensitive
from .store import ResearchError


class ExecutionOutcome(str, Enum):
    SUCCESS = "success"
    USAGE_LIMIT = "usage_limit"
    TEMP_SERVICE_ERROR = "temp_service_error"
    AUTH_REQUIRED = "auth_required"
    PERMISSION_REQUIRED = "permission_required"
    NETWORK_UNAVAILABLE = "network_unavailable"
    TIMEOUT = "timeout"
    INVALID_TASK = "invalid_task"
    SPEND_AUTH_REQUIRED = "spend_auth_required"
    UNKNOWN_FAILURE = "unknown_failure"


@dataclass(frozen=True)
class AdapterAvailability:
    name: str
    adapter: str
    installed: bool
    binary_path: str | None
    version: str | None
    enabled_by_default: bool
    quota_group: str
    reason: str = ""
    docs_notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "adapter": self.adapter,
            "installed": self.installed,
            "binary_path": redact_sensitive(self.binary_path) if self.binary_path else None,
            "version": self.version,
            "enabled_by_default": self.enabled_by_default,
            "quota_group": self.quota_group,
            "reason": redact_sensitive(self.reason),
            "docs_notes": list(self.docs_notes),
        }


@dataclass(frozen=True)
class AgentRunRequest:
    attempt_id: str
    task_id: str
    prompt: str
    cwd: Path
    role: str  # "implement" | "review" | "supervise"
    session_id: str | None = None
    model: str | None = None
    timeout_seconds: int = 1800
    log_path: Path | None = None
    policy: ExecutionPolicy = field(default_factory=ExecutionPolicy)
    agent_billing_mode: str = "subscription_only"
    agent_spend_cap: float = 0.0
    extra_writable_dirs: tuple[Path, ...] = ()
    extra_env: dict[str, str] | None = None


@dataclass
class AgentRunResult:
    outcome: ExecutionOutcome
    exit_code: int | None
    session_id: str | None = None
    summary: str = ""
    final_output: str = ""
    reset_at: str | None = None
    error_message: str = ""
    billing_mode: str = "subscription"
    estimated_additional_spend_usd: float = 0.0
    duration_seconds: float = 0.0
    events_count: int = 0
    command_redacted: str = ""
    log_path: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_input_tokens: int | None = None
    reasoning_tokens: int | None = None
    provider_total_tokens: int | None = None
    model: str | None = None
    reasoning_level: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome.value,
            "exit_code": self.exit_code,
            "session_id": self.session_id,
            "summary": redact_sensitive(self.summary),
            "final_output": redact_sensitive(self.final_output),
            "reset_at": self.reset_at,
            "error_message": redact_sensitive(self.error_message),
            "billing_mode": self.billing_mode,
            "estimated_additional_spend_usd": self.estimated_additional_spend_usd,
            "duration_seconds": self.duration_seconds,
            "events_count": self.events_count,
            "command_redacted": self.command_redacted,
            "log_path": redact_sensitive(self.log_path) if self.log_path else None,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "provider_total_tokens": self.provider_total_tokens,
            "model": self.model,
            "reasoning_level": self.reasoning_level,
        }


_ISO_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))\b")
_RETRY_AFTER_SECS_RE = re.compile(r"(?i)\bretry[- ]after\s*[:=]?\s*(\d+)\s*(?:s|sec|secs|second|seconds)?\b")
_REL_HMS_RE = re.compile(
    r"(?i)(?:resets?\s+in|try\s+again\s+in|retry\s+in|available\s+in)\s+"
    r"(?:(\d+)\s*(?:hours?|hrs?|h))?\s*(?:(\d+)\s*(?:minutes?|mins?|m))?\s*(?:(\d+)\s*(?:seconds?|secs?|s))?"
)
_UTC_TIME_RE = re.compile(r"(?i)(?:resets?(?:\s+at)?)\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*\(?\s*utc\s*\)?")


def parse_reset_time(text: str | None, now_dt: datetime | None = None) -> str | None:
    """Conservatively parse an unambiguous reset timestamp from provider output."""
    if not text:
        return None
    ref = (now_dt or datetime.now(timezone.utc)).astimezone(timezone.utc)

    iso_match = _ISO_RE.search(text)
    if iso_match:
        try:
            dt = datetime.fromisoformat(iso_match.group(1).replace("Z", "+00:00"))
            return dt.astimezone(timezone.utc).isoformat(timespec="seconds")
        except ValueError:
            pass

    ra_match = _RETRY_AFTER_SECS_RE.search(text)
    if ra_match:
        secs = int(ra_match.group(1))
        if secs > 0:
            return (ref + timedelta(seconds=secs)).isoformat(timespec="seconds")

    rel_match = _REL_HMS_RE.search(text)
    if rel_match and any(rel_match.groups()):
        hours = int(rel_match.group(1) or 0)
        mins = int(rel_match.group(2) or 0)
        secs = int(rel_match.group(3) or 0)
        total = hours * 3600 + mins * 60 + secs
        if total > 0:
            return (ref + timedelta(seconds=total)).isoformat(timespec="seconds")

    utc_match = _UTC_TIME_RE.search(text)
    if utc_match:
        hour = int(utc_match.group(1))
        minute = int(utc_match.group(2) or 0)
        ampm = (utc_match.group(3) or "").casefold()
        if ampm == "pm" and hour < 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            candidate = ref.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if candidate <= ref:
                candidate += timedelta(days=1)
            return candidate.isoformat(timespec="seconds")

    return None


def _extract_error_blobs(events: list[dict[str, Any]]) -> tuple[bool, list[str]]:
    has_error_event = False
    blobs: list[str] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        ev_type = str(ev.get("type", "")).casefold()
        status = str(ev.get("status", "")).casefold()
        is_err = bool(ev.get("is_error"))
        err_obj = ev.get("error")
        if ev_type in ("error", "turn.failed") or status == "error" or is_err:
            # Codex stream emits transient `"Reconnecting... 1/5"` under type=error before recovery.
            msg_candidate = ""
            if isinstance(err_obj, dict):
                msg_candidate = f"{err_obj.get('code', '')} {err_obj.get('type', '')} {err_obj.get('message', '')}"
            elif isinstance(err_obj, str):
                msg_candidate = err_obj
            else:
                msg_candidate = str(ev.get("message", ""))
            if ev_type == "error" and "reconnecting" in msg_candidate.casefold():
                continue
            has_error_event = True
            if msg_candidate.strip():
                blobs.append(msg_candidate.strip())
        elif isinstance(err_obj, (dict, str)) and err_obj:
            blobs.append(json.dumps(err_obj, ensure_ascii=False) if isinstance(err_obj, dict) else str(err_obj))
    return has_error_event, blobs


def classify_output(
    *,
    provider: str,
    exit_code: int | None,
    stdout: str,
    stderr: str,
    events: list[dict[str, Any]] | None = None,
    timed_out: bool = False,
) -> ExecutionOutcome:
    """Conservatively classify agent execution outcomes without over-attributing usage limits."""
    if timed_out:
        return ExecutionOutcome.TIMEOUT

    ev_list = events or []
    has_error_event, err_blobs = _extract_error_blobs(ev_list)
    combined = "\n".join(x for x in (stdout, stderr, *err_blobs) if x).casefold()

    # Successful completion requires exit_code == 0 and no terminal JSON error event.
    if exit_code == 0 and not has_error_event:
        return ExecutionOutcome.SUCCESS

    # Provider-specific explicit exit codes (Gemini CLI documented exit codes).
    if provider == "gemini":
        if exit_code == 42:
            return ExecutionOutcome.INVALID_TASK
        if exit_code == 53:
            return ExecutionOutcome.USAGE_LIMIT

    # Spend / paid credit exhaustion patterns (do not fall back to paid credits).
    spend_patterns = (
        "insufficient_quota",
        "credit_balance_exhausted",
        "credit balance",
        "billing hard limit",
        "spending limit",
        "extra usage",
        "paid credits required",
        "budget exceeded",
        "payment required",
        "402",
    )
    if any(p in combined for p in spend_patterns):
        return ExecutionOutcome.SPEND_AUTH_REQUIRED

    # Subscription usage / rate limit patterns.
    limit_patterns = (
        "rate_limit_error",
        "rate_limit_exceeded",
        "plan_limit_reached",
        "organization_usage_limit_exceeded",
        "usage limit",
        "session limit",
        "weekly limit",
        "daily limit",
        "you've hit your",
        "hit your limit",
        "limit reached",
        "quota exceeded",
        "resource_exhausted",
        "too many requests",
        "requests per minute",
        "tokens per minute",
    )
    if any(p in combined for p in limit_patterns) or (
        re.search(r"\b429\b", combined) and any(k in combined for k in ("rate", "limit", "quota", "retry"))
    ):
        return ExecutionOutcome.USAGE_LIMIT

    # Auth required patterns.
    auth_patterns = (
        "not logged in",
        "please login",
        "log in",
        "login required",
        "authentication required",
        "authentication failed",
        "invalid_api_key",
        "invalid api key",
        "unauthorized",
        "token expired",
        "re-authenticate",
        "401",
    )
    if any(p in combined for p in auth_patterns):
        return ExecutionOutcome.AUTH_REQUIRED

    # Permission / sandbox refusal patterns.
    perm_patterns = (
        "permission required",
        "permission denied",
        "approval required",
        "would require approval",
        "blocked by sandbox",
        "read-only file system",
        "operation not permitted",
        "cannot execute in plan mode",
    )
    if any(p in combined for p in perm_patterns):
        return ExecutionOutcome.PERMISSION_REQUIRED

    # Network failure patterns.
    net_patterns = (
        "connection refused",
        "connection reset",
        "econnreset",
        "enotfound",
        "temporary failure in name resolution",
        "could not resolve host",
        "network is unreachable",
        "tls handshake timeout",
        "socket hang up",
        "dns error",
    )
    if any(p in combined for p in net_patterns):
        return ExecutionOutcome.NETWORK_UNAVAILABLE

    # Temporary upstream outage / overload patterns.
    temp_patterns = (
        "overloaded_error",
        "server overloaded",
        "service unavailable",
        "bad gateway",
        "gateway timeout",
        "internal server error",
        "upstream error",
        "temporarily unavailable",
    )
    if any(p in combined for p in temp_patterns) or any(
        re.search(rf"\b{code}\b", combined) for code in ("502", "503", "504", "529")
    ):
        return ExecutionOutcome.TEMP_SERVICE_ERROR

    # Invalid task / bad inputs.
    invalid_patterns = (
        "fatalinputerror",
        "invalid prompt",
        "prompt is empty",
        "unknown option",
        "unrecognized option",
        "invalid model",
        "invalid argument",
    )
    if any(p in combined for p in invalid_patterns):
        return ExecutionOutcome.INVALID_TASK

    return ExecutionOutcome.UNKNOWN_FAILURE


_PEM_BEGIN_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_PEM_END_RE = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY-----")


def _extract_reset_at_from_events(events: list[dict[str, Any]]) -> str | None:
    """Extract unambiguous UTC ISO reset timestamp from structured provider JSON events."""
    for ev in events:
        if not isinstance(ev, dict):
            continue
        info = ev.get("rate_limit_info") if ev.get("type") == "rate_limit_event" or isinstance(ev.get("rate_limit_info"), dict) else None
        if not isinstance(info, dict):
            continue
        resets_at = info.get("resetsAt")
        if isinstance(resets_at, (int, float)) and resets_at > 0:
            try:
                return datetime.fromtimestamp(float(resets_at), tz=timezone.utc).isoformat(timespec="seconds")
            except (OverflowError, OSError, ValueError):
                pass
    return None


def _usage_input_tokens(usage: dict[str, Any]) -> int | None:
    """Return total input tokens across uncached and Anthropic cache fields."""
    base = usage.get("input_tokens")
    cache_create = usage.get("cache_creation_input_tokens")
    cache_read = usage.get("cache_read_input_tokens")
    has_any = any(isinstance(v, (int, float)) for v in (base, cache_create, cache_read))
    if not has_any:
        return None
    total = 0
    for val in (base, cache_create, cache_read):
        if isinstance(val, (int, float)):
            total += int(val)
    return total


def _extract_usage_details_from_events(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Extract rich provider-reported token and model metadata without double counting."""
    total_in = 0
    total_out = 0
    total_cached = 0
    total_reas = 0
    total_prov = 0
    saw_in = saw_out = saw_cached = saw_reas = saw_prov = False
    model_seen: str | None = None
    reasoning_seen: str | None = None

    def _cached_from(usage: dict[str, Any]) -> int | None:
        c_create = usage.get("cache_creation_input_tokens")
        c_read = usage.get("cache_read_input_tokens")
        c_in = usage.get("cached_input_tokens")
        c_plain = usage.get("cached")
        vals = [int(v) for v in (c_create, c_read, c_in, c_plain) if isinstance(v, (int, float)) and not isinstance(v, bool)]
        return sum(vals) if vals else None

    def _reas_from(usage: dict[str, Any]) -> int | None:
        for k in ("reasoning_output_tokens", "reasoning_tokens", "thoughts"):
            v = usage.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return int(v)
        return None

    def _prov_tot_from(usage: dict[str, Any]) -> int | None:
        for k in ("total_tokens", "total"):
            v = usage.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return int(v)
        return None

    for ev in events:
        if not isinstance(ev, dict):
            continue
        if ev.get("model"):
            model_seen = str(ev["model"])
        msg = ev.get("message")
        if isinstance(msg, dict) and msg.get("model"):
            model_seen = str(msg["model"])
        if ev.get("reasoning_effort") or ev.get("effort"):
            reasoning_seen = str(ev.get("reasoning_effort") or ev.get("effort"))

        usage = ev.get("usage")
        if not isinstance(usage, dict):
            if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
                usage = msg["usage"]
        if not isinstance(usage, dict):
            continue
        ev_type = str(ev.get("type", "")).casefold()
        in_val = _usage_input_tokens(usage)
        out_val = usage.get("output_tokens")
        out_t = int(out_val) if isinstance(out_val, (int, float)) and not isinstance(out_val, bool) else None
        cached_t = _cached_from(usage)
        reas_t = _reas_from(usage)
        prov_t = _prov_tot_from(usage)
        if ev_type in ("result", "turn.completed"):
            if any(v is not None for v in (in_val, out_t, cached_t, reas_t, prov_t)):
                return {
                    "input_tokens": in_val,
                    "output_tokens": out_t,
                    "cached_input_tokens": cached_t,
                    "reasoning_tokens": reas_t,
                    "provider_total_tokens": prov_t,
                    "model": model_seen,
                    "reasoning_level": reasoning_seen,
                }
        if in_val is not None:
            total_in += in_val
            saw_in = True
        if out_t is not None:
            total_out += out_t
            saw_out = True
        if cached_t is not None:
            total_cached += cached_t
            saw_cached = True
        if reas_t is not None:
            total_reas += reas_t
            saw_reas = True
        if prov_t is not None:
            total_prov += prov_t
            saw_prov = True

    return {
        "input_tokens": total_in if saw_in else None,
        "output_tokens": total_out if saw_out else None,
        "cached_input_tokens": total_cached if saw_cached else None,
        "reasoning_tokens": total_reas if saw_reas else None,
        "provider_total_tokens": total_prov if saw_prov else None,
        "model": model_seen,
        "reasoning_level": reasoning_seen,
    }


def _extract_usage_from_events(events: list[dict[str, Any]]) -> tuple[int | None, int | None]:
    """Extract provider-reported token counts from structured JSON events; return (None, None) when absent."""
    details = _extract_usage_details_from_events(events)
    return details["input_tokens"], details["output_tokens"]


def _paid_mode_authorized(
    policy: ExecutionPolicy,
    agent_billing_mode: str,
    agent_spend_cap: float,
) -> tuple[bool, float, str]:
    """Fail-closed gate verifying both policy and agent registry allow paid usage."""
    if policy.subscription_only:
        return False, 0.0, "Execution policy forbids non-subscription paid usage (subscription_only=True)"
    if agent_billing_mode == "subscription_only":
        return False, 0.0, "Agent registry billing_mode is 'subscription_only'; paid fallback requires explicit agent opt-in"
    cap = float(agent_spend_cap) if agent_spend_cap is not None else 0.0
    if policy.max_additional_spend_usd <= 0 or cap <= 0:
        return False, 0.0, "Paid execution requires both policy.max_additional_spend_usd > 0 and agent spend_cap_usd > 0"
    effective_cap = min(float(policy.max_additional_spend_usd), cap)
    return True, effective_cap, f"Explicitly authorized paid fallback (effective_cap=${effective_cap:.2f})"


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        return
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = None
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            if pgid is not None:
                os.killpg(pgid, sig)
            else:
                proc.send_signal(sig)
            proc.wait(timeout=3 if sig == signal.SIGTERM else 2)
            return
        except subprocess.TimeoutExpired:
            continue
        except OSError:
            return


def _extract_session_id_from_event(ev: dict[str, Any]) -> str | None:
    for key in ("session_id", "sessionId", "thread_id", "threadId", "conversation_id", "conversationId"):
        val = ev.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    thread = ev.get("thread")
    if isinstance(thread, dict):
        val = thread.get("id")
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _extract_text_from_event(ev: dict[str, Any]) -> str | None:
    # Claude stream-json result / assistant message formats
    ev_type = ev.get("type")
    if ev_type == "result" and isinstance(ev.get("result"), str):
        return ev["result"]
    msg = ev.get("message")
    if isinstance(msg, dict) and isinstance(msg.get("content"), list):
        parts = [c.get("text", "") for c in msg["content"] if isinstance(c, dict) and c.get("type") == "text"]
        text = "\n".join(p for p in parts if p)
        if text:
            return text
    # Codex JSONL item.completed event
    if ev_type == "item.completed" and isinstance(ev.get("item"), dict):
        item = ev["item"]
        if isinstance(item.get("text"), str) and item["text"].strip():
            return item["text"]
    if isinstance(ev.get("response"), str) and ev["response"].strip():
        return ev["response"]
    if isinstance(ev.get("text"), str) and ev["text"].strip():
        return ev["text"]
    return None


DETERMINISTIC_BLOCKER_PATTERNS: tuple[str, ...] = (
    "blocked by session permissions",
    "denied write to ckpt_dir",
    "denied ckpt_dir write",
    "cannot write to ckpt_dir",
    "permission denied",
    "operation not permitted",
    "read-only file system",
    "blocked by sandbox",
    "sandbox denied",
    "would require approval",
    "permission required",
)


def detect_deterministic_blocker(text: str | None) -> str | None:
    """Detect deterministic permission/sandbox environment failures that will not resolve on blind retry."""
    if not text:
        return None
    low = str(text).casefold()
    for pat in DETERMINISTIC_BLOCKER_PATTERNS:
        if pat in low:
            return pat
    return None


def run_streaming_subprocess(
    cmd: list[str],
    *,
    cwd: Path,
    stdin_text: str | None,
    timeout_seconds: int,
    log_path: Path | None,
    cancel_event: threading.Event | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Execute subprocess in an isolated process group, streaming lines safely."""
    start = time.monotonic()
    sub_env = None
    if extra_env:
        sub_env = dict(os.environ)
        sub_env.update({str(k): str(v) for k, v in extra_env.items()})
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "stdin": subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "bufsize": 1,
    }
    if sub_env is not None:
        kwargs["env"] = sub_env
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **kwargs)
    t_in: threading.Thread | None = None
    if stdin_text is not None and proc.stdin is not None:
        def _feed_stdin() -> None:
            assert proc.stdin is not None
            try:
                proc.stdin.write(stdin_text)
                proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError):
                pass
            finally:
                try:
                    proc.stdin.close()
                except (OSError, ValueError):
                    pass

        t_in = threading.Thread(target=_feed_stdin, daemon=True)
        t_in.start()

    q: "queue.Queue[tuple[str, str | None]]" = queue.Queue()

    def _pump(stream: Any, kind: str) -> None:
        try:
            for line in iter(stream.readline, ""):
                q.put((kind, line))
        finally:
            q.put((kind, None))
            try:
                stream.close()
            except OSError:
                pass

    t_out = threading.Thread(target=_pump, args=(proc.stdout, "stdout"), daemon=True)
    t_err = threading.Thread(target=_pump, args=(proc.stderr, "stderr"), daemon=True)
    t_out.start()
    t_err.start()

    log_file = None
    if log_path is not None:
        log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(log_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        log_file = os.fdopen(fd, "w", encoding="utf-8")

    stdout_lines: list[str] = []
    stderr_lines: list[str] = []
    events: list[dict[str, Any]] = []
    text_chunks: list[str] = []
    session_id: str | None = None
    eof_count = 0
    timed_out = False
    cancelled = False
    pem_active: dict[str, bool] = {"stdout": False, "stderr": False}

    try:
        while eof_count < 2:
            if cancel_event is not None and cancel_event.is_set() and not cancelled:
                cancelled = True
                _kill_process_tree(proc)
            elapsed = time.monotonic() - start
            if elapsed >= timeout_seconds and not timed_out:
                timed_out = True
                _kill_process_tree(proc)
            try:
                kind, line = q.get(timeout=0.1)
            except queue.Empty:
                if proc.poll() is not None and not t_out.is_alive() and not t_err.is_alive():
                    break
                continue
            if line is None:
                eof_count += 1
                continue
            if log_file is not None:
                if _PEM_BEGIN_RE.search(line) and not _PEM_END_RE.search(line):
                    pem_active[kind] = True
                    log_line = redact_sensitive(line)
                elif pem_active.get(kind):
                    if _PEM_END_RE.search(line):
                        pem_active[kind] = False
                        log_line = redact_sensitive(line)
                    else:
                        log_line = "[REDACTED-PRIVATE-KEY-BODY]\n"
                else:
                    log_line = redact_sensitive(line)
                log_file.write(f"[{kind}] {log_line}")
                log_file.flush()
            if kind == "stdout":
                stdout_lines.append(line)
                stripped = line.strip()
                if stripped.startswith("{") and stripped.endswith("}"):
                    try:
                        ev = json.loads(stripped)
                        if isinstance(ev, dict):
                            events.append(ev)
                            sid = _extract_session_id_from_event(ev)
                            if sid:
                                session_id = sid
                            txt = _extract_text_from_event(ev)
                            if txt:
                                text_chunks.append(txt)
                            if on_event is not None:
                                on_event(ev)
                    except json.JSONDecodeError:
                        pass
            else:
                stderr_lines.append(line)
    finally:
        if log_file is not None:
            log_file.close()

    exit_code = proc.wait()
    if t_in is not None:
        t_in.join(timeout=2)
    t_out.join(timeout=2)
    t_err.join(timeout=2)
    duration = time.monotonic() - start
    stdout_text = "".join(stdout_lines)
    stderr_text = "".join(stderr_lines)
    final_output = text_chunks[-1] if text_chunks else stdout_text.strip()
    return {
        "exit_code": exit_code,
        "stdout": stdout_text,
        "stderr": stderr_text,
        "events": events,
        "session_id": session_id,
        "final_output": final_output,
        "duration_seconds": duration,
        "timed_out": timed_out,
        "cancelled": cancelled,
    }


def _find_binary(name: str, extra_paths: tuple[Path, ...] = ()) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for candidate in extra_paths:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _run_probe(cmd: list[str], timeout: int = 8) -> tuple[int, str, str]:
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout, check=False)
        return res.returncode, res.stdout.strip(), res.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return -1, "", str(exc)


class AgentAdapter(ABC):
    """Common non-interactive automation adapter contract."""

    adapter_type: str = ""
    default_quota_group: str = ""
    enabled_by_default: bool = True

    def __init__(self, name: str | None = None, quota_group: str | None = None, model: str | None = None) -> None:
        self.name = (name or self.adapter_type).casefold()
        self.quota_group = quota_group or self.default_quota_group or self.name
        self.model = model

    @abstractmethod
    def check_availability(self) -> AdapterAvailability:
        """Inspect local binary and documentation/support readiness."""

    @abstractmethod
    def preflight_billing(
        self,
        policy: ExecutionPolicy,
        *,
        agent_billing_mode: str = "subscription_only",
        agent_spend_cap: float = 0.0,
    ) -> BillingPreflightResult:
        """Verify auth and billing guarantees before starting an execution attempt."""

    @abstractmethod
    def execute(
        self,
        request: AgentRunRequest,
        *,
        cancel_event: threading.Event | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> AgentRunResult:
        """Run non-interactive task execution cleanly with structured outcome."""


class ClaudeCodeAdapter(AgentAdapter):
    adapter_type = "claude"
    default_quota_group = "anthropic-claude-subscription"
    enabled_by_default = True

    def _binary(self) -> str | None:
        return _find_binary("claude", (Path.home() / ".local" / "bin" / "claude",))

    def check_availability(self) -> AdapterAvailability:
        binary = self._binary()
        if not binary:
            return AdapterAvailability(
                name=self.name, adapter=self.adapter_type, installed=False,
                binary_path=None, version=None, enabled_by_default=True,
                quota_group=self.quota_group, reason="claude binary not found on PATH",
            )
        rc, out, err = _run_probe([binary, "--version"])
        ver = out or err or None
        return AdapterAvailability(
            name=self.name, adapter=self.adapter_type, installed=True,
            binary_path=binary, version=ver, enabled_by_default=True,
            quota_group=self.quota_group, reason="Installed locally" if rc == 0 else "Version probe failed",
            docs_notes=(
                "Uses `claude -p --output-format stream-json --verbose`; never uses `--bare` or `--dangerously-skip-permissions`.",
                "Shares rolling 5h/weekly quota with Claude Web and Desktop.",
            ),
        )

    def preflight_billing(
        self,
        policy: ExecutionPolicy,
        *,
        agent_billing_mode: str = "subscription_only",
        agent_spend_cap: float = 0.0,
    ) -> BillingPreflightResult:
        avail = self.check_availability()
        if not avail.installed or not avail.binary_path:
            return BillingPreflightResult(
                eligible=False, billing_mode="unknown", confidence="high",
                reason="claude CLI is not installed",
            )
        conflicts = detect_conflicting_env("claude")
        if conflicts and policy.subscription_only:
            return BillingPreflightResult(
                eligible=False, billing_mode="api_metered", confidence="high",
                reason="Conflicting API or cloud billing environment variable(s) present: " + ", ".join(conflicts),
                conflicting_env_vars=conflicts,
            )

        rc, out, err = _run_probe([avail.binary_path, "auth", "status"])
        if rc != 0:
            return BillingPreflightResult(
                eligible=False, billing_mode="unknown", confidence="medium",
                requires_interactive_auth=True,
                reason="claude auth status failed; interactive `claude auth login` may be required",
                warnings=(redact_sensitive(err or out),),
            )
        try:
            payload = json.loads(out)
        except json.JSONDecodeError:
            return BillingPreflightResult(
                eligible=False, billing_mode="unknown", confidence="low",
                requires_interactive_auth=True,
                reason="Could not parse claude auth status JSON; refusing unsafe execution",
            )
        # Never store/expose email, orgId, orgName, or user paths from payload.
        logged_in = bool(payload.get("loggedIn"))
        auth_method = str(payload.get("authMethod", ""))
        api_provider = str(payload.get("apiProvider", ""))
        sub_type = str(payload.get("subscriptionType") or payload.get("planTier") or "")
        if not logged_in:
            return BillingPreflightResult(
                eligible=False, billing_mode="unknown", confidence="high",
                requires_interactive_auth=True, reason="Claude CLI reports loggedIn=false; run interactive login",
            )
        is_sub = auth_method == "claude.ai" and api_provider == "firstParty" and bool(sub_type)
        if is_sub and not conflicts:
            return BillingPreflightResult(
                eligible=True,
                billing_mode="subscription",
                confidence="high",
                reason=f"Verified claude.ai subscription session (tier={sub_type})",
                uncertainties=(
                    "Server-side claude.ai Usage Credits ('extra usage') setting cannot be verified locally; ensure it is disabled on your account if $0 overages are required.",
                ),
            )
        paid_ok, _eff_cap, paid_reason = _paid_mode_authorized(policy, agent_billing_mode, agent_spend_cap)
        if paid_ok:
            return BillingPreflightResult(
                eligible=True,
                billing_mode="paid_authorized",
                confidence="medium",
                reason=f"Non-subscription billing authorized ({paid_reason}; authMethod={auth_method or 'unknown'})",
                conflicting_env_vars=conflicts,
            )
        return BillingPreflightResult(
            eligible=False,
            billing_mode="api_metered" if conflicts or auth_method != "claude.ai" else "unknown",
            confidence="high",
            requires_interactive_auth=(auth_method != "claude.ai"),
            reason=f"{paid_reason}; rejected authMethod={auth_method!r}, apiProvider={api_provider!r}",
            conflicting_env_vars=conflicts,
        )

    _SCOPED_VERIFY_BASH_TOOLS: tuple[str, ...] = (
        "Bash(python3 *)",
        "Bash(python *)",
        "Bash(/opt/anaconda3/bin/python3 *)",
        "Bash(pytest *)",
        "Bash(git status*)",
        "Bash(git diff*)",
        "Bash(git log*)",
        "Bash(ls *)",
        "Bash(shasum *)",
    )

    def build_command(self, binary: str, request: AgentRunRequest) -> list[str]:
        perm_mode = "plan" if request.role in ("review", "supervise") else "acceptEdits"
        cmd = [
            binary,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--permission-mode",
            perm_mode,
            "--permission-prompts",
            "none",
        ]
        if request.role in ("review", "supervise"):
            allowed = ("Read", "Glob", "Grep", *self._SCOPED_VERIFY_BASH_TOOLS)
            cmd.extend(["--allowedTools", ",".join(allowed)])
            cmd.extend(["--disallowedTools", "Edit,Write,NotebookEdit"])
        else:
            allowed = ("Read", "Edit", "Write", "NotebookEdit", "Glob", "Grep", *self._SCOPED_VERIFY_BASH_TOOLS)
            cmd.extend(["--allowedTools", ",".join(allowed)])
        for extra_dir in request.extra_writable_dirs:
            cmd.extend(["--add-dir", str(extra_dir)])
        if request.session_id:
            cmd.extend(["--resume", request.session_id])
        if request.model or self.model:
            cmd.extend(["--model", str(request.model or self.model)])
        return cmd

    def execute(
        self,
        request: AgentRunRequest,
        *,
        cancel_event: threading.Event | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> AgentRunResult:
        preflight = self.preflight_billing(
            request.policy,
            agent_billing_mode=request.agent_billing_mode,
            agent_spend_cap=request.agent_spend_cap,
        )
        if not preflight.eligible:
            outcome = ExecutionOutcome.AUTH_REQUIRED if preflight.requires_interactive_auth else ExecutionOutcome.SPEND_AUTH_REQUIRED
            return AgentRunResult(
                outcome=outcome, exit_code=None, error_message=preflight.reason,
                billing_mode=preflight.billing_mode,
            )
        binary = self._binary()
        assert binary is not None
        cmd = self.build_command(binary, request)
        redacted_cmd = " ".join(shlex.quote(arg) for arg in cmd) + " <stdin:PROMPT>"
        raw = run_streaming_subprocess(
            cmd, cwd=request.cwd, stdin_text=request.prompt, timeout_seconds=request.timeout_seconds,
            log_path=request.log_path, cancel_event=cancel_event, on_event=on_event,
            extra_env=request.extra_env,
        )
        outcome = classify_output(
            provider="claude",
            exit_code=raw["exit_code"],
            stdout=raw["stdout"],
            stderr=raw["stderr"],
            events=raw["events"],
            timed_out=raw["timed_out"],
        )
        combined_text = "\n".join((raw["final_output"], raw["stdout"], raw["stderr"]))
        reset_at = (
            (_extract_reset_at_from_events(raw["events"]) or parse_reset_time(combined_text))
            if outcome == ExecutionOutcome.USAGE_LIMIT
            else None
        )
        u_details = _extract_usage_details_from_events(raw["events"])
        err = "" if outcome == ExecutionOutcome.SUCCESS else redact_sensitive(raw["stderr"] or raw["final_output"] or f"exit={raw['exit_code']}")[:500]
        return AgentRunResult(
            outcome=outcome,
            exit_code=raw["exit_code"],
            session_id=raw["session_id"],
            summary=redact_sensitive(raw["final_output"][:400]) if outcome == ExecutionOutcome.SUCCESS else err,
            final_output=raw["final_output"],
            reset_at=reset_at,
            error_message=err,
            billing_mode=preflight.billing_mode,
            duration_seconds=raw["duration_seconds"],
            events_count=len(raw["events"]),
            command_redacted=redacted_cmd,
            log_path=str(request.log_path) if request.log_path else None,
            input_tokens=u_details["input_tokens"],
            output_tokens=u_details["output_tokens"],
            cached_input_tokens=u_details["cached_input_tokens"],
            reasoning_tokens=u_details["reasoning_tokens"],
            provider_total_tokens=u_details["provider_total_tokens"],
            model=u_details["model"] or request.model or self.model,
            reasoning_level=u_details["reasoning_level"],
        )


class CodexAdapter(AgentAdapter):
    adapter_type = "codex"
    default_quota_group = "openai-chatgpt-subscription"
    enabled_by_default = True

    def _binary(self) -> str | None:
        return _find_binary("codex", (Path("/opt/homebrew/bin/codex"), Path("/usr/local/bin/codex")))

    def check_availability(self) -> AdapterAvailability:
        binary = self._binary()
        if not binary:
            return AdapterAvailability(
                name=self.name, adapter=self.adapter_type, installed=False,
                binary_path=None, version=None, enabled_by_default=True,
                quota_group=self.quota_group, reason="codex binary not found on PATH",
            )
        rc, out, err = _run_probe([binary, "--version"])
        ver = out or err or None
        return AdapterAvailability(
            name=self.name, adapter=self.adapter_type, installed=True,
            binary_path=binary, version=ver, enabled_by_default=True,
            quota_group=self.quota_group, reason="Installed locally" if rc == 0 else "Version probe failed",
            docs_notes=(
                "Uses `codex exec --json -s workspace-write|read-only -C <dir> -`; never uses dangerous sandbox bypass.",
                "Shares ChatGPT subscription quota pool across ChatGPT and Codex CLI.",
            ),
        )

    def preflight_billing(
        self,
        policy: ExecutionPolicy,
        *,
        agent_billing_mode: str = "subscription_only",
        agent_spend_cap: float = 0.0,
    ) -> BillingPreflightResult:
        avail = self.check_availability()
        if not avail.installed or not avail.binary_path:
            return BillingPreflightResult(
                eligible=False, billing_mode="unknown", confidence="high",
                reason="codex CLI is not installed",
            )
        conflicts = detect_conflicting_env("codex")
        if conflicts and policy.subscription_only:
            return BillingPreflightResult(
                eligible=False, billing_mode="api_metered", confidence="high",
                reason="Conflicting OpenAI/Codex API key env var(s) present: " + ", ".join(conflicts),
                conflicting_env_vars=conflicts,
            )
        rc, out, err = _run_probe([avail.binary_path, "login", "status"])
        status_text = (out or err).casefold()
        if rc != 0:
            return BillingPreflightResult(
                eligible=False, billing_mode="unknown", confidence="medium",
                requires_interactive_auth=True,
                reason="codex login status failed; interactive `codex login` required",
            )
        if "logged in using chatgpt" in status_text and not conflicts:
            return BillingPreflightResult(
                eligible=True,
                billing_mode="subscription",
                confidence="high",
                reason="Verified ChatGPT subscription login (`codex login status`)",
                uncertainties=(
                    "Server-side purchased Codex/ChatGPT extra credits cannot be inspected via `codex login status`; keep extra credits disabled if $0 overages are required.",
                ),
            )
        paid_ok, _eff_cap, paid_reason = _paid_mode_authorized(policy, agent_billing_mode, agent_spend_cap)
        if paid_ok:
            return BillingPreflightResult(
                eligible=True,
                billing_mode="paid_authorized",
                confidence="medium",
                reason=f"API/non-subscription Codex mode enabled ({paid_reason})",
                conflicting_env_vars=conflicts,
            )
        return BillingPreflightResult(
            eligible=False,
            billing_mode="api_metered" if "api" in status_text or conflicts else "unknown",
            confidence="high",
            requires_interactive_auth=("chatgpt" not in status_text),
            reason=f"{paid_reason}; ChatGPT login required; observed: {redact_sensitive(out or err)}",
            conflicting_env_vars=conflicts,
        )

    def build_command(self, binary: str, request: AgentRunRequest) -> list[str]:
        sandbox = "read-only" if request.role in ("review", "supervise") else "workspace-write"
        if request.session_id:
            cmd = [
                binary,
                "exec",
                "resume",
                request.session_id,
                "--json",
                "--skip-git-repo-check",
            ]
        else:
            cmd = [
                binary,
                "exec",
                "--json",
                "-C",
                str(request.cwd),
                "-s",
                sandbox,
                "--skip-git-repo-check",
            ]
            if request.role == "implement":
                for extra_dir in request.extra_writable_dirs:
                    cmd.extend(["--add-dir", str(extra_dir)])
        if request.model or self.model:
            cmd.extend(["-m", str(request.model or self.model)])
        cmd.append("-")
        return cmd

    def execute(
        self,
        request: AgentRunRequest,
        *,
        cancel_event: threading.Event | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> AgentRunResult:
        preflight = self.preflight_billing(
            request.policy,
            agent_billing_mode=request.agent_billing_mode,
            agent_spend_cap=request.agent_spend_cap,
        )
        if not preflight.eligible:
            outcome = ExecutionOutcome.AUTH_REQUIRED if preflight.requires_interactive_auth else ExecutionOutcome.SPEND_AUTH_REQUIRED
            return AgentRunResult(
                outcome=outcome, exit_code=None, error_message=preflight.reason,
                billing_mode=preflight.billing_mode,
            )
        binary = self._binary()
        assert binary is not None
        cmd = self.build_command(binary, request)
        redacted_cmd = " ".join(shlex.quote(arg) for arg in cmd) + " <stdin:PROMPT>"
        raw = run_streaming_subprocess(
            cmd, cwd=request.cwd, stdin_text=request.prompt, timeout_seconds=request.timeout_seconds,
            log_path=request.log_path, cancel_event=cancel_event, on_event=on_event,
            extra_env=request.extra_env,
        )
        outcome = classify_output(
            provider="codex",
            exit_code=raw["exit_code"],
            stdout=raw["stdout"],
            stderr=raw["stderr"],
            events=raw["events"],
            timed_out=raw["timed_out"],
        )
        combined_text = "\n".join((raw["final_output"], raw["stdout"], raw["stderr"]))
        reset_at = parse_reset_time(combined_text) if outcome == ExecutionOutcome.USAGE_LIMIT else None
        u_details = _extract_usage_details_from_events(raw["events"])
        err = "" if outcome == ExecutionOutcome.SUCCESS else redact_sensitive(raw["stderr"] or raw["final_output"] or f"exit={raw['exit_code']}")[:500]
        return AgentRunResult(
            outcome=outcome,
            exit_code=raw["exit_code"],
            session_id=raw["session_id"],
            summary=redact_sensitive(raw["final_output"][:400]) if outcome == ExecutionOutcome.SUCCESS else err,
            final_output=raw["final_output"],
            reset_at=reset_at,
            error_message=err,
            billing_mode=preflight.billing_mode,
            duration_seconds=raw["duration_seconds"],
            events_count=len(raw["events"]),
            command_redacted=redacted_cmd,
            log_path=str(request.log_path) if request.log_path else None,
            input_tokens=u_details["input_tokens"],
            output_tokens=u_details["output_tokens"],
            cached_input_tokens=u_details["cached_input_tokens"],
            reasoning_tokens=u_details["reasoning_tokens"],
            provider_total_tokens=u_details["provider_total_tokens"],
            model=u_details["model"] or request.model or self.model,
            reasoning_level=u_details["reasoning_level"],
        )


class AntigravityAdapter(AgentAdapter):
    """Guarded adapter for Google Antigravity CLI (`agy`). Disabled by default."""

    adapter_type = "antigravity"
    default_quota_group = "google-ai-subscription"
    enabled_by_default = False

    def _binary(self) -> str | None:
        return _find_binary(
            "agy",
            (
                Path("/Applications/Antigravity.app/Contents/Resources/app/bin/agy"),
                Path.home() / ".antigravity" / "bin" / "agy",
                Path.home() / ".local" / "bin" / "agy",
            ),
        )

    def _inspect_credit_settings(self) -> tuple[bool | None, str]:
        paths = (
            Path.home() / ".gemini" / "antigravity-cli" / "settings.json",
            Path.home() / ".gemini" / "config" / "config.json",
        )
        for path in paths:
            if not path.is_file():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return None, f"Unreadable settings file: {path.name}"
            if data.get("useAiCredits") is True or data.get("useG1Credits") is True:
                return False, f"Paid credit fallback is enabled in {path.name}"
            if data.get("useAiCredits") is False and data.get("useG1Credits") is False:
                return True, f"Verified useAiCredits=false and useG1Credits=false in {path.name}"
        return None, "Could not confirm useAiCredits=false / useG1Credits=false in Antigravity config"

    def check_availability(self) -> AdapterAvailability:
        binary = self._binary()
        if not binary:
            return AdapterAvailability(
                name=self.name, adapter=self.adapter_type, installed=False,
                binary_path=None, version=None, enabled_by_default=False,
                quota_group=self.quota_group,
                reason="agy binary not installed; disabled by default",
                docs_notes=(
                    "Consumer Google AI plans caution against unattended background polling loops.",
                    "Requires useAiCredits=false & useG1Credits=false to avoid credit charges.",
                ),
            )
        rc, out, err = _run_probe([binary, "--version"])
        return AdapterAvailability(
            name=self.name, adapter=self.adapter_type, installed=True,
            binary_path=binary, version=out or err or None, enabled_by_default=False,
            quota_group=self.quota_group,
            reason="Installed, but disabled by default pending explicit config/ToS opt-in" if rc == 0 else "Version probe failed",
        )

    def preflight_billing(
        self,
        policy: ExecutionPolicy,
        *,
        agent_billing_mode: str = "subscription_only",
        agent_spend_cap: float = 0.0,
    ) -> BillingPreflightResult:
        avail = self.check_availability()
        if not avail.installed or not avail.binary_path:
            return BillingPreflightResult(
                eligible=False, billing_mode="unknown", confidence="high",
                reason="agy CLI is not installed (adapter disabled)",
            )
        conflicts = detect_conflicting_env("antigravity")
        if conflicts and policy.subscription_only:
            return BillingPreflightResult(
                eligible=False, billing_mode="api_metered", confidence="high",
                reason="Conflicting Google/Gemini API or Cloud env var(s) set: " + ", ".join(conflicts),
                conflicting_env_vars=conflicts,
            )
        credit_safe, credit_msg = self._inspect_credit_settings()
        if credit_safe is True and not conflicts:
            return BillingPreflightResult(
                eligible=True, billing_mode="subscription",
                confidence="medium", reason=credit_msg,
                warnings=("Avoid tight polling or daemonized unattended loops on consumer Google AI plans.",),
            )
        paid_ok, _eff_cap, paid_reason = _paid_mode_authorized(policy, agent_billing_mode, agent_spend_cap)
        if paid_ok:
            return BillingPreflightResult(
                eligible=True, billing_mode="paid_authorized",
                confidence="medium", reason=f"{credit_msg}; {paid_reason}",
                conflicting_env_vars=conflicts,
                warnings=("Avoid tight polling or daemonized unattended loops on consumer Google AI plans.",),
            )
        return BillingPreflightResult(
            eligible=False,
            billing_mode="api_metered" if conflicts or credit_safe is False else "unknown",
            confidence="low" if credit_safe is None else "high",
            reason=f"Subscription billing not verified ({credit_msg}); {paid_reason}",
            conflicting_env_vars=conflicts,
            uncertainties=("Consumer Google AI accounts risk abuse detection if used in aggressive background daemons.",),
        )

    def execute(
        self,
        request: AgentRunRequest,
        *,
        cancel_event: threading.Event | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> AgentRunResult:
        preflight = self.preflight_billing(
            request.policy,
            agent_billing_mode=request.agent_billing_mode,
            agent_spend_cap=request.agent_spend_cap,
        )
        if not preflight.eligible:
            return AgentRunResult(
                outcome=ExecutionOutcome.SPEND_AUTH_REQUIRED, exit_code=None,
                error_message=preflight.reason, billing_mode=preflight.billing_mode,
            )
        binary = self._binary()
        assert binary is not None
        cmd = [binary, "-p", "--output-format", "stream-json", "--sandbox"]
        if request.role not in ("review", "supervise"):
            cmd.extend(["--mode", "accept-edit"])
        raw = run_streaming_subprocess(
            cmd, cwd=request.cwd, stdin_text=request.prompt, timeout_seconds=request.timeout_seconds,
            log_path=request.log_path, cancel_event=cancel_event, on_event=on_event,
            extra_env=request.extra_env,
        )
        outcome = classify_output(
            provider="antigravity", exit_code=raw["exit_code"], stdout=raw["stdout"],
            stderr=raw["stderr"], events=raw["events"], timed_out=raw["timed_out"],
        )
        u_details = _extract_usage_details_from_events(raw["events"])
        return AgentRunResult(
            outcome=outcome, exit_code=raw["exit_code"], session_id=raw["session_id"],
            summary=redact_sensitive(raw["final_output"][:400]), final_output=raw["final_output"],
            reset_at=parse_reset_time(raw["stdout"] + "\n" + raw["stderr"]) if outcome == ExecutionOutcome.USAGE_LIMIT else None,
            error_message="" if outcome == ExecutionOutcome.SUCCESS else redact_sensitive(raw["stderr"] or raw["stdout"])[:500],
            billing_mode=preflight.billing_mode, duration_seconds=raw["duration_seconds"],
            events_count=len(raw["events"]), command_redacted=" ".join(shlex.quote(arg) for arg in cmd) + " <stdin:PROMPT>",
            log_path=str(request.log_path) if request.log_path else None,
            input_tokens=u_details["input_tokens"], output_tokens=u_details["output_tokens"],
            cached_input_tokens=u_details["cached_input_tokens"], reasoning_tokens=u_details["reasoning_tokens"],
            provider_total_tokens=u_details["provider_total_tokens"],
            model=u_details["model"] or request.model or self.model,
            reasoning_level=u_details["reasoning_level"],
        )


class GeminiCLIAdapter(AgentAdapter):
    """Guarded adapter for Gemini CLI (`gemini`). Disabled by default."""

    adapter_type = "gemini"
    default_quota_group = "google-ai-subscription"
    enabled_by_default = False

    def _binary(self) -> str | None:
        return _find_binary(
            "gemini",
            (
                Path("/opt/homebrew/bin/gemini"),
                Path("/usr/local/bin/gemini"),
                Path.home() / ".local" / "bin" / "gemini",
            ),
        )

    def check_availability(self) -> AdapterAvailability:
        binary = self._binary()
        if not binary:
            return AdapterAvailability(
                name=self.name, adapter=self.adapter_type, installed=False,
                binary_path=None, version=None, enabled_by_default=False,
                quota_group=self.quota_group,
                reason="gemini binary not installed; disabled by default",
                docs_notes=(
                    "Exit codes documented as 0 (ok), 1 (error), 42 (FatalInputError), 53 (FatalTurnLimitedError).",
                    "Consumer Google AI plans do not expose deterministic CLI billing preflight; disabled by default.",
                ),
            )
        rc, out, err = _run_probe([binary, "--version"])
        return AdapterAvailability(
            name=self.name, adapter=self.adapter_type, installed=True,
            binary_path=binary, version=out or err or None, enabled_by_default=False,
            quota_group=self.quota_group,
            reason="Installed, but disabled by default because billing mode cannot be verified non-interactively" if rc == 0 else "Version probe failed",
        )

    def preflight_billing(
        self,
        policy: ExecutionPolicy,
        *,
        agent_billing_mode: str = "subscription_only",
        agent_spend_cap: float = 0.0,
    ) -> BillingPreflightResult:
        avail = self.check_availability()
        if not avail.installed:
            return BillingPreflightResult(
                eligible=False, billing_mode="unknown", confidence="high",
                reason="gemini CLI is not installed (adapter disabled)",
            )
        conflicts = detect_conflicting_env("gemini")
        if conflicts and policy.subscription_only:
            return BillingPreflightResult(
                eligible=False, billing_mode="api_metered", confidence="high",
                reason="Conflicting Gemini/Google Cloud env var(s) present: " + ", ".join(conflicts),
                conflicting_env_vars=conflicts,
            )
        if policy.subscription_only:
            return BillingPreflightResult(
                eligible=False,
                billing_mode="unknown",
                confidence="low",
                requires_interactive_auth=True,
                reason="Gemini CLI does not expose a verified non-interactive subscription/OAuth billing preflight; refused under subscription-only policy",
                uncertainties=("Consumer Google AI Pro plans may fall back to free-tier CLI quotas or paid Code Assist licenses.",),
            )
        paid_ok, _eff_cap, paid_reason = _paid_mode_authorized(policy, agent_billing_mode, agent_spend_cap)
        if paid_ok:
            return BillingPreflightResult(
                eligible=True, billing_mode="paid_authorized", confidence="medium",
                reason=f"Paid Gemini execution explicitly authorized ({paid_reason})",
                conflicting_env_vars=conflicts,
            )
        return BillingPreflightResult(
            eligible=False, billing_mode="api_metered" if conflicts else "unknown", confidence="low",
            reason=paid_reason,
            conflicting_env_vars=conflicts,
        )

    def execute(
        self,
        request: AgentRunRequest,
        *,
        cancel_event: threading.Event | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> AgentRunResult:
        preflight = self.preflight_billing(
            request.policy,
            agent_billing_mode=request.agent_billing_mode,
            agent_spend_cap=request.agent_spend_cap,
        )
        if not preflight.eligible:
            return AgentRunResult(
                outcome=ExecutionOutcome.SPEND_AUTH_REQUIRED, exit_code=None,
                error_message=preflight.reason, billing_mode=preflight.billing_mode,
            )
        binary = self._binary()
        assert binary is not None
        cmd = [binary, "-p", "--output-format", "stream-json"]
        if request.model or self.model:
            cmd.extend(["-m", str(request.model or self.model)])
        raw = run_streaming_subprocess(
            cmd, cwd=request.cwd, stdin_text=request.prompt, timeout_seconds=request.timeout_seconds,
            log_path=request.log_path, cancel_event=cancel_event, on_event=on_event,
            extra_env=request.extra_env,
        )
        outcome = classify_output(
            provider="gemini", exit_code=raw["exit_code"], stdout=raw["stdout"],
            stderr=raw["stderr"], events=raw["events"], timed_out=raw["timed_out"],
        )
        u_details = _extract_usage_details_from_events(raw["events"])
        return AgentRunResult(
            outcome=outcome, exit_code=raw["exit_code"], session_id=raw["session_id"],
            summary=redact_sensitive(raw["final_output"][:400]), final_output=raw["final_output"],
            reset_at=parse_reset_time(raw["stdout"] + "\n" + raw["stderr"]) if outcome == ExecutionOutcome.USAGE_LIMIT else None,
            error_message="" if outcome == ExecutionOutcome.SUCCESS else redact_sensitive(raw["stderr"] or raw["stdout"])[:500],
            billing_mode=preflight.billing_mode, duration_seconds=raw["duration_seconds"],
            events_count=len(raw["events"]), command_redacted=" ".join(shlex.quote(arg) for arg in cmd) + " <stdin:PROMPT>",
            log_path=str(request.log_path) if request.log_path else None,
            input_tokens=u_details["input_tokens"], output_tokens=u_details["output_tokens"],
            cached_input_tokens=u_details["cached_input_tokens"], reasoning_tokens=u_details["reasoning_tokens"],
            provider_total_tokens=u_details["provider_total_tokens"],
            model=u_details["model"] or request.model or self.model,
            reasoning_level=u_details["reasoning_level"],
        )


class SimulatedAdapter(AgentAdapter):
    """Deterministic programmable adapter for testing failover, isolation, and reviews."""

    adapter_type = "simulated"
    enabled_by_default = True

    def __init__(
        self,
        name: str,
        *,
        quota_group: str | None = None,
        handler: Callable[[AgentRunRequest], AgentRunResult] | None = None,
        preflight_handler: Callable[[ExecutionPolicy], BillingPreflightResult] | None = None,
        model: str | None = None,
    ) -> None:
        super().__init__(name=name, quota_group=quota_group or f"sim-{name}", model=model)
        self._handler = handler
        self._preflight_handler = preflight_handler
        self.calls: list[AgentRunRequest] = []

    def check_availability(self) -> AdapterAvailability:
        return AdapterAvailability(
            name=self.name, adapter="simulated", installed=True, binary_path="simulated://local",
            version="sim-1.0", enabled_by_default=True, quota_group=self.quota_group,
            reason="Deterministic test simulator",
        )

    def preflight_billing(
        self,
        policy: ExecutionPolicy,
        *,
        agent_billing_mode: str = "subscription_only",
        agent_spend_cap: float = 0.0,
    ) -> BillingPreflightResult:
        if self._preflight_handler is not None:
            res = self._preflight_handler(policy)
            if res.eligible and res.billing_mode == "paid_authorized":
                paid_ok, _eff_cap, paid_reason = _paid_mode_authorized(policy, agent_billing_mode, agent_spend_cap)
                if not paid_ok:
                    return BillingPreflightResult(
                        eligible=False, billing_mode="api_metered", confidence=res.confidence,
                        reason=paid_reason, conflicting_env_vars=res.conflicting_env_vars,
                    )
            return res
        return BillingPreflightResult(
            eligible=True, billing_mode="subscription", confidence="high",
            reason=f"Simulated subscription session for {self.name}",
        )

    def execute(
        self,
        request: AgentRunRequest,
        *,
        cancel_event: threading.Event | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> AgentRunResult:
        self.calls.append(request)
        preflight = self.preflight_billing(
            request.policy,
            agent_billing_mode=request.agent_billing_mode,
            agent_spend_cap=request.agent_spend_cap,
        )
        if not preflight.eligible:
            outcome = ExecutionOutcome.AUTH_REQUIRED if preflight.requires_interactive_auth else ExecutionOutcome.SPEND_AUTH_REQUIRED
            return AgentRunResult(
                outcome=outcome, exit_code=1, error_message=preflight.reason,
                billing_mode=preflight.billing_mode,
            )
        if self._handler is None:
            return AgentRunResult(
                outcome=ExecutionOutcome.SUCCESS, exit_code=0,
                session_id=f"sim-{self.name}-{len(self.calls)}",
                summary=f"Simulated completion by {self.name}",
                final_output=f"Simulated completion by {self.name}",
            )
        res = self._handler(request)
        if on_event is not None:
            on_event({"type": "simulated", "agent": self.name, "outcome": res.outcome.value})
        return res


ADAPTER_CLASSES: dict[str, type[AgentAdapter]] = {
    "claude": ClaudeCodeAdapter,
    "codex": CodexAdapter,
    "antigravity": AntigravityAdapter,
    "gemini": GeminiCLIAdapter,
}


def build_adapter_from_config(cfg: Mapping[str, Any], overrides: Mapping[str, AgentAdapter] | None = None) -> AgentAdapter:
    name = str(cfg["name"]).casefold()
    if overrides and name in overrides:
        return overrides[name]
    adapter_key = str(cfg.get("adapter", name)).casefold()
    cls = ADAPTER_CLASSES.get(adapter_key)
    if cls is None:
        raise ResearchError(f"Unknown agent adapter: {adapter_key}")
    return cls(name=name, quota_group=str(cfg.get("quota_group") or ""), model=cfg.get("model"))
