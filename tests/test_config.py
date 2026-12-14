import pytest

from guardette.config import ConfigManager
from guardette.exceptions import ConfigurationException


def test_config_manager_requires_client_secret(monkeypatch):
    monkeypatch.delenv("CLIENT_SECRET", raising=False)

    with pytest.raises(ConfigurationException, match="CLIENT_SECRET"):
        ConfigManager()


def test_config_manager_parses_environment_settings(monkeypatch):
    monkeypatch.setenv("CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("PSEUDONYMIZE_SALT", "salt")
    monkeypatch.setenv("PROXY_CLIENT_TIMEOUT_SECS", "30")
    monkeypatch.setenv("SECRET_MANAGER_CACHE_TTL_SECS", "45")
    monkeypatch.setenv("PSEUDONYMIZE_EMAIL_DOMAINS_ALLOWLIST", "Example.COM,internal.test")

    config = ConfigManager()

    assert config.CLIENT_SECRET == "client-secret"  # noqa: S105
    assert config.PSEUDONYMIZE_SALT == "salt"
    assert config.PROXY_CLIENT_TIMEOUT_SECS == 30
    assert config.SECRET_MANAGER_CACHE_TTL_SECS == 45
    assert config.PSEUDONYMIZE_EMAIL_DOMAINS_ALLOWLIST == ("example.com", "internal.test")
    assert config.get("MISSING_SETTING", default="fallback") == "fallback"


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, True), ("false", False), ("0", False), (" OFF ", False), ("true", True), ("1", True), ("yes", True)],
)
def test_config_manager_meta_endpoint_setting(monkeypatch, value, expected):
    monkeypatch.setenv("CLIENT_SECRET", "client-secret")
    if value is None:
        monkeypatch.delenv("GUARDETTE_META_ENABLED", raising=False)
    else:
        monkeypatch.setenv("GUARDETTE_META_ENABLED", value)

    assert ConfigManager().GUARDETTE_META_ENABLED is expected
