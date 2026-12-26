"""actions/cmd_control.py -- safe subset of "system commands".

The planner has long advertised a ``cmd_control`` tool ("open files or run
system commands"), but the module never existed, so every planned step
failed on import. This implements only the commands that do not weaken
security, and refuses everything else explicitly -- there is deliberately
no shell here.

Implemented (structured ``action`` preferred; a few narrow natural
language ``task`` phrasings are parsed into the same actions):

- ``open_file``   open a document/media file, optionally in an allowlisted
                  text editor (notepad, notepad++, wordpad, VS Code,
                  TextEdit, gedit, kate). Executables/scripts are never
                  launched; with the default handler only safe document /
                  media extensions open. In a text editor any regular file
                  may be *viewed* (the editor does not execute it).
- ``open_folder`` open a folder in the OS file manager.
- ``open_url``    open an http/https URL (no credentials, no file://).
- ``list_dir``    list a folder under the user's home (bounded, hidden
                  and credential-looking entries filtered out).
- ``disk_usage``  free/used space for a path under home.
- ``system_info`` OS, CPU count, memory, uptime. No environment variables
                  (they can hold secrets), no command lines.
- ``process_list`` process names/PIDs/memory only -- never command lines,
                  which can contain tokens. Read-only; nothing is killed.
- ``ping``        one ICMP ping to a validated hostname/IP, no shell.
- ``dns_lookup``  resolve a hostname.

Explicitly EXCLUDED (refused with EXCLUDED_COMMAND, documented in README):
arbitrary shell / cmd / PowerShell, running executables or scripts,
installing or uninstalling software, deleting/moving/writing files (use
file_controller), killing processes, shutdown/restart/logoff, registry,
services, firewall or network configuration, elevation/admin, and reading
credentials, tokens, or environment variables.

Paths are confined to the user's home directory (plus the current working
directory when it is outside home, e.g. a dev checkout), and credential
locations (.ssh, .aws, .gnupg, *.pem/*.key, .env, api_keys, ...) are
refused even inside home. All subprocesses use argument lists, never
``shell=True``, with timeouts and capped output.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

SAFE_ACTIONS = (
    "open_file",
    "open_folder",
    "open_url",
    "list_dir",
    "disk_usage",
    "system_info",
    "process_list",
    "ping",
    "dns_lookup",
)

EXCLUDED_COMMANDS = {
    "shell": "arbitrary shell/cmd/PowerShell execution",
    "run_program": "running executables or scripts",
    "install": "installing or uninstalling software",
    "delete": "deleting files (use file_controller)",
    "kill_process": "killing processes",
    "shutdown": "shutdown/restart/logoff",
    "registry": "registry, service, firewall, or network configuration",
    "elevate": "elevation/admin execution",
    "read_secrets": "reading credentials, tokens, or environment variables",
}

# Extensions that must never be handed to the OS default handler: opening
# them executes code or installs software.
_EXECUTABLE_EXTENSIONS = {
    ".exe", ".msi", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".jse", ".wsf",
    ".wsh", ".scr", ".com", ".pif", ".hta", ".lnk", ".url", ".jar", ".apk",
    ".dmg", ".pkg", ".deb", ".rpm", ".appimage", ".sh", ".bash", ".zsh",
    ".py", ".pyc", ".dll", ".so", ".dylib", ".reg", ".inf", ".scf", ".gadget",
}

# Extensions safe to open with the default handler (documents/media/data).
_SAFE_OPEN_EXTENSIONS = {
    ".txt", ".md", ".log", ".csv", ".tsv", ".json", ".xml", ".yaml", ".yml",
    ".ini", ".cfg", ".toml", ".pdf", ".doc", ".docx", ".odt", ".rtf",
    ".xls", ".xlsx", ".ods", ".ppt", ".pptx", ".odp",
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".svg", ".ico",
    ".mp3", ".wav", ".ogg", ".flac", ".m4a", ".mp4", ".mkv", ".avi",
    ".mov", ".webm", ".zip", ".7z", ".rar", ".tar", ".gz",
    ".html", ".htm",
}

# Allowlisted editors: name -> candidate executables per platform.
_EDITORS: dict[str, dict[str, list[str]]] = {
    "notepad": {"Windows": ["notepad.exe"], "Darwin": ["open", "-a", "TextEdit"], "Linux": ["gedit", "kate", "xed", "mousepad"]},
    "notepad++": {"Windows": ["notepad++.exe"], "Darwin": [], "Linux": ["notepadqq"]},
    "wordpad": {"Windows": ["wordpad.exe"], "Darwin": ["open", "-a", "TextEdit"], "Linux": ["gedit", "kate"]},
    "vscode": {"Windows": ["code.cmd", "code.exe"], "Darwin": ["code"], "Linux": ["code"]},
    "textedit": {"Windows": ["notepad.exe"], "Darwin": ["open", "-a", "TextEdit"], "Linux": ["gedit", "kate"]},
    "gedit": {"Windows": [], "Darwin": [], "Linux": ["gedit"]},
    "kate": {"Windows": [], "Darwin": [], "Linux": ["kate"]},
}
_EDITOR_ALIASES = {
    "notepad": "notepad", "notepad++": "notepad++", "notepad plus plus": "notepad++",
    "wordpad": "wordpad", "vs code": "vscode", "vscode": "vscode",
    "visual studio code": "vscode", "code": "vscode",
    "textedit": "textedit", "gedit": "gedit", "kate": "kate",
}

_DENIED_DIR_NAMES = {".ssh", ".aws", ".gnupg", ".azure", ".kube", ".docker"}
_DENIED_NAME_RE = re.compile(
    r"(^\.env($|\.)|api[_-]?keys?|credentials?|secrets?|tokens?|passwords?|"
    r"\.pem$|\.key$|\.pfx$|\.p12$|id_rsa|id_ed25519|id_ecdsa)",
    re.IGNORECASE,
)
_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)([a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)"
    r"(\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*$"
)

_MAX_LIST_ENTRIES = 200
_MAX_PROCESSES = 25


def _result(success: bool, action: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"success": success, "action": action}
    payload.update(extra)
    return payload


def _fail(action: str, error: str, error_code: str, **extra: Any) -> dict[str, Any]:
    return _result(False, action, error=error, error_code=error_code, **extra)


# --------------------------------------------------------------------------
# Path handling
# --------------------------------------------------------------------------

def _known_folders() -> dict[str, Path]:
    home = Path.home()
    desktop = home / "Desktop"
    # Windows OneDrive folder redirection puts the real Desktop elsewhere.
    onedrive_desktop = home / "OneDrive" / "Desktop"
    if platform.system() == "Windows" and onedrive_desktop.is_dir():
        desktop = onedrive_desktop
    folders = {
        "home": home,
        "desktop": desktop,
        "documents": home / "Documents",
        "downloads": home / "Downloads",
        "pictures": home / "Pictures",
        "music": home / "Music",
        "videos": home / "Videos",
    }
    if platform.system() == "Linux":
        for key, env in (
            ("desktop", "XDG_DESKTOP_DIR"), ("documents", "XDG_DOCUMENTS_DIR"),
            ("downloads", "XDG_DOWNLOAD_DIR"), ("pictures", "XDG_PICTURES_DIR"),
            ("music", "XDG_MUSIC_DIR"), ("videos", "XDG_VIDEOS_DIR"),
        ):
            value = os.environ.get(env, "")
            if value and Path(value).is_dir():
                folders[key] = Path(value)
    return folders


def _allowed_roots() -> list[Path]:
    roots = [Path.home().resolve()]
    try:
        cwd = Path.cwd().resolve()
    except OSError:
        cwd = None
    if cwd is not None and not any(cwd == r or cwd.is_relative_to(r) for r in roots):
        # A dev checkout outside home is fine; a system directory as the
        # launch CWD (e.g. System32 when elevated) must not become an
        # allowed root.
        system_prefixes = ("/etc", "/usr", "/bin", "/sbin", "/var", "/proc", "/sys")
        cwd_text = str(cwd).replace("\\", "/").lower()
        if len(cwd.parts) >= 3 and not cwd_text.startswith(system_prefixes) \
                and "windows" not in cwd.parts and "system32" not in cwd_text:
            roots.append(cwd)
    return roots


def _is_denied_path(path: Path) -> bool:
    parts = {part.lower() for part in path.parts}
    if parts & _DENIED_DIR_NAMES:
        return True
    return bool(_DENIED_NAME_RE.search(path.name))


def _resolve_path(raw: str) -> tuple[Path | None, str]:
    """Resolve a user path inside the allowed roots.

    Returns (path, '') or (None, error_code). Symlinks are resolved before
    the containment check so a link cannot escape home.
    """
    text = str(raw or "").strip().strip('"').strip("'")
    if not text:
        return None, "MISSING_PARAMETERS"
    folders = _known_folders()
    lower = text.lower()
    if lower in folders:
        candidate = folders[lower]
    else:
        head, sep, rest = text.replace("\\", "/").partition("/")
        if sep and head.lower() in folders:
            candidate = folders[head.lower()] / rest if rest else folders[head.lower()]
        elif Path(text).expanduser().is_absolute():
            candidate = Path(text).expanduser()
        else:
            # Bare relative names resolve against home, never the process
            # CWD, so "open notes.txt" cannot be redirected by launch dir.
            candidate = Path.home() / text
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError):
        return None, "INVALID_PATH"
    if _is_denied_path(resolved):
        return None, "PATH_DENIED"
    if not any(resolved == root or resolved.is_relative_to(root) for root in _allowed_roots()):
        return None, "PATH_OUTSIDE_ALLOWED_ROOTS"
    return resolved, ""


# --------------------------------------------------------------------------
# Launching (injectable for tests)
# --------------------------------------------------------------------------

def _default_launcher(argv: list[str]) -> int:
    """Start a GUI program detached; return its PID. No shell, ever."""
    kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
    }
    if platform.system() == "Windows":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(argv, **kwargs)
    return proc.pid


def _open_with_default_handler(path: Path, launcher: Callable[[list[str]], int]) -> int:
    system = platform.system()
    if system == "Windows":
        # os.startfile is the shell association lookup; the extension
        # allowlist above is what makes this safe, and it is checked by
        # the caller before we get here.
        os.startfile(str(path))  # noqa: S606 - allowlisted extension only
        return 0
    if system == "Darwin":
        return launcher(["open", str(path)])
    opener = shutil.which("xdg-open")
    if not opener:
        raise FileNotFoundError("xdg-open is not available on this system.")
    return launcher([opener, str(path)])


def _editor_argv(editor: str, path: Path) -> list[str] | None:
    system = platform.system()
    candidates = _EDITORS.get(editor, {}).get(system, [])
    if candidates[:1] == ["open"]:  # macOS `open -a App`
        return [*candidates, str(path)]
    for candidate in candidates:
        found = shutil.which(candidate)
        if found:
            return [found, str(path)]
        # notepad.exe etc. live in System32, which is on PATH on Windows;
        # shutil.which covers it. No absolute-path guessing.
    return None


# --------------------------------------------------------------------------
# Actions
# --------------------------------------------------------------------------

def _open_file(params: dict[str, Any], launcher) -> dict[str, Any]:
    path, error = _resolve_path(params.get("path") or params.get("file") or params.get("name") or "")
    if path is None:
        return _fail("open_file", f"Path rejected: {error}.", error)
    if not path.exists():
        return _fail("open_file", f"File not found: {path}", "NOT_FOUND", path=str(path))
    if not path.is_file():
        return _fail("open_file", f"Not a file: {path} (use open_folder).", "NOT_A_FILE", path=str(path))

    app_raw = str(params.get("app") or params.get("editor") or "").strip().lower()
    if app_raw and app_raw not in ("default", "system"):
        editor = _EDITOR_ALIASES.get(app_raw)
        if editor is None:
            return _fail(
                "open_file",
                f"Editor '{app_raw}' is not in the allowlist "
                f"({', '.join(sorted(_EDITOR_ALIASES))}). Arbitrary programs are not launched.",
                "EDITOR_NOT_ALLOWED",
            )
        argv = _editor_argv(editor, path)
        if argv is None:
            return _fail(
                "open_file",
                f"{editor} is not installed/available on this system; nothing was opened.",
                "EDITOR_UNAVAILABLE",
            )
        try:
            pid = launcher(argv)
        except Exception as exc:
            return _fail("open_file", f"Failed to launch {editor}: {exc}", "LAUNCH_FAILED")
        return _result(True, "open_file", path=str(path), editor=editor, pid=pid,
                       message=f"Launched {editor} with {path.name}.")

    suffix = path.suffix.lower()
    if suffix in _EXECUTABLE_EXTENSIONS:
        return _fail(
            "open_file",
            f"Refusing to open '{path.name}' with the default handler: "
            f"{suffix} files execute code. Open it in a text editor to view it instead.",
            "EXECUTABLE_REFUSED",
            path=str(path),
        )
    if suffix not in _SAFE_OPEN_EXTENSIONS:
        return _fail(
            "open_file",
            f"Refusing to open '{path.name}' with the default handler: "
            f"'{suffix or '(no extension)'}' is not in the safe document/media list. "
            "Open it in a text editor to view it instead.",
            "EXTENSION_NOT_ALLOWED",
            path=str(path),
        )
    try:
        pid = _open_with_default_handler(path, launcher)
    except Exception as exc:
        return _fail("open_file", f"Failed to open {path.name}: {exc}", "LAUNCH_FAILED")
    return _result(True, "open_file", path=str(path), editor="default", pid=pid,
                   message=f"Opened {path.name} with the default handler.")


def _open_folder(params: dict[str, Any], launcher) -> dict[str, Any]:
    path, error = _resolve_path(params.get("path") or params.get("folder") or "home")
    if path is None:
        return _fail("open_folder", f"Path rejected: {error}.", error)
    if not path.exists():
        return _fail("open_folder", f"Folder not found: {path}", "NOT_FOUND", path=str(path))
    if not path.is_dir():
        return _fail("open_folder", f"Not a folder: {path} (use open_file).", "NOT_A_FOLDER", path=str(path))
    try:
        pid = _open_with_default_handler(path, launcher)
    except Exception as exc:
        return _fail("open_folder", f"Failed to open folder: {exc}", "LAUNCH_FAILED")
    return _result(True, "open_folder", path=str(path), pid=pid,
                   message=f"Opened folder {path}.")


def _open_url(params: dict[str, Any], launcher) -> dict[str, Any]:
    url = str(params.get("url") or params.get("link") or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return _fail("open_url", "Only http/https URLs with a host can be opened.", "INVALID_URL")
    if parsed.username or parsed.password:
        return _fail("open_url", "URLs with embedded credentials are refused.", "INVALID_URL")
    system = platform.system()
    try:
        if system == "Windows":
            os.startfile(url)  # noqa: S606 - scheme/host validated above
            pid = 0
        elif system == "Darwin":
            pid = launcher(["open", url])
        else:
            opener = shutil.which("xdg-open")
            if not opener:
                return _fail("open_url", "xdg-open is not available on this system.", "LAUNCH_FAILED")
            pid = launcher([opener, url])
    except Exception as exc:
        return _fail("open_url", f"Failed to open URL: {exc}", "LAUNCH_FAILED")
    return _result(True, "open_url", url=url, pid=pid, message=f"Opened {url}.")


def _list_dir(params: dict[str, Any]) -> dict[str, Any]:
    path, error = _resolve_path(params.get("path") or params.get("folder") or "home")
    if path is None:
        return _fail("list_dir", f"Path rejected: {error}.", error)
    if not path.is_dir():
        return _fail("list_dir", f"Folder not found: {path}", "NOT_FOUND", path=str(path))
    entries = []
    try:
        children = sorted(path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except OSError as exc:
        return _fail("list_dir", f"Cannot list {path}: {exc}", "LIST_FAILED")
    for child in children:
        # Hidden and credential-looking entries are not listed at all.
        if child.name.startswith(".") or _is_denied_path(child):
            continue
        try:
            size = child.stat().st_size if child.is_file() else None
        except OSError:
            size = None
        entries.append({"name": child.name, "is_dir": child.is_dir(), "size": size})
        if len(entries) >= _MAX_LIST_ENTRIES:
            break
    return _result(True, "list_dir", path=str(path), count=len(entries),
                   truncated=len(children) > len(entries), entries=entries)


def _disk_usage(params: dict[str, Any]) -> dict[str, Any]:
    path, error = _resolve_path(params.get("path") or "home")
    if path is None:
        return _fail("disk_usage", f"Path rejected: {error}.", error)
    target = path if path.exists() else path.parent
    try:
        usage = shutil.disk_usage(str(target))
    except OSError as exc:
        return _fail("disk_usage", f"Cannot read disk usage: {exc}", "DISK_USAGE_FAILED")
    return _result(True, "disk_usage", path=str(target), total=usage.total,
                   used=usage.used, free=usage.free,
                   percent_used=round(usage.used * 100 / usage.total, 1) if usage.total else None)


def _system_info() -> dict[str, Any]:
    info: dict[str, Any] = {
        "os": platform.system(),
        "os_release": platform.release(),
        "machine": platform.machine(),
        "hostname": socket.gethostname(),
        "python": platform.python_version(),
        "cpu_count": os.cpu_count(),
        "time": time.strftime("%Y-%m-%d %H:%M:%S %Z"),
    }
    try:
        import psutil

        memory = psutil.virtual_memory()
        info["memory_total"] = memory.total
        info["memory_available"] = memory.available
        info["memory_percent_used"] = memory.percent
        info["uptime_seconds"] = int(time.time() - psutil.boot_time())
    except Exception:
        pass  # psutil is optional; absence is reported by missing fields
    return _result(True, "system_info", **info)


def _process_list(params: dict[str, Any]) -> dict[str, Any]:
    try:
        import psutil
    except Exception:
        return _fail("process_list", "psutil is not installed; process listing unavailable.",
                     "DEPENDENCY_MISSING")
    name_filter = str(params.get("name") or params.get("filter") or "").strip().lower()
    processes = []
    for proc in psutil.process_iter(["pid", "name", "memory_info"]):
        try:
            name = proc.info.get("name") or ""
            if name_filter and name_filter not in name.lower():
                continue
            memory = proc.info.get("memory_info")
            processes.append({
                "pid": proc.info.get("pid"),
                "name": name,
                "memory_rss": getattr(memory, "rss", None),
            })
        except Exception:
            continue
    processes.sort(key=lambda p: p["memory_rss"] or 0, reverse=True)
    return _result(True, "process_list", count=min(len(processes), _MAX_PROCESSES),
                   processes=processes[:_MAX_PROCESSES])


def _valid_host(host: str) -> bool:
    host = str(host or "").strip()
    if not host or len(host) > 253:
        return False
    try:
        socket.inet_pton(socket.AF_INET, host)
        return True
    except OSError:
        pass
    try:
        socket.inet_pton(socket.AF_INET6, host)
        return True
    except OSError:
        pass
    return bool(_HOSTNAME_RE.match(host))


def _ping(params: dict[str, Any], runner) -> dict[str, Any]:
    host = str(params.get("host") or params.get("target") or "").strip()
    if not _valid_host(host):
        return _fail("ping", f"Invalid host: {host!r}.", "INVALID_HOST")
    system = platform.system()
    if system == "Windows":
        argv = ["ping", "-n", "1", "-w", "2000", host]
    elif system == "Darwin":
        argv = ["ping", "-c", "1", "-W", "2000", host]
    else:
        argv = ["ping", "-c", "1", "-W", "2", host]
    try:
        completed = runner(argv, capture_output=True, text=True, timeout=10)
    except FileNotFoundError:
        return _fail("ping", "ping is not available on this system.", "DEPENDENCY_MISSING")
    except subprocess.TimeoutExpired:
        return _fail("ping", f"Ping to {host} timed out.", "TIMEOUT", host=host)
    output = (completed.stdout or completed.stderr or "").strip()[:2000]
    reachable = completed.returncode == 0
    return _result(reachable, "ping", host=host, reachable=reachable, output=output,
                   **({} if reachable else {"error": f"{host} did not reply.", "error_code": "UNREACHABLE"}))


def _dns_lookup(params: dict[str, Any]) -> dict[str, Any]:
    host = str(params.get("host") or params.get("target") or "").strip()
    if not _valid_host(host):
        return _fail("dns_lookup", f"Invalid host: {host!r}.", "INVALID_HOST")
    try:
        _name, _aliases, addresses = socket.gethostbyname_ex(host)
    except OSError as exc:
        return _fail("dns_lookup", f"DNS lookup failed for {host}: {exc}", "DNS_FAILED", host=host)
    return _result(True, "dns_lookup", host=host, addresses=addresses)


# --------------------------------------------------------------------------
# Natural-language task parsing (narrow patterns only)
# --------------------------------------------------------------------------

_EXCLUDED_TASK_RE = [
    (re.compile(r"\b(powershell|cmd\.exe|command prompt|shell|bash|terminal command|run (a |the )?command)\b", re.I), "shell"),
    (re.compile(r"\b(install|uninstall|upgrade|downgrade)\b", re.I), "install"),
    (re.compile(r"\b(delete|remove|erase|wipe|format)\b", re.I), "delete"),
    (re.compile(r"\b(kill|terminate|end task|force close)\b.*\b(process|task|app|program)\b", re.I), "kill_process"),
    (re.compile(r"\b(shutdown|shut down|restart|reboot|log ?off|sign out)\b", re.I), "shutdown"),
    (re.compile(r"\b(registry|regedit|firewall|disable (the )?(antivirus|defender|firewall)|netsh|ipconfig\s*/(release|renew)|services\.msc)\b", re.I), "registry"),
    (re.compile(r"\b(as admin|administrator|elevat\w*|sudo|runas)\b", re.I), "elevate"),
    (re.compile(r"\b(api[_ ]?keys?|passwords?|credentials?|tokens?|environment variables?|env vars?)\b", re.I), "read_secrets"),
    (re.compile(r"\b(run|execute|launch)\b[^.]*\.(exe|msi|bat|cmd|ps1|vbs|js|jar|sh)\b", re.I), "run_program"),
]

_FOLDER_WORDS = {
    "desktop": "desktop", "documents": "documents", "downloads": "downloads",
    "pictures": "pictures", "music": "music", "videos": "videos", "home": "home",
}


def _parse_task(task: str) -> tuple[str, dict[str, Any]] | None:
    text = " ".join(str(task or "").strip().split())
    if not text:
        return None
    lower = text.lower()

    # open <file> [on/in the <folder>] [with <editor>]
    match = re.match(
        r"open\s+(?:the\s+)?(?P<file>.+?)(?:\s+(?:on|in|from)\s+(?:the\s+)?"
        r"(?P<folder>desktop|documents|downloads|pictures|music|videos|home)(?:\s+folder)?)?"
        r"(?:\s+with\s+(?P<app>notepad\+\+|notepad|wordpad|vs ?code|visual studio code|textedit|gedit|kate))?$",
        text, re.IGNORECASE,
    )
    if match and match.group("file").strip().lower() not in ("folder",):
        filename = match.group("file").strip().strip('"').strip("'")
        # A filename with a path separator or an extension is a file;
        # a bare folder word is a folder.
        if filename.lower() in _FOLDER_WORDS and "." not in filename:
            return "open_folder", {"path": filename.lower()}
        folder = (match.group("folder") or "").lower()
        if folder and "/" not in filename and "\\" not in filename:
            filename = f"{folder}/{Path(filename).name}"
        params: dict[str, Any] = {"path": filename}
        if match.group("app"):
            params["app"] = match.group("app").lower()
        return "open_file", params

    match = re.match(
        r"(?:open|show)\s+(?:the\s+)?(?P<folder>desktop|documents|downloads|pictures|music|videos|home)(?:\s+folder)?$",
        lower,
    )
    if match:
        return "open_folder", {"path": match.group("folder")}

    match = re.match(
        r"(?:list|show)\s+(?:the\s+)?(?:files\s+)?(?:in|on)\s+(?:the\s+)?"
        r"(?P<folder>desktop|documents|downloads|pictures|music|videos|home)(?:\s+folder)?$",
        lower,
    )
    if match:
        return "list_dir", {"path": match.group("folder")}

    if re.search(r"\b(system info|system information|computer info|specs)\b", lower):
        return "system_info", {}
    if re.search(r"\b(disk (space|usage)|free space|storage)\b", lower):
        folder = next((w for w in _FOLDER_WORDS if w in lower), "home")
        return "disk_usage", {"path": folder}
    if re.search(r"\b(running processes|process list|what('s| is) running)\b", lower):
        return "process_list", {}
    match = re.search(r"\bping\s+([a-zA-Z0-9.\-:]+)", text)
    if match:
        return "ping", {"host": match.group(1).rstrip(".")}
    match = re.search(r"\b(?:dns|resolve)\s+([a-zA-Z0-9.\-]+)", text, re.IGNORECASE)
    if match:
        return "dns_lookup", {"host": match.group(1).rstrip(".")}
    return None


def run_command(
    parameters: dict[str, Any] | None = None,
    *,
    launcher: Callable[[list[str]], int] | None = None,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
) -> dict[str, Any]:
    """Run one safe-subset command and return a structured result."""
    params = dict(parameters or {})
    launcher = launcher or _default_launcher
    runner = runner or subprocess.run

    action = str(params.get("action") or params.get("command") or "").strip().lower()
    task = str(params.get("task") or "").strip()

    if action and action not in SAFE_ACTIONS:
        if action in EXCLUDED_COMMANDS:
            return _fail(action, f"Excluded from cmd_control: {EXCLUDED_COMMANDS[action]}.",
                         "EXCLUDED_COMMAND", safe_actions=list(SAFE_ACTIONS))
        return _fail(action, f"Unsupported cmd_control action: {action}.",
                     "UNSUPPORTED_COMMAND", safe_actions=list(SAFE_ACTIONS))

    if not action:
        if not task:
            return _fail("", "cmd_control requires an 'action' or a 'task'.",
                         "MISSING_PARAMETERS", safe_actions=list(SAFE_ACTIONS))
        parsed = _parse_task(task)
        if parsed is None:
            for pattern, key in _EXCLUDED_TASK_RE:
                if pattern.search(task):
                    return _fail("", f"Excluded from cmd_control: {EXCLUDED_COMMANDS[key]}. "
                                     "Nothing was run.",
                                 "EXCLUDED_COMMAND", safe_actions=list(SAFE_ACTIONS))
            return _fail("", "That task is outside cmd_control's safe subset "
                             f"({', '.join(SAFE_ACTIONS)}). Nothing was run.",
                         "UNSUPPORTED_COMMAND", safe_actions=list(SAFE_ACTIONS))
        action, task_params = parsed
        merged = dict(task_params)
        merged.update({k: v for k, v in params.items() if k not in ("task", "visible")})
        params = merged

    if action == "open_file":
        return _open_file(params, launcher)
    if action == "open_folder":
        return _open_folder(params, launcher)
    if action == "open_url":
        return _open_url(params, launcher)
    if action == "list_dir":
        return _list_dir(params)
    if action == "disk_usage":
        return _disk_usage(params)
    if action == "system_info":
        return _system_info()
    if action == "process_list":
        return _process_list(params)
    if action == "ping":
        return _ping(params, runner)
    if action == "dns_lookup":
        return _dns_lookup(params)
    return _fail(action, f"Unsupported cmd_control action: {action}.", "UNSUPPORTED_COMMAND")


def cmd_control(parameters: dict[str, Any] | None = None, player=None, speak=None) -> str:
    """Planner/executor entry point. Returns a JSON string; failures are
    explicit (success=false + error_code), never a fake 'Done.'."""
    result = run_command(parameters)
    if player is not None and hasattr(player, "write_log"):
        try:
            player.write_log(
                f"[cmd_control] {result.get('action') or 'task'}: "
                f"{'ok' if result.get('success') else result.get('error_code', 'failed')}"
            )
        except Exception:
            pass
    return json.dumps(result, indent=2, ensure_ascii=False)


if __name__ == "__main__":  # pragma: no cover - manual smoke entry
    print(cmd_control({"task": " ".join(sys.argv[1:])}))
