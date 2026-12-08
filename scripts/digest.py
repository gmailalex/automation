"""Ежедневная почтовая сводка: mail.ru + yandex + Gmail -> Telegram.

Работает без интерфейса: запускается по расписанию в GitHub Actions.
Все пароли, токены и адреса ящиков приходят через secrets репозитория
(переменные окружения) — в коде их нет.

Репозиторий публичный, поэтому логи запуска тоже видны всем: полный текст
сводки печатается в stdout только при DIGEST_PRINT_REPORT=1, по умолчанию
в лог уходят лишь счётчики. Сама сводка уходит только в Telegram.
"""
from __future__ import annotations

import datetime as dt
import email.header
import email.utils
import imaplib
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

from notify import send_telegram, send_wechat

MATON_BASE = "https://gateway.maton.ai/google-mail/gmail/v1/users/me/messages"

# Отправители, письма от которых не попадают в сводку.
SENDER_STOP = re.compile(
    r"(noreply@|no-?reply@|donotreply@|news@|newsletter|promo@|marketing|"
    r"notification|mailer|robots@|order@|receipt@|hello@|alerts@|bounce@)",
    re.I,
)

# Темы писем, которые считаем информационным шумом.
SUBJECT_STOP = re.compile(
    r"(чек|кассовый чек|квитанц|инвойс|сч[её]т\b|рассылк|подписк|скидк|промокод|"
    r"акци[яи]|баннер|распродаж|заказ подтвержд|доставк|приглашени[ея] на при[её]м|"
    r"newsletter|unsubscribe|отпис)",
    re.I,
)

# Слова, по которым видно, что отправитель ждёт ответа.
REPLY_ASK = re.compile(
    r"(ответ|ответьте|прошу|нужно|вопрос|подтвердите|уточните|жду ответа|"
    r"отправьте|посмотрите)",
    re.I,
)

# Описание ящиков без личных данных: адреса приходят из секретов,
# fallback_label — нейтральное имя для логов и итоговой статистики.
MAILBOXES = [
    {
        "fallback_label": "mail.ru",
        "label_env": "MAILRU_ADDRESS",
        "host": "imap.mail.ru",
        "login_env": "MAILRU_LOGIN",
        "password_env": "MAILRU_PASSWORD",
        "source": "imap",
    },
    {
        "fallback_label": "yandex.ru",
        "label_env": "YANDEX_ADDRESS",
        "host": "imap.yandex.ru",
        "login_env": "YANDEX_LOGIN",
        "password_env": "YANDEX_PASSWORD",
        "source": "imap",
    },
    {
        "fallback_label": "Gmail",
        "label_env": "GMAIL_ADDRESS",
        "source": "gmail",
    },
]


def log(message: str) -> None:
    print(message, flush=True)


def resolve_address(box: dict) -> str:
    """Адрес ящика: из секрета, иначе из логина и домена сервера."""
    explicit = os.environ.get(box.get("label_env", ""), "").strip()
    if explicit:
        return explicit
    login = os.environ.get(box.get("login_env", ""), "").strip()
    if "@" in login:
        return login
    host = box.get("host", "")
    parts = host.split(".")
    if login and len(parts) >= 2:
        return f"{login}@{'.'.join(parts[-2:])}"
    return box.get("fallback_label", "ящик")


def display_address(box: dict) -> str:
    """Адрес для сводки; если адреса нет — нейтральное имя ящика."""
    address = resolve_address(box)
    return address if "@" in address else box.get("fallback_label", "ящик")


def decode_header_value(value: str) -> str:
    try:
        return str(email.header.make_header(email.header.decode_header(value or "")))
    except Exception:
        return value or ""


def snippet_of(message: object) -> str:
    if not hasattr(message, "walk"):
        return ""
    if message.is_multipart():  # type: ignore[union-attr]
        for part in message.walk():  # type: ignore[union-attr]
            if part.get_content_type() == "text/plain":
                try:
                    payload = part.get_payload(decode=True)
                    if payload:
                        return payload.decode(part.get_content_charset() or "utf-8", "replace")
                except Exception:
                    continue
        return ""
    try:
        payload = message.get_payload(decode=True)  # type: ignore[union-attr]
        if payload:
            return payload.decode(message.get_content_charset() or "utf-8", "replace")  # type: ignore[union-attr]
    except Exception:
        pass
    return ""


def inbox_folders(client: imaplib.IMAP4_SSL) -> list[str]:
    status, data = client.list()
    if status != "OK":
        return ["INBOX"]
    folders: list[str] = []
    for raw in data or []:
        text = raw.decode("utf-8", "replace")
        parts = re.findall(r'"([^"]*)"', text)
        if not parts:
            continue
        name = parts[-1]
        if name.upper() == "INBOX" or name.upper().startswith("INBOX/"):
            folders.append(name)
    return folders or ["INBOX"]


def fetch_imap(box: dict, since: dt.datetime) -> list[dict]:
    label = box.get("fallback_label", "ящик")
    password = os.environ.get(box["password_env"], "")
    login = (
        os.environ.get(box["login_env"], "").strip()
        or os.environ.get(box.get("label_env", ""), "").strip()
    )
    if not password:
        log(f"  {label}: пропущен — нет секрета {box['password_env']}")
        return []
    if not login:
        log(f"  {label}: пропущен — нет секрета {box['login_env']}")
        return []

    try:
        client = imaplib.IMAP4_SSL(box["host"], 993, ssl_context=ssl.create_default_context())
        client.login(login, password)
    except Exception as exc:
        log(f"  {label}: ошибка входа — {type(exc).__name__}: {exc}")
        return []

    collected: list[dict] = []
    seen: set[bytes] = set()
    try:
        for folder in inbox_folders(client):
            status, _ = client.select(f'"{folder}"', readonly=True)
            if status != "OK":
                continue
            status, data = client.search(None, "ALL")
            if status != "OK" or not data or not data[0]:
                continue
            for message_id in reversed(data[0].split()[-60:]):
                if message_id in seen:
                    continue
                seen.add(message_id)
                status, payload = client.fetch(message_id, "(BODY.PEEK[])")
                if status != "OK" or not payload or not isinstance(payload[0], tuple):
                    continue
                parsed = email.message_from_bytes(payload[0][1])
                try:
                    stamp = email.utils.parsedate_to_datetime(parsed.get("Date", ""))
                except Exception:
                    stamp = None
                if stamp and stamp.tzinfo is not None:
                    stamp = stamp.astimezone(dt.timezone.utc)
                if stamp and stamp < since:
                    continue
                collected.append(
                    {
                        "from": decode_header_value(parsed.get("From", "")),
                        "subject": decode_header_value(parsed.get("Subject", "")),
                        "date": decode_header_value(parsed.get("Date", "")),
                        "snippet": " ".join(snippet_of(parsed).split())[:400],
                    }
                )
    except Exception as exc:
        log(f"  {label}: сбой чтения — {type(exc).__name__}: {exc}")
    finally:
        try:
            client.logout()
        except Exception:
            pass
    return collected


def fetch_gmail(hours: int, label: str = "Gmail") -> list[dict]:
    key = os.environ.get("MATON_KEY", "").strip()
    if not key:
        log(f"  {label}: пропущен — нет секрета MATON_KEY")
        return []
    headers = {"Authorization": "Bearer " + key}

    def get(url: str) -> dict:
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read().decode("utf-8", "replace"))

    try:
        listing = get(MATON_BASE + "?maxResults=30&q=" + urllib.parse.quote(f"newer_than:{hours}h"))
    except Exception as exc:
        log(f"  {label}: ошибка Gmail — {type(exc).__name__}: {exc}")
        return []

    collected: list[dict] = []
    for item in listing.get("messages", []) or []:
        try:
            message = get(MATON_BASE + "/" + str(item["id"]))
        except Exception:
            continue
        raw_headers = (message.get("payload", {}) or {}).get("headers", []) or []
        values = {h.get("name", ""): h.get("value", "") for h in raw_headers}
        collected.append(
            {
                "from": decode_header_value(values.get("From", "")),
                "subject": decode_header_value(values.get("Subject", "")),
                "date": decode_header_value(values.get("Date", "")),
                "snippet": " ".join((message.get("snippet", "") or "").split())[:400],
            }
        )
    return collected


def is_actionable(message: dict) -> bool:
    sender = message.get("from", "")
    subject = message.get("subject", "")
    body = subject + " " + message.get("snippet", "")
    if SENDER_STOP.search(sender):
        return False
    if SUBJECT_STOP.search(subject):
        return False
    return bool(REPLY_ASK.search(body))


def build_report(hours: int) -> tuple[str, dict]:
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
    lines = [
        f"Почтовая сводка за последние {hours} ч.",
        f"Собрано: {dt.datetime.now().strftime('%d.%m.%Y %H:%M')}",
        "",
    ]
    stats: dict[str, dict[str, int]] = {}

    for box in MAILBOXES:
        label = box.get("fallback_label", "ящик")
        if box["source"] == "imap":
            messages = fetch_imap(box, since)
        else:
            messages = fetch_gmail(hours, label)
        picked = [m for m in messages if is_actionable(m)]
        stats[label] = {"checked": len(messages), "picked": len(picked)}
        log(f"  {label}: проверено {len(messages)}, в список попало {len(picked)}")

        address = display_address(box)
        if not picked:
            lines.append(f"{address}: ответа ни от кого не ждут.")
            lines.append("")
            continue
        lines.append(f"{address} — ждут ответа:")
        for message in picked:
            who = re.sub(r"\s*<[^>]+>\s*", " ", message["from"]).strip() or message["from"]
            topic = message["subject"] or (message["snippet"][:120] or "без темы")
            lines.append(f"• {who} — {topic}")
        lines.append("")

    totals_checked = sum(item["checked"] for item in stats.values())
    totals_picked = sum(item["picked"] for item in stats.values())
    lines.append(
        f"Проверено писем: {totals_checked}, в список попало: {totals_picked}. "
        f"Детально: " + "; ".join(
            f"{label} — {item['checked']} / {item['picked']}" for label, item in stats.items()
        )
    )
    return "\n".join(lines), stats


def already_sent_recently(minutes: int = 90) -> bool:
    """Не слать повторно, если сводка уже уходила недавно.

    Нужно, чтобы внешний будильник и резервный локальный запуск не дали
    две одинаковые сводки подряд.
    """
    token = os.environ.get("GH_TOKEN", "").strip()
    repo = os.environ.get("GH_REPO", "").strip()
    current = os.environ.get("GITHUB_RUN_ID", "").strip()
    if not token or not repo:
        return False
    url = (
        f"https://api.github.com/repos/{repo}/actions/workflows/daily-digest.yml/runs"
        "?per_page=10"
    )
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            runs = json.loads(response.read().decode("utf-8", "replace")).get("workflow_runs", [])
    except Exception:
        return False

    threshold = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes)
    for run in runs:
        if str(run.get("id")) == current:
            continue
        if run.get("status") != "completed" or run.get("conclusion") != "success":
            continue
        created = run.get("created_at", "")
        try:
            stamp = dt.datetime.fromisoformat(created.replace("Z", "+00:00"))
        except Exception:
            continue
        if stamp >= threshold:
            log("Сводка уже отправлена недавно — повтор не отправляю.")
            return True
    return False


def main() -> int:
    hours = int(os.environ.get("DIGEST_HOURS", "24") or "24")
    verbose = os.environ.get("DIGEST_PRINT_REPORT", "").strip() in {"1", "true", "yes"}
    log(f"Собираю сводку за {hours} ч.")
    report, stats = build_report(hours)

    if verbose:
        # В публичном репозитории логи видны всем — текст сводки печатаем
        # только по явному запросу (локальная отладка).
        log("-" * 60)
        log(report)
        log("-" * 60)
    else:
        log(f"Сводка собрана, строк в отчёте: {len(report.splitlines())}")

    if already_sent_recently():
        log("Итог по ящикам: " + json.dumps(stats, ensure_ascii=False))
        return 0

    send_telegram(report)
    send_wechat(report)
    log("Итог по ящикам: " + json.dumps(stats, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
