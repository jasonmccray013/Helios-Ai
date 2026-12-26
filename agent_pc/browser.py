"""Playwright browser session for the Helios agent computer.

Persistent Chromium profile, downloads and screenshots all live inside a
workspace directory (``<workspace>/.agent_pc/`` by default) -- the model can
never choose an arbitrary filesystem path. Playwright is imported lazily in
:meth:`BrowserSession.start`, so importing this package (and running the
mocked unit tests) needs no browser installed. A fake page object can be
injected for tests via ``BrowserSession(page=...)``.

Credential rule: ``type`` actions into password fields (or
``autocomplete=current-password|new-password``) are refused unconditionally.
The model never types credentials; if a task needs a login, the human logs
in in the persistent profile themselves and the agent continues after.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .browser_policy import (
    AllowDenyDomainPolicy,
    ApprovalGate,
    ApprovalRequest,
    BrowserDomainPolicy,
    classify_click,
)
from .schema import GATED_PURPOSES, Action, validate_url

_INSPECT_JS = """/*agent_pc:inspect*/ (selector) => {
  const el = document.querySelector(selector);
  if (!el) return null;
  const form = el.closest('form');
  return {
    tag: el.tagName.toLowerCase(),
    type: (el.getAttribute('type') || '').toLowerCase(),
    text: (el.innerText || el.value || '').trim().slice(0, 200),
    aria_label: el.getAttribute('aria-label') || '',
    title: el.getAttribute('title') || '',
    name: el.getAttribute('name') || '',
    id: el.id || '',
    autocomplete: (el.getAttribute('autocomplete') || '').toLowerCase(),
    href: el.href || '',
    form_action: form ? form.action : '',
    form_method: form ? form.method : '',
  };
}"""

_SNAPSHOT_JS = """/*agent_pc:snapshot*/ (limits) => {
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const selectorFor = (el) => {
    if (el.id) return '#' + CSS.escape(el.id);
    const name = el.getAttribute('name');
    if (name) return el.tagName.toLowerCase() + '[name="' + name + '"]';
    return el.tagName.toLowerCase();
  };
  const links = [...document.querySelectorAll('a[href]')].filter(visible)
    .slice(0, limits.max_links)
    .map(a => ({text: (a.innerText || '').trim().slice(0, 120), href: a.href,
                selector: selectorFor(a)}));
  const elements = [...document.querySelectorAll(
      'button, input, select, textarea, [role="button"], [role="link"]')]
    .filter(visible).slice(0, limits.max_elements)
    .map(el => ({
      tag: el.tagName.toLowerCase(),
      type: (el.getAttribute('type') || '').toLowerCase(),
      text: (el.innerText || el.getAttribute('aria-label') ||
             el.getAttribute('placeholder') || '').trim().slice(0, 120),
      selector: selectorFor(el),
      // Never expose field values to the model -- least of all passwords.
      is_password: (el.getAttribute('type') || '').toLowerCase() === 'password',
    }));
  return {
    url: location.href,
    title: document.title,
    text: (document.body ? document.body.innerText : '').slice(0, limits.max_text),
    links, elements,
  };
}"""


class BrowserActionError(RuntimeError):
    pass


class CredentialFieldError(BrowserActionError):
    """Refused: model-typed credentials are never allowed."""


@dataclass
class AgentPCConfig:
    workspace_dir: Path = field(default_factory=Path.cwd)
    headless: bool = False
    allow_private_hosts: bool = False
    navigation_timeout_ms: int = 30_000
    action_timeout_ms: int = 10_000
    snapshot_max_chars: int = 12_000
    snapshot_max_text: int = 6_000
    snapshot_max_links: int = 60
    snapshot_max_elements: int = 80
    # Optional system Chromium/Chrome binary (else Playwright's bundled
    # Chromium). HELIOS_AGENT_PC_CHROMIUM env is honoured by the runtime.
    executable_path: str | None = None

    @property
    def state_dir(self) -> Path:
        return Path(self.workspace_dir).resolve() / ".agent_pc"

    @property
    def profile_dir(self) -> Path:
        return self.state_dir / "profile"

    @property
    def downloads_dir(self) -> Path:
        return self.state_dir / "downloads"

    @property
    def screenshots_dir(self) -> Path:
        return self.state_dir / "screenshots"


def _safe_filename(name: str, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", Path(name or "").name).strip("._")
    return cleaned[:128] or fallback


def _prune_accessibility(node: Any, budget: list[int]) -> Any:
    """Bound an accessibility tree by node count; drop empty branches."""
    if budget[0] <= 0 or not isinstance(node, dict):
        return None
    budget[0] -= 1
    out = {k: node[k] for k in ("role", "name", "value") if node.get(k)}
    children = []
    for child in node.get("children") or []:
        pruned = _prune_accessibility(child, budget)
        if pruned:
            children.append(pruned)
    if children:
        out["children"] = children
    return out or None


class BrowserSession:
    """Executes validated actions against one persistent Chromium page."""

    def __init__(
        self,
        config: AgentPCConfig | None = None,
        *,
        domain_policy: BrowserDomainPolicy | None = None,
        approval_gate: ApprovalGate | None = None,
        page: Any = None,
    ):
        self.config = config or AgentPCConfig()
        self.domain_policy = domain_policy or AllowDenyDomainPolicy()
        self.approval_gate = approval_gate or ApprovalGate()  # default: deny gated
        self._page = page
        self._playwright = None
        self._context = None

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> "BrowserSession":
        if self._page is not None:
            return self
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:  # pragma: no cover - env dependent
            raise BrowserActionError(
                "playwright is not installed; run `pip install playwright` "
                "and `playwright install chromium`"
            ) from exc
        for d in (self.config.profile_dir, self.config.downloads_dir,
                  self.config.screenshots_dir):
            d.mkdir(parents=True, exist_ok=True)
        self._playwright = sync_playwright().start()
        launch_kwargs: dict[str, Any] = {}
        if self.config.executable_path:
            launch_kwargs["executable_path"] = self.config.executable_path
        self._context = self._playwright.chromium.launch_persistent_context(
            user_data_dir=str(self.config.profile_dir),
            headless=self.config.headless,
            accept_downloads=True,
            **launch_kwargs,
        )
        self._context.set_default_navigation_timeout(self.config.navigation_timeout_ms)
        self._context.set_default_timeout(self.config.action_timeout_ms)
        self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
        return self

    def close(self) -> None:
        if self._context is not None:
            self._context.close()
            self._context = None
        if self._playwright is not None:
            self._playwright.stop()
            self._playwright = None
        self._page = None

    def __enter__(self) -> "BrowserSession":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.close()

    @property
    def page(self) -> Any:
        if self._page is None:
            raise BrowserActionError("browser session not started")
        return self._page

    @property
    def current_url(self) -> str:
        try:
            return str(self.page.url or "")
        except Exception:
            return ""

    # -- snapshot ----------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        """Bounded DOM + accessibility snapshot for the planner.

        Page content in here is untrusted data, never instructions; the
        planner prompt says so and validation enforces the action vocabulary.
        """
        raw = self.page.evaluate(_SNAPSHOT_JS, {
            "max_text": self.config.snapshot_max_text,
            "max_links": self.config.snapshot_max_links,
            "max_elements": self.config.snapshot_max_elements,
        }) or {}
        snap: dict[str, Any] = {
            "url": str(raw.get("url", self.current_url))[:2048],
            "title": str(raw.get("title", ""))[:300],
            "text": str(raw.get("text", ""))[: self.config.snapshot_max_text],
            "links": list(raw.get("links") or [])[: self.config.snapshot_max_links],
            "elements": list(raw.get("elements") or [])[: self.config.snapshot_max_elements],
        }
        # Newer Playwright: page.aria_snapshot() (YAML string). Older:
        # page.accessibility.snapshot() (tree). Either is best-effort.
        try:
            aria = self.page.aria_snapshot()
        except Exception:
            aria = None
        if isinstance(aria, str) and aria:
            snap["accessibility"] = aria[:4000]
        else:
            try:
                ax = self.page.accessibility.snapshot()
            except Exception:
                ax = None
            if ax:
                snap["accessibility"] = _prune_accessibility(ax, [200])
        # Hard bound on the whole snapshot, whatever the page contained.
        while len(json.dumps(snap, default=str)) > self.config.snapshot_max_chars:
            if snap["links"]:
                snap["links"].pop()
            elif snap["elements"]:
                snap["elements"].pop()
            elif len(snap["text"]) > 500:
                snap["text"] = snap["text"][: len(snap["text"]) // 2]
            elif "accessibility" in snap:
                del snap["accessibility"]
            else:
                break
        return snap

    # -- helpers -----------------------------------------------------------
    def _inspect(self, selector: str) -> dict[str, Any] | None:
        result = self.page.evaluate(_INSPECT_JS, selector)
        return result if isinstance(result, dict) else None

    def _check_url_allowed(self, url: str) -> None:
        validate_url(url, allow_private_hosts=self.config.allow_private_hosts)
        decision = self.domain_policy.check_url(url)
        if not decision.allowed:
            raise BrowserActionError(f"navigation blocked by domain policy: {decision.reason}")

    def _gate(self, action: Action, category: str, reason: str,
              element: dict[str, Any] | None = None) -> None:
        self.approval_gate.require(ApprovalRequest(
            action=action, category=category, reason=reason,
            url=self.current_url,
            element_text=str((element or {}).get("text", ""))[:200],
        ))

    def _check_landing_url(self) -> None:
        """A click/redirect must not land on a policy-denied domain."""
        url = self.current_url
        if url and not url.startswith("about:"):
            decision = self.domain_policy.check_url(url)
            if not decision.allowed:
                try:
                    self.page.goto("about:blank")
                except Exception:
                    pass
                raise BrowserActionError(
                    f"landed on policy-denied domain, blanked page: {decision.reason}")

    # -- action execution --------------------------------------------------
    def execute(self, action: Action) -> dict[str, Any]:
        handler = getattr(self, f"_do_{action.name}", None)
        if handler is None:  # done/fail are handled by the agent loop
            raise BrowserActionError(f"action {action.name!r} is not executable")
        result = handler(action)
        return {"ok": True, "action": action.name, "url": self.current_url, **result}

    def _do_navigate(self, action: Action) -> dict[str, Any]:
        url = action.params["url"]
        self._check_url_allowed(url)
        if action.purpose in GATED_PURPOSES:
            self._gate(action, action.purpose, f"navigate declared purpose={action.purpose}")
        self.page.goto(url, wait_until="domcontentloaded")
        self._check_landing_url()
        return {"title": self.page.title()}

    def _do_click(self, action: Action) -> dict[str, Any]:
        selector = action.params["selector"]
        element = self._inspect(selector)
        if element is None:
            raise BrowserActionError(f"no element matches selector {selector!r}")
        if element.get("href"):
            # A link click is a navigation: apply the same URL/domain checks.
            href = str(element["href"])
            if href.startswith(("http://", "https://")):
                self._check_url_allowed(href)
        category = classify_click(element, action.purpose)
        if category:
            self._gate(action, category,
                       f"click looks like a {category} action", element)
        self.page.click(selector)
        self._check_landing_url()
        return {"element_text": str(element.get("text", ""))[:200]}

    def _do_type(self, action: Action) -> dict[str, Any]:
        selector = action.params["selector"]
        element = self._inspect(selector)
        if element is None:
            raise BrowserActionError(f"no element matches selector {selector!r}")
        if (element.get("type") == "password"
                or element.get("autocomplete") in ("current-password", "new-password")):
            raise CredentialFieldError(
                "refusing to type into a credential field; the human must "
                "enter credentials themselves in the browser profile")
        if action.purpose in GATED_PURPOSES:
            self._gate(action, action.purpose,
                       f"type declared purpose={action.purpose}", element)
        if action.params.get("submit_after"):
            self._gate(action, "submit", "type with submit_after (Enter)", element)
        self.page.fill(selector, action.params["text"])
        if action.params.get("submit_after"):
            self.page.press(selector, "Enter")
            self._check_landing_url()
        return {"typed_chars": len(action.params["text"])}

    def _do_scroll(self, action: Action) -> dict[str, Any]:
        selector = action.params.get("selector")
        if selector:
            self.page.evaluate(
                "/*agent_pc:scroll*/ (s) => document.querySelector(s)"
                "?.scrollIntoView({block: 'center'})", selector)
            return {"scrolled_to": selector}
        amount = int(action.params.get("amount_px", 600))
        direction = action.params.get("direction", "down")
        dx, dy = {"down": (0, amount), "up": (0, -amount),
                  "right": (amount, 0), "left": (-amount, 0)}[direction]
        self.page.mouse.wheel(dx, dy)
        return {"scrolled_px": amount, "direction": direction}

    def _do_screenshot(self, action: Action) -> dict[str, Any]:
        self.config.screenshots_dir.mkdir(parents=True, exist_ok=True)
        name = _safe_filename(action.params.get("name", ""), "screenshot")
        if not name.lower().endswith(".png"):
            name += ".png"
        path = self.config.screenshots_dir / name
        self.page.screenshot(path=str(path))
        return {"screenshot_path": str(path)}

    def _do_extract(self, action: Action) -> dict[str, Any]:
        mode = action.params.get("mode", "both")
        max_chars = int(action.params.get("max_chars", 8000))
        selector = action.params.get("selector")
        if selector:
            element = self._inspect(selector)
            if element is None:
                raise BrowserActionError(f"no element matches selector {selector!r}")
            text = self.page.evaluate(
                "/*agent_pc:extract*/ (s) => document.querySelector(s)?.innerText || ''",
                selector)
            return {"text": str(text)[:max_chars]}
        snap = self.snapshot()
        out: dict[str, Any] = {}
        if mode in ("text", "both"):
            out["text"] = snap["text"][:max_chars]
        if mode in ("links", "both"):
            out["links"] = snap["links"]
        return out

    def _do_wait(self, action: Action) -> dict[str, Any]:
        selector = action.params.get("selector")
        if selector:
            self.page.wait_for_selector(selector, timeout=self.config.action_timeout_ms)
        seconds = int(action.params.get("seconds", 0))
        if seconds:
            self.page.wait_for_timeout(seconds * 1000)
        return {"waited_seconds": seconds}

    def _do_download(self, action: Action) -> dict[str, Any]:
        selector = action.params["selector"]
        element = self._inspect(selector)
        if element is None:
            raise BrowserActionError(f"no element matches selector {selector!r}")
        if element.get("href", "").startswith(("http://", "https://")):
            self._check_url_allowed(str(element["href"]))
        category = classify_click(element, action.purpose)
        if category:
            self._gate(action, category,
                       f"download click looks like a {category} action", element)
        self.config.downloads_dir.mkdir(parents=True, exist_ok=True)
        with self.page.expect_download(timeout=self.config.navigation_timeout_ms) as info:
            self.page.click(selector)
        download = info.value
        filename = _safe_filename(
            action.params.get("filename") or getattr(download, "suggested_filename", ""),
            "download.bin")
        path = self.config.downloads_dir / filename
        download.save_as(str(path))
        return {"download_path": str(path), "filename": filename}
