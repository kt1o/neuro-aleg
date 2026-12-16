"""Настройки берутся из файла .env (см. .env.example)."""
import os
from pathlib import Path

from dotenv import load_dotenv

BASE = Path(__file__).resolve().parent
load_dotenv(BASE / ".env")

DATA = BASE / "data"
DATA.mkdir(exist_ok=True)


def _s(name, default=""):
    v = os.getenv(name)
    return default if v is None or v.strip() == "" else v.strip()


def _b(name, default):
    v = os.getenv(name)
    if v is None or v.strip() == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on", "да")


def _i(name, default):
    try:
        return int(_s(name, str(default)))
    except ValueError:
        return default


def _f(name, default):
    try:
        return float(_s(name, str(default)).replace(",", "."))
    except ValueError:
        return default


def _list(name):
    return [x.strip().lstrip("@").lower() for x in os.getenv(name, "").split(",") if x.strip()]


# --- Telegram (бот от @BotFather, подключённый через Telegram Business) ---
BOT_TOKEN = _s("BOT_TOKEN")
TG_PROXY = _s("TG_PROXY")  # например socks5://127.0.0.1:1080 — если api.telegram.org не открывается

# --- DeepSeek ---
DEEPSEEK_API_KEY = _s("DEEPSEEK_API_KEY")
DEEPSEEK_BASE_URL = _s("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
DEEPSEEK_MODEL = _s("DEEPSEEK_MODEL", "deepseek-flash")
VISION_MODEL = _s("VISION_MODEL", "deepseek-flash")
VISION_ENABLED = _b("VISION_ENABLED", True)
TEMPERATURE = _f("TEMPERATURE", 0.9)

# --- Распознавание речи (локально, faster-whisper) ---
WHISPER_MODEL = _s("WHISPER_MODEL", "small")
WHISPER_DEVICE = _s("WHISPER_DEVICE", "cpu")
WHISPER_LANG = _s("WHISPER_LANG", "ru")
MAX_MEDIA_SEC = _i("MAX_MEDIA_SEC", 300)

# --- Кому отвечать ---
SKIP_STRANGERS = _b("SKIP_STRANGERS", True)

# --- Поведение ---
DRY_RUN = _b("DRY_RUN", True)
REPLY_LENGTH = _i("REPLY_LENGTH", 3)  # 1..5, дальше меняется кнопками
DEBOUNCE_SEC = _f("DEBOUNCE_SEC", 10)
EXTRA_DELAY_MIN = _f("EXTRA_DELAY_MIN", 3)
EXTRA_DELAY_MAX = _f("EXTRA_DELAY_MAX", 30)
PAUSE_AFTER_MANUAL_MIN = _f("PAUSE_AFTER_MANUAL_MIN", 15)
HISTORY_LIMIT = _i("HISTORY_LIMIT", 30)
EXAMPLES_K = _i("EXAMPLES_K", 10)
MAX_PARTS = _i("MAX_PARTS", 5)
MARK_READ = _b("MARK_READ", True)
TYPING_SPEED = _f("TYPING_SPEED", 0.06)  # секунд «печати» на символ
BOT_MARK = _s("BOT_MARK", "")
MY_NAME = _s("MY_NAME", "")
