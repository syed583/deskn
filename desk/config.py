"""Configuration. Every secret comes from the .env file (or the process
environment). Nothing here is ever logged or sent to the frontend in full."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent


def env_path() -> Path:
    """The .env file. Set DESK_ENV_FILE to keep it outside the project folder."""
    return Path(os.environ.get("DESK_ENV_FILE") or (ROOT / ".env"))


def _bool(value, default: bool = False) -> bool:
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _int(value, default: int) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def mask(value) -> str:
    """Partial view of a non-secret value: never the full text."""
    if not value:
        return "(not set)"
    s = str(value)
    if len(s) < 8:
        return "***"
    return f"{s[:3]}***{s[-2:]}"


def is_set(value) -> str:
    """For passwords and keys: only whether a value exists."""
    return "set" if value else "(not set)"


@dataclass(frozen=True)
class Settings:
    mode: str = "demo"                      # demo | live
    port: int = 8765
    mt_base_url: str = "https://mt5full3.mtapi.io"
    mt_api_key: str = ""
    mt_login: str = ""
    mt_password: str = ""
    mt_server: str = ""
    mt_investor: bool = False
    odin_host: str = "127.0.0.1"
    odin_http_port: int = 3005
    odin_tcp_port: int = 3006
    odin_user: str = ""
    odin_password: str = ""
    odin_data_dir: str = ""                 # read-only; config.json token map
    orders_enabled: bool = False            # master gate for LIVE order sending
    expiry: str = "DEC"                     # front-month token on MT5 symbols (DESK_EXPIRY)
    allowed_hosts: tuple = ()               # extra web addresses, e.g. deskn.in (DESK_ALLOWED_HOSTS)
    login_user: str = ""                    # DESK_LOGIN_USER: needed for any internet access
    login_hash: str = ""                    # DESK_LOGIN_HASH: hash only, never the password
    secure_cookies: bool = False            # DESK_SECURE_COOKIES=true behind HTTPS
    env_file: str = ""

    def __repr__(self) -> str:              # never print secrets by accident
        return f"Settings(mode={self.mode!r}, orders_enabled={self.orders_enabled})"

    def connection_info(self) -> dict:
        """What the Settings page shows. No value appears in full."""
        return {
            "env_file_found": bool(self.env_file),
            "MT_BASE_URL": mask(self.mt_base_url),
            "MT_API_KEY": is_set(self.mt_api_key),
            "MT_LOGIN": mask(self.mt_login),
            "MT_PASSWORD": is_set(self.mt_password),
            "MT_SERVER": mask(self.mt_server),
            "MT_INVESTOR": "true" if self.mt_investor else "false",
            "ODIN_HTTP_PORT": str(self.odin_http_port),
            "ODIN_TCP_PORT": str(self.odin_tcp_port),
            "ODIN_USER": mask(self.odin_user),
            "ODIN_PASSWORD": is_set(self.odin_password),
            "ODIN_DATA_DIR": "set" if self.odin_data_dir else "(not set)",
            "DESK_ORDERS_ENABLED": "true" if self.orders_enabled else "false",
            "DESK_EXPIRY": self.expiry,
            "DESK_ALLOWED_HOSTS": ", ".join(self.allowed_hosts) or "(local only)",
            "DESK_LOGIN_USER": mask(self.login_user),
            "DESK_LOGIN_HASH": is_set(self.login_hash),
            "DESK_SECURE_COOKIES": "true" if self.secure_cookies else "false",
        }


def load_settings(path: Path | None = None, environ: dict | None = None) -> Settings:
    path = path or env_path()
    values: dict = {}
    found = path.is_file()
    if found:
        values.update({k: v for k, v in dotenv_values(path).items() if v is not None})
    environ = os.environ if environ is None else environ
    for key in list(values) + [k for k in environ if k.startswith(("MT_", "ODIN_", "DESK_"))]:
        if key in environ:
            values[key] = environ[key]
    g = lambda k, d="": (values.get(k) or d).strip()
    mode = g("DESK_MODE", "demo").lower()
    return Settings(
        mode="live" if mode == "live" else "demo",
        port=_int(values.get("DESK_PORT"), 8765),
        mt_base_url=g("MT_BASE_URL", "https://mt5full3.mtapi.io").rstrip("/"),
        mt_api_key=g("MT_API_KEY"),
        mt_login=g("MT_LOGIN"),
        mt_password=values.get("MT_PASSWORD") or "",
        mt_server=g("MT_SERVER"),
        mt_investor=_bool(values.get("MT_INVESTOR")),
        odin_host=g("ODIN_HOST", "127.0.0.1"),
        odin_http_port=_int(values.get("ODIN_HTTP_PORT"), 3005),
        odin_tcp_port=_int(values.get("ODIN_TCP_PORT"), 3006),
        odin_user=g("ODIN_USER"),
        odin_password=values.get("ODIN_PASSWORD") or "",
        odin_data_dir=g("ODIN_DATA_DIR"),
        orders_enabled=_bool(values.get("DESK_ORDERS_ENABLED")),
        expiry=(g("DESK_EXPIRY", "DEC") or "DEC").upper(),
        allowed_hosts=tuple(h.strip().lower() for h in g("DESK_ALLOWED_HOSTS").split(",") if h.strip()),
        login_user=g("DESK_LOGIN_USER"),
        login_hash=g("DESK_LOGIN_HASH"),
        secure_cookies=_bool(values.get("DESK_SECURE_COOKIES")),
        env_file=str(path) if found else "",
    )
