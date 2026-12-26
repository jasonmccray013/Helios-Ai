"""agent_pc/credentials.py — credential access without exposure.

Existing repo patterns (inspected at bb71e91): there is no vault
module; secrets live in config/api_keys.json under the user data dir
(%LOCALAPPDATA%\\Helios-Ai\\config\\api_keys.json on Windows, see
core/user_paths.py, llm_client.py, dashboard/server.py) and in
HELIOS_* environment variables (e.g. dashboard TTL overrides).

This accessor follows those patterns and nothing else:

  * lookup order: HELIOS_AGENT_PC_<NAME> env var, then the
    "<name>" key of api_keys.json (lower_snake_case);
  * values are NEVER returned to the caller, logged, or included in
    repr/exceptions. has()/presence() answer booleans only;
  * inject(name, callback) hands the value to a trusted callback
    (e.g. the browser core filling a login field) and returns the
    callback's result. The model-facing layer only ever sees
    presence + "injected ok/failed";
  * values are read fresh on each inject and not cached on the
    object, so rotating a key needs no restart and a heap dump of
    this object holds no secret.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional

ENV_PREFIX = "HELIOS_AGENT_PC_"
_NAME_OK = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")


def _default_api_keys_path() -> Path:
    # Mirrors core/user_paths.get_user_data_dir() without importing it
    # (importing repo modules here would couple tests to the app).
    app_data = os.getenv("LOCALAPPDATA") or os.path.expanduser("~")
    return Path(app_data) / "Helios-Ai" / "config" / "api_keys.json"


class CredentialMissing(KeyError):
    """Raised by inject() when no value exists. Carries the NAME only."""


class CredentialStore:
    def __init__(self, api_keys_path=None,
                 environ: Optional[Mapping[str, str]] = None,
                 env_prefix: str = ENV_PREFIX):
        self._api_keys_path = (Path(api_keys_path) if api_keys_path
                               else _default_api_keys_path())
        self._environ = os.environ if environ is None else environ
        self._env_prefix = env_prefix

    def __repr__(self) -> str:
        return (f"CredentialStore(api_keys_path={self._api_keys_path!r}, "
                f"env_prefix={self._env_prefix!r}, values=<never shown>)")

    @staticmethod
    def _check_name(name: str) -> str:
        name = str(name or "").strip()
        if not _NAME_OK.match(name):
            raise ValueError(
                f"invalid credential name {name!r}: use letters, digits, "
                "underscores (e.g. 'example_site_password')")
        return name

    def _lookup(self, name: str) -> Optional[str]:
        env_name = self._env_prefix + name.upper()
        value = self._environ.get(env_name)
        if value:
            return str(value)
        try:
            data = json.loads(
                self._api_keys_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if isinstance(data, dict):
            value = data.get(name.lower())
            if value:
                return str(value)
        return None

    def has(self, name: str) -> bool:
        return self._lookup(self._check_name(name)) is not None

    def presence(self, names: Iterable[str]) -> dict:
        """{name: bool} — safe to show the model / HUD / audit log."""
        return {name: self.has(name) for name in names}

    def inject(self, name: str, callback: Callable[[str], object]):
        """Pass the secret to a trusted callback; return its result.

        The callback is the browser core's field-filler (or similar),
        never model-generated code. If the callback raises, the
        exception propagates unchanged — callers must not log callback
        arguments.
        """
        name = self._check_name(name)
        value = self._lookup(name)
        if value is None:
            raise CredentialMissing(
                f"no credential configured for {name!r} "
                f"(set {self._env_prefix}{name.upper()} or add "
                f"'{name.lower()}' to api_keys.json)")
        return callback(value)

    # Alias that reads naturally at form-filling call sites.
    fill = inject
