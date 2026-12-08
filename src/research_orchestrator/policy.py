"""Execution, billing-safety, and redaction policies for autonomous runs."""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
import os
import re
from typing import Iterable, Mapping

from .store import ResearchError


VALID_ISOLATION_MODES = ("worktree", "shared")
VALID_INTEGRATION_POLICIES = ("branch-only", "fast-forward")
VALID_FALLBACK_POLICIES = ("allow_any_capable", "wait_for_capable", "preferred_only", "fail_fast")
VALID_DELEGATED_ACCEPTANCE_MODES = ("ai_reviewed_delegated", "human_approved_only", "unreviewed_allowed")
VALID_DECISION_POLICIES = ("supervisor_routine", "human_only")
NON_SCHEDULABLE_TASK_TYPES: frozenset[str] = frozenset({"portfolio_index", "management"})
COMPLEX_TIMEOUT_TASK_TYPES: frozenset[str] = frozenset({
    "mathematical_analysis",
    "advanced_mathematical_reasoning",
    "numerical_experiments",
})


def is_non_schedulable_task_type(task_type: str | None) -> bool:
    """Return True when a task_type represents a management/index record rather than schedulable scientific work."""
    return str(task_type or "").strip().casefold() in NON_SCHEDULABLE_TASK_TYPES

CAPABILITY_LITERATURE_REVIEW = "literature_review"
CAPABILITY_MATHEMATICAL_ANALYSIS = "mathematical_analysis"
CAPABILITY_ADVANCED_MATH = "advanced_mathematical_reasoning"
CAPABILITY_SOFTWARE_IMPLEMENTATION = "software_implementation"
CAPABILITY_NUMERICAL_EXPERIMENTS = "numerical_experiments"
CAPABILITY_VERIFICATION = "verification"
CAPABILITY_SUPERVISION = "supervision"
CAPABILITY_EDITORIAL_PROSE = "editorial_prose"
CAPABILITY_MATHEMATICAL_EXPOSITION = "mathematical_exposition"

CONFLICTING_API_ENV_VARS: dict[str, tuple[str, ...]] = {
    "claude": (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
    ),
    "codex": (
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "AZURE_OPENAI_API_KEY",
    ),
    "antigravity": (
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_APPLICATION_CREDENTIALS",
    ),
    "gemini": (
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_APPLICATION_CREDENTIALS",
    ),
    "simulated": (),
}

DEFAULT_CAPABILITIES: dict[str, tuple[str, ...]] = {
    "claude": (
        CAPABILITY_LITERATURE_REVIEW,
        CAPABILITY_MATHEMATICAL_ANALYSIS,
        CAPABILITY_ADVANCED_MATH,
        CAPABILITY_SOFTWARE_IMPLEMENTATION,
        CAPABILITY_NUMERICAL_EXPERIMENTS,
        CAPABILITY_VERIFICATION,
        CAPABILITY_SUPERVISION,
        CAPABILITY_EDITORIAL_PROSE,
        CAPABILITY_MATHEMATICAL_EXPOSITION,
    ),
    "codex": (
        CAPABILITY_SOFTWARE_IMPLEMENTATION,
        CAPABILITY_NUMERICAL_EXPERIMENTS,
        CAPABILITY_MATHEMATICAL_ANALYSIS,
        CAPABILITY_VERIFICATION,
        CAPABILITY_SUPERVISION,
        CAPABILITY_EDITORIAL_PROSE,
        CAPABILITY_MATHEMATICAL_EXPOSITION,
    ),
    "antigravity": (
        CAPABILITY_SOFTWARE_IMPLEMENTATION,
        CAPABILITY_LITERATURE_REVIEW,
        CAPABILITY_VERIFICATION,
        CAPABILITY_EDITORIAL_PROSE,
    ),
    "gemini": (
        CAPABILITY_LITERATURE_REVIEW,
        CAPABILITY_MATHEMATICAL_ANALYSIS,
        CAPABILITY_VERIFICATION,
        CAPABILITY_EDITORIAL_PROSE,
        CAPABILITY_MATHEMATICAL_EXPOSITION,
    ),
}

DEFAULT_QUOTA_GROUPS: dict[str, str] = {
    "claude": "anthropic-claude-subscription",
    "codex": "openai-chatgpt-subscription",
    "antigravity": "google-ai-subscription",
    "gemini": "google-ai-subscription",
}

_SENSITIVE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED-PRIVATE-KEY]"),
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED-PRIVATE-KEY-BEGIN]"),
    (re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED-PRIVATE-KEY-END]"),
    (re.compile(r"\b(?:sk-ant-[A-Za-z0-9_-]{12,}|sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|pypi-[A-Za-z0-9_-]{20,}|AIza[0-9A-Za-z_-]{25,}|AKIA[A-Z0-9]{16})\b"), "[REDACTED-TOKEN]"),
    (re.compile(r"(?i)\b(authorization\s*[:=]\s*bearer\s+)[^\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r'''(?i)(["']?\b(?:api[_-]?key|auth[_-]?token|access[_-]?token|refresh[_-]?token|client[_-]?secret|password|secret(?:[_-]?key)?|token)\b["']?\s*[:=]\s*["']?)(?!\[REDACTED)[^\s"',<>]{8,}(["']?)'''), r"\1[REDACTED]\2"),
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[REDACTED-EMAIL]"),
    (re.compile(r'(?i)("?(?:orgId|orgName|organization_id|account_id)"?\s*:\s*")([^"]+)(")'), r"\1[REDACTED-ORG]\3"),
    (re.compile(r"/Users/[A-Za-z0-9_.-]+"), "/Users/[REDACTED]"),
    (re.compile(r"/home/[A-Za-z0-9_.-]+"), "/home/[REDACTED]"),
    (re.compile(r"[A-Za-z]:\\Users\\[A-Za-z0-9_. -]+"), r"C:\\Users\\[REDACTED]"),
)


def redact_sensitive(text: str | None) -> str:
    """Strip credentials, tokens, emails, org identifiers, and local user paths."""
    if not text:
        return ""
    cleaned = str(text)
    for pattern, replacement in _SENSITIVE_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


@dataclass(frozen=True)
class ExecutionPolicy:
    """Validated policy governing billing safety, limits, isolation, and verification."""

    subscription_only: bool = True
    max_additional_spend_usd: float = 0.0
    allow_paid_fallback: bool = False
    allowed_agents: tuple[str, ...] | None = None
    max_concurrency: int = 1
    max_attempts_per_task: int = 3
    max_review_cycles: int = 2
    max_supervision_decisions_per_task: int = 2
    attempt_timeout_seconds: int = 1800
    complex_attempt_timeout_seconds: int = 3600
    lease_ttl_seconds: int = 120
    heartbeat_interval_seconds: int = 15
    workspace_isolation: str = "worktree"
    integration_policy: str = "branch-only"
    require_independent_review: bool = True
    backoff_base_seconds: int = 300
    backoff_max_seconds: int = 3600
    max_wait_cycles: int = 24
    max_prompt_chars: int = 16000
    deterministic_prechecks: bool = True
    conserve_scarce_capabilities: bool = False
    allowed_workspace_roots: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.subscription_only:
            if self.max_additional_spend_usd != 0.0:
                raise ResearchError("Subscription-only policy requires max_additional_spend_usd = 0.0")
            if self.allow_paid_fallback:
                raise ResearchError("Subscription-only policy forbids allow_paid_fallback")
        else:
            if self.max_additional_spend_usd < 0.0:
                raise ResearchError("max_additional_spend_usd must be non-negative")
        if self.max_concurrency < 1:
            raise ResearchError("max_concurrency must be at least 1")
        if self.max_attempts_per_task < 1:
            raise ResearchError("max_attempts_per_task must be at least 1")
        if self.max_review_cycles < 0:
            raise ResearchError("max_review_cycles must be non-negative")
        if self.max_supervision_decisions_per_task < 0:
            raise ResearchError("max_supervision_decisions_per_task must be non-negative")
        if self.attempt_timeout_seconds < 1:
            raise ResearchError("attempt_timeout_seconds must be positive")
        if self.complex_attempt_timeout_seconds < 1:
            raise ResearchError("complex_attempt_timeout_seconds must be positive")
        if self.lease_ttl_seconds < 10:
            raise ResearchError("lease_ttl_seconds must be at least 10")

    def timeout_for_task_type(self, task_type: str | None) -> int:
        """Return appropriate execution timeout for routine vs. complex mathematical/numerical tasks."""
        tt = str(task_type or "").strip().casefold()
        if tt in COMPLEX_TIMEOUT_TASK_TYPES:
            return max(self.attempt_timeout_seconds, self.complex_attempt_timeout_seconds)
        return self.attempt_timeout_seconds
        if self.heartbeat_interval_seconds < 1 or self.heartbeat_interval_seconds >= self.lease_ttl_seconds:
            raise ResearchError("heartbeat_interval_seconds must be >= 1 and < lease_ttl_seconds")
        if self.workspace_isolation not in VALID_ISOLATION_MODES:
            raise ResearchError(f"Unsupported workspace_isolation: {self.workspace_isolation}")
        if self.integration_policy not in VALID_INTEGRATION_POLICIES:
            raise ResearchError(f"Unsupported integration_policy: {self.integration_policy}")
        if self.backoff_base_seconds < 1 or self.backoff_max_seconds < self.backoff_base_seconds:
            raise ResearchError("Invalid backoff bounds")
        if self.max_prompt_chars < 1000:
            raise ResearchError("max_prompt_chars must be at least 1000")

    def to_dict(self) -> dict[str, object]:
        data = asdict(self)
        data["allowed_agents"] = list(self.allowed_agents) if self.allowed_agents is not None else None
        data["allowed_workspace_roots"] = list(self.allowed_workspace_roots)
        return data

    @classmethod
    def from_dict(cls, raw: Mapping[str, object] | None) -> "ExecutionPolicy":
        if not raw:
            return cls()
        allowed = raw.get("allowed_agents")
        roots = raw.get("allowed_workspace_roots") or ()
        return cls(
            subscription_only=bool(raw.get("subscription_only", True)),
            max_additional_spend_usd=float(raw.get("max_additional_spend_usd", 0.0)),
            allow_paid_fallback=bool(raw.get("allow_paid_fallback", False)),
            allowed_agents=tuple(str(x) for x in allowed) if isinstance(allowed, (list, tuple)) else None,
            max_concurrency=int(raw.get("max_concurrency", 1)),
            max_attempts_per_task=int(raw.get("max_attempts_per_task", 3)),
            max_review_cycles=int(raw.get("max_review_cycles", 2)),
            max_supervision_decisions_per_task=int(raw.get("max_supervision_decisions_per_task", 2)),
            attempt_timeout_seconds=int(raw.get("attempt_timeout_seconds", 1800)),
            lease_ttl_seconds=int(raw.get("lease_ttl_seconds", 120)),
            heartbeat_interval_seconds=int(raw.get("heartbeat_interval_seconds", 15)),
            workspace_isolation=str(raw.get("workspace_isolation", "worktree")),
            integration_policy=str(raw.get("integration_policy", "branch-only")),
            require_independent_review=bool(raw.get("require_independent_review", True)),
            backoff_base_seconds=int(raw.get("backoff_base_seconds", 300)),
            backoff_max_seconds=int(raw.get("backoff_max_seconds", 3600)),
            max_wait_cycles=int(raw.get("max_wait_cycles", 24)),
            max_prompt_chars=int(raw.get("max_prompt_chars", 16000)),
            deterministic_prechecks=bool(raw.get("deterministic_prechecks", True)),
            conserve_scarce_capabilities=bool(raw.get("conserve_scarce_capabilities", False)),
            allowed_workspace_roots=tuple(str(x) for x in roots),
        )


@dataclass(frozen=True)
class BillingPreflightResult:
    """Billing-mode and authentication safety determination before launching an agent."""

    eligible: bool
    billing_mode: str  # "subscription" | "api_metered" | "paid_authorized" | "unknown"
    confidence: str  # "high" | "medium" | "low"
    requires_interactive_auth: bool = False
    reason: str = ""
    warnings: tuple[str, ...] = ()
    uncertainties: tuple[str, ...] = ()
    conflicting_env_vars: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "eligible": self.eligible,
            "billing_mode": self.billing_mode,
            "confidence": self.confidence,
            "requires_interactive_auth": self.requires_interactive_auth,
            "reason": redact_sensitive(self.reason),
            "warnings": [redact_sensitive(w) for w in self.warnings],
            "uncertainties": [redact_sensitive(u) for u in self.uncertainties],
            "conflicting_env_vars": list(self.conflicting_env_vars),
        }


def detect_conflicting_env(provider: str, environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Return names (never values) of environment variables that can switch billing to API/cloud."""
    env = os.environ if environ is None else environ
    candidates: Iterable[str] = CONFLICTING_API_ENV_VARS.get(provider.casefold(), ())
    found = [var for var in candidates if str(env.get(var, "")).strip()]
    return tuple(found)
