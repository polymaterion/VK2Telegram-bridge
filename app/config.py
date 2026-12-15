"""Настройки из переменных окружения (.env). Маршруты хранятся в Redis, не в файлах."""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping

MIN_PEER_ID = 2_000_000_001


class ConfigError(Exception):
    """Ошибка конфигурации: процесс завершается с кодом 1."""


@dataclass
class Settings:
    tg_bot_token: str
    tg_owner_id: int
    redis_url: str
    vk_token_file: str
    vk_profile_dir: str
    log_level: str
    vk_browser_headless: bool = False


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env
    token = (env.get("TG_BOT_TOKEN") or "").strip()
    owner = (env.get("TG_OWNER_ID") or "").strip()
    if not token:
        raise ConfigError("не задан TG_BOT_TOKEN")
    if not owner.lstrip("-").isdigit():
        raise ConfigError("TG_OWNER_ID должен быть числом")
    return Settings(
        tg_bot_token=token,
        tg_owner_id=int(owner),
        redis_url=env.get("REDIS_URL") or "redis://redis:6379/0",
        vk_token_file=env.get("VK_TOKEN_FILE") or "/data/web_token.json",
        vk_profile_dir=env.get("VK_PROFILE_DIR") or "/data/vk_profile",
        log_level=(env.get("LOG_LEVEL") or "INFO").upper(),
        # по умолчанию Chromium работает с виртуальным экраном (Xvfb), как и при входе
        vk_browser_headless=(env.get("VK_BROWSER_HEADLESS") or "0").strip().lower() in ("1", "true", "yes"),
    )


def load_vk_paths(env: Mapping[str, str] | None = None) -> tuple[str, str]:
    """Для CLI входа: нужны только пути к токену и профилю."""
    env = os.environ if env is None else env
    return (
        env.get("VK_TOKEN_FILE") or "/data/web_token.json",
        env.get("VK_PROFILE_DIR") or "/data/vk_profile",
    )
