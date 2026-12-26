"""agent_pc/workspace.py — the agent computer's dedicated folder.

All agent file access goes through AgentWorkspace. Guarantees:

  * configurable root (constructor arg > HELIOS_AGENT_PC_WORKSPACE env
    > ~/Helios-Ai-Agent-Workspace), created on first use;
  * strict containment: absolute paths, drive letters, "~", NUL and
    ".." escapes are refused, and the fully-resolved target must stay
    inside the fully-resolved root;
  * symlinks anywhere inside the workspace are refused (the root
    itself may be a symlink — it is resolved once at construction —
    but nothing beneath it may redirect access elsewhere);
  * credential/secret-shaped paths are refused for read AND write
    (.env*, *.pem/*.key, id_rsa*, api_keys.json, credentials*, .ssh/,
    cookies/session stores, ...), mirroring the repo .gitignore list;
  * downloads/artifacts are registered in a JSON registry inside the
    workspace and surfaced via list_artifacts()/get_artifact();
  * delete is single-file, non-recursive, and requires approved=True —
    the caller must have cleared it through approvals.py first. This
    module never decides approval itself.

Stdlib only. Windows-safe: reserved device names and trailing
dot/space components are refused on every platform so a workspace
created on Linux cannot contain names that break on Windows.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

ENV_WORKSPACE = "HELIOS_AGENT_PC_WORKSPACE"
REGISTRY_NAME = ".agent_pc_registry.json"
DEFAULT_MAX_READ_BYTES = 10 * 1024 * 1024
DEFAULT_MAX_WRITE_BYTES = 50 * 1024 * 1024

_SECRET_COMPONENT = re.compile(
    r"^(\.env(\..*)?|.*\.env|id_rsa.*|id_ed25519.*|id_ecdsa.*|"
    r".*\.(pem|key|p12|pfx|keystore)|api_keys\.json|"
    r"email_credentials\.json|credentials.*|.*secret.*|"
    r".*_token(\..*)?|ig_session\.json|.*cookies.*|.*session.*\.json|"
    r"spotify-config\.json|\.netrc|\.git-credentials)$",
    re.IGNORECASE)
_SECRET_DIRS = {".ssh", ".aws", ".gnupg", ".git", ".config"}
_WINDOWS_RESERVED = {"con", "prn", "aux", "nul"} | {
    f"{p}{i}" for p in ("com", "lpt") for i in range(1, 10)}


class WorkspaceError(Exception):
    pass


class PathRefused(WorkspaceError, PermissionError):
    pass


def default_workspace_root() -> Path:
    env = os.environ.get(ENV_WORKSPACE, "").strip()
    if env:
        return Path(env).expanduser()
    return Path.home() / "Helios-Ai-Agent-Workspace"


def is_secret_path(parts) -> bool:
    for part in parts:
        low = str(part).lower()
        if low in _SECRET_DIRS or _SECRET_COMPONENT.match(low):
            return True
    return False


class AgentWorkspace:
    def __init__(self, root=None,
                 max_read_bytes: int = DEFAULT_MAX_READ_BYTES,
                 max_write_bytes: int = DEFAULT_MAX_WRITE_BYTES):
        root = Path(root).expanduser() if root else default_workspace_root()
        root.mkdir(parents=True, exist_ok=True)
        # Resolve the root once: a symlinked root is the owner's
        # explicit choice; containment is judged against the real dir.
        self.root = root.resolve()
        self.max_read_bytes = int(max_read_bytes)
        self.max_write_bytes = int(max_write_bytes)
        self._lock = threading.RLock()

    # ---------------------------------------------------------- paths
    def resolve(self, rel: str, allow_root: bool = False) -> Path:
        """Resolve a workspace-relative path or raise PathRefused."""
        text = str(rel or "")
        if "\x00" in text:
            raise PathRefused("NUL byte in path")
        text = text.replace("\\", "/")
        if text != text.strip():
            raise PathRefused(f"path has leading/trailing whitespace: {rel!r}")
        if not text or text == ".":
            if allow_root:
                return self.root
            raise PathRefused("empty path")
        if text.startswith("/") or text.startswith("~") \
                or re.match(r"^[A-Za-z]:", text):
            raise PathRefused(f"absolute paths are refused: {rel!r}")
        parts = []
        for part in text.split("/"):
            if part in ("", "."):
                continue
            if part == "..":
                raise PathRefused(f"path traversal refused: {rel!r}")
            if part != part.rstrip(". ") or not part.strip():
                raise PathRefused(f"invalid path component: {part!r}")
            if part.split(".")[0].lower() in _WINDOWS_RESERVED:
                raise PathRefused(f"reserved device name refused: {part!r}")
            parts.append(part)
        if not parts:
            if allow_root:
                return self.root
            raise PathRefused("empty path")
        if is_secret_path(parts):
            raise PathRefused(f"credential/secret path refused: {rel!r}")
        # No symlink may appear in any existing component beneath root.
        current = self.root
        for part in parts:
            current = current / part
            if current.is_symlink():
                raise PathRefused(f"symlink inside workspace refused: {rel!r}")
        target = (self.root.joinpath(*parts)).resolve()
        if target != self.root and self.root not in target.parents:
            raise PathRefused(f"path escapes workspace: {rel!r}")
        return target

    def _rel(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    # ------------------------------------------------------------ CRUD
    def list_dir(self, rel: str = ".", include_registry: bool = False) -> list:
        target = self.resolve(rel, allow_root=True)
        if not target.is_dir():
            raise WorkspaceError(f"not a directory: {rel!r}")
        entries = []
        for child in sorted(target.iterdir(), key=lambda p: p.name.lower()):
            if child.name == REGISTRY_NAME and not include_registry:
                continue
            if child.is_symlink():
                entries.append({"name": child.name, "kind": "symlink_refused",
                                "path": self._rel(child)})
                continue
            stat = child.stat()
            entries.append({
                "name": child.name,
                "kind": "dir" if child.is_dir() else "file",
                "path": self._rel(child),
                "size": stat.st_size if child.is_file() else None,
                "modified": stat.st_mtime,
            })
        return entries

    def exists(self, rel: str) -> bool:
        try:
            return self.resolve(rel).exists()
        except PathRefused:
            return False

    def read_bytes(self, rel: str) -> bytes:
        target = self.resolve(rel)
        if not target.is_file():
            raise WorkspaceError(f"not a file: {rel!r}")
        if target.stat().st_size > self.max_read_bytes:
            raise WorkspaceError(
                f"file exceeds read cap ({self.max_read_bytes} bytes): {rel!r}")
        return target.read_bytes()

    def read_text(self, rel: str, encoding: str = "utf-8") -> str:
        return self.read_bytes(rel).decode(encoding, errors="replace")

    def write_bytes(self, rel: str, data: bytes) -> dict:
        if len(data) > self.max_write_bytes:
            raise WorkspaceError(
                f"write exceeds cap ({self.max_write_bytes} bytes): {rel!r}")
        target = self.resolve(rel)
        if target == self.root or target.is_dir():
            raise WorkspaceError(f"not a file path: {rel!r}")
        with self._lock:
            target.parent.mkdir(parents=True, exist_ok=True)
            # Re-check after mkdir: a parent created concurrently as a
            # symlink must not redirect the write.
            self.resolve(rel)
            tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
            try:
                tmp.write_bytes(data)
                os.replace(tmp, target)
            finally:
                if tmp.exists():
                    tmp.unlink()
        return {"path": self._rel(target), "size": len(data)}

    def write_text(self, rel: str, text: str, encoding: str = "utf-8") -> dict:
        return self.write_bytes(rel, str(text).encode(encoding))

    def mkdir(self, rel: str) -> dict:
        target = self.resolve(rel)
        target.mkdir(parents=True, exist_ok=True)
        return {"path": self._rel(target), "kind": "dir"}

    def delete(self, rel: str, approved: bool = False) -> dict:
        """Delete one file. approved=True is the caller's assertion
        that approvals.py cleared this exact deletion."""
        if not approved:
            raise PathRefused(
                "delete requires approval (approvals.py) before calling")
        target = self.resolve(rel)
        if target.is_dir() or not target.is_file():
            raise WorkspaceError(f"not a deletable file: {rel!r}")
        with self._lock:
            target.unlink()
            self._registry_remove(self._rel(target))
        return {"path": self._rel(target), "deleted": True}

    # -------------------------------------------------------- registry
    @property
    def _registry_path(self) -> Path:
        return self.root / REGISTRY_NAME

    def _registry_load(self) -> list:
        try:
            data = json.loads(self._registry_path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _registry_save(self, items: list) -> None:
        tmp = self._registry_path.with_name(f"{REGISTRY_NAME}.tmp")
        tmp.write_text(json.dumps(items, indent=2), encoding="utf-8")
        os.replace(tmp, self._registry_path)

    def _registry_remove(self, rel: str) -> None:
        items = [i for i in self._registry_load() if i.get("path") != rel]
        self._registry_save(items)

    def register_artifact(self, rel: str, kind: str = "artifact",
                          source_url: str = "",
                          metadata: Optional[dict] = None) -> dict:
        """Register a download/artifact already inside the workspace.
        source_url is stored with sensitive query params redacted."""
        target = self.resolve(rel)
        if not target.is_file():
            raise WorkspaceError(f"artifact not found in workspace: {rel!r}")
        try:
            from .audit import redact, redact_url
        except ImportError:  # direct-module import (tests, scripts)
            from audit import redact, redact_url  # type: ignore
        entry = {
            "id": uuid.uuid4().hex,
            "path": self._rel(target),
            "kind": str(kind or "artifact"),
            "size": target.stat().st_size,
            "source_url": redact_url(source_url) if source_url else "",
            "metadata": redact(metadata or {}),
            "registered_at": time.time(),
        }
        with self._lock:
            items = [i for i in self._registry_load()
                     if i.get("path") != entry["path"]]
            items.append(entry)
            self._registry_save(items)
        return entry

    def list_artifacts(self, kind: Optional[str] = None) -> list:
        items = self._registry_load()
        if kind:
            items = [i for i in items if i.get("kind") == kind]
        # Annotate liveness; a registered file deleted outside this
        # API shows as missing instead of silently vanishing.
        for item in items:
            item["exists"] = (self.root / item.get("path", "")).is_file()
        return items

    def get_artifact(self, artifact_id: str) -> Optional[dict]:
        for item in self.list_artifacts():
            if item.get("id") == artifact_id:
                return item
        return None
