import pytest

from assistant.config import Config, ConfigError

BASE = {
    "TELEGRAM_TOKEN": "123:secret-token",
    "TELEGRAM_CHAT_ID": "42",
    "ASANA_PAT": "asana-secret",
    "DATABASE_URL": "postgresql://u:dbsecret@db/x",
    "TZ": "America/Chicago",
}


def test_loads_required_and_optional():
    c = Config.from_env({**BASE, "ASANA_PROJECT_GIDS": " 1, 2 ,,", "WASH_MINUTES": "2"})
    assert c.telegram_chat_id == 42
    assert c.asana_project_gids == ("1", "2")
    assert c.tz.key == "America/Chicago"
    assert c.wash_minutes == 2 and c.dry_minutes is None


@pytest.mark.parametrize("name", ["TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID", "ASANA_PAT", "DATABASE_URL"])
def test_missing_required_fails(name):
    with pytest.raises(ConfigError, match=name):
        Config.from_env({**BASE, name: "  "})


@pytest.mark.parametrize(
    "override",
    [{"TELEGRAM_CHAT_ID": "abc"}, {"TZ": "Mars/Base"}, {"WASH_MINUTES": "0"}, {"DRY_MINUTES": "x"}],
)
def test_invalid_values_fail(override):
    with pytest.raises(ConfigError):
        Config.from_env({**BASE, **override})


def test_secrets_not_in_repr():
    text = repr(Config.from_env(BASE))
    for secret in ("secret-token", "asana-secret", "dbsecret"):
        assert secret not in text
    assert "42" in text


def test_tz_defaults_to_utc():
    assert Config.from_env({k: v for k, v in BASE.items() if k != "TZ"}).tz.key == "UTC"


def test_asana_flag_defaults_on_and_off_needs_no_token():
    assert Config.from_env(BASE).asana_enabled is True
    off = Config.from_env({**BASE, "ASANA_ENABLED": "false", "ASANA_PAT": ""})
    assert off.asana_enabled is False and off.asana_pat is None
    assert Config.from_env({**BASE, "ASANA_ENABLED": " Yes "}).asana_enabled is True


def test_asana_flag_rejects_typos():
    with pytest.raises(ConfigError, match="ASANA_ENABLED"):
        Config.from_env({**BASE, "ASANA_ENABLED": "flase"})
