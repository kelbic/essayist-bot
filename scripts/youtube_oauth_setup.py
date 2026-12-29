#!/usr/bin/env python3
"""Одноразовая генерация read-only `YOUTUBE_OAUTH_REFRESH_TOKEN` для YouTube Analytics API v2.

Поддерживает 3 способа запуска (интерактивный ввод защищает от спецсимволов bash вроде `&` и `$`):
  1) Интерактивно (рекомендуется — просто запусти без аргументов):
     /root/twidgest-bot/venv/bin/python /root/essayist-bot/scripts/youtube_oauth_setup.py --save

  2) Из скачанного JSON-файла клиента Google Cloud («Download JSON»):
     /root/twidgest-bot/venv/bin/python /root/essayist-bot/scripts/youtube_oauth_setup.py --client-json client_secret.json --save

  3) Через флаги:
     /root/twidgest-bot/venv/bin/python /root/essayist-bot/scripts/youtube_oauth_setup.py --client-id '...' --client-secret '...' --save

Запрашивает скоупы для аналитики и загрузки Shorts (`yt-analytics.readonly`, `youtube.readonly`, `youtube.upload`).
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import urllib.error
import urllib.parse
import urllib.request

SCOPES = (
    "https://www.googleapis.com/auth/yt-analytics.readonly "
    "https://www.googleapis.com/auth/youtube.readonly "
    "https://www.googleapis.com/auth/youtube.upload"
)
REDIRECT_URI = "http://localhost:8765"
DEFAULT_ENV_FILE = Path("/etc/essayist-video.env")


def _clean_cred(val: str) -> str:
    return (val or "").strip().strip("'\"")


def _load_from_json_text_or_path(raw: str) -> tuple[str, str]:
    s = raw.strip()
    if s.startswith("{"):
        doc = json.loads(s)
    else:
        doc = json.loads(Path(s).expanduser().read_text("utf-8"))
    block = doc.get("installed") or doc.get("web") or doc
    cid = _clean_cred(str(block.get("client_id") or ""))
    sec = _clean_cred(str(block.get("client_secret") or ""))
    if not cid or not sec:
        raise ValueError("В JSON не найдены поля client_id / client_secret")
    return cid, sec


def _upsert_env_vars(env_path: Path, updates: dict[str, str]) -> None:
    lines: list[str] = []
    if env_path.is_file():
        lines = env_path.read_text("utf-8").splitlines()
    seen: set[str] = set()
    new_lines: list[str] = []
    for ln in lines:
        s = ln.strip()
        if s and not s.startswith("#") and "=" in s:
            k = s.split("=", 1)[0].strip()
            if k in updates:
                new_lines.append(f"{k}={updates[k]}")
                seen.add(k)
                continue
        new_lines.append(ln)
    for k, v in updates.items():
        if k not in seen:
            new_lines.append(f"{k}={v}")
    tmp = env_path.with_name(f".{env_path.name}.{os.getpid()}.tmp")
    tmp.write_text("\n".join(new_lines).rstrip() + "\n", encoding="utf-8")
    if env_path.is_file():
        st_mode = env_path.stat().st_mode
        os.chmod(tmp, st_mode)
    else:
        os.chmod(tmp, 0o600)
    os.replace(tmp, env_path)


def _read_env_vars(env_path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not env_path.is_file():
        return out
    for ln in env_path.read_text("utf-8").splitlines():
        s = ln.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[k.strip()] = _clean_cred(v)
    return out


def _verify_channel_for_token(access_token: str) -> tuple[str, str]:
    if not access_token:
        return "", ""
    req = urllib.request.Request(
        "https://www.googleapis.com/youtube/v3/channels?part=snippet&mine=true",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            doc = json.loads(resp.read().decode("utf-8"))
        items = doc.get("items") or []
        if items and isinstance(items[0], dict):
            cid = str(items[0].get("id") or "")
            title = str((items[0].get("snippet") or {}).get("title") or "")
            return cid, title
    except Exception:
        pass
    return "", ""


def main() -> None:
    ap = argparse.ArgumentParser(description="Obtain YouTube Analytics/Upload OAuth2 refresh token")
    ap.add_argument("--client-id", default="", help="Google Cloud OAuth 2.0 Client ID (.apps.googleusercontent.com)")
    ap.add_argument("--client-secret", default="", help="Google Cloud OAuth 2.0 Client Secret (обычно начинается с GOCSPX-)")
    ap.add_argument("--client-json", default="", help="Путь к скачанному client_secret_*.json (или сама JSON-строка)")
    ap.add_argument(
        "--use-existing-client",
        action="store_true",
        help="Взять YOUTUBE_OAUTH_CLIENT_ID / SECRET из /etc/essayist-video.env",
    )
    ap.add_argument(
        "--token-var",
        default="YOUTUBE_OAUTH_REFRESH_TOKEN",
        help="Имя переменной для сохранения refresh_token (по умолчанию YOUTUBE_OAUTH_REFRESH_TOKEN)",
    )
    ap.add_argument(
        "--expect-channel-id",
        default="",
        help="Опциональная проверка channel_id (UC...) после авторизации, чтобы не перепутать бренд-канал",
    )
    ap.add_argument("--save", action="store_true", help="Сразу прописать токен в /etc/essayist-video.env")
    args = ap.parse_args()

    cid = _clean_cred(args.client_id)
    sec = _clean_cred(args.client_secret)

    if args.use_existing_client:
        env_map = _read_env_vars(DEFAULT_ENV_FILE)
        cid = cid or env_map.get("YOUTUBE_OAUTH_CLIENT_ID", "")
        sec = sec or env_map.get("YOUTUBE_OAUTH_CLIENT_SECRET", "")

    if args.client_json:
        cid, sec = _load_from_json_text_or_path(args.client_json)
    elif not cid or not sec:
        print("\nПодсказка: можно вставить сразу ВЕСЬ текст скачанного JSON («Download JSON» в Google Cloud)")
        print("ИЛИ вставить по очереди Client ID и полный Client Secret (начинается с GOCSPX-).\n")
        first = input("Вставь Client ID (или JSON целиком в одну строку): ").strip()
        if first.startswith("{"):
            cid, sec = _load_from_json_text_or_path(first)
        else:
            cid = _clean_cred(first)
            sec = _clean_cred(input("Вставь Client Secret (полный GOCSPX-..., НЕ замаскированный ****): "))

    if not cid or ".apps.googleusercontent.com" not in cid:
        raise SystemExit(
            f"❌ Ошибка: Client ID выглядит неверно ({cid!r}). Он должен заканчиваться на .apps.googleusercontent.com"
        )
    if not sec or "*" in sec or sec == "SECRET" or len(sec) < 16:
        raise SystemExit(
            "❌ Ошибка: Client Secret пустой, замаскирован звёздочками (****) или слишком короткий.\n"
            "В Google Cloud Console после закрытия окна секрет скрывается под ****!\n"
            "Открой свой OAuth Client в Google Cloud -> нажми «+ Add secret» (создать новый секрет) -> "
            "сразу скопируй полный GOCSPX-... (или нажми «Download JSON»)."
        )

    auth_params = {
        "client_id": cid,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": SCOPES,
        "access_type": "offline",
        "prompt": "select_account consent",
    }
    auth_url = f"https://accounts.google.com/o/oauth2/v2/auth?{urllib.parse.urlencode(auth_params)}"
    print("\n1. Открой эту НОВУЮ ссылку в браузере и выбери нужный бренд-аккаунт YouTube:\n")
    print(auth_url)
    print(
        "\n2. Нажми «Continue / Разрешить», дождись перехода на http://localhost:8765/?... "
        "и вставь сюда полный адрес из строки браузера:\n"
    )
    raw = input("Вставь полный redirect URL (или параметр code): ").strip().strip("'\"")
    if "code=" in raw:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(raw).query)
        code = (qs.get("code") or [""])[0].strip()
    else:
        code = raw
    if not code:
        raise SystemExit("❌ Ошибка: пустой code.")

    body = urllib.parse.urlencode(
        {
            "code": code,
            "client_id": cid,
            "client_secret": sec,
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
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            doc = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        print(f"\n❌ Google вернул HTTP {exc.code}: {err_body}\n")
        if exc.code == 401 or "invalid_client" in err_body:
            print(
                "Причина `401 / invalid_client`: Client ID верный, но НЕ совпал Client Secret (или тип клиента не Desktop/Web без секрета).\n"
                "Решение за 15 секунд:\n"
                "  1) Открой свой OAuth 2.0 Client в Google Cloud Console -> Clients.\n"
                "  2) Убедись, что Application type = Desktop app.\n"
                "  3) В блоке Client secrets нажми «+ Add secret» и скопируй ПОЛНУЮ строку `GOCSPX-...` (не `****xxxx` из таблицы!).\n"
                "  4) Запусти этот скрипт заново и пройди по новой ссылке (старый `code` одноразовый)."
            )
        elif "invalid_grant" in err_body:
            print("Причина `invalid_grant`: одноразовый `code` устарел или уже использовался. Просто запусти скрипт ещё раз.")
        raise SystemExit(1)

    rt = str(doc.get("refresh_token") or "").strip()
    if not rt:
        raise SystemExit(f"❌ Google не вернул refresh_token: {doc}")

    at = str(doc.get("access_token") or "").strip()
    got_cid, got_title = _verify_channel_for_token(at)
    if got_cid:
        print(f"\n🔎 Авторизован YouTube-канал: «{got_title}» ({got_cid})")
    if args.expect_channel_id and got_cid and got_cid != args.expect_channel_id.strip():
        raise SystemExit(
            f"❌ Выбран не тот канал! Ожидался {args.expect_channel_id}, а авторизован «{got_title}» ({got_cid}).\n"
            "Запусти скрипт ещё раз и в списке бренд-аккаунтов Google выбери нужный канал."
        )

    token_var = args.token_var.strip() or "YOUTUBE_OAUTH_REFRESH_TOKEN"
    if token_var == "YOUTUBE_OAUTH_REFRESH_TOKEN":
        updates = {
            "YOUTUBE_OAUTH_CLIENT_ID": cid,
            "YOUTUBE_OAUTH_CLIENT_SECRET": sec,
            token_var: rt,
        }
    else:
        updates = {token_var: rt}

    if args.save:
        _upsert_env_vars(DEFAULT_ENV_FILE, updates)
        print(f"\n✅ Сохранено прямо в {DEFAULT_ENV_FILE} ({', '.join(updates.keys())})!")
        print("Kelbic (`YOUTUBE_OAUTH_REFRESH_TOKEN`) не затронут.")
    else:
        print(f"\n✅ Готово! Добавь в {DEFAULT_ENV_FILE}:\n")
        for k, v in updates.items():
            print(f"{k}={v}")
        print()


if __name__ == "__main__":
    main()
