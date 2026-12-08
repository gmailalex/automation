"""Ежедневная почтовая сводка: mail.ru + yandex + Gmail -> Telegram и WeChat.

Работает без интерфейса: запускается по расписанию в GitHub Actions.
Все пароли, токены и адреса ящиков приходят через secrets репозитория
(переменные окружения) — в коде их нет.

В сводке по каждому ящику видно, от кого пришли письма; те, где ждут ответа,
помечены звёздочкой.

Репозиторий публичный, поэтому логи запуска тоже видны всем: полный текст
сводки печатается в stdout только при DIGEST_PRINT_REPORT=1, по умолчанию
в лог уходят лишь счётчики. Сама сводка уходит только в мессенджеры.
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

# Сколько писем показывать по одному ящику. Остальные сворачиваются
# в строку «… и ещё N», чтобы отчёт не разрастался до размера почты.
MAX_LINES_PER_BOX = 12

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


def attachment_names(parsed: object) -> list[str]:
    """Имена вложений письма — иногда это единственное, что есть в письме."""
    names: list[str] = []
    if not hasattr(parsed, "walk"):
        return names
    try:
        for part in parsed.walk():  # type: ignore[union-attr]
            filename = part.get_filename()
            if filename:
                names.append(decode_header_value(filename))
    except Exception:
        return names
    return names


def gmail_attachment_names(payload: object) -> list[str]:
    """Имена вложений из структуры письма Gmail."""
    names: list[str] = []

    def walk(node: object) -> None:
        if not isinstance(node, dict):
            return
        filename = node.get("filename")
        if isinstance(filename, str) and filename.strip():
            names.append(decode_header_value(filename))
        for part in node.get("parts") or []:
            walk(part)

    walk(payload)
    return names


def snippet_of(message: object) -> str:
    """Текст письма: сначала обычная текстовая часть, при её отсутствии — HTML."""
    if not hasattr(message, "walk"):
        return ""
    html_part = ""
    if message.is_multipart():  # type: ignore[union-attr]
        for part in message.walk():  # type: ignore[union-attr]
            content_type = part.get_content_type()
            try:
                payload = part.get_payload(decode=True)
            except Exception:
                continue
            if not payload:
                continue
            charset = part.get_content_charset() or "utf-8"
            if content_type == "text/plain":
                return payload.decode(charset, "replace")
            if content_type == "text/html" and not html_part:
                html_part = payload.decode(charset, "replace")
    else:
        try:
            payload = message.get_payload(decode=True)  # type: ignore[union-attr]
            if payload:
                charset = message.get_content_charset() or "utf-8"  # type: ignore[union-attr]
                text = payload.decode(charset, "replace")
                if message.get_content_type() == "text/html":  # type: ignore[union-attr]
                    html_part = text
                else:
                    return text
        except Exception:
            pass

    if not html_part:
        return ""
    # Убираем теги и разворачиваем HTML-разметку в читаемый текст.
    html_part = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", html_part)
    html_part = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", html_part)
    text = re.sub(r"(?s)<[^>]+>", " ", html_part)
    text = (
        text.replace("&nbsp;", " ")
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", '"')
        .replace("&#39;", "'")
    )
    return "\n".join(" ".join(line.split()) for line in text.splitlines() if line.strip())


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
                        "attachments": attachment_names(parsed),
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
                "attachments": gmail_attachment_names(message.get("payload", {})),
            }
        )
    return collected


def is_noise(message: dict) -> bool:
    """Рассылки, чеки и промо — отправителя у них показывать бессмысленно."""
    sender = message.get("from", "")
    subject = message.get("subject", "")
    if SENDER_STOP.search(sender):
        return True
    if SUBJECT_STOP.search(subject):
        return True
    return False


def needs_reply(message: dict) -> bool:
    """Похоже, что отправитель ждёт ответа."""
    body = str(message.get("subject", "")) + " " + str(message.get("snippet", ""))
    return bool(REPLY_ASK.search(body))


def clean_sender(value: str) -> str:
    """Имя отправителя без почтового адреса."""
    name = re.sub(r"\s*<[^>]+>\s*", " ", value or "").strip()
    name = name.strip('"').strip()
    return name[:50] or value[:50]


def short_topic(message: dict) -> str:
    """О чём письмо: тема, иначе текст, иначе вложение."""
    subject = " ".join(str(message.get("subject", "")).split())
    if subject:
        return subject[:90]
    snippet = " ".join(str(message.get("snippet", "")).split())
    if snippet:
        return snippet[:90]
    attachments = [
        " ".join(str(name).split()) for name in (message.get("attachments") or []) if str(name).strip()
    ]
    if attachments:
        return ("вложение: " + ", ".join(attachments))[:90]
    return "без темы"


def build_report(hours: int) -> tuple[str, dict]:
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
    lines = [
        f"Почтовая сводка за последние {hours} ч.",
        f"Собрано: {dt.datetime.now().strftime('%d.%m.%Y %H:%M')}",
        "",
        "⭐ — ждут ответа, остальное можно отложить.",
        "",
    ]
    stats: dict[str, dict[str, int]] = {}

    for box in MAILBOXES:
        label = box.get("fallback_label", "ящик")
        if box["source"] == "imap":
            messages = fetch_imap(box, since)
        else:
            messages = fetch_gmail(hours, label)

        # Шум отбрасываем, из остальных отмечаем те, где ждут ответа.
        scored = [(m, needs_reply(m)) for m in messages if not is_noise(m)]
        picked = [m for m, flag in scored if flag]
        stats[label] = {
            "checked": len(messages),
            "shown": len(scored),
            "reply": len(picked),
        }
        log(
            f"  {label}: проверено {len(messages)}, "
            f"показано {len(scored)}, ждут ответа {len(picked)}"
        )

        address = display_address(box)
        if not messages:
            lines.append(f"{address}: писем нет.")
            lines.append("")
            continue

        if not scored:
            lines.append(f"{address}: писем нет, кроме рассылок.")
            lines.append("")
            continue

        # Сначала то, что требует ответа, затем остальное в порядке свежести.
        ordered = [(m, flag) for m, flag in scored if flag]
        ordered += [(m, flag) for m, flag in scored if not flag]
        shown = ordered[:MAX_LINES_PER_BOX]
        lines.append(f"{address} — писем: {len(scored)}")
        for message, reply_expected in shown:
            mark = "⭐" if reply_expected else "•"
            lines.append(f"  {mark} {clean_sender(message['from'])} — {short_topic(message)}")
        hidden = len(ordered) - len(shown)
        if hidden > 0:
            lines.append(f"  … и ещё {hidden}")
        if not picked:
            lines.append("  (ответа ни от кого не ждут)")
        lines.append("")

    total_checked = sum(item["checked"] for item in stats.values())
    total_shown = sum(item["shown"] for item in stats.values())
    total_reply = sum(item["reply"] for item in stats.values())
    lines.append(
        f"Итог: проверено {total_checked}, показано {total_shown}, ждут ответа {total_reply}."
    )
    lines.append(
        "По ящикам (проверено / показано / ждут ответа): "
        + "; ".join(
            f"{label} — {item['checked']} / {item['shown']} / {item['reply']}"
            for label, item in stats.items()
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
    force = os.environ.get("DIGEST_FORCE", "").strip().lower() in {"1", "true", "yes", "on"}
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

    if not force and already_sent_recently():
        log("Итог по ящикам: " + json.dumps(stats, ensure_ascii=False))
        return 0

    send_telegram(report)
    send_wechat(report)
    log("Итог по ящикам: " + json.dumps(stats, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
