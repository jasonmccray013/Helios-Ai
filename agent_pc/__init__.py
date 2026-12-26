"""agent_pc — Helios-Ai Phase 1 agent computer (browser + workspace).

Wiring (registration hook for integrating batch):
    from agent_pc import AgentPCConfig, BrowserAgent, BrowserSession, make_default_planner
    from agent_pc.browser_policy import ApprovalGate
    session = BrowserSession(AgentPCConfig(workspace_dir=...),
                             approval_gate=ApprovalGate(approver=my_approval_ui))
    with session:
        result = BrowserAgent(make_default_planner(), session).run(task, start_url)
"""
from .agent import AgentResult, BrowserAgent, StepRecord
from .approvals import ApprovalQueue, ApprovalUIHook, ConfirmBannerHook
from .audit import AuditLog, redact, redact_text, redact_url
from .browser import AgentPCConfig, BrowserActionError, BrowserSession, CredentialFieldError
from .browser_policy import (
    AllowDenyDomainPolicy, ApprovalDenied, ApprovalGate, ApprovalRequest,
    BrowserDomainPolicy, PolicyDecision,
)
from .credentials import CredentialMissing, CredentialStore
from .planner import LLMPlanner, Planner, make_default_planner
from .policy import (
    ActionClass, Decision, DomainPolicy, PolicyEngine, RateLimiter,
    assert_loopback_bind, classify_action, requires_approval,
)
from .schema import Action, ActionValidationError, validate_action, validate_url
from .runtime import AgentPcRuntime, get_runtime, parse_browser_command, run_agent_pc_task
from .sandbox import (
    ApprovalRequired, BackendUnavailable, CommandDenied, ExecResult,
    SandboxConfig, SandboxError, SandboxManager, Tier, classify_command,
    get_sandbox_manager, run_sandbox_command, set_sandbox_manager,
)
from .workspace import AgentWorkspace, PathRefused, WorkspaceError

__all__ = [
    "Action", "ActionClass", "ActionValidationError", "AgentPCConfig",
    "AgentPcRuntime",
    "AgentResult", "AgentWorkspace", "AllowDenyDomainPolicy", "ApprovalDenied",
    "ApprovalGate", "ApprovalQueue", "ApprovalRequest", "ApprovalUIHook",
    "AuditLog", "BrowserActionError", "BrowserAgent", "BrowserDomainPolicy",
    "BrowserSession", "ConfirmBannerHook", "CredentialFieldError",
    "CredentialMissing", "CredentialStore", "Decision", "DomainPolicy",
    "LLMPlanner", "PathRefused", "Planner", "PolicyDecision", "PolicyEngine",
    "RateLimiter", "StepRecord", "WorkspaceError", "assert_loopback_bind",
    "classify_action", "get_runtime", "make_default_planner",
    "parse_browser_command", "redact", "redact_text", "run_agent_pc_task",
    "redact_url", "requires_approval", "validate_action", "validate_url",
    "ApprovalRequired", "BackendUnavailable", "CommandDenied", "ExecResult",
    "SandboxConfig", "SandboxError", "SandboxManager", "Tier",
    "classify_command", "get_sandbox_manager", "run_sandbox_command",
    "set_sandbox_manager",
]
