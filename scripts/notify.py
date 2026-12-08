"""Отправка отчётов в Telegram и WeChat.

Токены и адреса приходят из секретов репозитория (переменные окружения),
в коде их нет. Если секрета нет — отчёт просто не уходит в этот канал,
задача при этом не падает.
"""
from __future__ import annotations

import base64
import json
import os
import secrets
import time
import urllib.error
import urllib.request

TELEGRAM_API = "https://api.telegram.org/bot{token}/sendMessage"
WECHAT_BASE = "https://ilinkai.wechat.com"
WECHAT_CHANNEL_VERSION = "2.4.6"
WECHAT_CLIENT_VERSION = 132102  # 2.4.6 -> (2 << 16) | (4 << 8) | 6
WECHAT_MESSAGE_TYPE_BOT = 2
WECHAT_MESSAGE_STATE_FINISH = 2
WECHAT_ITEM_TYPE_TEXT = 1

# Ограничения каналов на длину одного сообщения.
TELEGRAM_TEXT_LIMIT = 4096
WECHAT_TEXT_LIMIT = 1500
# Пауза между частями одного отчёта, чтобы не упереться в лимиты.
CHUNK_DELAY = 0.6


def log(message: str) -> None:
    print(message, flush=True)


def split_text(text: str, limit: int) -> list[str]:
    """Режет текст на части не длиннее limit символов, стараясь не рвать строки.

    Строки длиннее лимита режутся жёстко — иначе отчёт не уйдёт целиком.
    """
    text = (text or "").strip()
    if not text:
        return []
    if limit <= 0:
        return [text]

    chunks: list[str] = []
    current = ""
    for line in text.splitlines():
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) <= limit:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = line
    if current:
        chunks.append(current)
    return chunks


def send_telegram(text: str) -> bool:
    """Отправляет текст в Telegram. Требует TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID.

    Длинный отчёт уходит несколькими сообщениями подряд.
    """
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        log("Telegram: нет секретов TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID — отчёт не отправлен")
        return False

    chunks = split_text(text, TELEGRAM_TEXT_LIMIT)
    if not chunks:
        log("Telegram: отчёт пустой — отправлять нечего")
        return False

    ok_all = True
    for index, chunk in enumerate(chunks, start=1):
        payload = json.dumps(
            {"chat_id": chat_id, "text": chunk, "disable_web_page_preview": True}
        ).encode("utf-8")
        request = urllib.request.Request(
            TELEGRAM_API.format(token=token),
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        ok = False
        try:
            with urllib.request.urlopen(request, timeout=45) as response:
                body = json.loads(response.read().decode("utf-8", "replace"))
            ok = bool(body.get("ok"))
            if not ok:
                log("Telegram: ошибка — " + str(body)[:200])
        except urllib.error.HTTPError as exc:
            log(f"Telegram: HTTP {exc.code} — " + exc.read().decode("utf-8", "replace")[:200])
        except Exception as exc:  # noqa: BLE001
            log(f"Telegram: {type(exc).__name__}: {exc}")
        ok_all = ok_all and ok
        if not ok:
            break
        if index < len(chunks):
            time.sleep(CHUNK_DELAY)
    if ok_all:
        log(f"Telegram: отчёт отправлен ({len(chunks)} сообщ.)")
    return ok_all


def send_wechat(text: str) -> bool:
    """Отправляет текст в WeChat. Требует WECHAT_BOT_TOKEN и WECHAT_USER_ID.

    Длинный отчёт уходит несколькими сообщениями подряд.
    """
    token = os.environ.get("WECHAT_BOT_TOKEN", "").strip()
    user_id = os.environ.get("WECHAT_USER_ID", "").strip()
    if not token or not user_id:
        log("WeChat: нет секретов WECHAT_BOT_TOKEN / WECHAT_USER_ID — отчёт не отправлен")
        return False

    chunks = split_text(text, WECHAT_TEXT_LIMIT)
    if not chunks:
        log("WeChat: отчёт пустой — отправлять нечего")
        return False

    ok_all = True
    for index, chunk in enumerate(chunks, start=1):
        body = {
            "msg": {
                "from_user_id": "",
                "to_user_id": user_id,
                "client_id": f"sdk-wx-{int(time.time() * 1000)}-{secrets.token_hex(4)}",
                "message_type": WECHAT_MESSAGE_TYPE_BOT,
                "message_state": WECHAT_MESSAGE_STATE_FINISH,
                "item_list": [
                    {
                        "type": WECHAT_ITEM_TYPE_TEXT,
                        "text_item": {"text": chunk},
                    }
                ],
            },
            "base_info": {
                "channel_version": WECHAT_CHANNEL_VERSION,
                "bot_agent": f"Mavis/{WECHAT_CHANNEL_VERSION}",
            },
        }
        uin = base64.b64encode(str(secrets.randbelow(2**32)).encode("utf-8")).decode("ascii")
        request = urllib.request.Request(
            WECHAT_BASE + "/ilink/bot/sendmessage",
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "AuthorizationType": "ilink_bot_token",
                "X-WECHAT-UIN": uin,
                "iLink-App-Id": "bot",
                "iLink-App-ClientVersion": str(WECHAT_CLIENT_VERSION),
                "User-Agent": f"Mavis/{WECHAT_CHANNEL_VERSION}",
                "Authorization": "Bearer " + token,
            },
        )
        ok = False
        try:
            with urllib.request.urlopen(request, timeout=45) as response:
                raw = response.read().decode("utf-8", "replace")
            parsed = json.loads(raw) if raw else {}
            ret = parsed.get("ret")
            errcode = parsed.get("errcode")
            ok = ret in (None, 0) and errcode in (None, 0) and "message_id" in parsed
            if not ok:
                log("WeChat: ответ сервера — " + raw[:200])
        except urllib.error.HTTPError as exc:
            log(f"WeChat: HTTP {exc.code} — " + exc.read().decode("utf-8", "replace")[:200])
        except Exception as exc:  # noqa: BLE001
            log(f"WeChat: {type(exc).__name__}: {exc}")
        ok_all = ok_all and ok
        if not ok:
            break
        if index < len(chunks):
            time.sleep(CHUNK_DELAY)
    if ok_all:
        log(f"WeChat: отчёт отправлен ({len(chunks)} сообщ.)")
    return ok_all


def send_all(text: str) -> None:
    """Отчёт уходит в оба мессенджера."""
    send_telegram(text)
    send_wechat(text)
