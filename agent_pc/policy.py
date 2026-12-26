"""agent_pc/policy.py — domain policy, action classification, rate limits.

Phase 1 agent computer, workstream 2. Stdlib only; no imports from the
existing Helios codebase, so this module can be unit-tested headless and
wired into the browser core / gateway later without side effects.

Safety posture (fail closed):
  * read/browse actions are automatic; submit/send/purchase/delete and
    account changes require human approval (see approvals.py);
  * unknown actions classify as WRITE and require approval;
  * deny-list wins over allow-list; a non-empty allow-list means
    "only these domains";
  * loopback / private / link-local hosts are denied by default so the
    agent browser cannot be pointed at the local gateway, dashboard or
    LAN services (gateway auth itself is unchanged and untouched here);
  * any server this package might one day expose must bind loopback
    only — assert_loopback_bind() enforces "no port-forwarding".
"""

from __future__ import annotations

import ipaddress
import json
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional
from urllib.parse import urlparse


class ActionClass(str, Enum):
    READ = "read"
    WRITE = "write"
    DESTRUCTIVE = "destructive"


# Actions that never mutate remote or local state.
READ_ACTIONS = frozenset({
    "read", "browse", "navigate", "open_url", "search", "scroll",
    "screenshot", "list", "list_files", "read_file", "get", "head",
    "inspect", "extract", "hover", "wait", "back", "forward", "reload",
})

# Actions that mutate something but are ordinarily reversible / local.
WRITE_ACTIONS = frozenset({
    "click", "type", "fill", "fill_form", "select", "upload",
    "download", "write_file", "create_file", "mkdir", "post", "put",
    "patch", "login", "sign_in", "logout", "sign_out",
})

# Irreversible or money/account-affecting actions.
DESTRUCTIVE_ACTIONS = frozenset({
    "delete", "delete_file", "remove", "purchase", "buy", "checkout",
    "pay", "payment", "transfer", "account_change", "change_password",
    "change_email", "close_account", "cancel_subscription",
})

# The exact set the Phase 1 spec gates behind human approval, plus the
# destructive set (a superset is intentional: approval is cheap, an
# unapproved purchase/delete is not). Note "click"/"type"/"fill" are
# WRITE but NOT approval-gated on their own — the gate fires on the
# submit/send/purchase/... step that commits the change. Callers that
# cannot distinguish a committing click from a navigating click MUST
# label it "submit".
APPROVAL_REQUIRED_ACTIONS = frozenset({
    "submit", "send", "send_message", "send_email", "purchase", "buy",
    "checkout", "pay", "payment", "transfer", "delete", "delete_file",
    "remove", "account_change", "change_password", "change_email",
    "close_account", "cancel_subscription", "upload",
})

_HTTP_METHOD_CLASS = {
    "GET": ActionClass.READ,
    "HEAD": ActionClass.READ,
    "OPTIONS": ActionClass.READ,
    "POST": ActionClass.WRITE,
    "PUT": ActionClass.WRITE,
    "PATCH": ActionClass.WRITE,
    "DELETE": ActionClass.DESTRUCTIVE,
}


def _norm(action: str) -> str:
    return str(action or "").strip().lower().replace("-", "_").replace(" ", "_")


def classify_action(action: str, method: Optional[str] = None) -> ActionClass:
    """Classify an action as read / write / destructive. Unknown = WRITE."""
    name = _norm(action)
    if name in DESTRUCTIVE_ACTIONS or name in ("submit", "send",
                                               "send_message", "send_email"):
        # submit/send commit state on someone else's system; treat as
        # destructive-class for policy purposes even though the spec
        # lists them beside purchase/delete as approval-gated.
        return ActionClass.DESTRUCTIVE
    if name in READ_ACTIONS:
        return ActionClass.READ
    if name in WRITE_ACTIONS:
        return ActionClass.WRITE
    if method:
        return _HTTP_METHOD_CLASS.get(str(method).upper(), ActionClass.WRITE)
    return ActionClass.WRITE  # fail closed


def requires_approval(action: str, method: Optional[str] = None) -> bool:
    name = _norm(action)
    if name in READ_ACTIONS and not method:
        return False
    if name in APPROVAL_REQUIRED_ACTIONS:
        return True
    if name in READ_ACTIONS:
        return False
    # Unknown actions and bare mutating HTTP methods need a human.
    if name not in WRITE_ACTIONS:
        return True
    return False


# ---------------------------------------------------------------- domains

def _host_of(url_or_host: str) -> str:
    text = str(url_or_host or "").strip()
    if "://" in text:
        host = urlparse(text).hostname or ""
    else:
        host = text.split("/")[0].split(":")[0]
    return host.strip().lower().rstrip(".")


def _domain_matches(host: str, pattern: str) -> bool:
    pat = str(pattern or "").strip().lower().rstrip(".")
    if not pat or not host:
        return False
    if pat.startswith("*."):
        suffix = pat[1:]  # ".example.com"
        return host.endswith(suffix) and host != pat[2:]
    return host == pat


def _is_private_host(host: str) -> bool:
    if host in ("localhost",) or host.endswith(".local") \
            or host.endswith(".localhost") or host.endswith(".internal"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return bool(ip.is_loopback or ip.is_private or ip.is_link_local
                or ip.is_multicast or ip.is_reserved or ip.is_unspecified)


@dataclass
class DomainPolicy:
    """Allow/deny domain config. Deny wins; empty allow = allow any
    public domain not denied. Patterns: "example.com" (exact) or
    "*.example.com" (subdomains only, not the apex)."""

    allow: tuple = ()
    deny: tuple = ()
    allow_private: bool = False
    allowed_schemes: tuple = ("http", "https")

    def check(self, url: str) -> tuple:
        """Return (allowed: bool, reason: str)."""
        text = str(url or "").strip()
        parsed = urlparse(text)
        if parsed.scheme and parsed.scheme.lower() not in self.allowed_schemes:
            return False, f"scheme {parsed.scheme!r} not allowed"
        if parsed.username or parsed.password:
            return False, "URLs with embedded credentials are refused"
        host = _host_of(text)
        if not host:
            return False, "no host in URL"
        if not self.allow_private and _is_private_host(host):
            return False, f"private/loopback host {host!r} denied by default"
        for pat in self.deny:
            if _domain_matches(host, pat):
                return False, f"domain {host!r} is on the deny list"
        if self.allow and not any(_domain_matches(host, p) for p in self.allow):
            return False, f"domain {host!r} is not on the allow list"
        return True, "ok"


# ------------------------------------------------------------ rate limits

@dataclass
class RateLimit:
    max_events: int
    window_seconds: float


class RateLimiter:
    """Sliding-window limiter keyed by an arbitrary string (domain,
    domain+class, ...). Injectable clock for tests."""

    def __init__(self, limits: Optional[Mapping[str, RateLimit]] = None,
                 clock: Callable[[], float] = time.monotonic):
        # Keys: an ActionClass value ("read"/"write"/"destructive"),
        # a specific action name, or "*" for the global default.
        self._limits = dict(limits or {
            "*": RateLimit(120, 60.0),
            ActionClass.WRITE.value: RateLimit(30, 60.0),
            ActionClass.DESTRUCTIVE.value: RateLimit(10, 60.0),
        })
        self._clock = clock
        self._events: dict = {}
        self._lock = threading.Lock()

    def _limit_for(self, bucket: str) -> Optional[RateLimit]:
        return self._limits.get(bucket) or self._limits.get("*")

    def check(self, key: str, bucket: str = "*") -> tuple:
        """(allowed, retry_after_seconds). Does not record an event."""
        limit = self._limit_for(bucket)
        if limit is None:
            return True, 0.0
        now = self._clock()
        with self._lock:
            events = [t for t in self._events.get((key, bucket), [])
                      if now - t < limit.window_seconds]
            self._events[(key, bucket)] = events
            if len(events) < limit.max_events:
                return True, 0.0
            retry = limit.window_seconds - (now - events[0]) if events else 0.0
            return False, max(retry, 0.0)

    def acquire(self, key: str, bucket: str = "*") -> tuple:
        """Check and, if allowed, record one event."""
        allowed, retry = self.check(key, bucket)
        if allowed:
            with self._lock:
                self._events.setdefault((key, bucket), []).append(self._clock())
        return allowed, retry

    def reset(self, key: Optional[str] = None) -> None:
        with self._lock:
            if key is None:
                self._events.clear()
            else:
                for k in [k for k in self._events if k[0] == key]:
                    del self._events[k]


# ----------------------------------------------------------------- engine

@dataclass
class Decision:
    allowed: bool
    action: str
    action_class: ActionClass
    requires_approval: bool
    reason: str
    retry_after: float = 0.0

    def to_dict(self) -> dict:
        return {
            "allowed": self.allowed,
            "action": self.action,
            "action_class": self.action_class.value,
            "requires_approval": self.requires_approval,
            "reason": self.reason,
            "retry_after": self.retry_after,
        }


@dataclass
class PolicyEngine:
    domains: DomainPolicy = field(default_factory=DomainPolicy)
    rate_limiter: RateLimiter = field(default_factory=RateLimiter)

    def evaluate(self, action: str, url: str = "",
                 method: Optional[str] = None,
                 record_rate: bool = True) -> Decision:
        """One call the browser core makes before every action.

        Order: domain policy first (a denied domain consumes no rate
        budget), then rate limit. Approval is reported, not enforced
        here — approvals.py owns the queue; the caller must not execute
        a requires_approval action until the queue says approved.
        """
        name = _norm(action)
        cls = classify_action(name, method)
        gate = requires_approval(name, method)
        if url:
            ok, reason = self.domains.check(url)
            if not ok:
                return Decision(False, name, cls, gate, reason)
        host = _host_of(url) if url else "local"
        bucket = cls.value
        if record_rate:
            ok, retry = self.rate_limiter.acquire(host, bucket)
        else:
            ok, retry = self.rate_limiter.check(host, bucket)
        if not ok:
            return Decision(False, name, cls, gate,
                            f"rate limit exceeded for {host!r} ({bucket})",
                            retry_after=retry)
        return Decision(True, name, cls, gate,
                        "approval required" if gate else "ok")

    # -- config -------------------------------------------------------
    @classmethod
    def from_config(cls, cfg: Mapping) -> "PolicyEngine":
        cfg = dict(cfg or {})
        domains = DomainPolicy(
            allow=tuple(cfg.get("allow_domains") or ()),
            deny=tuple(cfg.get("deny_domains") or ()),
            allow_private=bool(cfg.get("allow_private_hosts", False)),
        )
        limits = {}
        for bucket, spec in (cfg.get("rate_limits") or {}).items():
            if isinstance(spec, Mapping):
                limits[str(bucket)] = RateLimit(
                    int(spec.get("max_events", 60)),
                    float(spec.get("window_seconds", 60.0)))
        return cls(domains=domains,
                   rate_limiter=RateLimiter(limits or None))

    @classmethod
    def from_file(cls, path) -> "PolicyEngine":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_config(data)


def assert_loopback_bind(host: str) -> str:
    """Refuse any non-loopback bind for agent_pc-served surfaces.

    The existing gateway keeps its own auth and bind behaviour; this
    package adds no listening socket at all in Phase 1, and anything
    added later must stay loopback-only (no port-forwarding).
    """
    h = str(host or "").strip().lower()
    if h in ("127.0.0.1", "localhost", "::1"):
        return h
    raise ValueError(
        f"refusing non-loopback bind {host!r}: agent_pc surfaces are "
        "local-only and must never be port-forwarded")
