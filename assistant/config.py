"""Settings read from the environment (.env via Docker Compose).

Secrets are kept out of repr() so they never end up in logs or tracebacks.
"""
from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from . import push

_PROJECT = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]")
_HOST = re.compile(r"[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?")


class ConfigError(Exception):
    pass


def _required(env: dict[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} is required")
    return value


@dataclass(frozen=True)
class Config:
    telegram_token: str = field(repr=False)
    telegram_chat_id: int
    asana_pat: str | None = field(repr=False)  # None when Asana is turned off
    database_url: str = field(repr=False)
    tz: ZoneInfo
    # Feature flag for the whole Asana integration. Off means no client is built,
    # so nothing calls Asana: no sync, no /today refresh, no completions.
    asana_enabled: bool = True
    asana_workspace_gid: str | None = None
    asana_project_gids: tuple[str, ...] = ()
    # Shortened only for the acceptance demo; normal defaults live in the settings table.
    wash_minutes: int | None = None
    dry_minutes: int | None = None
    # Rough location for weather and daylight, rounded to 2 decimals (about 1 km).
    # Personal data: kept out of repr and logs, and sent only to Open-Meteo.
    latitude: float | None = field(default=None, repr=False)
    longitude: float | None = field(default=None, repr=False)
    # Where the web server listens. Only this machine by default; Docker Compose widens it
    # to the container and publishes the port on the host's 127.0.0.1 only.
    api_host: str = "127.0.0.1"
    api_port: int = 8420
    # Where the updater puts new versions of the app, the watcher and the add-on.
    updates_dir: str = "updates"
    # Starting with an empty database is only right the first time.
    new_database: bool = False
    # Other names it's reached by, such as the PC's Tailscale name. Calls to any other are refused.
    api_hosts: tuple[str, ...] = ()
    # Firebase, for waking the phone: all three from its service account's JSON file, or none.
    firebase_project: str | None = None
    firebase_email: str | None = None
    firebase_key: str | None = field(default=None, repr=False)

    @property
    def has_location(self) -> bool:
        return self.latitude is not None and self.longitude is not None

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Config":
        env = dict(os.environ if env is None else env)
        chat_id = _required(env, "TELEGRAM_CHAT_ID")
        try:
            chat_id_int = int(chat_id)
        except ValueError:
            raise ConfigError("TELEGRAM_CHAT_ID must be a number") from None
        tz_name = env.get("TZ", "").strip() or "UTC"
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            raise ConfigError(f"TZ {tz_name!r} is not a known time zone") from None
        asana_enabled = _flag(env, "ASANA_ENABLED", default=True)
        projects = tuple(p.strip() for p in env.get("ASANA_PROJECT_GIDS", "").split(",") if p.strip())
        return cls(
            telegram_token=_required(env, "TELEGRAM_TOKEN"),
            telegram_chat_id=chat_id_int,
            asana_pat=_required(env, "ASANA_PAT") if asana_enabled else None,
            database_url=_required(env, "DATABASE_URL"),
            tz=tz,
            asana_enabled=asana_enabled,
            asana_workspace_gid=env.get("ASANA_WORKSPACE_GID", "").strip() or None,
            asana_project_gids=projects,
            wash_minutes=_opt_int(env, "WASH_MINUTES"),
            dry_minutes=_opt_int(env, "DRY_MINUTES"),
            **_location(env),
            api_host=env.get("API_HOST", "").strip() or "127.0.0.1",
            api_port=_port(env, "API_PORT", 8420),
            api_hosts=_hosts(env),
            updates_dir=env.get("UPDATES_DIR", "").strip() or "updates",
            new_database=_flag(env, "NEW_DATABASE", default=False),
            **_firebase(env),
        )


def _location(env: dict[str, str]) -> dict[str, float | None]:
    """LATITUDE and LONGITUDE: both or neither. Errors never include the values."""
    raw = {name: env.get(name, "").strip() for name in ("LATITUDE", "LONGITUDE")}
    if not any(raw.values()):
        return {"latitude": None, "longitude": None}
    if not all(raw.values()):
        raise ConfigError("set both LATITUDE and LONGITUDE, or neither")
    out = {}
    for name, limit in (("LATITUDE", 90), ("LONGITUDE", 180)):
        try:
            value = float(raw[name])
        except ValueError:
            raise ConfigError(f"{name} must be a number") from None
        if not math.isfinite(value) or abs(value) > limit:
            raise ConfigError(f"{name} must be between -{limit} and {limit}")
        out[name.lower()] = round(value, 2)
    return out


def _flag(env: dict[str, str], name: str, default: bool) -> bool:
    raw = env.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("true", "1", "yes", "on"):
        return True
    if raw in ("false", "0", "no", "off"):
        return False
    raise ConfigError(f"{name} must be true or false")


def _firebase(env: dict[str, str]) -> dict[str, str]:
    names = {"firebase_project": "FIREBASE_PROJECT_ID", "firebase_email": "FIREBASE_CLIENT_EMAIL",
             "firebase_key": "FIREBASE_PRIVATE_KEY"}
    raw = {key: env.get(name, "").strip().strip("\"'") for key, name in names.items()}
    if not any(raw.values()):
        return {}
    if not all(raw.values()):
        raise ConfigError(f"set all of {', '.join(names.values())}, or none")
    if not _PROJECT.fullmatch(raw["firebase_project"]):
        raise ConfigError("FIREBASE_PROJECT_ID must be a project id such as my-assistant-1a2b3")
    try:
        push.load_key(raw["firebase_key"])
    except ValueError:
        raise ConfigError("FIREBASE_PRIVATE_KEY must be private_key from the JSON file, on one line with its \\n") from None
    return raw


def _hosts(env: dict[str, str]) -> tuple[str, ...]:
    hosts = tuple(h.strip().casefold() for h in env.get("API_HOSTS", "").split(",") if h.strip())
    if any(not _HOST.fullmatch(h) for h in hosts):
        raise ConfigError("API_HOSTS must be plain names such as my-pc.example.ts.net, without https:// or a port")
    return hosts


def _port(env: dict[str, str], name: str, default: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    if not raw.isascii() or not raw.isdigit() or not 1 <= int(raw[:6]) <= 65535:
        raise ConfigError(f"{name} must be a port number between 1 and 65535")
    return int(raw)


def _opt_int(env: dict[str, str], name: str) -> int | None:
    raw = env.get(name, "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a whole number of minutes") from None
    if not 1 <= value <= 24 * 60:
        raise ConfigError(f"{name} must be between 1 and 1440")
    return value
