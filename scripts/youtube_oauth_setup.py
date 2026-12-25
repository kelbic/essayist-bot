#!/usr/bin/env python3
"""Одноразовая генерация read-only `YOUTUBE_OAUTH_REFRESH_TOKEN` для YouTube Analytics API v2.

Запуск на ноутбуке или сервере (с пробросом порта или ручным копированием `code` из адресной строки):
  python3 scripts/youtube_oauth_setup.py --client-id <ID> --client-secret <SECRET>

Запрашивает ТОЛЬКО read-only скоупы (`yt-analytics.readonly` и `youtube.readonly`) —
никаких прав на удаление/изменение роликов токен не имеет.
"""
from __future__ import annotations

import argparse
import json
import urllib.parse
import urllib.request

SCOPES = (
    "https://www.googleapis.com/auth/yt-analytics.readonly "
    "https://www.googleapis.com/auth/youtube.readonly"
)
REDIRECT_URI = "http://localhost:8765"


def main() -> None:
    ap = argparse.ArgumentParser(description="Obtain read-only YouTube Analytics OAuth2 refresh token")
    ap.add_argument("--client-id", required=True, help="Google Cloud OAuth 2.0 Client ID (Desktop app)")
    ap.add_argument("--client-secret", required=True, help="Google Cloud OAuth 2.0 Client Secret")
    args = ap.parse_args()

    auth_params = {
        "client_id": args.client_id.strip(),
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": SCOPES,
        "access_type": "offline",
        "prompt": "consent",
    }
    auth_url = f"https://accounts.google.com/o/oauth2/v2/auth?{urllib.parse.urlencode(auth_params)}"
    print("\n1. Открой эту ссылку в браузере под аккаунтом владельца канала @kelbic.computer:\n")
    print(auth_url)
    print(
        "\n2. После нажатия «Разрешить» браузер перейдёт на http://localhost:8765/?code=4/0A... "
        "(даже если страница покажет ERR_CONNECTION_REFUSED — просто скопируй весь URL или параметр code=):\n"
    )
    raw = input("Вставь полный redirect URL или сам code: ").strip()
    if "code=" in raw:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(raw).query)
        code = (qs.get("code") or [""])[0].strip()
    else:
        code = raw
    if not code:
        raise SystemExit("Ошибка: пустой code.")

    body = urllib.parse.urlencode(
        {
            "code": code,
            "client_id": args.client_id.strip(),
            "client_secret": args.client_secret.strip(),
            "redirect_uri": REDIRECT_URI,
            "grant_type": "authorization_code",
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://oauth2.googleapis.com/token",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        doc = json.loads(resp.read().decode("utf-8"))
    rt = str(doc.get("refresh_token") or "").strip()
    if not rt:
        raise SystemExit(f"Google не вернул refresh_token: {doc}")

    print("\n✅ Готово! Добавь эти 3 строки в /etc/essayist-video.env и перезапусти essayist-bot.service:\n")
    print(f"YOUTUBE_OAUTH_CLIENT_ID={args.client_id.strip()}")
    print(f"YOUTUBE_OAUTH_CLIENT_SECRET={args.client_secret.strip()}")
    print(f"YOUTUBE_OAUTH_REFRESH_TOKEN={rt}\n")


if __name__ == "__main__":
    main()
