"""Общие фикстуры тестов EssayistBot: изолируют локальный `.env` боевого сервера,
чтобы модульные тесты OpenRouter и Polza.ai не зависели от ключей на диске."""
from __future__ import annotations

import os
import tempfile

import pytest

_BOOT_ENV_DIR = tempfile.mkdtemp(prefix="essayist-test-env-")
_EMPTY_ENV_FILE = os.path.join(_BOOT_ENV_DIR, ".env.empty")
with open(_EMPTY_ENV_FILE, "w", encoding="utf-8") as _f:
    _f.write("")

os.environ["ESSAYIST_ENV_PATH"] = _EMPTY_ENV_FILE
for _k in (
    "POLZA_API_KEY",
    "LLM_BASE_URL",
    "OPENROUTER_BASE_URL",
    "OPENROUTER_WEB_ENGINE",
    "OPENROUTER_MODEL_FAST",
    "OPENROUTER_MODEL_CRITIC",
    "OPENROUTER_MODEL_STRONG",
    "OPENROUTER_MODEL_FALLBACK",
    "OPENROUTER_PROVIDER_SORT",
    "OPENROUTER_ALLOW_FALLBACKS",
):
    os.environ.pop(_k, None)
os.environ.setdefault("OPENROUTER_API_KEY", "test-openrouter-key")
os.environ.setdefault("ADMIN_USER_ID", "1")
os.environ.setdefault("TWIDGEST_BOT_USERNAME", "TwidgestBot")
# Музыка с диска сервера не должна влиять на тесты: по умолчанию библиотека пуста
os.environ["KELBIC_MUSIC_DIR"] = tempfile.mkdtemp(prefix="kelbic-music-empty-")


@pytest.fixture(autouse=True)
def _isolate_live_dotenv(monkeypatch):
    monkeypatch.setenv("ESSAYIST_ENV_PATH", _EMPTY_ENV_FILE)
    for key in (
        "POLZA_API_KEY",
        "LLM_BASE_URL",
        "OPENROUTER_BASE_URL",
        "OPENROUTER_WEB_ENGINE",
        "OPENROUTER_MODEL_FAST",
        "OPENROUTER_MODEL_CRITIC",
        "OPENROUTER_MODEL_STRONG",
        "OPENROUTER_MODEL_FALLBACK",
        "OPENROUTER_PROVIDER_SORT",
        "OPENROUTER_ALLOW_FALLBACKS",
    ):
        monkeypatch.delenv(key, raising=False)
