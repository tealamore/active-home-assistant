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


# ---------- location ----------

def test_location_is_optional_and_off_by_default():
    c = Config.from_env(BASE)
    assert c.latitude is None and c.longitude is None and not c.has_location


def test_location_is_rounded_to_two_decimals():
    c = Config.from_env({**BASE, "LATITUDE": " 41.878113 ", "LONGITUDE": "-87.629799"})
    assert (c.latitude, c.longitude) == (41.88, -87.63) and c.has_location


def test_location_is_not_in_repr():
    text = repr(Config.from_env({**BASE, "LATITUDE": "41.87", "LONGITUDE": "-87.62"}))
    assert "41.87" not in text and "87.62" not in text


@pytest.mark.parametrize("lat,lon", [("41.8", ""), ("", "-87.6")])
def test_location_needs_both(lat, lon):
    with pytest.raises(ConfigError, match="both"):
        Config.from_env({**BASE, "LATITUDE": lat, "LONGITUDE": lon})


@pytest.mark.parametrize("lat,lon", [
    ("91", "0"), ("0", "-180.5"), ("nan", "0"), ("0", "inf"), ("41,8", "0"), ("north", "0"), ("1e400", "0"),
])
def test_bad_location_fails_without_echoing_it(lat, lon):
    with pytest.raises(ConfigError) as caught:
        Config.from_env({**BASE, "LATITUDE": lat, "LONGITUDE": lon})
    message = str(caught.value)
    assert lat not in message or lat == "0"
    assert ("LATITUDE" in message) or ("LONGITUDE" in message)


def test_a_new_database_has_to_be_asked_for():
    assert not Config.from_env(BASE).new_database and Config.from_env({**BASE, "NEW_DATABASE": "true"}).new_database
