"""agent_pc/sandbox.py — Phase 2 sandboxed workspace computer.

Helios's own machine for shell/code work, separate from the host as far
as the chosen backend actually allows. Honest isolation levels:

  * ``docker`` — a real container: only the agent workspace is mounted
    (at ``/workspace``), all Linux capabilities dropped, no-new-privileges,
    read-only root filesystem with a tmpfs ``/tmp``, CPU/memory/PID limits.
    This is the only backend that is a genuine sandbox boundary.
  * ``wsl`` — a WSL2 distro on Windows. Process/filesystem separation
    from Windows is partial: WSL can reach Windows drives via ``/mnt/c``
    unless the distro is configured otherwise, so this is *weaker* than
    Docker and is labelled as such everywhere it surfaces.
  * ``local`` — restricted subprocess on the host, same user. Command
    classification, scrubbed environment, workspace cwd and (on POSIX)
    rlimits reduce accidents; they do NOT isolate. A command that tries
    hard enough can touch the host. Labelled ``isolation="none"``.

Backend selection: explicit config wins; ``auto`` prefers Docker, then
WSL, then local. Detection never fabricates availability — a backend
is only reported usable after its CLI answers.

Command tiers (classify_command):
  * read        — runs automatically (ls/cat/grep/python -c read-only-ish…)
  * write       — gated behind approval (mkdir/cp/mv/touch/redirects…)
  * install     — gated behind approval (pip/apt/npm install…)
  * destructive — gated behind approval (rm/chmod/kill…)
  * denied      — never runs (rm -rf /, mkfs, dd to a device, fork
                  bombs, pipe-to-shell, credential paths, host mounts)

Approval comes from a caller-supplied approver callback (dashboard /
HUD queue). No approver = gated commands are denied. There is no
model-supplied "approved" flag that bypasses this: ``approved=True``
is only honoured when the *caller* (trusted code, e.g. the dashboard
decide endpoint after a human tap) passes it.

Secrets: injected by NAME only. For Docker, ``-e NAME`` lets the docker
CLI read the value from its own environment — the value never appears
in argv, audit, terminal log or results. For WSL/local the value is
placed in the child environment dict by a trusted CredentialStore
inject callback, likewise never logged.

Network policy: ``off`` (Docker: --network none; other backends:
network commands denied), ``allowlist`` (default; known network tools
may only address allowlisted domains — enforced at command level, NOT
packet level, and labelled so), ``open`` (no domain restriction;
still audited). Docker allowlist mode uses the default bridge because
Docker has no native per-domain egress filter; the command-level check
is the enforcement, which a determined process inside the container
could bypass — stated in status output, not hidden.

Snapshots: workspace tarball (+ Docker image commit when on Docker).
Rollback restores the workspace tarball (and recreates the container
from the committed image on Docker). Snapshot/rollback are gated
actions at the dashboard layer; the manager audits both.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from .audit import AuditLog, redact_text
from .workspace import AgentWorkspace, default_workspace_root, is_secret_path

MAX_OUTPUT_BYTES = 256 * 1024
DEFAULT_IMAGE = "python:3.12-slim"
CONTAINER_NAME = "helios-agent-sandbox"
SNAPSHOT_IMAGE_PREFIX = "helios-agent-sandbox-snap"


class SandboxError(Exception):
    pass


class CommandDenied(SandboxError, PermissionError):
    pass


class ApprovalRequired(SandboxError, PermissionError):
    pass


class BackendUnavailable(SandboxError):
    pass


class Tier(str, Enum):
    READ = "read"
    WRITE = "write"
    INSTALL = "install"
    DESTRUCTIVE = "destructive"
    DENIED = "denied"


ISOLATION = {
    "docker": "container",
    "wsl": "partial (WSL2; Windows drives reachable via /mnt unless distro-configured)",
    "local": "none (restricted host subprocess, same user — not a sandbox boundary)",
}

_READ_CMDS = {
    "ls", "cat", "head", "tail", "grep", "egrep", "fgrep", "rg", "find",
    "pwd", "echo", "printf", "wc", "du", "df", "stat", "file", "which",
    "whoami", "id", "date", "env", "printenv", "uname", "hostname",
    "ps", "tree", "diff", "sort", "uniq", "cut", "tr", "jq", "sed",
    "awk", "less", "more", "true", "false", "test", "[", "basename",
    "dirname", "realpath", "readlink", "md5sum", "sha256sum", "xxd",
    "od", "strings", "git",  # git subcommands filtered below
}
_WRITE_CMDS = {
    "mkdir", "touch", "cp", "mv", "ln", "tee", "tar", "zip", "unzip",
    "gzip", "gunzip", "patch", "install", "dd", "truncate", "split",
}
_INSTALL_PATTERNS = (
    re.compile(r"\b(pip3?|python3?\s+-m\s+pip)\s+install\b"),
    re.compile(r"\b(apt|apt-get|apk|dnf|yum|pacman|brew)\s+(install|add|update|upgrade)\b"),
    re.compile(r"\b(npm|yarn|pnpm)\s+(install|add|i)\b"),
    re.compile(r"\b(cargo|gem|go)\s+install\b"),
    re.compile(r"\bconda\s+install\b"),
)
_DESTRUCTIVE_CMDS = {"rm", "rmdir", "chmod", "chown", "kill", "killall", "pkill", "shred"}
_DENIED_PATTERNS = (
    (re.compile(r"\brm\s+(-[a-zA-Z]*\s+)*(/|/\*|~|\$HOME)(\s|$)"), "recursive delete of root/home"),
    (re.compile(r"\bmkfs\b|\bfdisk\b|\bparted\b"), "filesystem formatting"),
    (re.compile(r"\bdd\b[^|]*\bof=/dev/"), "raw device write"),
    (re.compile(r":\(\)\s*\{.*\|.*&\s*\}\s*;"), "fork bomb"),
    (re.compile(r"\b(curl|wget)\b[^|]*\|\s*(sudo\s+)?(sh|bash|zsh|python3?)\b"), "pipe remote code to shell"),
    (re.compile(r"\b(shutdown|reboot|halt|poweroff|init\s+0|init\s+6)\b"), "host power control"),
    (re.compile(r"\bsudo\b"), "privilege escalation"),
    (re.compile(r"(^|\s)/mnt/[a-zA-Z](/|\s|$)"), "host drive access via /mnt"),
    (re.compile(r"\b(docker|podman|kubectl)\b"), "container control from inside sandbox"),
    (re.compile(r">\s*/dev/(sd|nvme|hd|disk)"), "raw device write"),
    (re.compile(r"\bchmod\s+(-[a-zA-Z]+\s+)*777\s+/"), "world-writable root"),
)
_NETWORK_CMDS = {"curl", "wget", "ping", "nc", "netcat", "ssh", "scp", "sftp",
                 "ftp", "telnet", "dig", "nslookup", "host"}
_GIT_READ = {"status", "log", "diff", "show", "branch", "remote", "rev-parse", "ls-files"}
_GIT_WRITE = {"add", "commit", "checkout", "switch", "stash", "merge", "rebase", "tag"}
_GIT_NETWORK = {"clone", "fetch", "pull", "push"}
_SHELL_META = re.compile(r"[;|&`$><\n]|\$\(")


@dataclass
class SandboxConfig:
    backend: str = "auto"            # auto | docker | wsl | local
    image: str = DEFAULT_IMAGE
    wsl_distro: str = ""             # empty = default distro
    cpus: float = 2.0
    memory_mb: int = 2048
    pids_limit: int = 256
    timeout_s: float = 120.0
    network: str = "allowlist"       # off | allowlist | open
    allow_domains: tuple = ("pypi.org", "files.pythonhosted.org",
                            "registry.npmjs.org", "github.com",
                            "raw.githubusercontent.com", "objects.githubusercontent.com")
    env_names: tuple = ()            # secret names injectable by name
    workspace_root: Optional[str] = None

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "SandboxConfig":
        env = os.environ if environ is None else environ
        cfg = cls()
        if env.get("HELIOS_SANDBOX_BACKEND"):
            cfg.backend = env["HELIOS_SANDBOX_BACKEND"].strip().lower()
        if env.get("HELIOS_SANDBOX_IMAGE"):
            cfg.image = env["HELIOS_SANDBOX_IMAGE"].strip()
        if env.get("HELIOS_SANDBOX_NETWORK"):
            cfg.network = env["HELIOS_SANDBOX_NETWORK"].strip().lower()
        if env.get("HELIOS_SANDBOX_ALLOW_DOMAINS"):
            cfg.allow_domains = tuple(
                d.strip().lower() for d in
                env["HELIOS_SANDBOX_ALLOW_DOMAINS"].split(",") if d.strip())
        return cfg

    @classmethod
    def from_file(cls, path) -> "SandboxConfig":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        cfg = cls()
        for key in ("backend", "image", "wsl_distro", "network"):
            if data.get(key):
                setattr(cfg, key, str(data[key]))
        for key in ("cpus", "memory_mb", "pids_limit", "timeout_s"):
            if data.get(key) is not None:
                setattr(cfg, key, type(getattr(cfg, key))(data[key]))
        if data.get("allow_domains") is not None:
            cfg.allow_domains = tuple(str(d).lower() for d in data["allow_domains"])
        if data.get("env_names") is not None:
            cfg.env_names = tuple(str(n) for n in data["env_names"])
        return cfg

    def validate(self) -> None:
        if self.backend not in ("auto", "docker", "wsl", "local"):
            raise SandboxError(f"unknown sandbox backend {self.backend!r}")
        if self.network not in ("off", "allowlist", "open"):
            raise SandboxError(f"unknown network policy {self.network!r}")
        if not (0 < self.cpus <= 16 and 128 <= self.memory_mb <= 65536):
            raise SandboxError("resource limits out of range")
        if not (1 <= self.timeout_s <= 3600):
            raise SandboxError("timeout out of range")


def _first_token(command: str) -> str:
    try:
        parts = shlex.split(command)
    except ValueError:
        return ""
    for part in parts:
        if "=" in part and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", part):
            continue  # leading VAR=value assignments
        return Path(part).name.lower()
    return ""


def _domains_in(command: str) -> list:
    return [m.group(1).lower() for m in
            re.finditer(r"https?://([A-Za-z0-9.\-]+)", command)]


def classify_command(command: str, *, network: str = "allowlist",
                     allow_domains: Sequence[str] = ()) -> tuple:
    """Return (Tier, reason). Fail closed: unknown = write (gated)."""
    text = str(command or "").strip()
    if not text:
        return Tier.DENIED, "empty command"
    for pattern, reason in _DENIED_PATTERNS:
        if pattern.search(text):
            return Tier.DENIED, reason
    # Credential-shaped paths anywhere in the command are refused.
    for token in re.split(r"[\s;|&]+", text):
        clean = token.strip("'\"")
        # key=value tokens are assignments, not paths (values are
        # redacted in audit/output); only path-like values are checked.
        if "=" in clean and "/" not in clean.split("=", 1)[1]:
            continue
        if clean and is_secret_path(Path(clean).parts):
            return Tier.DENIED, f"credential path refused: {clean}"
    for pattern in _INSTALL_PATTERNS:
        if pattern.search(text):
            tier, reason = Tier.INSTALL, "package installation"
            break
    else:
        tier = reason = None
    first = _first_token(text)
    if tier is None:
        if first in _DESTRUCTIVE_CMDS:
            tier, reason = Tier.DESTRUCTIVE, f"{first} can destroy data"
        elif first == "git":
            parts = shlex.split(text)
            sub = parts[1].lower() if len(parts) > 1 else ""
            if sub in _GIT_READ:
                tier, reason = Tier.READ, "git read"
            elif sub in _GIT_NETWORK:
                tier, reason = Tier.WRITE, "git network operation"
            elif sub in _GIT_WRITE:
                tier, reason = Tier.WRITE, "git write"
            else:
                tier, reason = Tier.WRITE, "git (unclassified subcommand)"
        elif first in ("python", "python3", "node", "ruby", "perl"):
            # Arbitrary code: gated as write. Crucible tests pass through
            # the trusted internal path, not this classifier.
            tier, reason = Tier.WRITE, "arbitrary code execution"
        elif first in _WRITE_CMDS:
            tier, reason = Tier.WRITE, f"{first} writes files"
        elif first in _NETWORK_CMDS:
            tier, reason = Tier.WRITE, "network access"
        elif first in _READ_CMDS:
            tier, reason = Tier.READ, "read-only command"
        else:
            tier, reason = Tier.WRITE, f"unclassified command {first!r} (fail closed)"
    # Shell composition escalates read -> write (a pipeline can hide writes).
    if tier is Tier.READ and _SHELL_META.search(text):
        tier, reason = Tier.WRITE, "shell composition (pipeline/redirect/substitution)"
    # Network policy.
    uses_network = first in _NETWORK_CMDS or tier is Tier.INSTALL or \
        (first == "git" and len(shlex.split(text)) > 1
         and shlex.split(text)[1].lower() in _GIT_NETWORK)
    if uses_network:
        if network == "off":
            return Tier.DENIED, "network policy is off"
        if network == "allowlist":
            for domain in _domains_in(text):
                if not any(domain == d or domain.endswith("." + d)
                           for d in allow_domains):
                    return Tier.DENIED, f"domain not allowlisted: {domain}"
    return tier, reason


@dataclass
class ExecResult:
    command: str
    tier: str
    backend: str
    exit_code: Optional[int]
    stdout: str
    stderr: str
    duration_s: float
    timed_out: bool = False
    truncated: bool = False
    artifacts: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "command": redact_text(self.command), "tier": self.tier,
            "backend": self.backend, "exit_code": self.exit_code,
            "stdout": self.stdout, "stderr": self.stderr,
            "duration_s": round(self.duration_s, 3),
            "timed_out": self.timed_out, "truncated": self.truncated,
            "artifacts": self.artifacts,
        }


def _bound(text: str) -> tuple:
    raw = str(text or "")
    if len(raw.encode("utf-8", "replace")) <= MAX_OUTPUT_BYTES:
        return redact_text(raw), False
    clipped = raw.encode("utf-8", "replace")[:MAX_OUTPUT_BYTES].decode("utf-8", "replace")
    return redact_text(clipped) + "\n[output truncated]", True


# A runner executes argv and returns (exit_code, stdout, stderr).
# Tests inject fakes; production uses subprocess with a timeout.
Runner = Callable[..., tuple]


def _subprocess_runner(argv, *, timeout, env=None, cwd=None, input_text=None):
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              timeout=timeout, env=env, cwd=cwd,
                              input=input_text)
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode() if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode() if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return None, out, err + "\n[timed out]"
    except FileNotFoundError as exc:
        raise BackendUnavailable(str(exc)) from exc


class SandboxManager:
    """Lifecycle + execution for one sandbox computer."""

    def __init__(self, config: Optional[SandboxConfig] = None, *,
                 workspace: Optional[AgentWorkspace] = None,
                 audit: Optional[AuditLog] = None,
                 approver: Optional[Callable[[str, str, str], bool]] = None,
                 credential_store=None,
                 runner: Optional[Runner] = None,
                 environ: Optional[Mapping[str, str]] = None):
        self.config = config or SandboxConfig.from_env(environ)
        self.config.validate()
        self.workspace = workspace or AgentWorkspace(
            self.config.workspace_root or default_workspace_root())
        self.state_dir = self.workspace.root / ".agent_pc"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.audit = audit or AuditLog(self.state_dir / "audit.jsonl")
        self._approver = approver
        self._credentials = credential_store
        self._runner = runner or _subprocess_runner
        self._environ = os.environ if environ is None else environ
        self._lock = threading.RLock()
        self._backend: Optional[str] = None
        self._state = "stopped"      # stopped|running|error
        self._image_override: Optional[str] = None
        self._terminal: list = []
        self._load_state()

    # ------------------------------------------------------------ state
    def _state_path(self) -> Path:
        return self.state_dir / "sandbox_state.json"

    def _load_state(self) -> None:
        try:
            data = json.loads(self._state_path().read_text(encoding="utf-8"))
            self._backend = data.get("backend")
            self._state = data.get("state", "stopped")
            self._image_override = data.get("image_override")
        except Exception:
            pass

    def _save_state(self) -> None:
        tmp = self._state_path().with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "backend": self._backend, "state": self._state,
            "image_override": self._image_override,
        }), encoding="utf-8")
        tmp.replace(self._state_path())

    # -------------------------------------------------------- detection
    def detect(self) -> dict:
        """Probe backends. Only a CLI that answers counts as available."""
        found = {"docker": False, "wsl": False, "local": True}
        detail = {}
        if shutil.which("docker"):
            try:
                code, out, err = self._runner(
                    ["docker", "info", "--format", "{{.ServerVersion}}"],
                    timeout=15)
                found["docker"] = code == 0
                detail["docker"] = (out or err).strip()[:200]
            except Exception as exc:
                detail["docker"] = str(exc)[:200]
        if sys.platform.startswith("win") and shutil.which("wsl"):
            try:
                code, out, err = self._runner(["wsl", "--status"], timeout=15)
                found["wsl"] = code == 0
                detail["wsl"] = (out or err).strip()[:200]
            except Exception as exc:
                detail["wsl"] = str(exc)[:200]
        return {"available": found, "detail": detail,
                "isolation": {k: ISOLATION[k] for k in found}}

    def _select_backend(self) -> str:
        wanted = self.config.backend
        if wanted != "auto":
            if wanted == "local":
                return "local"
            if not self.detect()["available"].get(wanted):
                raise BackendUnavailable(
                    f"sandbox backend {wanted!r} configured but not available; "
                    "refusing to silently fall back to a weaker backend")
            return wanted
        available = self.detect()["available"]
        for candidate in ("docker", "wsl", "local"):
            if available.get(candidate):
                return candidate
        return "local"

    # -------------------------------------------------------- lifecycle
    def start(self) -> dict:
        with self._lock:
            if self._state == "running" and self._backend:
                return self.status()
            backend = self._select_backend()
            self._backend = backend
            if backend == "docker":
                self._docker_start()
            elif backend == "wsl":
                code, out, err = self._runner(
                    self._wsl_argv("echo helios-sandbox-ready"), timeout=60)
                if code != 0:
                    self._state = "error"
                    self._save_state()
                    raise SandboxError(f"WSL start failed: {(err or out).strip()[:300]}")
            # local: nothing to start; workspace dir is the boundary.
            self._state = "running"
            self._save_state()
            self.audit.record("sandbox:start", "ok", detail={
                "backend": backend, "isolation": ISOLATION[backend],
                "network": self.config.network,
                "network_enforcement": self._network_enforcement(backend)})
            return self.status()

    def _network_enforcement(self, backend: str) -> str:
        if self.config.network == "off" and backend == "docker":
            return "packet-level (--network none)"
        if self.config.network == "allowlist":
            return "command-level domain check only (not packet-level)"
        if self.config.network == "off":
            return "command-level denial of network tools"
        return "none (open)"

    def _docker_start(self) -> None:
        # Remove any stale container with our name first.
        self._runner(["docker", "rm", "-f", CONTAINER_NAME], timeout=30)
        image = self._image_override or self.config.image
        argv = [
            "docker", "run", "-d", "--name", CONTAINER_NAME,
            "--cpus", str(self.config.cpus),
            "--memory", f"{self.config.memory_mb}m",
            "--pids-limit", str(self.config.pids_limit),
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--read-only", "--tmpfs", "/tmp:rw,size=256m",
            "--network", "none" if self.config.network == "off" else "bridge",
            "-v", f"{self.workspace.root}:/workspace",
            "-w", "/workspace",
            "--label", "helios.agent_pc=sandbox",
            image, "sleep", "infinity",
        ]
        code, out, err = self._runner(argv, timeout=300)
        if code != 0:
            self._state = "error"
            self._save_state()
            raise SandboxError(
                f"docker start failed: {(err or out).strip()[:400]}")

    def stop(self, *, kill: bool = False) -> dict:
        with self._lock:
            if self._backend == "docker":
                verb = "kill" if kill else "stop"
                self._runner(["docker", verb, CONTAINER_NAME], timeout=60)
                self._runner(["docker", "rm", "-f", CONTAINER_NAME], timeout=60)
            elif self._backend == "wsl" and kill:
                # Terminating the whole distro is destructive to anything
                # else in it; only on explicit kill.
                argv = ["wsl", "--terminate"]
                if self.config.wsl_distro:
                    argv.append(self.config.wsl_distro)
                self._runner(argv, timeout=60)
            self._state = "stopped"
            self._save_state()
            self.audit.record("sandbox:kill" if kill else "sandbox:stop", "ok",
                              actor="user", detail={"backend": self._backend})
            return self.status()

    def status(self) -> dict:
        backend = self._backend or (
            self.config.backend if self.config.backend != "auto" else None)
        return {
            "state": self._state,
            "backend": backend,
            "configured_backend": self.config.backend,
            "isolation": ISOLATION.get(backend) if backend else None,
            "network": self.config.network,
            "network_enforcement": self._network_enforcement(backend or "local"),
            "image": self._image_override or self.config.image,
            "limits": {"cpus": self.config.cpus,
                       "memory_mb": self.config.memory_mb,
                       "pids_limit": self.config.pids_limit,
                       "timeout_s": self.config.timeout_s},
            "workspace": str(self.workspace.root),
            "env_names": list(self.config.env_names),
        }

    # ------------------------------------------------------------- exec
    def _wsl_argv(self, command: str) -> list:
        argv = ["wsl"]
        if self.config.wsl_distro:
            argv += ["-d", self.config.wsl_distro]
        argv += ["--", "bash", "-lc", command]
        return argv

    def _secret_env(self, names: Sequence[str]) -> dict:
        """Resolve secret values by name via trusted store/env.

        Values go only into the child environment dict; callers must
        never log the returned dict."""
        env = {}
        for name in names:
            if name not in self.config.env_names:
                raise CommandDenied(
                    f"secret {name!r} is not in the sandbox env allowlist")
            value = None
            if self._credentials is not None:
                try:
                    value = self._credentials.inject(name, lambda v: v)
                except Exception:
                    value = None
            if value is None:
                value = self._environ.get(name)
            if value is None:
                raise SandboxError(f"secret {name!r} is not configured")
            env[name] = value
        return env

    def exec(self, command: str, *, timeout_s: Optional[float] = None,
             env_names: Sequence[str] = (), approved: bool = False,
             actor: str = "agent", trusted_internal: bool = False) -> ExecResult:
        """Run one command under tier policy. Gated tiers need approval.

        ``trusted_internal`` is for Helios's own code paths (Crucible
        harness) — it skips tier classification but NOT denied-pattern
        checks, audit, timeouts or output bounds. Model-generated
        commands must never set it."""
        with self._lock:
            if self._state != "running":
                self.start()
            backend = self._backend or "local"
            tier, reason = classify_command(
                command, network=self.config.network,
                allow_domains=self.config.allow_domains)
            if tier is Tier.DENIED:
                self.audit.record("sandbox:exec", "denied", actor=actor,
                                  detail={"command": redact_text(command),
                                          "reason": reason})
                raise CommandDenied(f"command denied: {reason}")
            if tier is not Tier.READ and not trusted_internal and not approved:
                granted = False
                if self._approver is not None:
                    try:
                        granted = bool(self._approver(
                            redact_text(command), tier.value, reason))
                    except Exception:
                        granted = False
                if not granted:
                    self.audit.record("sandbox:exec", "approval_denied",
                                      actor=actor,
                                      detail={"command": redact_text(command),
                                              "tier": tier.value, "reason": reason})
                    raise ApprovalRequired(
                        f"{tier.value} command requires approval: {reason}")
            timeout = min(float(timeout_s or self.config.timeout_s),
                          self.config.timeout_s)
            before = {a.get("path") for a in self.workspace.list_artifacts()}
            started = time.monotonic()
            code, out, err = self._dispatch(backend, command, timeout, env_names)
            duration = time.monotonic() - started
            stdout, trunc_out = _bound(out)
            stderr, trunc_err = _bound(err)
            artifacts = self._register_new_artifacts(before)
            result = ExecResult(
                command=command, tier=tier.value, backend=backend,
                exit_code=code, stdout=stdout, stderr=stderr,
                duration_s=duration, timed_out=code is None,
                truncated=trunc_out or trunc_err, artifacts=artifacts)
            entry = {"ts": time.time(), **result.to_dict()}
            self._terminal.append(entry)
            self._terminal = self._terminal[-200:]
            self.audit.record(
                "sandbox:exec", "timeout" if code is None else f"exit:{code}",
                actor=actor,
                detail={"command": redact_text(command), "tier": tier.value,
                        "backend": backend, "duration_s": round(duration, 3),
                        "artifacts": artifacts,
                        "env_names": list(env_names)})
            return result

    def _dispatch(self, backend: str, command: str, timeout: float,
                  env_names: Sequence[str]) -> tuple:
        if backend == "docker":
            argv = ["docker", "exec", "-w", "/workspace"]
            for name in env_names:
                if name not in self.config.env_names:
                    raise CommandDenied(
                        f"secret {name!r} is not in the sandbox env allowlist")
                argv += ["-e", name]  # value read by docker CLI from env
            argv += [CONTAINER_NAME, "bash", "-lc", command]
            # The docker CLI needs the secret in ITS environment to pass
            # it through by name; build that env without logging it.
            cli_env = dict(self._environ)
            cli_env.update(self._secret_env(env_names))
            return self._runner(argv, timeout=timeout, env=cli_env)
        if backend == "wsl":
            env = dict(self._environ)
            env.update(self._secret_env(env_names))
            return self._runner(self._wsl_argv(command), timeout=timeout, env=env)
        # local restricted subprocess
        env = {k: self._environ[k] for k in
               ("PATH", "SystemRoot", "TEMP", "TMP", "LANG", "LC_ALL", "HOME")
               if k in self._environ}
        env["HOME"] = str(self.state_dir / "sandbox_home")
        Path(env["HOME"]).mkdir(parents=True, exist_ok=True)
        env.update(self._secret_env(env_names))
        if os.name == "nt":
            argv = ["cmd", "/c", command]
        else:
            argv = ["bash", "-lc", command]
        return self._runner(argv, timeout=timeout, env=env,
                            cwd=str(self.workspace.root))

    def _register_new_artifacts(self, before: set) -> list:
        """Register workspace files created by the command as artifacts."""
        new = []
        try:
            for path in sorted(self.workspace.root.rglob("*")):
                if not path.is_file():
                    continue
                rel = path.relative_to(self.workspace.root).as_posix()
                if rel.startswith(".agent_pc/") or rel in before:
                    continue
                if is_secret_path(Path(rel).parts):
                    continue
                try:
                    self.workspace.register_artifact(rel, kind="sandbox-output")
                    new.append(rel)
                except Exception:
                    pass
        except Exception:
            pass
        return new[:100]

    def terminal_log(self, *, limit: int = 100) -> list:
        return list(self._terminal[-max(1, min(limit, 200)):])

    # -------------------------------------------------------- snapshots
    def _snapshots_dir(self) -> Path:
        path = self.state_dir / "snapshots"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def list_snapshots(self) -> list:
        out = []
        for meta in sorted(self._snapshots_dir().glob("*.json")):
            try:
                out.append(json.loads(meta.read_text(encoding="utf-8")))
            except Exception:
                continue
        return out

    def snapshot(self, label: str = "") -> dict:
        with self._lock:
            snap_id = time.strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:6]
            tar_path = self._snapshots_dir() / f"{snap_id}.tar.gz"
            with tarfile.open(tar_path, "w:gz") as tar:
                for path in sorted(self.workspace.root.rglob("*")):
                    rel = path.relative_to(self.workspace.root)
                    if rel.parts and rel.parts[0] == ".agent_pc":
                        continue
                    if path.is_file() and not path.is_symlink():
                        tar.add(path, arcname=rel.as_posix())
            image = None
            if self._backend == "docker" and self._state == "running":
                image = f"{SNAPSHOT_IMAGE_PREFIX}:{snap_id}"
                code, out, err = self._runner(
                    ["docker", "commit", CONTAINER_NAME, image], timeout=300)
                if code != 0:
                    image = None
                    self.audit.record("sandbox:snapshot", "image_commit_failed",
                                      detail={"snapshot": snap_id,
                                              "error": (err or out).strip()[:300]})
            meta = {"id": snap_id, "label": str(label or "")[:120],
                    "created_at": time.time(), "backend": self._backend,
                    "image": image, "archive": tar_path.name,
                    "size_bytes": tar_path.stat().st_size}
            (self._snapshots_dir() / f"{snap_id}.json").write_text(
                json.dumps(meta), encoding="utf-8")
            self.audit.record("sandbox:snapshot", "ok", actor="user",
                              detail={"snapshot": snap_id, "image": image})
            return meta

    def rollback(self, snap_id: str) -> dict:
        with self._lock:
            meta_path = self._snapshots_dir() / f"{snap_id}.json"
            if not meta_path.is_file():
                raise SandboxError(f"unknown snapshot {snap_id!r}")
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            tar_path = self._snapshots_dir() / meta["archive"]
            # Clear workspace (except .agent_pc state) then extract.
            for path in sorted(self.workspace.root.iterdir()):
                if path.name == ".agent_pc":
                    continue
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink()
            with tarfile.open(tar_path, "r:gz") as tar:
                for member in tar.getmembers():
                    target = (self.workspace.root / member.name).resolve()
                    if not str(target).startswith(str(self.workspace.root.resolve())):
                        raise SandboxError("snapshot archive escapes workspace")
                tar.extractall(self.workspace.root, filter='data')  # members validated above
            if meta.get("image") and self._backend == "docker":
                self._image_override = meta["image"]
                self._state = "stopped"
                self._save_state()
                self.start()
            self.audit.record("sandbox:rollback", "ok", actor="user",
                              detail={"snapshot": snap_id})
            return {"rolled_back_to": snap_id, **self.status()}


_manager: Optional[SandboxManager] = None
_manager_lock = threading.Lock()


def get_sandbox_manager(**kwargs) -> SandboxManager:
    global _manager
    with _manager_lock:
        if _manager is None:
            _manager = SandboxManager(**kwargs)
        return _manager


def set_sandbox_manager(manager: Optional[SandboxManager]) -> None:
    global _manager
    with _manager_lock:
        _manager = manager


def run_sandbox_command(command: str, **kwargs) -> str:
    """Tool entry point (main.py): human-readable, honest result."""
    manager = get_sandbox_manager()
    try:
        result = manager.exec(command, **kwargs)
    except (CommandDenied, ApprovalRequired, BackendUnavailable, SandboxError) as exc:
        return f"Sandbox command not run: {exc}"
    status = manager.status()
    lines = [
        f"[{status['backend']} sandbox, isolation: {status['isolation']}] "
        f"exit={result.exit_code} tier={result.tier} "
        f"({result.duration_s:.1f}s)",
    ]
    if result.stdout.strip():
        lines.append(result.stdout.strip()[:4000])
    if result.stderr.strip():
        lines.append("stderr: " + result.stderr.strip()[:2000])
    if result.artifacts:
        lines.append("New workspace artifacts: " + ", ".join(result.artifacts))
    return "\n".join(lines)
