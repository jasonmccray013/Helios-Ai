"""Policy + approval interfaces for the browser agent.

Workstream 2 owns the persistent policy store; this module defines the clean
interfaces it plugs into, plus a configurable in-memory stub:

* :class:`BrowserDomainPolicy` -- decides whether a URL may be visited.
  Stub: :class:`AllowDenyDomainPolicy` (deny-list empty + allow-all by
  default, both configurable; deny wins over allow).
* :class:`Approver` -- decides whether a gated action (submit / send /
  purchase / delete / account) may proceed. No approver wired up means
  gated actions are denied by default.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Protocol, runtime_checkable
from urllib.parse import urlparse

from .schema import Action


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    reason: str = ""


@runtime_checkable
class BrowserDomainPolicy(Protocol):
    """Interface workstream 2's policy store implements."""

    def check_url(self, url: str) -> PolicyDecision:
        ...


def _host_matches(host: str, domain: str) -> bool:
    domain = domain.strip().lower().lstrip(".")
    return bool(domain) and (host == domain or host.endswith("." + domain))


@dataclass
class AllowDenyDomainPolicy:
    """Stub BrowserDomainPolicy: suffix-matched allow/deny domain lists.

    ``allow_domains=None`` (default) means allow-all; a non-empty tuple
    restricts navigation to those domains (and subdomains). ``deny_domains``
    defaults empty and always wins.
    """

    allow_domains: tuple[str, ...] | None = None
    deny_domains: tuple[str, ...] = ()

    def check_url(self, url: str) -> PolicyDecision:
        host = (urlparse(url).hostname or "").lower()
        if not host:
            return PolicyDecision(False, "URL has no host")
        for domain in self.deny_domains:
            if _host_matches(host, domain):
                return PolicyDecision(False, f"domain {host} is on the deny-list")
        if self.allow_domains is not None:
            if not any(_host_matches(host, d) for d in self.allow_domains):
                return PolicyDecision(False, f"domain {host} is not on the allow-list")
        return PolicyDecision(True)


@dataclass(frozen=True)
class ApprovalRequest:
    """What the human is being asked to approve, in plain terms."""

    action: Action
    category: str  # submit | send | purchase | delete | account
    reason: str
    url: str = ""
    element_text: str = ""

    def describe(self) -> str:
        bits = [f"{self.category}: {self.reason}", f"action={self.action.to_dict()}"]
        if self.element_text:
            bits.append(f"element={self.element_text!r}")
        if self.url:
            bits.append(f"url={self.url}")
        return " | ".join(bits)


@runtime_checkable
class Approver(Protocol):
    """Return True to allow the gated action, False to deny it."""

    def __call__(self, request: ApprovalRequest) -> bool:
        ...


class ApprovalDenied(PermissionError):
    def __init__(self, request: ApprovalRequest):
        super().__init__(f"approval denied ({request.describe()})")
        self.request = request


@dataclass
class ApprovalGate:
    """Calls the approver for gated actions; denies if none is wired up."""

    approver: Callable[[ApprovalRequest], bool] | None = None
    requests: list[ApprovalRequest] = field(default_factory=list)

    def require(self, request: ApprovalRequest) -> None:
        self.requests.append(request)
        if self.approver is None:
            raise ApprovalDenied(request)
        if not self.approver(request):
            raise ApprovalDenied(request)


# Keyword heuristics: a click is gated by what the element *is*, not only by
# the purpose the planner declared -- a prompt-injected page steering the
# planner to label a "Buy now" click as purpose=normal must not slip through.
_CATEGORY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "purchase": ("buy", "checkout", "pay", "purchase", "place order", "order now",
                 "add to cart", "subscribe", "confirm payment"),
    "delete": ("delete", "remove", "trash", "erase", "deactivate", "close account"),
    "send": ("send", "post", "publish", "reply", "message"),
    "account": ("sign in", "log in", "login", "sign up", "register",
                "create account", "change password", "reset password"),
    "submit": ("submit", "confirm", "save changes", "apply now"),
}


def classify_click(element: dict[str, Any] | None, declared_purpose: str) -> str | None:
    """Return the gated category for a click, or None if it is ungated."""
    if declared_purpose in _CATEGORY_KEYWORDS:
        return declared_purpose
    if not element:
        return None
    if str(element.get("type", "")).lower() == "submit":
        return "submit"
    haystack = " ".join(
        str(element.get(k, "")) for k in ("text", "aria_label", "title", "name", "id")
    ).lower()
    for category, keywords in _CATEGORY_KEYWORDS.items():
        if any(kw in haystack for kw in keywords):
            return category
    return None
