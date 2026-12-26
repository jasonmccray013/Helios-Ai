from core.user_paths import get_user_data_dir
"""
dashboard/server.py — Helios-Ai Local HTTP Dashboard

Plain HTTP on port 8000 (no SSL warnings, no firewall issues).
Security at the application layer: AES-256-CBC with session-key-derived key.
CryptoJS is auto-downloaded once and served locally — no CDN needed after that.

Install deps:  pip install fastapi "uvicorn[standard]" cryptography
"""

import asyncio
import os
from typing import Any, Callable, Optional
import json
import base64
import hashlib
import re
import secrets
import socket
import string
import sys
import time
from pathlib import Path

_DEPS_OK = False
try:
    from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request
    from fastapi.responses import HTMLResponse, JSONResponse, FileResponse
    import uvicorn
    _DEPS_OK = True
except ImportError:
    pass

# python-multipart is required for file uploads — optional dependency
_UPLOAD_OK = False
try:
    from fastapi import UploadFile, File as FastAPIFile
    _UPLOAD_OK = True
except Exception:
    pass

BASE_DIR    = Path(__file__).resolve().parent.parent

def _get_static_dir() -> Path:
    if getattr(sys, "frozen", False):
        candidate = Path(sys._MEIPASS) / "dashboard" / "static"
        if candidate.exists():
            return candidate
        candidate = Path(sys._MEIPASS) / "static"
        if candidate.exists():
            return candidate
    return Path(__file__).resolve().parent / "static"

STATIC_DIR  = _get_static_dir()
PORT        = 8000
MAX_UPLOAD_MB = 500

# Session/device lifetimes, enforced server-side on every request and
# every WebSocket message. A dashboard auth token (from the one-time PIN
# or QR key) is short-lived; the paired-device token stored by the phone
# browser lives longer but still expires and can be revoked per device.
# Override with HELIOS_DASHBOARD_SESSION_TTL_SECONDS /
# HELIOS_DASHBOARD_DEVICE_TTL_SECONDS (positive integers).
def _ttl_from_env(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


SESSION_TTL_SECONDS = _ttl_from_env("HELIOS_DASHBOARD_SESSION_TTL_SECONDS", 12 * 3600)
DEVICE_TTL_SECONDS = _ttl_from_env("HELIOS_DASHBOARD_DEVICE_TTL_SECONDS", 30 * 24 * 3600)


def _make_uploads_dir() -> Path:
    """Return (and create) the cross-platform uploads folder."""
    for candidate in [
        Path.home() / "Downloads" / "Helios-Ai Uploads",
        Path.home() / "Documents" / "Helios-Ai Uploads",
        BASE_DIR / "uploads",
    ]:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            return candidate
        except Exception:
            pass
    return BASE_DIR / "uploads"


UPLOADS_DIR = _make_uploads_dir()

def _quiet_run(*args, **kwargs):
    import platform
    import subprocess

    if platform.system() == 'Windows':
        kwargs.setdefault('creationflags', getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    return subprocess.run(*args, **kwargs)


def _get_gemini_key() -> str | None:
    try:
        import json as _json
        with open(get_user_data_dir() / "config" / "api_keys.json", "r", encoding="utf-8") as f:
            return _json.load(f).get("gemini_api_key")
    except Exception:
        return None

_KEY_CHARS = [c for c in (string.ascii_uppercase + string.digits)
              if c not in ('O', 'I', 'L', '0', '1')]

# ── AES-256-CBC ───────────────────────────────────────────────────────────────
_AES_SALT = b'HELIOS-AI-DASHBOARD-v1'


def _derive_key(session_key: str, salt: bytes = _AES_SALT) -> bytes:
    """SHA-256(sessionKey‖salt) → 32-byte AES-256 key (microseconds, no PBKDF2 needed)."""
    return hashlib.sha256(session_key.encode('utf-8') + salt).digest()


def _decrypt_cbc(aes_key: bytes, enc_b64: str) -> str:
    """Decrypt base64(IV[16] ‖ ciphertext) with AES-256-CBC + PKCS7."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives import padding as sym_pad
    raw      = base64.b64decode(enc_b64)
    iv, ct   = raw[:16], raw[16:]
    dec      = Cipher(algorithms.AES(aes_key), modes.CBC(iv)).decryptor()
    padded   = dec.update(ct) + dec.finalize()
    unpadder = sym_pad.PKCS7(128).unpadder()
    return (unpadder.update(padded) + unpadder.finalize()).decode('utf-8')


# ── CryptoJS (auto-download once, served locally) ─────────────────────────────
_CRYPTOJS_CDN  = ("https://cdnjs.cloudflare.com/ajax/libs/"
                  "crypto-js/4.2.0/crypto-js.min.js")
_CRYPTOJS_FILE = STATIC_DIR / "crypto-js.min.js"


def _ensure_network_access(port: int) -> None:
    """Cross-platform, best-effort: open port in the OS firewall for LAN access.

    Runs in a background thread — never blocks uvicorn startup.

    Windows : writes a .bat file, runs it elevated via Windows ShellExecuteW
              (native UAC dialog, guaranteed to appear). One-time setup.
    macOS   : osascript admin dialog if the Application Firewall is on.
    Linux   : pkexec GUI → sudo -n → prints manual command as fallback.
    """
    import sys, subprocess, os, tempfile, threading

    # ── Windows ──────────────────────────────────────────────────────────────
    if sys.platform == "win32":
        import ctypes, time

        port_rule = f"Helios-Ai Dashboard Port {port}"
        prog_rule  = "Helios-Ai Dashboard Python"
        py_exe     = sys.executable

        def _netsh_rule_exists(name: str) -> bool:
            try:
                r = _quiet_run(
                    ["netsh", "advfirewall", "firewall", "show", "rule", f"name={name}"],
                    capture_output=True, text=True, timeout=5,
                )
                return r.returncode == 0 and "No rules match" not in r.stdout
            except Exception:
                return False

        def _network_is_public() -> bool:
            try:
                r = _quiet_run(
                    ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                     "(Get-NetConnectionProfile | "
                     "Where-Object {$_.NetworkCategory -eq 'Public'} | "
                     "Measure-Object).Count"],
                    capture_output=True, text=True, timeout=6,
                )
                return r.stdout.strip() not in ("", "0")
            except Exception:
                return False

        need_port    = not _netsh_rule_exists(port_rule)
        need_prog    = not _netsh_rule_exists(prog_rule)
        need_private = _network_is_public()

        if not need_port and not need_prog and not need_private:
            return  # already fully configured

        # Build a .bat file — netsh + powershell, runs fast when elevated
        bat_lines = ["@echo off"]
        if need_private:
            bat_lines.append(
                'powershell -NoProfile -NonInteractive -Command "'
                'Get-NetConnectionProfile | '
                "Where-Object {$_.NetworkCategory -eq 'Public'} | "
                'Set-NetConnectionProfile -NetworkCategory Private"'
            )
        if need_port:
            bat_lines.append(
                f'netsh advfirewall firewall add rule '
                f'name="{port_rule}" protocol=TCP dir=in '
                f'localport={port} action=allow'
            )
        if need_prog:
            bat_lines.append(
                f'netsh advfirewall firewall add rule '
                f'name="{prog_rule}" dir=in action=allow '
                f'program="{py_exe}" enable=yes'
            )

        bat_body = "\r\n".join(bat_lines) + "\r\n"
        fd, bat_path = tempfile.mkstemp(suffix=".bat", prefix="helios-ai_fw_")
        try:
            os.write(fd, bat_body.encode("mbcs"))   # Windows cmd.exe expects ANSI
            os.close(fd)
        except Exception:
            try:
                os.close(fd)
            except Exception:
                pass
            return

        # ── Try running directly (succeeds when already admin) ────────────────
        try:
            r = _quiet_run(
                [bat_path], capture_output=True, timeout=8, shell=True
            )
            if r.returncode == 0:
                print(f"[Dashboard] Firewall configured for port {port}.")
                try:
                    os.unlink(bat_path)
                except Exception:
                    pass
                return
        except Exception:
            pass

        # ── ShellExecuteW: native UAC elevation (most reliable on Windows) ────
        # ShellExecuteW with verb "runas" always shows the UAC dialog regardless
        # of UAC level settings. Non-blocking — uvicorn is already running.
        print("[Dashboard] One-time network setup required.")
        print("[Dashboard] >>> A Windows security dialog will appear — click 'Yes' <<<")
        try:
            ret = ctypes.windll.shell32.ShellExecuteW(
                None,       # hwnd  (no parent window)
                "runas",    # verb  (request elevation)
                bat_path,   # file  (our .bat)
                None,       # params
                None,       # working dir
                0,          # SW_HIDE (run without a visible cmd window)
            )
            if int(ret) > 32:
                # ShellExecuteW returns immediately; bat finishes in ~1 second.
                # Sleep briefly so the rules are in place before the first retry.
                time.sleep(2)
                print(f"[Dashboard] Network setup complete — port {port} is open.")
                print("[Dashboard] Refresh your phone browser to connect.")
            else:
                print("[Dashboard] Setup was not allowed.")
                print("[Dashboard] Phone connections may fail until Helios-Ai is run as Administrator.")
        except Exception as e:
            print(f"[Dashboard] Firewall setup error: {e}")
        finally:
            # Cleanup after the bat has had time to run
            def _cleanup(path: str) -> None:
                time.sleep(5)
                try:
                    os.unlink(path)
                except Exception:
                    pass
            threading.Thread(target=_cleanup, args=(bat_path,), daemon=True).start()
        return

    # ── macOS ─────────────────────────────────────────────────────────────────
    if sys.platform == "darwin":
        fw_ctl = "/usr/libexec/ApplicationFirewall/socketfilterfw"
        try:
            r = _quiet_run(
                [fw_ctl, "--getglobalstate"], capture_output=True, text=True, timeout=5,
            )
            if "disabled" in r.stdout.lower():
                return  # firewall off — nothing to do

            py = sys.executable
            listed = _quiet_run(
                [fw_ctl, "--listapps"], capture_output=True, text=True, timeout=5,
            )
            if py in listed.stdout:
                return  # already allowed

            print("[Dashboard] One-time network setup — enter your password in the macOS dialog.")
            _quiet_run(
                ["osascript", "-e",
                 f'do shell script "{fw_ctl} --add {py} && {fw_ctl} --unblockapp {py}"'
                 f' with administrator privileges'],
                timeout=60,
            )
        except Exception:
            pass  # macOS firewall is off by default — silent failure is fine
        return

    # ── Linux ─────────────────────────────────────────────────────────────────
    def _privileged(cmd: list[str]) -> bool:
        for prefix in (["pkexec"], ["sudo", "-n"]):
            try:
                r = _quiet_run(prefix + cmd, capture_output=True, timeout=30)
                if r.returncode == 0:
                    return True
            except Exception:
                pass
        return False

    try:  # ufw
        r = _quiet_run(["ufw", "status"], capture_output=True, text=True, timeout=5)
        if "active" in r.stdout.lower():
            if _privileged(["ufw", "allow", f"{port}/tcp"]):
                print(f"[Dashboard] ufw: port {port} allowed.")
            else:
                print(f"[Dashboard] Run manually:  sudo ufw allow {port}/tcp")
            return
    except FileNotFoundError:
        pass

    try:  # firewalld
        r = _quiet_run(
            ["firewall-cmd", "--state"], capture_output=True, text=True, timeout=5,
        )
        if "running" in r.stdout.lower():
            ok = (_privileged(["firewall-cmd", "--add-port", f"{port}/tcp", "--permanent"])
                  and _privileged(["firewall-cmd", "--reload"]))
            if ok:
                print(f"[Dashboard] firewalld: port {port} allowed.")
            else:
                print(f"[Dashboard] Run manually:  sudo firewall-cmd --add-port={port}/tcp --permanent && sudo firewall-cmd --reload")
            return
    except FileNotFoundError:
        pass

    try:  # iptables (not persistent but works until reboot)
        r = _quiet_run(["iptables", "-L", "INPUT", "-n"], capture_output=True, timeout=5)
        if r.returncode == 0:
            if _privileged(["iptables", "-A", "INPUT", "-p", "tcp", "--dport", str(port), "-j", "ACCEPT"]):
                print(f"[Dashboard] iptables: port {port} opened.")
            else:
                print(f"[Dashboard] Run manually:  sudo iptables -A INPUT -p tcp --dport {port} -j ACCEPT")
    except FileNotFoundError:
        pass  # no iptables means firewall is probably off — nothing to do


def _ensure_crypto_js() -> None:
    if _CRYPTOJS_FILE.exists():
        return
    try:
        import urllib.request
        print("[Dashboard] Downloading CryptoJS (one-time setup)…")
        urllib.request.urlretrieve(_CRYPTOJS_CDN, str(_CRYPTOJS_FILE))
        print("[Dashboard] CryptoJS cached — will serve locally from now on.")
    except Exception as e:
        print(f"[Dashboard] CryptoJS download failed: {e}")
        print(f"[Dashboard] Encryption will fall back to CDN load on client.")


_ensure_crypto_js()


# ── helpers ───────────────────────────────────────────────────────────────────

def _is_private_ipv4(ip: str) -> bool:
    try:
        parts = [int(part) for part in ip.split('.')]
        if len(parts) != 4:
            return False
        a, b, c, d = parts
        if a == 10:
            return True
        if a == 172 and 16 <= b <= 31:
            return True
        if a == 192 and b == 168:
            return True
        return False
    except Exception:
        return False


def _local_ip() -> str:
    """Return the best LAN-facing IPv4 address, preferring a private network IP."""
    preferred_private: list[str] = []
    private_candidates: list[str] = []
    other_candidates: list[str] = []

    def _add_candidate(ip: str, preferred: bool = False) -> None:
        if not ip or ip in ('127.0.0.1', '0.0.0.0'):
            return
        if ip.startswith('127.') or ip.startswith('169.254.'):
            return
        if _is_private_ipv4(ip):
            if preferred:
                preferred_private.append(ip)
            else:
                private_candidates.append(ip)
        else:
            other_candidates.append(ip)

    try:
        import psutil
        for addrs in psutil.net_if_addrs().values():
            for addr in addrs:
                ip = getattr(addr, 'address', '') or ''
                if ip and '.' in ip:
                    _add_candidate(ip)
    except Exception:
        pass

    try:
        host = socket.gethostname()
        for info in socket.getaddrinfo(host, None, socket.AF_INET):
            _add_candidate(info[4][0])
    except Exception:
        pass

    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            _add_candidate(ip)
    except Exception:
        pass

    try:
        import subprocess
        r = _quiet_run(['ipconfig'], capture_output=True, text=True, timeout=8)
        for ip in re.findall(r'IPv4[^:]*:\s*([0-9]+(?:\.[0-9]+){3})', r.stdout):
            _add_candidate(ip)
    except Exception:
        pass

    for probe in ('8.8.8.8', '1.1.1.1', '192.168.1.1'):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.5)
            s.connect((probe, 80))
            _add_candidate(s.getsockname()[0], preferred=True)
            s.close()
        except Exception:
            pass

    for ip in preferred_private:
        if _is_private_ipv4(ip):
            return ip

    for ip in private_candidates:
        if _is_private_ipv4(ip):
            return ip

    for ip in other_candidates:
        if ip:
            return ip

    return '127.0.0.1'


def _read(name: str) -> str:
    return (STATIC_DIR / name).read_text(encoding="utf-8")


def _ensure_ssl_certs() -> bool:
    """Create local self-signed certs when missing so phones can use HTTPS."""
    certs = get_user_data_dir() / "config" / "certs"
    key_path = certs / "helios-ai.key"
    cert_path = certs / "helios-ai.crt"
    if key_path.exists() and cert_path.exists():
        return True
    try:
        import datetime
        import ipaddress
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID

        certs.mkdir(parents=True, exist_ok=True)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = issuer = x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, "Helios-Ai Local Remote"),
        ])
        alt_names = [
            x509.DNSName("localhost"),
            x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
        ]
        try:
            alt_names.append(x509.IPAddress(ipaddress.ip_address(_local_ip())))
        except Exception:
            pass
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(datetime.datetime.utcnow() - datetime.timedelta(days=1))
            .not_valid_after(datetime.datetime.utcnow() + datetime.timedelta(days=3650))
            .add_extension(x509.SubjectAlternativeName(alt_names), critical=False)
            .sign(key, hashes.SHA256())
        )
        key_path.write_bytes(
            key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        return True
    except Exception as exc:
        print(f"[Dashboard] Could not create HTTPS certificate: {exc}")
        return False


# ── DashboardServer ───────────────────────────────────────────────────────────

class DashboardServer:

    def __init__(
        self,
        *,
        session_ttl_seconds: int | None = None,
        device_ttl_seconds: int | None = None,
        clock: Callable[[], float] | None = None,
    ):
        self._ip                          = _local_ip()
        self._clock                       = clock or time.time
        self._session_ttl                 = (
            int(session_ttl_seconds) if session_ttl_seconds and int(session_ttl_seconds) > 0
            else SESSION_TTL_SECONDS
        )
        self._device_ttl                  = (
            int(device_ttl_seconds) if device_ttl_seconds and int(device_ttl_seconds) > 0
            else DEVICE_TTL_SECONDS
        )
        # auth_token → {session_key, issued_at, expires_at, source, device_id}
        self._tokens: dict[str, dict]     = {}
        self._token_keys: dict[str, str]  = {}   # auth_token → session_key
        # Hashes of revoked/expired credentials, kept until they would
        # have expired anyway so callers get TOKEN_REVOKED / TOKEN_EXPIRED
        # instead of an ambiguous "invalid". Hashes only, never raw tokens.
        self._revoked_token_hashes: dict[str, float] = {}
        self._expired_token_hashes: dict[str, float] = {}
        self._revoked_device_hashes: dict[str, float] = {}
        self._expired_device_hashes: dict[str, float] = {}
        self._aes_cache:  dict[str, bytes]= {}   # session_key → AES bytes
        self._clients: set[WebSocket]     = set()
        self._token_sockets: dict[str, set] = {}  # auth_token → live websockets
        self._history: list[dict]         = []
        self._command_queue               = asyncio.Queue()
        self._wake_callback               = None
        self._connect_callback            = None
        self._pending_keys: dict[str, float] = {}
        # device_token → {session_key, device_id, created_at, expires_at, last_used_at}
        self._device_sessions: dict[str, dict] = {}
        self._phone_audio_queue: asyncio.Queue    = asyncio.Queue(maxsize=200)
        self._uploads_dir                 = UPLOADS_DIR
        self._login_html                  = _read("login.html")
        self._app_html                    = _read("app.html")
        self._voice_html                  = _read("voice.html")
        self.app                          = self._build_app()


    # ── token / paired-device lifecycle ──────────────────────────────────
    # Every credential has an absolute expiry and can be revoked.
    # Revoking a device also revokes every live session token issued from
    # it and closes its WebSockets: revocation cuts current access, not
    # just future logins. Error codes are explicit: AUTH_REQUIRED,
    # TOKEN_INVALID, TOKEN_EXPIRED, TOKEN_REVOKED, DEVICE_TOKEN_INVALID,
    # DEVICE_TOKEN_EXPIRED, DEVICE_REVOKED, DEVICE_NOT_FOUND.

    @staticmethod
    def _cred_hash(token: str) -> str:
        return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()

    @classmethod
    def _public_device_id(cls, device_token: str) -> str:
        """Stable public id for listing/revoking one device without
        exposing its token."""
        return cls._cred_hash(device_token)[:16]

    def _prune(self, now: float | None = None) -> None:
        now = self._clock() if now is None else now
        for tok, record in list(self._tokens.items()):
            if record["expires_at"] <= now:
                self._expired_token_hashes[self._cred_hash(tok)] = (
                    record["expires_at"] + self._session_ttl
                )
                del self._tokens[tok]
                self._token_keys.pop(tok, None)
        for dev_tok, record in list(self._device_sessions.items()):
            if record["expires_at"] <= now:
                self._expired_device_hashes[self._cred_hash(dev_tok)] = (
                    record["expires_at"] + self._device_ttl
                )
                del self._device_sessions[dev_tok]
                # Sessions minted from an expired device die with it.
                self._revoke_sessions_for_device(record["device_id"], now=now)
        for store in (
            self._revoked_token_hashes, self._expired_token_hashes,
            self._revoked_device_hashes, self._expired_device_hashes,
        ):
            for key, until in list(store.items()):
                if until <= now:
                    del store[key]
        self._pending_keys = {k: v for k, v in self._pending_keys.items() if v > now}

    def _issue_token(self, session_key: str, *, source: str, device_id: str = "") -> tuple[str, dict]:
        now = self._clock()
        self._prune(now)
        tok = secrets.token_urlsafe(32)
        record = {
            "session_key": session_key,
            "issued_at": now,
            "expires_at": now + self._session_ttl,
            "source": source,
            "device_id": device_id,
        }
        self._tokens[tok] = record
        self._token_keys[tok] = session_key
        self._aes_key(session_key)
        return tok, record

    def _token_error(self, tok: str) -> str:
        """'' if the token is currently valid, else an explicit code."""
        tok = str(tok or "").strip()
        if not tok:
            return "AUTH_REQUIRED"
        self._prune()
        if tok in self._tokens:
            return ""
        digest = self._cred_hash(tok)
        if digest in self._revoked_token_hashes:
            return "TOKEN_REVOKED"
        if digest in self._expired_token_hashes:
            return "TOKEN_EXPIRED"
        return "TOKEN_INVALID"

    def _revoke_token(self, tok: str, *, now: float | None = None) -> bool:
        now = self._clock() if now is None else now
        record = self._tokens.pop(str(tok or ""), None)
        self._token_keys.pop(str(tok or ""), None)
        if record is None:
            return False
        self._revoked_token_hashes[self._cred_hash(tok)] = max(
            record["expires_at"], now + self._session_ttl
        )
        return True

    def _revoke_sessions_for_device(self, device_id: str, *, now: float | None = None) -> list[str]:
        revoked = [
            tok for tok, record in list(self._tokens.items())
            if record.get("device_id") == device_id
        ]
        for tok in revoked:
            self._revoke_token(tok, now=now)
        return revoked

    def _register_socket(self, tok: str, websocket: Any) -> None:
        self._token_sockets.setdefault(tok, set()).add(websocket)

    def _forget_socket(self, websocket: Any) -> None:
        for tok, sockets in list(self._token_sockets.items()):
            sockets.discard(websocket)
            if not sockets:
                del self._token_sockets[tok]

    async def _close_token_sockets(self, tokens: list[str], *, code: int = 4001, reason: str = "Session revoked.") -> int:
        closed = 0
        for tok in tokens:
            for ws in list(self._token_sockets.pop(tok, set())):
                self._clients.discard(ws)
                try:
                    await ws.close(code=code, reason=reason)
                    closed += 1
                except Exception:
                    pass
        return closed

    def list_paired_devices(self) -> list[dict]:
        """Paired dashboard devices. Never includes tokens or session keys."""
        self._prune()
        devices = []
        for record in self._device_sessions.values():
            devices.append({
                "device_id": record["device_id"],
                "created_at": record["created_at"],
                "expires_at": record["expires_at"],
                "last_used_at": record["last_used_at"],
                "active_sessions": sum(
                    1 for t in self._tokens.values()
                    if t.get("device_id") == record["device_id"]
                ),
            })
        return sorted(devices, key=lambda d: d["created_at"])

    async def revoke_device(self, device_id: str) -> dict | None:
        """Revoke one paired device by public id. Returns counts, or None
        if no such device (explicit DEVICE_NOT_FOUND at the HTTP layer)."""
        self._prune()
        target = str(device_id or "").strip()
        match = next(
            (tok for tok, r in self._device_sessions.items() if r["device_id"] == target),
            None,
        )
        if match is None:
            return None
        record = self._device_sessions.pop(match)
        now = self._clock()
        self._revoked_device_hashes[self._cred_hash(match)] = max(
            record["expires_at"], now + self._device_ttl
        )
        revoked_tokens = self._revoke_sessions_for_device(target, now=now)
        closed = await self._close_token_sockets(revoked_tokens, reason="Device revoked.")
        return {
            "device_id": target,
            "revoked_sessions": len(revoked_tokens),
            "closed_sockets": closed,
        }

    async def revoke_all_devices(self) -> dict:
        self._prune()
        device_ids = [r["device_id"] for r in self._device_sessions.values()]
        results = [await self.revoke_device(d) for d in device_ids]
        return {
            "revoked_devices": len([r for r in results if r]),
            "revoked_sessions": sum(r["revoked_sessions"] for r in results if r),
            "closed_sockets": sum(r["closed_sockets"] for r in results if r),
        }

    async def _handle_live_speech_command(self, text_cmd: str, websocket: Any):
        """Processes recognized live speech, executes fast desktop actions, and returns live speech feedback."""
        text_cmd = (text_cmd or "").strip()
        if not text_cmd:
            return

        from core.live_voice_engine import LiveVoiceEngine
        engine = LiveVoiceEngine.get_instance()

        # 1. Immediately send final user subtitle directly to caller & broadcast
        user_msg = {
            "type": "transcript",
            "role": "user",
            "text": text_cmd,
            "interim": False,
        }
        try:
            await websocket.send_text(json.dumps(user_msg))
        except Exception:
            pass
        engine.broadcast_control_json(user_msg)

        # 2. Instant conversational reflex for greetings
        norm_speech = text_cmd.lower().strip().rstrip(".?!")
        if norm_speech in ("hello", "hey", "hi", "hey helios-ai", "hello helios-ai", "hi helios-ai", "yo"):
            greeting = "Hello there! How can I help you today, sir?"
            try:
                await websocket.send_text(json.dumps({
                    "type": "transcript",
                    "role": "model",
                    "text": greeting,
                    "interim": False,
                }))
            except Exception:
                pass
            await engine.speak_live_text(greeting)
            return

        # 3. Check for fast desktop intents
        try:
            from core.intent_dispatcher import get_intent_dispatcher
            disp = get_intent_dispatcher()
            intent_res = disp.resolve(text_cmd, enable_ai_tier=False)

            if intent_res.intent == "open_app":
                app_name = intent_res.parameters.get("app_name", "")
                print(f"[Dashboard LiveVoice] [EXEC] Executing open_app: {app_name}")
                from actions.open_app import open_app
                from core.verification import (
                    FAILED as _V_FAILED,
                    VERIFIED as _V_VERIFIED,
                    capture_pre_state,
                    verify_tool_result,
                )
                pre = capture_pre_state("open_app", {"app_name": app_name})
                result = ""
                try:
                    result = open_app({"app_name": app_name})
                except Exception as _e_app:
                    print(f"[Dashboard LiveVoice] Error launching app: {_e_app}")
                    result = f"Error opening {app_name}: {_e_app}"
                verdict = await asyncio.to_thread(
                    verify_tool_result, "open_app", {"app_name": app_name},
                    result, pre)
                print(f"[Dashboard LiveVoice] Verification [open_app]: "
                      f"{verdict.status} — {verdict.detail}")
                if verdict.status == _V_VERIFIED:
                    ack = intent_res.voice_ack or f"Opening {app_name}, sir."
                elif verdict.status == _V_FAILED:
                    ack = f"I couldn't confirm {app_name} opened, sir."
                else:
                    ack = (f"I sent the launch for {app_name}, sir, "
                           "but couldn't verify it opened.")
                try:
                    await websocket.send_text(json.dumps({
                        "type": "transcript",
                        "role": "model",
                        "text": ack,
                        "interim": False,
                    }))
                except Exception:
                    pass
                await engine.speak_live_text(ack)
                return

            if intent_res.intent == "media_control":
                from core.verification import (
                    FAILED as _V_FAILED,
                    VERIFIED as _V_VERIFIED,
                    capture_pre_state,
                    verify_tool_result,
                )
                verify_args = {"action": intent_res.action,
                               **dict(intent_res.parameters or {})}
                pre = capture_pre_state("computer_settings", verify_args)
                try:
                    from actions import media_keys
                    result = media_keys.execute(intent_res.action, intent_res.parameters)
                except Exception as exc:
                    result = {"status": "error", "message": str(exc)}
                if result["status"] != "success":
                    ack = f"Media control failed: {result['message']}"
                else:
                    verdict = await asyncio.to_thread(
                        verify_tool_result, "computer_settings", verify_args,
                        "Media key sent.", pre)
                    print(f"[Dashboard LiveVoice] Verification [media_control]: "
                          f"{verdict.status} — {verdict.detail}")
                    if verdict.status == _V_FAILED:
                        ack = f"That didn't take effect, sir. {verdict.detail}"
                    elif verdict.status == _V_VERIFIED:
                        ack = intent_res.voice_ack or "Done, sir."
                    else:
                        ack = "Sent, sir — I can't confirm the player responded."
                await engine.speak_live_text(ack)
                return

            if intent_res.intent == "general_conversation" and intent_res.voice_ack:
                try:
                    await websocket.send_text(json.dumps({
                        "type": "transcript",
                        "role": "model",
                        "text": intent_res.voice_ack,
                        "interim": False,
                    }))
                except Exception:
                    pass
                await engine.speak_live_text(intent_res.voice_ack)
                return
        except Exception as _e_disp:
            print(f"[Dashboard LiveVoice] Intent dispatch error: {_e_disp}")

        # 3. For all other speech/questions, deliver turn to Gemini Live session
        try:
            await engine.send_text_turn(text_cmd)
        except Exception as _e_turn:
            print(f"[Dashboard LiveVoice] send_text_turn error: {_e_turn}")

    # ── one-time key management ───────────────────────────────────────────

    def new_key(self, expiry_secs: int = 600) -> str:
        now = self._clock()
        self._pending_keys = {k: v for k, v in self._pending_keys.items() if v > now}
        key = ''.join(secrets.choice(_KEY_CHARS) for _ in range(6))
        self._pending_keys[key] = now + expiry_secs
        return key
    def get_url(self) -> str:
        return f"http://{self._ip}:{PORT}"

    def get_manual_url(self) -> str:
        """URL for manual browser entry on the local network."""
        return f"http://{self._ip}:{PORT}"

    def _aes_key(self, session_key: str) -> bytes:
        if session_key not in self._aes_cache:
            self._aes_cache[session_key] = _derive_key(session_key)
        return self._aes_cache[session_key]

    def _decrypt(self, token: str, enc_b64: str) -> str | None:
        if self._token_error(token):
            return None
        sk = self._token_keys.get(token)
        if not sk:
            return None
        # Try primary salt
        try:
            return _decrypt_cbc(self._aes_key(sk), enc_b64)
        except Exception:
            pass
        # Fallback to alternate salts
        for alt_salt in (b'HELIOS-AI HELIOS-AI-DASHBOARD-v1', b'HELIOS-AI-DASHBOARD-v1'):
            try:
                alt_key = _derive_key(sk, salt=alt_salt)
                return _decrypt_cbc(alt_key, enc_b64)
            except Exception:
                pass
        return None

    # ── callbacks ────────────────────────────────────────────────────────

    def set_wake_callback(self, fn) -> None:
        self._wake_callback = fn

    def set_connect_callback(self, fn) -> None:
        self._connect_callback = fn

    # ── broadcast ────────────────────────────────────────────────────────

    async def broadcast(self, msg: dict) -> None:
        self._history.append(msg)
        if len(self._history) > 300:
            self._history = self._history[-300:]
        # Expired/revoked sessions stop receiving broadcasts even if
        # their socket has not sent anything since expiry.
        self._prune()
        live_tokens = set(self._tokens)
        for tok, sockets in list(self._token_sockets.items()):
            if tok not in live_tokens:
                for ws in list(sockets):
                    self._clients.discard(ws)
                    try:
                        await ws.close(code=4001, reason="TOKEN_EXPIRED")
                    except Exception:
                        pass
                self._token_sockets.pop(tok, None)
        dead: set[WebSocket] = set()
        for ws in list(self._clients):
            try:
                await ws.send_json(msg)
            except Exception:
                dead.add(ws)
        self._clients -= dead
        for ws in dead:
            self._forget_socket(ws)

    # ── FastAPI app ───────────────────────────────────────────────────────

    def _build_app(self) -> "FastAPI":
        app = FastAPI(docs_url=None, redoc_url=None)

        # Agent-PC live view + control API (Phase 1). API routes require
        # the gateway admin token AND a valid dashboard session; the
        # /agent-pc page shell carries no data. Until agent_pc.runtime
        # registers a session, the API honestly reports not_running.
        try:
            from dashboard.agent_pc_liveview import mount_agent_pc

            mount_agent_pc(
                app,
                dashboard_token_error=self._token_error,
                page_html_provider=lambda: _read("agent_pc.html"),
            )
        except Exception as exc:
            print(f"[Dashboard] Agent-PC live view unavailable: {exc}")

        # Agent-PC sandbox (Phase 2): status/terminal/snapshots/control.
        # Same fail-closed auth as the live view.
        try:
            from dashboard.agent_pc_sandbox import mount_sandbox

            mount_sandbox(app, dashboard_token_error=self._token_error)
        except Exception as exc:
            print(f"[Dashboard] Agent-PC sandbox unavailable: {exc}")

        def _request_token(req: Request) -> str:
            return req.headers.get("authorization", "").removeprefix("Bearer ").strip()

        def _auth(req: Request) -> bool:
            return not self._token_error(_request_token(req))

        def _unauthorized(req: Request) -> JSONResponse:
            return _unauthorized_token(_request_token(req))

        def _unauthorized_token(tok: str) -> JSONResponse:
            code = self._token_error(tok) or "TOKEN_INVALID"
            messages = {
                "AUTH_REQUIRED": "Authentication required.",
                "TOKEN_INVALID": "Invalid session token. Log in again.",
                "TOKEN_EXPIRED": "Session expired. Log in again.",
                "TOKEN_REVOKED": "Session revoked. Log in again.",
            }
            return JSONResponse(
                {"ok": False, "error": messages.get(code, "Unauthorized."), "error_code": code},
                status_code=401,
            )

        # serve CryptoJS from local cache, fallback to CDN redirect
        @app.get("/static/crypto.js")
        async def serve_crypto():
            if _CRYPTOJS_FILE.exists():
                return FileResponse(str(_CRYPTOJS_FILE),
                                    media_type="application/javascript")
            from fastapi.responses import RedirectResponse
            return RedirectResponse(_CRYPTOJS_CDN)

        @app.get("/login", response_class=HTMLResponse)
        async def login_page():
            return HTMLResponse(self._login_html)

        @app.get("/", response_class=HTMLResponse)
        async def index():
            # Auth is handled client-side via sessionStorage bearer token.
            # Server-side header auth can't work here because browser navigations
            # don't send custom headers (location.href doesn't carry Authorization).
            html = (self._app_html
                    .replace("__IP__", self._ip)
                    .replace("__PORT__", str(PORT)))
            return HTMLResponse(html)

        @app.get("/voice", response_class=HTMLResponse)
        async def live_voice_page():
            return HTMLResponse(self._voice_html)

        @app.post("/login")
        async def login(req: Request):
            body    = await req.json()
            entered = str(body.get("pin", "")).strip().upper()
            now     = self._clock()
            self._prune(now)
            if entered in self._pending_keys and self._pending_keys[entered] > now:
                del self._pending_keys[entered]          # one-time use
                tok, record = self._issue_token(entered, source="pin")
                if self._connect_callback:
                    self._connect_callback()
                asyncio.create_task(self.broadcast(
                    {"type": "sys", "text": "Remote connection established."}
                ))
                # Bearer token in response body — no cookies needed (works on any browser/HTTP)
                return JSONResponse({
                    "ok": True, "token": tok,
                    "expires_at": record["expires_at"],
                    "expires_in": self._session_ttl,
                })
            return JSONResponse(
                {"ok": False, "error": "Invalid or expired key",
                 "error_code": "PAIRING_KEY_INVALID_OR_EXPIRED"},
                status_code=401,
            )

        @app.get("/auto-login")
        async def auto_login(key: str = ""):
            """QR code target — validates one-time key, creates session, redirects phone."""
            now = self._clock()
            self._prune(now)
            if not key or key not in self._pending_keys or self._pending_keys[key] <= now:
                return HTMLResponse("""<!DOCTYPE html>
<html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width">
<style>
  body{background:#07090f;color:#dde3ed;font-family:sans-serif;
       display:flex;align-items:center;justify-content:center;height:100vh;margin:0;text-align:center}
  h2{color:#f87171;margin-bottom:12px}p{color:#5e6a7e;font-size:14px}
</style></head>
<body><div><h2>Link Expired</h2>
<p>Press <strong style="color:#dde3ed">Mobile Connect</strong> in Helios-Ai to get a new QR code.</p>
</div></body></html>""")

            del self._pending_keys[key]
            dev_tok = secrets.token_urlsafe(32)
            device_id = self._public_device_id(dev_tok)
            self._device_sessions[dev_tok] = {
                "session_key": key,
                "device_id": device_id,
                "created_at": now,
                "expires_at": now + self._device_ttl,
                "last_used_at": now,
            }
            tok, _record = self._issue_token(key, source="qr", device_id=device_id)

            if self._connect_callback:
                self._connect_callback()
            asyncio.create_task(self.broadcast(
                {"type": "sys", "text": "Remote connection established via QR code."}
            ))

            return HTMLResponse(f"""<!DOCTYPE html>
<html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width">
<style>
  body{{background:#07090f;color:#dde3ed;font-family:sans-serif;
       display:flex;align-items:center;justify-content:center;height:100vh;margin:0;text-align:center}}
  p{{color:#5e6a7e;font-size:14px}}
</style></head>
<body>
<script>
  sessionStorage.setItem('helios-ai_token','{tok}');
  sessionStorage.setItem('helios-ai_key','{key}');
  localStorage.setItem('helios-ai_device_token','{dev_tok}');
  setTimeout(function(){{location.replace('/')}},400);
</script>
<p>Connecting to Helios-Ai…</p>
</body></html>""")

        @app.post("/api/device-login")
        async def device_login_ep(req: Request):
            """Return a fresh auth token for a previously paired device token.

            Expired and revoked device tokens fail explicitly so the
            client can drop the stored token and ask for a fresh QR/PIN
            pairing instead of retrying forever.
            """
            try:
                body = await req.json()
            except Exception:
                return JSONResponse(
                    {"ok": False, "error": "Invalid JSON body.", "error_code": "INVALID_BODY"},
                    status_code=400,
                )
            dev_tok = str(body.get("device_token") or "").strip()
            self._prune()
            record = self._device_sessions.get(dev_tok)
            if record is None:
                digest = self._cred_hash(dev_tok)
                if dev_tok and digest in self._revoked_device_hashes:
                    code, message = "DEVICE_REVOKED", "This device has been revoked. Pair again with a new QR code or PIN."
                elif dev_tok and digest in self._expired_device_hashes:
                    code, message = "DEVICE_TOKEN_EXPIRED", "This device pairing has expired. Pair again with a new QR code or PIN."
                else:
                    code, message = "DEVICE_TOKEN_INVALID", "Unknown device token. Pair again with a new QR code or PIN."
                return JSONResponse(
                    {"ok": False, "error": message, "error_code": code},
                    status_code=401,
                )
            record["last_used_at"] = self._clock()
            session_key = record["session_key"]
            tok, token_record = self._issue_token(
                session_key, source="device", device_id=record["device_id"]
            )
            if self._connect_callback:
                self._connect_callback()
            asyncio.create_task(self.broadcast(
                {"type": "sys", "text": "Known device reconnected automatically."}
            ))
            return JSONResponse({
                "ok": True, "token": tok, "key": session_key,
                "device_id": record["device_id"],
                "expires_at": token_record["expires_at"],
                "expires_in": self._session_ttl,
                "device_expires_at": record["expires_at"],
            })

        @app.get("/api/devices")
        async def list_devices(req: Request):
            """Paired dashboard devices (ids/expiry only, never tokens)."""
            if not _auth(req):
                return _unauthorized(req)
            return JSONResponse({"ok": True, "devices": self.list_paired_devices()})

        @app.post("/api/devices/{device_id}/revoke")
        async def revoke_one_device(device_id: str, req: Request):
            """Revoke one paired device, its live sessions, and its sockets."""
            if not _auth(req):
                return _unauthorized(req)
            result = await self.revoke_device(device_id)
            if result is None:
                return JSONResponse(
                    {"ok": False, "error": "Device not found.", "error_code": "DEVICE_NOT_FOUND"},
                    status_code=404,
                )
            return JSONResponse({"ok": True, **result})

        @app.post("/api/revoke-devices")
        async def revoke_devices(req: Request):
            """Revoke every paired device, its live sessions, and sockets.

            Note: if the caller's own session came from a paired device it
            is revoked too -- that is the point of the action.
            """
            if not _auth(req):
                return _unauthorized(req)
            result = await self.revoke_all_devices()
            return JSONResponse({"ok": True, "revoked": result["revoked_devices"], **result})

        @app.post("/api/logout")
        async def logout(req: Request):
            """Revoke the caller's own session token (device pairing, if
            any, is left intact; use the device revoke endpoints for that)."""
            if not _auth(req):
                return _unauthorized(req)
            tok = _request_token(req)
            self._revoke_token(tok)
            await self._close_token_sockets([tok], reason="Logged out.")
            return JSONResponse({"ok": True})

        @app.post("/api/command")
        async def command(req: Request):
            if not _auth(req):
                return _unauthorized(req)
            body  = await req.json()
            token = req.headers.get("authorization", "").removeprefix("Bearer ").strip()
            enc   = body.get("enc", "")
            if enc:
                text = self._decrypt(token, enc)
                if text is None:
                    return JSONResponse({"error": "Decryption failed"}, status_code=400)
            else:
                text = (body.get("text") or "").strip()
            if text:
                await self._command_queue.put(text)
                if self._wake_callback:
                    self._wake_callback()
            return JSONResponse({"ok": True})

        @app.post("/api/wake")
        async def wake_ep(req: Request):
            if not _auth(req):
                return _unauthorized(req)
            if self._wake_callback:
                self._wake_callback()
            return JSONResponse({"ok": True})

        @app.post("/api/action")
        async def remote_action_ep(req: Request):
            if not _auth(req):
                return _unauthorized(req)
            body = await req.json()
            act_type = body.get("type", "")
            action = body.get("action", "")
            try:
                import pyautogui
                if act_type == "media":
                    if action == "playpause":
                        pyautogui.press("playpause")
                    elif action == "next":
                        pyautogui.press("nexttrack")
                    elif action == "prev":
                        pyautogui.press("prevtrack")
                    elif action == "volume_up":
                        pyautogui.press("volumeup")
                    elif action == "volume_down":
                        pyautogui.press("volumedown")
                    elif action == "mute":
                        pyautogui.press("volumemute")
                elif act_type == "system":
                    if action == "lock":
                        import ctypes
                        ctypes.windll.user32.LockWorkStation()
                    elif action == "desktop":
                        pyautogui.hotkey("win", "d")
                    elif action == "screenshot":
                        pyautogui.hotkey("win", "printscreen")
                    elif action == "browser":
                        import webbrowser
                        webbrowser.open("https://www.google.com")
                    elif action == "taskmgr":
                        pyautogui.hotkey("ctrl", "shift", "esc")
                elif act_type == "mouse_click":
                    btn = body.get("button", "left")
                    if btn == "right":
                        pyautogui.rightClick()
                    elif btn == "double":
                        pyautogui.doubleClick()
                    else:
                        pyautogui.click()
                elif act_type == "type_text":
                    text = body.get("text", "")
                    if text:
                        pyautogui.write(text, interval=0.01)
                return JSONResponse({"ok": True})
            except Exception as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

        # ── Phone mic real-time audio → Gemini Live ──────────────────────────

        @app.websocket("/ws/phone-audio")
        async def phone_audio_ws(websocket: WebSocket, token: str = ""):
            tok = token.strip()
            error = self._token_error(tok)
            if error:
                await websocket.close(code=4001, reason=error)
                return
            await websocket.accept()
            self._register_socket(tok, websocket)
            asyncio.create_task(self.broadcast(
                {"type": "sys", "text": "Phone microphone live."}
            ))
            try:
                while True:
                    data = await websocket.receive_bytes()
                    # Expiry/revocation mid-stream cuts the socket.
                    error = self._token_error(tok)
                    if error:
                        await websocket.close(code=4001, reason=error)
                        break
                    try:
                        self._phone_audio_queue.put_nowait(
                            {"data": data, "mime_type": "audio/pcm"}
                        )
                    except asyncio.QueueFull:
                        pass  # drop frame rather than block
            except WebSocketDisconnect:
                pass
            finally:
                self._forget_socket(websocket)
                asyncio.create_task(self.broadcast(
                    {"type": "sys", "text": "Phone microphone stopped."}
                ))

        # ── Ultra-Low-Latency Bidirectional Live Voice WebSocket ─────────────
        @app.websocket("/ws/live-voice")
        async def live_voice_ws(websocket: WebSocket, token: str = ""):
            # Same session-token gate as /ws and /ws/phone-audio: this socket
            # feeds the voice engine and can trigger desktop commands, so it
            # must never accept unauthenticated LAN clients.
            tok = token.strip()
            error = self._token_error(tok)
            if error:
                await websocket.close(code=4001, reason=error)
                return
            await websocket.accept()
            self._register_socket(tok, websocket)
            from core.live_voice_engine import LiveVoiceEngine
            engine = LiveVoiceEngine.get_instance()
            engine.register_ws_client(websocket)

            # Ensure engine background runner is spawned if loop is running
            if getattr(self, "_live_voice_task", None) is None or self._live_voice_task.done():
                try:
                    self._live_voice_task = asyncio.create_task(engine.run(enable_local_hardware=False))
                except Exception as _e:
                    print(f"[Dashboard] Could not start live voice engine: {_e}")

            # Send current engine state immediately
            await websocket.send_text(json.dumps({
                "type": "state",
                "state": engine.state.lower(),
                "timestamp": time.time(),
            }))

            try:
                while True:
                    msg = await websocket.receive()
                    error = self._token_error(tok)
                    if error:
                        await websocket.send_text(json.dumps({
                            "type": "error", "error_code": error,
                            "error": "Session expired or revoked. Log in again.",
                        }))
                        await websocket.close(code=4001, reason=error)
                        break
                    if "bytes" in msg and msg["bytes"]:
                        engine.feed_pcm_audio(msg["bytes"], source="browser_ws")
                    elif "text" in msg and msg["text"]:
                        try:
                            payload = json.loads(msg["text"])
                            msg_type = payload.get("type")
                            if msg_type == "interrupt":
                                engine.trigger_interruption(source="browser_ws", force=True)  # explicit client interrupt, not voice
                            elif msg_type == "user_speech":
                                text_cmd = (payload.get("text") or "").strip()
                                if text_cmd:
                                    print(f"[Dashboard LiveVoice] [SPEECH] Received user speech: '{text_cmd}'")
                                    asyncio.create_task(self._handle_live_speech_command(text_cmd, websocket))
                            elif msg_type == "ping":
                                await websocket.send_text(json.dumps({"type": "pong", "time": time.time()}))
                        except Exception as _e_payload:
                            print(f"[Dashboard LiveVoice] Payload error: {_e_payload}")
            except WebSocketDisconnect:
                pass
            except Exception as e:
                print(f"[Dashboard] Live Voice WS error: {e}")
            finally:
                self._forget_socket(websocket)
                engine.unregister_ws_client(websocket)

        # ── File sharing ──────────────────────────────────────────────────────

        def _safe_filename(raw: str) -> str:
            name = Path(raw).name                          # strip path components
            name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', name).strip(". ")
            return name or "upload"

        if _UPLOAD_OK:
            @app.post("/api/upload")
            async def upload_file(req: Request, file: UploadFile = FastAPIFile(...)):
                if not _auth(req):
                    return _unauthorized(req)

                safe = _safe_filename(file.filename or "upload")
                dest = self._uploads_dir / safe
                stem, suffix = Path(safe).stem, Path(safe).suffix
                counter = 1
                while dest.exists():
                    dest = self._uploads_dir / f"{stem}_{counter}{suffix}"
                    counter += 1

                size = 0
                max_bytes = MAX_UPLOAD_MB * 1024 * 1024
                try:
                    with open(dest, "wb") as fout:
                        while True:
                            chunk = await file.read(65536)
                            if not chunk:
                                break
                            size += len(chunk)
                            if size > max_bytes:
                                fout.close()
                                dest.unlink(missing_ok=True)
                                return JSONResponse(
                                    {"error": f"File too large (max {MAX_UPLOAD_MB} MB)"},
                                    status_code=413,
                                )
                            fout.write(chunk)
                except Exception as exc:
                    try:
                        dest.unlink(missing_ok=True)
                    except Exception:
                        pass
                    return JSONResponse({"error": str(exc)}, status_code=500)

                asyncio.create_task(self.broadcast({
                    "type": "file_received",
                    "name": dest.name,
                    "size": size,
                    "saved_to": str(self._uploads_dir),
                }))
                return JSONResponse({"ok": True, "name": dest.name, "size": size})
        else:
            @app.post("/api/upload")
            async def upload_unavailable(req: Request):
                return JSONResponse(
                    {"error": "File uploads require: pip install python-multipart"},
                    status_code=503,
                )

        @app.get("/api/files")
        async def list_files(req: Request):
            if not _auth(req):
                return _unauthorized(req)
            files = []
            try:
                for f in sorted(
                    (p for p in self._uploads_dir.iterdir() if p.is_file()),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                ):
                    files.append({"name": f.name, "size": f.stat().st_size})
            except Exception:
                pass
            return JSONResponse({"files": files})

        @app.get("/uploads/{filename}")
        async def download_file(filename: str, token: str = ""):
            # Auth via query param — browser <a download> can't send custom headers
            tok = token.strip()
            if self._token_error(tok):
                return _unauthorized_token(tok)
            safe = re.sub(r'[/\\]', '', filename)
            path = self._uploads_dir / safe
            if not path.exists() or not path.is_file():
                return JSONResponse({"error": "Not found"}, status_code=404)
            return FileResponse(str(path), filename=safe)

        @app.get("/web_background/{filename:path}")
        async def web_background_static(filename: str):
            bg_dir = BASE_DIR / "assets" / "web_background"
            safe = filename if filename else "index.html"
            target = bg_dir / safe
            if target.exists() and target.is_file():
                return FileResponse(str(target))
            return JSONResponse({"error": "Not found"}, status_code=404)

        @app.websocket("/ws")
        async def ws_ep(websocket: WebSocket, token: str = ""):
            tok = token.strip()
            error = self._token_error(tok)
            if error:
                await websocket.close(code=4001, reason=error)
                return
            await websocket.accept()
            self._clients.add(websocket)
            self._register_socket(tok, websocket)
            for entry in self._history[-50:]:
                try:
                    await websocket.send_json(entry)
                except Exception:
                    break
            try:
                while True:
                    data = await websocket.receive_json()
                    # Re-validate on every message: a token that expired
                    # or was revoked after connect must not keep driving
                    # the desktop through this socket.
                    error = self._token_error(tok)
                    if error:
                        try:
                            await websocket.send_json({
                                "type": "error", "error_code": error,
                                "error": "Session expired or revoked. Log in again.",
                            })
                        except Exception:
                            pass
                        await websocket.close(code=4001, reason=error)
                        break
                    msg_type = data.get("type")
                    if msg_type == "command":
                        enc = data.get("enc", "")
                        t   = self._decrypt(tok, enc) if enc else (data.get("text") or "").strip()
                        if t:
                            await self._command_queue.put(t)
                            if self._wake_callback:
                                self._wake_callback()
                    elif msg_type == "mouse_move":
                        dx = float(data.get("dx", 0))
                        dy = float(data.get("dy", 0))
                        try:
                            import pyautogui
                            pyautogui.moveRel(dx, dy, _pause=False)
                        except Exception:
                            pass
                    elif msg_type == "mouse_click":
                        btn = data.get("button", "left")
                        try:
                            import pyautogui
                            if btn == "right":
                                pyautogui.rightClick()
                            elif btn == "double":
                                pyautogui.doubleClick()
                            elif btn == "middle":
                                pyautogui.middleClick()
                            else:
                                pyautogui.click()
                        except Exception:
                            pass
                    elif msg_type == "mouse_scroll":
                        dy = int(data.get("dy", 0))
                        try:
                            import pyautogui
                            pyautogui.scroll(dy)
                        except Exception:
                            pass
                    elif msg_type == "media":
                        action = data.get("action", "")
                        try:
                            import pyautogui
                            if action == "playpause":
                                pyautogui.press("playpause")
                            elif action == "next":
                                pyautogui.press("nexttrack")
                            elif action == "prev":
                                pyautogui.press("prevtrack")
                            elif action == "volume_up":
                                pyautogui.press("volumeup")
                            elif action == "volume_down":
                                pyautogui.press("volumedown")
                            elif action == "mute":
                                pyautogui.press("volumemute")
                        except Exception:
                            pass
                    elif msg_type == "system":
                        action = data.get("action", "")
                        try:
                            import pyautogui
                            if action == "lock":
                                import ctypes
                                ctypes.windll.user32.LockWorkStation()
                            elif action == "desktop":
                                pyautogui.hotkey("win", "d")
                            elif action == "screenshot":
                                pyautogui.hotkey("win", "printscreen")
                            elif action == "browser":
                                import webbrowser
                                webbrowser.open("https://www.google.com")
                            elif action == "taskmgr":
                                pyautogui.hotkey("ctrl", "shift", "esc")
                        except Exception:
                            pass
                    elif msg_type == "type_text":
                        text = data.get("text", "")
                        if text:
                            try:
                                import pyautogui
                                pyautogui.write(text, interval=0.01)
                            except Exception:
                                pass
            except WebSocketDisconnect:
                pass
            finally:
                self._clients.discard(websocket)
                self._forget_socket(websocket)

        return app

    # ── serve ─────────────────────────────────────────────────────────────
    async def _serve_alias(self) -> None:
        """Legacy HTTPS alias server kept for compatibility, but not used for QR pairing."""
        ssl_key  = get_user_data_dir() / "config" / "certs" / "helios-ai.key"
        ssl_cert = get_user_data_dir() / "config" / "certs" / "helios-ai.crt"
        asyncio.get_event_loop().run_in_executor(None, _ensure_network_access, PORT + 1)
        cfg = uvicorn.Config(
            self.app, host="0.0.0.0", port=PORT + 1, log_level="warning",
            ssl_keyfile=str(ssl_key), ssl_certfile=str(ssl_cert),
            log_config=None, access_log=False,
        )
        print(f"[Dashboard] Manual entry:  {self._ip}:{PORT + 1}  (legacy HTTPS alias)")
        await uvicorn.Server(cfg).serve()
    async def serve(self) -> None:
        if not _DEPS_OK:
            print("[Dashboard] fastapi/uvicorn not installed - dashboard disabled.")
            print("[Dashboard] Run:  pip install fastapi 'uvicorn[standard]' cryptography")
            return

        # Firewall setup runs in a thread - uvicorn starts immediately,
        # no waiting for UAC dialogs or subprocess timeouts.
        asyncio.get_event_loop().run_in_executor(None, _ensure_network_access, PORT)

        cfg = uvicorn.Config(
            self.app, host="0.0.0.0", port=PORT, log_level="warning",
            log_config=None, access_log=False,
        )

        print(f"[Dashboard] http://{self._ip}:{PORT}")
        print("[Dashboard] Press 'Mobile Connect' in Helios-Ai UI to get the QR code.")
        await uvicorn.Server(cfg).serve()
