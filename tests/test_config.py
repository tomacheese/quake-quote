"""config.py の環境変数読み込みに関するテスト。"""
import pytest

from config import Config, ConfigError, load_config


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("DOT_APP_API_TOKEN", "dummy-token")
    monkeypatch.setenv("DOT_DEVICE_ID", "dummy-device-id")
    monkeypatch.delenv("MIN_PUSH_INTERVAL_SEC", raising=False)
    monkeypatch.delenv("EARTHQUAKE_ENTRY_COUNT", raising=False)


@pytest.mark.parametrize("name", ["DOT_APP_API_TOKEN", "DOT_DEVICE_ID"])
def test_load_config_requires_setting(monkeypatch, name):
    monkeypatch.delenv(name)

    with pytest.raises(ConfigError) as error:
        load_config()

    assert str(error.value) == f"{name} が設定されていません。"


def test_load_config_uses_defaults():
    assert load_config() == Config("dummy-token", "dummy-device-id", 30, 3)


@pytest.mark.parametrize(("interval", "count"), [("60", "5"), ("0", "1")])
def test_load_config_reads_overrides_down_to_minimum(monkeypatch, interval, count):
    monkeypatch.setenv("MIN_PUSH_INTERVAL_SEC", interval)
    monkeypatch.setenv("EARTHQUAKE_ENTRY_COUNT", count)

    config = load_config()

    assert (config.min_push_interval_sec, config.entry_count) == (int(interval), int(count))


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("EARTHQUAKE_ENTRY_COUNT", "0", "EARTHQUAKE_ENTRY_COUNT must be >= 1."),
        ("EARTHQUAKE_ENTRY_COUNT", "-1", "EARTHQUAKE_ENTRY_COUNT must be >= 1."),
        ("EARTHQUAKE_ENTRY_COUNT", "abc", "EARTHQUAKE_ENTRY_COUNT must be an integer >= 1."),
        ("MIN_PUSH_INTERVAL_SEC", "-1", "MIN_PUSH_INTERVAL_SEC must be >= 0."),
        ("MIN_PUSH_INTERVAL_SEC", "abc", "MIN_PUSH_INTERVAL_SEC must be an integer >= 0."),
    ],
)
def test_load_config_rejects_invalid_numbers(monkeypatch, name, value, message):
    monkeypatch.setenv(name, value)

    with pytest.raises(ConfigError) as error:
        load_config()

    assert str(error.value) == message
