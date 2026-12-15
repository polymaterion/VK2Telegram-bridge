"""Константы сервиса (раздел 5 ТЗ) и параметры протокола ВК (раздел 4)."""

HISTORY_COUNT = 50
POLL_INTERVAL_SEC = 60
VK_MIN_CALL_INTERVAL_SEC = 0.35
DEDUP_TTL_SEC = 604800  # 7 суток
CAPTION_LIMIT = 1024
TEXT_LIMIT = 4096
ALBUM_LIMIT = 10
PHOTO_MAX_BYTES = 10 * 1024 * 1024
RETRY_ATTEMPTS = 3
RETRY_BACKOFF_SEC = (1, 2, 4)
DEST_MIN_INTERVAL_SEC = 1.0
QUEUE_MAXSIZE = 1000
OWNER_NOTIFY_MIN_INTERVAL_SEC = 600
MSG_LINK_ID_FIELD = "conversation_message_id"

# --- протокол ВК (раздел 4) ---
VK_API_URL = "https://api.vk.ru/method/{method}"
VK_API_VERSION = "5.199"
VK_BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
VK_HEADERS = {
    "User-Agent": VK_BROWSER_UA,
    "Origin": "https://vk.ru",
    "Referer": "https://vk.ru/",
}
VK_AUTH_ERROR_CODES = (5, 1110)
VK_RATE_ERROR_CODE = 6
VK_FLOOD_ERROR_CODE = 9
LONGPOLL_WAIT_SEC = 25
LONGPOLL_MODE = 234
LONGPOLL_VERSION = 3
VK_ERROR_PAUSE_SEC = 5
TOKEN_REFRESH_MAX_FAILURES = 3
# пауза перед 1-й, 2-й и 3-й попыткой обновления токена: даёт ВК время выдать новый токен
TOKEN_REFRESH_PAUSES_SEC = (0, 30, 120)

SESSION_EXPIRED_TEXT = (
    "Сессия ВК недействительна. Выполните вход (python -m app.vk.login) "
    "и перезапустите сервис."
)
