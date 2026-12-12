"""Settings read from the environment (.env via Docker Compose).

Secrets are kept out of repr() so they never end up in logs or tracebacks.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo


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
        )


def _flag(env: dict[str, str], name: str, default: bool) -> bool:
    raw = env.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("true", "1", "yes", "on"):
        return True
    if raw in ("false", "0", "no", "off"):
        return False
    raise ConfigError(f"{name} must be true or false")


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
