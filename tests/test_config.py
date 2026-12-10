import pytest

from app.config import ConfigError, load_settings, load_vk_paths


def test_settings_require_token_and_numeric_owner():
    with pytest.raises(ConfigError):
        load_settings({"TG_OWNER_ID": "1"})
    with pytest.raises(ConfigError):
        load_settings({"TG_BOT_TOKEN": "t", "TG_OWNER_ID": "abc"})
    with pytest.raises(ConfigError):
        load_settings({"TG_BOT_TOKEN": "  ", "TG_OWNER_ID": "1"})


def test_settings_defaults_and_overrides():
    s = load_settings({"TG_BOT_TOKEN": "t", "TG_OWNER_ID": "42"})
    assert s.tg_owner_id == 42 and s.vk_token_file == "/data/web_token.json"
    assert s.redis_url == "redis://redis:6379/0" and s.log_level == "INFO"
    s = load_settings({"TG_BOT_TOKEN": "t", "TG_OWNER_ID": "42", "REDIS_URL": "redis://x/1", "LOG_LEVEL": "debug"})
    assert s.redis_url == "redis://x/1" and s.log_level == "DEBUG"


def test_vk_paths_for_login_cli():
    assert load_vk_paths({}) == ("/data/web_token.json", "/data/vk_profile")
    assert load_vk_paths({"VK_TOKEN_FILE": "/a", "VK_PROFILE_DIR": "/b"}) == ("/a", "/b")
