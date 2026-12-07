"""Еженедельное обновление таблицы «ИИ-агенты (100 шт)» новыми продуктами.

Запускается по расписанию в GitHub Actions — компьютер может быть выключен.

Порядок работы:
1. Читаем таблицу (рабочая копия, вкладка «Сервисы»).
2. Собираем кандидатов из открытых источников: Hacker News и новые
   репозитории GitHub за последнюю неделю.
3. Модель отбирает из кандидатов реальные продукты, подбирает категорию из
   словаря и пишет короткое описание на русском. Ссылку модель не выдумывает —
   она выбирает только из предложенного списка.
4. Проверяем каждую ссылку живым запросом и убираем дубли по названию и URL.
5. Новые строки вставляем перед рекламным блоком, чтобы реклама осталась в конце.
6. Отчёт уходит в Telegram и в WeChat.

Переменные окружения:
  MATON_KEY          — ключ Maton, доступ к таблице [обязательно]
  MINIMAX_TOKEN      — токен доступа к модели [обязательно]
  TELEGRAM_BOT_TOKEN — токен бота Telegram [необязательно]
  TELEGRAM_CHAT_ID   — chat id для отчёта [необязательно]
  WECHAT_BOT_TOKEN   — токен бота WeChat [необязательно]
  WECHAT_USER_ID     — ваш id в WeChat [необязательно]
  WEEKLY_DAYS        — за сколько дней искать новинки (по умолчанию 7)
  DRY_RUN=1          — только показать, что было бы записано, таблицу не менять
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from notify import send_all

SPREADSHEET_ID = "1TLoIcqs1HnRTbDgSGU5NQOwkb7i3jeyiGdzxZOKU1B8"
SHEET_TITLE = "Сервисы"
SHEET_ID = 1318816598
MATON_BASE = "https://gateway.maton.ai/google-sheets/v4"
MATON_GITHUB = "https://gateway.maton.ai/github"
LLM_BASE = "https://agent.minimax.io/mavis/api/v1/llm/v1"
LLM_MODEL = "MiniMax-M3"

AD_MARKER = "t.me/inclient"
MAX_NEW_ROWS = 12
CANDIDATE_LIMIT = 90
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"
)

CATEGORIES = [
    "Кодинг",
    "Автоматизация",
    "Маркетинг",
    "Универсальные агенты",
    "Поддержка клиентов",
    "Продуктивность",
    "Голосовые агенты",
    "Персональный помощник",
    "LLM-модели",
    "Инструменты для разработчиков",
    "Разработка ПО",
    "Бизнес",
    "Платформа агентов",
    "Финансы",
    "Аналитика продаж",
]

KEYWORDS = re.compile(
    r"(agent|agentic|autonom|assistant|copilot|llm|gpt|claude|gemini|openai|anthropic|"
    r"mcp|model|orchestrat|runtime|workflow|rag|chat|inference|coding|devtools)",
    re.I,
)

HN_QUERIES = [
    "Show HN agent",
    "Show HN AI",
    "AI agent",
    "agentic",
    "MCP server",
    "voice agent",
    "LLM agent",
]

GITHUB_QUERIES = [
    "agent",
    "ai agent",
    "mcp",
    "claude",
    "gemini",
    "agent framework",
    "llm agent",
]


def log(message: str) -> None:
    print(message, flush=True)


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


# --------------------------------------------------------------------------
# Сеть
# --------------------------------------------------------------------------
def http_get(url: str, headers: dict | None = None, timeout: int = 30):
    head = {"User-Agent": BROWSER_UA, "Accept": "*/*"}
    head.update(headers or {})
    request = urllib.request.Request(url, headers=head)
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=ssl.create_default_context()) as response:
            return response.status, response.read(), response.geturl()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()[:200], url
    except Exception as exc:  # noqa: BLE001
        return None, str(exc).encode("utf-8"), url


def sheets_request(method: str, path: str, payload: dict | None = None):
    key = env("MATON_KEY")
    if not key:
        raise SystemExit("Нет секрета MATON_KEY — доступ к таблице невозможен.")
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        MATON_BASE + path,
        data=body,
        method=method,
        headers={
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            text = response.read().decode("utf-8", "replace")
            return response.status, (json.loads(text) if text else {})
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")[:300]
    except Exception as exc:  # noqa: BLE001
        return None, str(exc)


# --------------------------------------------------------------------------
# Таблица
# --------------------------------------------------------------------------
def read_table() -> tuple[list[list[str]], int]:
    """Возвращает строки таблицы и номер первой рекламной строки (1-based).

    Рекламный блок — это непрерывный хвост таблицы, где в первой колонке
    стоит ссылка на канал. Строка 2 с пояснением тоже упоминает этот канал,
    поэтому ищем блок именно с конца таблицы.
    """
    quoted = urllib.parse.quote(f"{SHEET_TITLE}!A1:D400")
    status, payload = sheets_request("GET", f"/spreadsheets/{SPREADSHEET_ID}/values/{quoted}")
    if status != 200 or not isinstance(payload, dict):
        raise SystemExit(f"Не удалось прочитать таблицу: {status} {payload}")
    rows = payload.get("values", []) or []

    ad_start = len(rows) + 1
    for index in range(len(rows), 2, -1):
        row = rows[index - 1]
        if row and AD_MARKER in str(row[0]):
            ad_start = index
        else:
            break
    return rows, ad_start


def normalize_url(url: str) -> str:
    value = url.strip().lower()
    value = re.sub(r"^https?://", "", value)
    value = re.sub(r"^www\.", "", value)
    return value.split("?")[0].split("#")[0].rstrip("/")


def normalize_name(name: str) -> str:
    return re.sub(r"[\s\-_]+", " ", name.strip().lower())


def existing_keys(rows: list[list[str]], ad_start: int) -> tuple[set[str], set[str]]:
    names: set[str] = set()
    urls: set[str] = set()
    for row in rows[2 : ad_start - 1]:
        if not row:
            continue
        if str(row[0]).strip():
            names.add(normalize_name(str(row[0])))
        if len(row) > 1 and str(row[1]).strip():
            urls.add(normalize_url(str(row[1])))
    return names, urls


# --------------------------------------------------------------------------
# Кандидаты
# --------------------------------------------------------------------------
def collect_hacker_news(days: int) -> list[dict]:
    since = int((dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).timestamp())
    found: list[dict] = []
    for query in HN_QUERIES:
        url = (
            "https://hn.algolia.com/api/v1/search_by_date?tags=story&hitsPerPage=12&query="
            + urllib.parse.quote(query)
            + f"&numericFilters=created_at_i>{since}"
        )
        status, body, _ = http_get(url)
        if status != 200:
            continue
        try:
            hits = json.loads(body.decode("utf-8", "replace")).get("hits", [])
        except Exception:
            continue
        for hit in hits:
            link = hit.get("url") or ""
            title = (hit.get("title") or "").strip()
            if not link or not title or "news.ycombinator.com" in link:
                continue
            found.append({"title": title, "url": link, "source": "Hacker News"})
    return found


def collect_github(days: int) -> list[dict]:
    key = env("MATON_KEY")
    if not key:
        return []
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).strftime("%Y-%m-%d")
    found: list[dict] = []
    for query in GITHUB_QUERIES:
        full = f"{query} created:>{since} stars:>25 fork:false"
        url = (
            MATON_GITHUB
            + "/search/repositories?q="
            + urllib.parse.quote(full)
            + "&sort=stars&order=desc&per_page=12"
        )
        status, body, _ = http_get(url, {"Authorization": "Bearer " + key})
        if status != 200:
            continue
        try:
            items = json.loads(body.decode("utf-8", "replace")).get("items", [])
        except Exception:
            continue
        for item in items:
            title = (item.get("name") or item.get("full_name") or "").strip()
            link = (item.get("html_url") or "").strip()
            description = (item.get("description") or "").strip()
            if not title or not link:
                continue
            found.append(
                {
                    "title": title,
                    "url": link,
                    "source": "GitHub",
                    "hint": description[:160],
                }
            )
    return found


def collect_candidates(days: int) -> list[dict]:
    raw = collect_hacker_news(days) + collect_github(days)
    seen: set[str] = set()
    unique: list[dict] = []
    for item in raw:
        key = normalize_url(item["url"])
        if key in seen:
            continue
        seen.add(key)
        if not KEYWORDS.search(f"{item['title']} {item.get('hint', '')}"):
            continue
        unique.append(item)
        if len(unique) >= CANDIDATE_LIMIT:
            break
    return unique


# --------------------------------------------------------------------------
# Модель
# --------------------------------------------------------------------------
def call_llm(system_prompt: str, user_prompt: str, max_tokens: int = 6000) -> str:
    token = env("MINIMAX_TOKEN")
    if not token:
        raise SystemExit("Нет секрета MINIMAX_TOKEN — отбор кандидатов невозможен.")
    payload = json.dumps(
        {
            "model": LLM_MODEL,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        LLM_BASE + "/messages",
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + token},
    )
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            data = json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raise SystemExit(
            f"Модель вернула ошибку {exc.code}: {exc.read().decode('utf-8', 'replace')[:200]}"
        )
    return "".join(
        block.get("text", "")
        for block in data.get("content", []) or []
        if block.get("type") == "text"
    )


def parse_json_array(text: str) -> list[dict]:
    cleaned = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    start = cleaned.find("[")
    end = cleaned.rfind("]")
    if start == -1 or end == -1 or end < start:
        return []
    try:
        data = json.loads(cleaned[start : end + 1])
    except Exception:
        return []
    return [item for item in data if isinstance(item, dict)]


def select_with_model(candidates: list[dict], known_names: list[str]) -> list[dict]:
    if not candidates:
        return []
    listing = "\n".join(
        f"{index}. {item['title']} — {item['url']}"
        + (f" ({item['hint']})" if item.get("hint") else "")
        for index, item in enumerate(candidates, start=1)
    )
    system_prompt = (
        "Ты ведёшь каталог ИИ-продуктов. Из списка кандидатов выбери только те, что "
        "являются отдельным продуктом, который можно добавить в каталог: агент, "
        "инструмент, SDK, библиотека, модель, платформа или сервис с ИИ.\n"
        "Правила:\n"
        "- Используй ТОЛЬКО ссылки из списка кандидатов. Не выдумывай названия и ссылки.\n"
        "- Не бери: статьи, блоги, обзоры, подборки, новости, теоретические исследования, "
        "примеры и туториалы, курсы, сообщества, списки репозиториев, продукты без своего сайта.\n"
        "- Название — официальное название продукта, как в заголовке, без перевода.\n"
        "- Категория — ровно одно значение из списка: " + ", ".join(CATEGORIES) + ".\n"
        "  Подсказки: инструмент для программистов, библиотека, SDK, отладка, "
        "тесты агентов — «Инструменты для разработчиков»; агент общего назначения — "
        "«Универсальные агенты»; среда, где собирают и запускают агентов — "
        "«Платформа агентов»; «Аналитика продаж» — только про продажи и выручку.\n"
        "- Описание — 1-2 предложения на русском: что это, чем отличается, кому полезно.\n"
        "- Не предлагай то, что уже есть в каталоге.\n"
        "- Если подходящих кандидатов нет — верни пустой массив []."
    )
    user_prompt = (
        "Кандидаты (номер — название — ссылка):\n"
        + listing
        + "\n\nУже есть в каталоге (не повторять): "
        + ", ".join(known_names[:200])
        + f"\n\nВерни не больше {MAX_NEW_ROWS} записей в формате JSON-массива:\n"
        '[{"name": "...", "url": "...", "category": "...", "description": "..."}]'
    )
    log(f"  модель: обрабатываю {len(candidates)} кандидатов…")
    picked = parse_json_array(call_llm(system_prompt, user_prompt))
    log(f"  модель вернула записей: {len(picked)}")
    return picked


# --------------------------------------------------------------------------
# Проверка ссылок
# --------------------------------------------------------------------------
def link_alive(url: str) -> bool:
    status, _, _ = http_get(url, {"Accept": "text/html"}, timeout=20)
    return status is not None and status < 400


def filter_alive(items: list[dict]) -> list[dict]:
    if not items:
        return []
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(link_alive, [item["url"] for item in items]))
    alive = [item for item, ok in zip(items, results) if ok]
    log(f"  ссылки живых: {len(alive)} из {len(items)}")
    return alive


# --------------------------------------------------------------------------
# Запись в таблицу
# --------------------------------------------------------------------------
def insert_rows(items: list[dict], ad_start: int) -> None:
    start_index = ad_start - 1
    count = len(items)
    batch = {
        "requests": [
            {
                "insertDimension": {
                    "range": {
                        "sheetId": SHEET_ID,
                        "dimension": "ROWS",
                        "startIndex": start_index,
                        "endIndex": start_index + count,
                    },
                    "inheritFromBefore": False,
                }
            }
        ]
    }
    status, payload = sheets_request("POST", f"/spreadsheets/{SPREADSHEET_ID}:batchUpdate", batch)
    if status not in (200, 204):
        raise SystemExit(f"Не удалось вставить строки: {status} {payload}")

    target = f"{SHEET_TITLE}!A{ad_start}:D{ad_start + count - 1}"
    values = {
        "range": target,
        "majorDimension": "ROWS",
        "values": [
            [item["name"], item["url"], item["category"], item["description"]]
            for item in items
        ],
    }
    quoted = urllib.parse.quote(target)
    status, payload = sheets_request(
        "PUT",
        f"/spreadsheets/{SPREADSHEET_ID}/values/{quoted}?valueInputOption=RAW",
        values,
    )
    if status not in (200, 204):
        raise SystemExit(f"Не удалось записать значения: {status} {payload}")


# --------------------------------------------------------------------------
# Основной сценарий
# --------------------------------------------------------------------------
def main() -> int:
    days = int(env("WEEKLY_DAYS", "7") or "7")
    dry_run = env("DRY_RUN", "").lower() in {"1", "true", "yes"}

    missing = [name for name in ("MATON_KEY", "MINIMAX_TOKEN") if not env(name)]
    if missing:
        log("Нет секретов: " + ", ".join(missing) + " — обновление таблицы пропущено.")
        send_all(
            "Обновление таблицы «ИИ-агенты» пропущено: не заданы секреты "
            + ", ".join(missing)
            + ". Добавьте их в Settings → Secrets and variables → Actions."
        )
        return 0

    log(f"Старт: ищу новые ИИ-продукты за последние {days} дн.")
    rows, ad_start = read_table()
    log(f"  таблица: строк {len(rows)}, рекламный блок начинается со строки {ad_start}")

    known_names, known_urls = existing_keys(rows, ad_start)
    log(f"  уже записано: {len(known_names)} названий, {len(known_urls)} ссылок")

    candidates = collect_candidates(days)
    log(f"  кандидатов собрано: {len(candidates)}")

    picked = select_with_model(candidates, sorted(known_names))
    if not picked:
        log("Новых продуктов не найдено — таблица не меняется.")
        send_all(
            "Обновление таблицы «ИИ-агенты»: новых продуктов не найдено — таблица не менялась."
        )
        return 0

    cleaned: list[dict] = []
    for item in picked:
        name = str(item.get("name", "")).strip()
        url = str(item.get("url", "")).strip()
        category = str(item.get("category", "")).strip()
        description = " ".join(str(item.get("description", "")).split()).strip()
        if not name or not url.startswith("http") or not description:
            continue
        if category not in CATEGORIES:
            category = "Универсальные агенты"
        cleaned.append(
            {"name": name, "url": url, "category": category, "description": description}
        )

    seen_names = set(known_names)
    seen_urls = set(known_urls)
    fresh: list[dict] = []
    for item in cleaned:
        name_key = normalize_name(item["name"])
        url_key = normalize_url(item["url"])
        if name_key in seen_names or url_key in seen_urls:
            log(f"  пропущен (дубль): {item['name']}")
            continue
        seen_names.add(name_key)
        seen_urls.add(url_key)
        fresh.append(item)
    fresh = fresh[:MAX_NEW_ROWS]

    alive = filter_alive(fresh)
    if not alive:
        log("Все ссылки оказались недоступными — таблица не меняется.")
        return 0

    if dry_run:
        log("РЕЖИМ ПРОВЕРКИ: таблица не изменяется. Были бы добавлены:")
        for item in alive:
            log(f"  • {item['name']} | {item['url']} | {item['category']} | {item['description'][:90]}")
        return 0

    insert_rows(alive, ad_start)
    log(f"  записано строк: {len(alive)} (вставлены перед строкой {ad_start})")

    lines = [
        "Обновление таблицы «ИИ-агенты»: добавлено новых записей — "
        f"{len(alive)}.",
        "",
    ]
    for item in alive:
        lines.append(f"• {item['name']} — {item['url']}")
    lines.append("")
    lines.append(
        f"Кандидатов просмотрено: {len(candidates)}, отобрано моделью: {len(picked)}, "
        f"записано: {len(alive)}."
    )
    send_all("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
