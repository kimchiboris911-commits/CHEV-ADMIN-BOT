import html
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
from urllib.parse import parse_qsl
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
# httpx logs request URLs; Telegram Bot API URLs contain the bot token.
# Suppress transport logs so credentials never appear in Render logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("chev-booking")

SUPABASE_URL = os.getenv("SUPABASE_URL", "").rstrip("/")
SUPABASE_API_KEY = os.getenv("SUPABASE_API_KEY", "")
CHEV_DB_API_KEY = os.getenv("CHEV_DB_API_KEY", "")
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL", "")
DEFAULT_TIMEZONE = os.getenv("DEFAULT_TIMEZONE", "Europe/Amsterdam")
ADMIN_IDS = {
    value.strip()
    for value in os.getenv("ADMIN_TELEGRAM_IDS", "").split(",")
    if value.strip()
}

db_http: httpx.AsyncClient | None = None
tg_http: httpx.AsyncClient | None = None
bot_username: str | None = None


class DatabaseError(Exception):
    def __init__(self, status_code: int, message: str):
        self.status_code = status_code
        self.message = message[:500]
        super().__init__(f"Supabase request failed ({status_code})")


def db_headers(prefer: str | None = None) -> dict[str, str]:
    headers = {
        "apikey": SUPABASE_API_KEY,
        "x-chev-api-key": CHEV_DB_API_KEY,
        "Content-Type": "application/json",
    }
    if prefer:
        headers["Prefer"] = prefer
    return headers


async def db_request(
    method: str,
    table: str,
    *,
    params: dict | None = None,
    payload=None,
    prefer: str = "return=representation",
):
    if not SUPABASE_URL or not SUPABASE_API_KEY or not CHEV_DB_API_KEY:
        raise RuntimeError("Supabase is not configured")
    if db_http is None:
        raise RuntimeError("Database client is not ready")
    response = await db_http.request(
        method,
        f"{SUPABASE_URL}/rest/v1/{table}",
        params=params,
        json=payload,
        headers=db_headers(prefer),
    )
    if response.status_code >= 400:
        raise DatabaseError(response.status_code, response.text)
    if not response.content:
        return None
    try:
        return response.json()
    except ValueError:
        return None


async def db_get(table: str, params: dict):
    return await db_request("GET", table, params=params, prefer="")


async def db_post(table: str, payload, *, prefer: str = "return=representation"):
    return await db_request("POST", table, payload=payload, prefer=prefer)


async def db_patch(table: str, params: dict, payload):
    return await db_request("PATCH", table, params=params, payload=payload)


async def db_delete(table: str, params: dict):
    return await db_request("DELETE", table, params=params, prefer="return=minimal")


async def save_session(user_id: int, chat_id: int, state: str, data: dict):
    await db_post(
        "bot_sessions",
        {
            "telegram_user_id": user_id,
            "chat_id": chat_id,
            "state": state,
            "data": data,
        },
        prefer="resolution=merge-duplicates,return=representation",
    )


async def get_session(user_id: int):
    rows = await db_get(
        "bot_sessions",
        {
            "select": "telegram_user_id,chat_id,state,data",
            "telegram_user_id": f"eq.{user_id}",
            "limit": "1",
        },
    )
    return rows[0] if rows else None


async def clear_session(user_id: int):
    await db_delete("bot_sessions", {"telegram_user_id": f"eq.{user_id}"})


async def telegram_call(method: str, payload: dict):
    if not BOT_TOKEN or tg_http is None:
        raise RuntimeError("Telegram bot token is not configured")
    response = await tg_http.post(
        f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
        json=payload,
    )
    response.raise_for_status()
    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(f"Telegram API error in {method}")
    return result.get("result")


async def send_message(chat_id: int, text: str, reply_markup: dict | None = None):
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    return await telegram_call("sendMessage", payload)


async def send_photo(chat_id: int, file_id: str, caption: str, reply_markup: dict | None = None):
    payload = {
        "chat_id": chat_id,
        "photo": file_id,
        "caption": caption[:1024],
        "parse_mode": "HTML",
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    return await telegram_call("sendPhoto", payload)


def inline_keyboard(rows: list[list[dict]]) -> dict:
    return {"inline_keyboard": rows}


def button(text: str, callback_data: str) -> dict:
    return {"text": text, "callback_data": callback_data}


def contact_keyboard() -> dict:
    return {
        "keyboard": [[{"text": "📱 Отправить номер телефона", "request_contact": True}]],
        "resize_keyboard": True,
        "one_time_keyboard": True,
    }


def remove_keyboard() -> dict:
    return {"remove_keyboard": True}


def is_admin(user_id: int) -> bool:
    return str(user_id) in ADMIN_IDS


def esc(value) -> str:
    return html.escape(str(value or ""))


def command_parts(text: str) -> tuple[str, str]:
    parts = (text or "").strip().split(maxsplit=1)
    if not parts:
        return "", ""
    command = parts[0].split("@", 1)[0].lower()
    return command, parts[1].strip() if len(parts) > 1 else ""


CURRENCY_SYMBOLS = {
    "RUB": "₽", "USD": "$", "EUR": "€", "GBP": "£", "KZT": "₸",
    "UAH": "₴", "TRY": "₺", "AED": "AED", "PLN": "zł", "CHF": "CHF",
    "CAD": "CA$", "AUD": "A$", "JPY": "¥", "CNY": "¥", "BYN": "Br",
    "GEL": "₾", "AMD": "֏", "UZS": "so'm", "INR": "₹",
}

CURRENCY_ALIASES = {
    "руб": "RUB", "рубль": "RUB", "рубли": "RUB", "рубля": "RUB", "рублей": "RUB", "рублях": "RUB", "₽": "RUB",
    "доллар": "USD", "доллары": "USD", "долларах": "USD", "долларами": "USD", "доллоры": "USD", "долларов": "USD", "$": "USD", "долл": "USD",
    "евро": "EUR", "€": "EUR", "фунт": "GBP", "фунты": "GBP", "£": "GBP",
    "тенге": "KZT", "₸": "KZT", "гривна": "UAH", "гривны": "UAH", "₴": "UAH",
    "лира": "TRY", "лиры": "TRY", "₺": "TRY", "дирхам": "AED", "дирхамы": "AED",
    "злотый": "PLN", "злотые": "PLN", "zł": "PLN", "франк": "CHF",
    "канадский доллар": "CAD", "австралийский доллар": "AUD",
    "иена": "JPY", "иены": "JPY", "юань": "CNY", "юани": "CNY", "₾": "GEL",
    "драм": "AMD", "сум": "UZS", "рупия": "INR",
}


def normalize_currency(raw: str | None) -> str:
    value = (raw or "EUR").strip().upper()
    lowered = (raw or "").strip().lower().replace("ё", "е")
    alias = CURRENCY_ALIASES.get(lowered)
    if alias:
        return alias
    for phrase, code in sorted(CURRENCY_ALIASES.items(), key=lambda item: len(item[0]), reverse=True):
        if phrase and phrase in lowered:
            return code
    if value in CURRENCY_SYMBOLS:
        return value
    if re.fullmatch(r"[A-Z]{3}", value):
        return value
    raise ValueError("Не распознал валюту. Укажи код RUB, USD, EUR, GBP, KZT, UAH, TRY, AED, PLN, CHF, CAD, AUD, JPY, CNY, BYN, GEL, AMD, UZS или INR.")


def format_price(raw: str | None, currency: str | None) -> str:
    value = str(raw or "").strip()
    if not value:
        return ""
    code = currency or "EUR"
    symbol = CURRENCY_SYMBOLS.get(code, code)
    if re.search(r"[A-Za-zА-Яа-я₽$€£₸₴₺¥₾֏₹]", value):
        return value
    compact = value.replace(" ", "").replace(",", ".")
    if re.fullmatch(r"\d+(?:\.\d{1,2})?", compact):
        try:
            number = float(compact)
            shown = f"{number:,.2f}".rstrip("0").rstrip(".").replace(",", " ")
            return f"{shown} {symbol}"
        except ValueError:
            pass
    return f"{value} {symbol}"


def parse_services(raw: str) -> list[dict]:
    services = []
    for line in raw.splitlines():
        line = re.sub(r"^[•*\-–—\s]+", "", line).strip()
        if not line:
            continue
        if "|" in line:
            parts = [part.strip() for part in line.split("|", 2)]
        else:
            parts = [part.strip() for part in re.split(r"\s+[—–-]\s+", line, maxsplit=2)]
        if len(parts) < 2:
            raise ValueError(f"Не понял услугу «{line}». Используй формат: Название | минуты | цена.")
        name = parts[0]
        duration_match = re.search(r"\d{1,3}", parts[1])
        if not duration_match:
            raise ValueError(f"Не понял длительность услуги «{name}». Укажи минуты.")
        duration = int(duration_match.group(0))
        if not name or not 5 <= duration <= 480:
            raise ValueError("Название обязательно, а длительность должна быть от 5 до 480 минут.")
        price = parts[2] if len(parts) == 3 else ""
        services.append({
            "name": name[:100],
            "duration_minutes": duration,
            "price": price[:40],
            "is_active": True,
            "sort_order": len(services),
        })
    if not services:
        raise ValueError("Добавь хотя бы одну услугу в блок «Услуги».")
    if len(services) > 30:
        raise ValueError("За один раз можно добавить не более 30 услуг.")
    return services




def _display_name(value: str) -> str:
    value = re.sub(r"\s+", " ", (value or "")).strip(" \t\r\n.,;:—-")
    corrections = {"масаж": "массаж"}
    value = corrections.get(value.lower(), value)
    return value[:1].upper() + value[1:] if value else value


def parse_hours(raw_range: str) -> tuple[str, str]:
    match = re.fullmatch(
        r"\s*(\d{1,2})(?::(\d{2}))?\s*[-–—]\s*(\d{1,2})(?::(\d{2}))?\s*",
        str(raw_range or ""),
    )
    if not match:
        raise ValueError("Не распознал рабочее время. Пример: 10:00-19:00.")
    sh, sm, eh, em = match.groups()
    start_hour, start_minute = int(sh), int(sm or 0)
    end_hour, end_minute = int(eh), int(em or 0)
    if start_hour > 23 or end_hour > 23 or start_minute > 59 or end_minute > 59:
        raise ValueError("Время должно быть в формате 00:00–23:59.")
    start_total = start_hour * 60 + start_minute
    end_total = end_hour * 60 + end_minute
    if end_total <= start_total:
        raise ValueError("Время окончания должно быть позже времени начала в пределах одного дня.")
    return f"{start_hour:02d}:{start_minute:02d}", f"{end_hour:02d}:{end_minute:02d}"


def parse_tg_time(value) -> time:
    """Parse Postgres TIME values such as HH:MM or HH:MM:SS."""
    if isinstance(value, time):
        return value.replace(tzinfo=None)
    try:
        return time.fromisoformat(str(value).strip()).replace(tzinfo=None)
    except (TypeError, ValueError):
        raise ValueError(f"Некорректное время в расписании: {value!r}")


def parse_days(raw: str) -> list[int]:
    value = (raw or "").lower().replace("ё", "е").strip()
    if re.search(r"\b(?:вся\s+недел\w*|всю\s+недел\w*|кажд\w*\s+день|ежедневно|все\s+дни|7\s*/\s*7)\b", value):
        return [0, 1, 2, 3, 4, 5, 6]
    if re.search(r"\b(?:будни|по\s+будням|рабочие\s+дни)\b", value):
        return [0, 1, 2, 3, 4]

    day_aliases = [
        (r"понедельник\w*|пн", 0),
        (r"вторник\w*|вт", 1),
        (r"сред\w*|ср", 2),
        (r"четверг\w*|чт", 3),
        (r"пятниц\w*|пт", 4),
        (r"суббот\w*|сб", 5),
        (r"воскресень\w*|вс", 6),
    ]
    token_pattern = r"понедельник\w*|пн|вторник\w*|вт|сред\w*|ср|четверг\w*|чт|пятниц\w*|пт|суббот\w*|сб|воскресень\w*|вс"
    day_number = {}
    for pattern, number in day_aliases:
        day_number[number] = pattern

    range_pattern = re.compile(
        rf"(?P<first>{token_pattern})\s*[-–—]\s*(?P<last>{token_pattern})",
        re.IGNORECASE,
    )
    matches = list(range_pattern.finditer(value))

    def resolve(token: str) -> int | None:
        token = token.lower()
        for pattern, number in day_aliases:
            if re.fullmatch(pattern, token):
                return number
        return None

    result = set()
    for match in matches:
        first = resolve(match.group("first"))
        last = resolve(match.group("last"))
        if first is None or last is None:
            continue
        day = first
        for _ in range(7):
            result.add(day)
            if day == last:
                break
            day = (day + 1) % 7

    if not matches:
        for token in re.findall(token_pattern, value, flags=re.IGNORECASE):
            day = resolve(token)
            if day is not None:
                result.add(day)

    if not result:
        raise ValueError("Не понял рабочие дни. Укажи, например, пн-пт или пн, ср, пт.")
    return sorted(result)


def _duration_minutes(value: str, allow_bare_number: bool = False) -> int | None:
    text = (value or "").strip().lower().replace("ё", "е")
    match = re.search(r"(?<!\d)(\d{1,3})\s*(мин(?:ут\w*)?\.?|час\w*)?", text)
    if not match:
        return None
    number = int(match.group(1))
    unit = (match.group(2) or "").lower()
    if not unit and not allow_bare_number:
        return None
    duration = number * 60 if unit.startswith("час") else number
    return duration if 5 <= duration <= 480 else None


def _parse_service_lines(lines: list[str]) -> list[dict]:
    services = []
    for original in lines:
        line = re.sub(r"^[•*\-–—\s]+", "", (original or "")).strip()
        if not line:
            continue

        chunks = [line]
        if "|" not in line:
            chunks = re.split(r"\s*(?:;|,|\bпотом\b|\bзатем\b|\bдалее\b|\bи\s+ещ[её])\s*", line, flags=re.IGNORECASE)

        for chunk in chunks:
            chunk = chunk.strip(" \t\r\n.,;:—-")
            if not chunk:
                continue

            name = ""
            duration = None
            price = ""

            if "|" in chunk:
                parts = [part.strip() for part in chunk.split("|", 2)]
                if len(parts) < 2:
                    continue
                name = parts[0]
                duration = _duration_minutes(parts[1], allow_bare_number=True)
                price = parts[2] if len(parts) > 2 else ""
            else:
                dash_parts = re.split(r"\s+[—–-]\s+", chunk, maxsplit=2)
                if len(dash_parts) >= 2 and _duration_minutes(dash_parts[1], allow_bare_number=True):
                    name = dash_parts[0]
                    duration = _duration_minutes(dash_parts[1], allow_bare_number=True)
                    price = dash_parts[2] if len(dash_parts) > 2 else ""
                else:
                    duration_match = re.search(
                        r"(?P<duration>\d{1,3}\s*(?:мин(?:ут\w*)?\.?|час\w*))",
                        chunk,
                        flags=re.IGNORECASE,
                    )
                    if duration_match:
                        name = chunk[:duration_match.start()].strip(" \t\r\n.,;:—-")
                        duration = _duration_minutes(duration_match.group("duration"))
                        tail = chunk[duration_match.end():].strip(" \t\r\n.,;:—-")
                        if tail:
                            price_match = re.search(r"(?:за\s*)?([\d][\d\s.,]*(?:\s*[A-Za-zА-Яа-я₽$€£₸₴₺¥₾֏₹]+)?)$", tail)
                            price = price_match.group(1).strip() if price_match else ""

            name = re.sub(r"\s+на$", "", name, flags=re.IGNORECASE)
            name = _display_name(name)
            if not name or duration is None:
                continue
            services.append({
                "name": name[:100],
                "duration_minutes": duration,
                "price": price[:40],
                "is_active": True,
                "sort_order": len(services),
            })

    if not services:
        raise ValueError(
            "Не нашёл услуги с длительностью. Пример: «Разбор | 30 | 3000 RUB» "
            "или «массаж на 60 минут, потом массаж на 2 часа»."
        )
    if len(services) > 30:
        raise ValueError("За один раз можно добавить не более 30 услуг.")
    return services


def _freeform_services(raw: str) -> list[dict]:
    normalized = (raw or "").lower().replace("ё", "е")
    start = re.search(r"\bуслуг[аи]\b(?:\s+(?:у\s+меня|у\s+нас|такие|следующие))?\s*[:—,-]?\s*", normalized)
    if not start:
        raise ValueError("Не нашёл список услуг. Добавь блок «Услуги» и укажи длительность каждой услуги.")
    block = normalized[start.end():]
    stop = re.search(
        r"\b(?:валюта|рубл\w*|доллар\w*|евро|работаю|график|дни\b|рабочие\s+дни|"
        r"часовой\s+пояс|таймзона|интервал|открываюсь|принимаю\s+с|время\s+работы|"
        r"время\s*:)",
        block,
    )
    if stop:
        block = block[:stop.start()]
    block = re.sub(r"^(?:у\s+меня|у\s+нас|есть|такие|следующие)\s+", "", block.strip())
    return _parse_service_lines([block])


def _freeform_hours(raw: str) -> tuple[str, str]:
    normalized = (raw or "").lower().replace("ё", "е")
    clock_range = re.search(r"\b(\d{1,2}:\d{2})\s*[-–—]\s*(\d{1,2}:\d{2})\b", normalized)
    if clock_range:
        return parse_hours(f"{clock_range.group(1)}-{clock_range.group(2)}")

    period = r"(?:утр\w*|вечер\w*|вечар\w*|дн[яе]\w*)"
    match = re.search(
        rf"\bс\s*(?P<sh>\d{{1,2}})(?::(?P<sm>\d{{2}}))?\s*(?P<sp>{period})?\s*"
        rf"(?:час(?:а|ов)?\s*)?до\s*(?P<eh>\d{{1,2}})(?::(?P<em>\d{{2}}))?\s*"
        rf"(?:час(?:а|ов)?\s*)?(?P<ep>{period})?",
        normalized,
    )
    if not match:
        raise ValueError("Не распознал рабочее время. Напиши, например: 10:00-19:00.")
    start_hour = int(match.group("sh"))
    start_minute = int(match.group("sm") or 0)
    end_hour = int(match.group("eh"))
    end_minute = int(match.group("em") or 0)
    start_period = match.group("sp") or ""
    end_period = match.group("ep") or ""

    def apply_period(hour: int, period_text: str) -> int:
        if period_text.startswith(("вечер", "вечар", "дн")) and hour < 12:
            return hour + 12
        if period_text.startswith("утр") and hour == 12:
            return 0
        return hour

    start_hour = apply_period(start_hour, start_period)
    end_hour = apply_period(end_hour, end_period)
    if not end_period and end_hour <= start_hour and end_hour < 12:
        end_hour += 12
    return parse_hours(f"{start_hour:02d}:{start_minute:02d}-{end_hour:02d}:{end_minute:02d}")


def _freeform_currency(raw: str) -> str:
    value = (raw or "").strip()
    code_match = re.search(r"(?<![A-Z])(RUB|USD|EUR|GBP|KZT|UAH|TRY|AED|PLN|CHF|CAD|AUD|JPY|CNY|BYN|GEL|AMD|UZS|INR)(?![A-Z])", value, re.IGNORECASE)
    if code_match:
        return code_match.group(1).upper()
    normalized = value.lower().replace("ё", "е")
    for phrase, code in sorted(CURRENCY_ALIASES.items(), key=lambda item: len(item[0]), reverse=True):
        if phrase and phrase in normalized:
            return code
    return "EUR"


def parse_freeform_business_message(raw: str) -> dict:
    normalized = re.sub(r"\s+", " ", (raw or "").strip().lower().replace("ё", "е"))
    if not normalized:
        raise ValueError("Отправь описание бизнеса одним сообщением.")

    name_patterns = [
        r"\b(?:мой\s+|наш\s+)?(?:бизнес|салон|студия|кабинет|центр|компания)\s+"
        r"(?:называется|называеться|назыв[а-я]+|под\s+названием)\s+(.+?)"
        r"(?=\s+(?:услуг[аи]?|работаю|валют\w*|график|дни\b|часовой\s+пояс|таймзона)\b|[,.;!?]|$)",
        r"\bназвание(?:\s+бизнеса)?\s*[:\-]?\s*(.+?)"
        r"(?=\s+(?:услуг[аи]?|работаю|валют\w*|график|дни\b|часовой\s+пояс|таймзона)\b|[,.;!?]|$)",
    ]
    business_name = ""
    for pattern in name_patterns:
        name_match = re.search(pattern, normalized)
        if name_match:
            business_name = _display_name(name_match.group(1))
            break
    if not business_name:
        raise ValueError("Не понял название бизнеса. Напиши, например: «Мой бизнес называется Максим РКО».")

    services = _freeform_services(normalized)
    opening, closing = _freeform_hours(normalized)
    currency = _freeform_currency(raw)

    if re.search(r"\b(?:вся\s+недел\w*|всю\s+недел\w*|все\s+дни|кажд\w*\s+день|ежедневно|7\s*/\s*7|пн\s*[-–]\s*вс)\b", normalized):
        open_days = [0, 1, 2, 3, 4, 5, 6]
    elif re.search(r"\b(?:будни|по\s+будням|пн\s*[-–]\s*пт)\b", normalized):
        open_days = [0, 1, 2, 3, 4]
    elif re.search(r"\b(?:выходные|сб\s*[-–]\s*вс)\b", normalized):
        open_days = [5, 6]
    else:
        days_match = re.search(r"\b(?:дни|рабочие\s+дни)\s*[:—-]?\s*(.+?)(?=\s+(?:валюта|часовой\s+пояс|интервал)\b|$)", normalized)
        open_days = parse_days(days_match.group(1)) if days_match else [0, 1, 2, 3, 4]

    timezone = DEFAULT_TIMEZONE
    timezone_match = re.search(r"\b([A-Za-z_]+/[A-Za-z_]+)\b", raw or "")
    if timezone_match:
        timezone = timezone_match.group(1)
    elif re.search(r"\bмоскв\w*\b", normalized):
        timezone = "Europe/Moscow"
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("Не распознал часовой пояс. Пример: Europe/Moscow или Europe/Berlin.")

    interval = 30
    interval_match = re.search(r"\b(?:интервал|шаг)\D{0,12}(\d{1,3})\s*(?:мин)?", normalized)
    if interval_match:
        interval = int(interval_match.group(1))
        if not 5 <= interval <= 120:
            raise ValueError("Интервал записи должен быть от 5 до 120 минут.")

    return {
        "business_name": business_name,
        "services": services,
        "open_time": opening,
        "close_time": closing,
        "open_days": open_days,
        "timezone": timezone,
        "currency": currency,
        "slot_interval_minutes": interval,
    }


def parse_labeled_business_message(raw: str) -> dict:
    lines = [line.strip() for line in (raw or "").splitlines() if line.strip()]
    values = {}
    service_lines = []
    in_services = False

    service_header = re.compile(r"^услуг[аи]\s*[:=—-]?\s*(.*)$", re.IGNORECASE)
    field_header = re.compile(
        r"^(название(?:\s+бизнеса)?|дни(?:\s+работы)?|рабочие\s+дни|время|рабочее\s+время|"
        r"валюта|часовой\s+пояс|таймзона|интервал|шаг\s+записи|заявки|уведомления)\s*[:=]\s*(.*)$",
        re.IGNORECASE,
    )

    for line in lines:
        service_match = service_header.match(line)
        if service_match:
            in_services = True
            if service_match.group(1).strip():
                service_lines.append(service_match.group(1).strip())
            continue

        field_match = field_header.match(line)
        if field_match:
            in_services = False
            values[field_match.group(1).lower()] = field_match.group(2).strip()
            continue

        if in_services:
            service_lines.append(line)

    business_name = values.get("название") or values.get("название бизнеса") or ""
    if not business_name:
        raise ValueError("Добавь строку «Название: ...».")

    if not service_lines:
        raise ValueError("Не нашёл список услуг. Добавь строки после «Услуги:», по одной услуге на строку.")

    services = _parse_service_lines(service_lines)

    days_value = values.get("дни") or values.get("дни работы") or values.get("рабочие дни")
    open_days = parse_days(days_value) if days_value else [0, 1, 2, 3, 4]

    time_value = values.get("время") or values.get("рабочее время")
    if time_value:
        time_match = re.search(r"(\d{1,2}:\d{2})\s*[-–—]\s*(\d{1,2}:\d{2})", time_value)
        if time_match:
            opening, closing = parse_hours(f"{time_match.group(1)}-{time_match.group(2)}")
        else:
            opening, closing = _freeform_hours(time_value)
    else:
        opening, closing = _freeform_hours(raw)

    currency_value = values.get("валюта", "")
    currency = normalize_currency(currency_value) if currency_value else _freeform_currency("\n".join(service_lines) + "\n" + raw)

    timezone = values.get("часовой пояс") or values.get("таймзона") or DEFAULT_TIMEZONE
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("Не распознал часовой пояс. Укажи, например, Europe/Moscow или Europe/Berlin.")

    interval = 30
    interval_value = values.get("интервал") or values.get("шаг записи")
    if interval_value:
        interval_match = re.search(r"\d{1,3}", interval_value)
        if not interval_match or not 5 <= int(interval_match.group(0)) <= 120:
            raise ValueError("Интервал записи должен быть от 5 до 120 минут.")
        interval = int(interval_match.group(0))

    return {
        "business_name": _display_name(business_name),
        "services": services,
        "open_time": opening,
        "close_time": closing,
        "open_days": open_days,
        "timezone": timezone,
        "currency": currency,
        "slot_interval_minutes": interval,
    }


def parse_business_message(raw: str) -> dict:
    if re.search(
        r"(?im)^\s*(?:название|название бизнеса|услуги|услуга|валюта|время|рабочее время|"
        r"дни|рабочие дни|часовой пояс|таймзона|интервал|шаг записи)\s*[:=]",
        raw or "",
    ):
        return parse_labeled_business_message(raw)
    return parse_freeform_business_message(raw)

async def get_business_by_slug(slug: str):
    rows = await db_get(
        "businesses",
        {
            "select": "*",
            "slug": f"eq.{slug}",
            "is_active": "eq.true",
            "limit": "1",
        },
    )
    return rows[0] if rows else None


async def get_services(business_id: str):
    return await db_get(
        "services",
        {
            "select": "id,business_id,name,duration_minutes,price,is_active,sort_order",
            "business_id": f"eq.{business_id}",
            "is_active": "eq.true",
            "order": "sort_order.asc",
        },
    )


async def start_booking(chat_id: int, user_id: int, slug: str):
    business = await get_business_by_slug(slug)
    if not business:
        await send_message(chat_id, "Не нашёл такую страницу записи. Проверьте ссылку у владельца бизнеса.")
        return
    if not await get_services(business["id"]):
        await send_message(chat_id, "У этого бизнеса пока нет доступных услуг.")
        return
    app_url = f"{PUBLIC_BASE_URL.rstrip('/')}/app/{slug}"
    markup = inline_keyboard([[{"text": "📅 Записаться онлайн", "web_app": {"url": app_url}}]])
    caption_template = business.get("greeting_text") or "Здравствуйте! Это онлайн-запись в {business_name}."
    caption = caption_template.replace("{business_name}", esc(business["name"]))
    if business.get("greeting_photo_file_id"):
        await send_photo(chat_id, business["greeting_photo_file_id"], caption, markup)
    else:
        await send_message(chat_id, caption + "\n\nНажмите кнопку ниже, чтобы выбрать услугу, дату и время.", markup)


async def connect_owner(chat_id: int, user_id: int, token: str, username: str | None = None):
    rows = await db_get(
        "businesses",
        {
            "select": "id,name,slug,owner_username",
            "owner_connect_token": f"eq.{token}",
            "is_active": "eq.true",
            "limit": "1",
        },
    )
    if not rows:
        await send_message(chat_id, "Ссылка подключения уже использована или недействительна.")
        return
    business = rows[0]
    expected_username = (business.get("owner_username") or "").lstrip("@").lower()
    actual_username = (username or "").lstrip("@").lower()
    if expected_username and expected_username != actual_username:
        await send_message(
            chat_id,
            f"Эта ссылка предназначена для @{esc(expected_username)}. Откройте её из нужного Telegram-аккаунта.",
        )
        return
    await db_patch(
        "businesses",
        {"id": f"eq.{business['id']}"},
        {
            "owner_chat_id": user_id,
            "owner_connected_username": actual_username or None,
            "owner_connect_token": None,
            "owner_connected_at": datetime.utcnow().isoformat() + "Z",
        },
    )
    booking_url = f"https://t.me/{bot_username}?start=b_{business['slug']}"
    await send_message(
        chat_id,
        f"Готово! Уведомления о новых заявках для <b>{esc(business['name'])}</b> будут приходить сюда.\n\n"
        f"<b>Ваша ссылка для клиентов:</b>\n{booking_url}\n\n"
        "Разместите её в описании канала. Ближайшие записи доступны командой /bookings.",
        remove_keyboard(),
    )


async def show_dates(chat_id: int, user_id: int, session: dict):
    data = session["data"]
    businesses = await db_get(
        "businesses",
        {"select": "id,name,timezone,open_days,days_ahead", "id": f"eq.{data['business_id']}", "limit": "1"},
    )
    if not businesses:
        await send_message(chat_id, "Бизнес больше недоступен.")
        await clear_session(user_id)
        return
    business = businesses[0]
    timezone = ZoneInfo(business.get("timezone") or DEFAULT_TIMEZONE)
    today = datetime.now(timezone).date()
    open_days = set(business.get("open_days") or [])
    horizon = max(1, min(int(business.get("days_ahead") or 21), 60))
    dates = [
        today + timedelta(days=offset)
        for offset in range(horizon)
        if (today + timedelta(days=offset)).weekday() in open_days
    ][:14]
    if not dates:
        await send_message(chat_id, "В ближайшие дни нет доступных дат.")
        return
    rows = []
    for index in range(0, len(dates), 2):
        chunk = dates[index:index + 2]
        rows.append([button(date_label(day), f"d|{day.isoformat()}") for day in chunk])
    await send_message(
        chat_id,
        f"<b>{esc(business['name'])}</b>\nВыберите удобный день:",
        inline_keyboard(rows),
    )


async def show_times(chat_id: int, user_id: int, session: dict, day: date):
    data = session["data"]
    business_rows = await db_get(
        "businesses",
        {"select": "*", "id": f"eq.{data['business_id']}", "limit": "1"},
    )
    service_rows = await db_get(
        "services",
        {"select": "*", "id": f"eq.{data['service_id']}", "business_id": f"eq.{data['business_id']}", "limit": "1"},
    )
    if not business_rows or not service_rows:
        await send_message(chat_id, "Не удалось загрузить параметры записи.")
        return
    business, service = business_rows[0], service_rows[0]
    timezone = ZoneInfo(business.get("timezone") or DEFAULT_TIMEZONE)
    now_local = datetime.now(timezone)
    if day < now_local.date():
        await send_message(chat_id, "Эта дата уже прошла. Выберите другой день.")
        await show_dates(chat_id, user_id, session)
        return
    if day.weekday() not in set(business.get("open_days") or []):
        await send_message(chat_id, "В этот день бизнес не работает.")
        return

    existing = await db_get(
        "bookings",
        {
            "select": "booking_time,duration_minutes",
            "business_id": f"eq.{data['business_id']}",
            "booking_date": f"eq.{day.isoformat()}",
            "status": "in.(pending,confirmed)",
        },
    )
    opening = parse_tg_time(business["open_time"])
    closing = parse_tg_time(business["close_time"])
    duration = int(service["duration_minutes"])
    interval = max(5, int(business.get("slot_interval_minutes") or 30))
    start_dt = datetime.combine(day, opening)
    close_dt = datetime.combine(day, closing)
    slots = []
    cursor = start_dt
    while cursor + timedelta(minutes=duration) <= close_dt:
        end_dt = cursor + timedelta(minutes=duration)
        conflict = day == now_local.date() and cursor <= now_local.replace(tzinfo=None)
        for booked in existing:
            booked_start = datetime.combine(day, parse_tg_time(booked["booking_time"]))
            booked_end = booked_start + timedelta(minutes=int(booked["duration_minutes"]))
            if cursor < booked_end and end_dt > booked_start:
                conflict = True
                break
        if not conflict:
            slots.append(cursor.strftime("%H:%M"))
        cursor += timedelta(minutes=interval)

    if not slots:
        await send_message(
            chat_id,
            f"На <b>{day.strftime('%d.%m.%Y')}</b> свободного времени нет.",
            inline_keyboard([[button("Выбрать другой день", "back|dates")]]),
        )
        return
    rows = []
    for index in range(0, min(len(slots), 24), 2):
        chunk = slots[index:index + 2]
        rows.append([button(slot, f"t|{slot}") for slot in chunk])
    rows.append([button("← Другой день", "back|dates")])
    await send_message(
        chat_id,
        f"<b>{date_label(day)}</b>\nУслуга: {esc(service['name'])}\nВыберите свободное время:",
        inline_keyboard(rows),
    )


async def finish_booking(chat_id: int, user_id: int, session: dict, phone: str):
    data = session["data"]
    business_rows = await db_get(
        "businesses",
        {"select": "id,name,owner_chat_id,timezone,currency", "id": f"eq.{data['business_id']}", "limit": "1"},
    )
    service_rows = await db_get(
        "services",
        {"select": "id,name,duration_minutes,price", "id": f"eq.{data['service_id']}", "business_id": f"eq.{data['business_id']}", "limit": "1"},
    )
    if not business_rows or not service_rows:
        await send_message(chat_id, "Не удалось завершить запись. Начните заново по ссылке бизнеса.")
        await clear_session(user_id)
        return
    business, service = business_rows[0], service_rows[0]
    booking = {
        "business_id": business["id"],
        "service_id": service["id"],
        "service_name": service["name"],
        "service_price": service.get("price") or "",
        "customer_chat_id": user_id,
        "customer_name": data["customer_name"],
        "customer_phone": "",
        "booking_date": data["booking_date"],
        "booking_time": data["booking_time"],
        "duration_minutes": int(service["duration_minutes"]),
        "status": "confirmed",
    }
    try:
        created = await db_post("bookings", booking)
    except DatabaseError as exc:
        if exc.status_code in {409, 422}:
            await send_message(
                chat_id,
                "К сожалению, это время только что заняли. Выберите другое.",
                remove_keyboard(),
            )
            retry_data = dict(data)
            retry_data.pop("booking_time", None)
            retry_data.pop("customer_name", None)
            await save_session(user_id, chat_id, "booking_date", retry_data)
            refreshed = await get_session(user_id)
            if refreshed:
                await show_dates(chat_id, user_id, refreshed)
            return
        raise
    row = created[0] if isinstance(created, list) and created else {}
    when = f"{data['booking_date']} в {data['booking_time']}"
    shown_price = format_price(service.get("price"), business.get("currency"))
    price = f"\nСтоимость: {esc(shown_price)}" if shown_price else ""
    owner_price = f"\nСтоимость: {esc(shown_price)}" if shown_price else ""
    await send_message(
        chat_id,
        f"✅ <b>Вы записаны!</b>\n\n"
        f"Бизнес: {esc(business['name'])}\n"
        f"Услуга: {esc(service['name'])}\n"
        f"Дата и время: <b>{esc(when)}</b>\n"
        f"Имя: {esc(data['customer_name'])}"
        f"{price}\n\n"
        "Спасибо! До встречи.",
        remove_keyboard(),
    )
    owner_chat_id = business.get("owner_chat_id")
    if owner_chat_id:
        try:
            await send_message(
                int(owner_chat_id),
                f"🔔 <b>Новая запись</b>\n\n"
                f"Бизнес: {esc(business['name'])}\n"
                f"Услуга: {esc(service['name'])}{owner_price}\n"
                f"Дата и время: <b>{esc(when)}</b>\n"
                f"Клиент: {esc(data['customer_name'])}\n"
                f"Телефон: {esc(phone)}\n"
                f"ID записи: <code>{esc(row.get('id', ''))}</code>",
            )
        except Exception:
            log.exception("Could not notify business owner")
    await clear_session(user_id)


async def create_business_from_session(chat_id: int, user_id: int, data: dict):
    if not bot_username:
        await send_message(chat_id, "Бот ещё не получил имя от Telegram. Попробуйте позже.")
        return
    slug = secrets.token_urlsafe(8).replace("_", "-")
    owner_token = secrets.token_urlsafe(24)
    payload = {
        "name": data["business_name"],
        "slug": slug,
        "timezone": data["timezone"],
        "open_days": data["open_days"],
        "open_time": data["open_time"],
        "close_time": data["close_time"],
        "slot_interval_minutes": data.get("slot_interval_minutes", 30),
        "days_ahead": 21,
        "currency": data.get("currency", "EUR"),
        "greeting_photo_file_id": data.get("greeting_photo_file_id"),
        "greeting_text": data.get("greeting_text") or "Здравствуйте! Это онлайн-запись в {business_name}.",
        "scenario_type": data.get("scenario_type", "business"),
        "owner_username": data.get("owner_username"),
        "owner_connect_token": owner_token,
        "created_by_telegram_id": user_id,
        "is_active": True,
    }
    created = await db_post("businesses", payload)
    business = created[0]
    service_payload = [
        {**service, "business_id": business["id"]}
        for service in data["services"]
    ]
    try:
        await db_post("services", service_payload)
    except Exception:
        await db_delete("businesses", {"id": f"eq.{business['id']}"})
        raise

    owner_url = f"https://t.me/{bot_username}?start=o_{owner_token}"
    days = ", ".join(["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"][i] for i in data["open_days"])
    service_lines = [
        f"• {esc(item['name'])} — {item['duration_minutes']} мин"
        + (f", {esc(format_price(item.get('price'), data.get('currency', 'EUR')))}" if item.get("price") else "")
        for item in data["services"]
    ]
    owner_text = f"@{esc(data['owner_username'])}" if data.get("owner_username") else "подключится по ссылке активации"
    await send_message(
        chat_id,
        f"✅ <b>Проект создан: {esc(data['business_name'])}</b>\n\n"
        f"Услуги:\n" + "\n".join(service_lines) + "\n"
        f"График: {esc(days)}, {esc(data['open_time'])}–{esc(data['close_time'])}\n"
        f"Часовой пояс: <code>{esc(data['timezone'])}</code>\n"
        f"Получатель заявок: <b>{owner_text}</b>\n\n"
        f"<b>Единственная ссылка для блогера:</b>\n{owner_url}\n\n"
        "Отправь её блогеру. Он откроет ссылку, подключит свой Telegram и сразу получит персональную ссылку для клиентов. "
        "Уведомления о заявках будут приходить в его аккаунт.",
    )


async def start_admin_wizard(chat_id: int, user_id: int):
    await save_session(user_id, chat_id, "admin_scenario", {})
    await send_message(
        chat_id,
        "Выбери сценарий создания профиля. От него зависят подсказки и правила разбора описания:",
        inline_keyboard([
            [button("🎙 Блогер / эксперт", "scenario|blogger_expert")],
            [button("🏢 Бизнес / компания", "scenario|business")],
            [button("✂️ Мастер / специалист", "scenario|specialist")],
            [button("⚙️ Свободный сценарий", "scenario|custom")],
        ]),
    )


async def handle_admin_step(message: dict, session: dict):
    chat_id = message["chat"]["id"]
    user_id = message["from"]["id"]
    text = (message.get("text") or message.get("caption") or "").strip()
    state = session["state"]
    data = dict(session.get("data") or {})

    if state == "admin_profile":
        if text.lower() == "/edit":
            data.pop("raw_description", None)
            await save_session(user_id, chat_id, "admin_profile", data)
            await send_message(chat_id, "Пришли описание проекта заново.")
            return
        photos = message.get("photo") or []
        if photos:
            data["greeting_photo_file_id"] = photos[-1]["file_id"]
        previous = data.get("raw_description", "")
        is_new_description = bool(
            re.search(r"(?im)^\s*(?:название|название бизнеса)\s*[:=]", text)
            or re.search(r"(?i)\b(?:мой|наш)\s+(?:бизнес|салон|студия|кабинет|центр|компания)\s+(?:называется|называеться|под\s+названием)\b", text)
        )
        combined = text if (not previous or is_new_description) else (previous + "\n" + text).strip()
        if not combined:
            await send_message(chat_id, "Пришли текст блогера или перешли его сообщение.")
            return
        data["raw_description"] = combined
        try:
            parsed = parse_business_message(combined)
        except ValueError as exc:
            await save_session(user_id, chat_id, "admin_profile", data)
            scenario = data.get("scenario_type", "business")
            examples = {
                "blogger_expert": "Пример:\nНазвание: Максим РКО\nУслуги:\nРазбор | 30 | 3000 RUB\nКонсультация | 60 | 6000 RUB\nДни: пн-пт\nВремя: 10:00-19:00\nЗаявки принимаю на @maxim",
                "business": "Пример:\nНазвание: Студия Аврора\nУслуги:\nКонсультация | 30 | 1500 RUB\nКомплексная услуга | 60 | 3000 RUB\nДни: пн-сб\nВремя: 09:00-18:00\nВалюта: RUB",
                "specialist": "Пример:\nНазвание: Мастер Анна\nУслуги:\nСтрижка | 60 | 2000 RUB\nОкрашивание | 120 | 5000 RUB\nДни: вт-вс\nВремя: 10:00-20:00\nВалюта: RUB",
                "custom": "Пример:\nНазвание: Проект\nУслуги:\nКонсультация | 30 | 0\nДни: пн-пт\nВремя: 09:00-18:00",
            }
            await send_message(
                chat_id,
                f"Не получилось разобрать описание: {esc(str(exc))}\n\n"
                f"Добавь недостающие данные следующим сообщением.\n{examples.get(scenario, examples['business'])}",
            )
            return

        data.update(parsed)
        raw_lower = combined.lower().replace("ё", "е")
        owner_match = re.search(
            r"(?:заявк\w*|уведомлен\w*|запис\w*|клиент\w*).{0,45}?@([a-z0-9_]{5,32})|"
            r"@([a-z0-9_]{5,32}).{0,35}?(?:заявк\w*|уведомлен\w*|приним\w*)",
            raw_lower,
        )
        if owner_match:
            data["owner_username"] = (owner_match.group(1) or owner_match.group(2)).lower()
        if not data.get("greeting_text"):
            greetings = {
                "blogger_expert": "Здравствуйте! Выберите удобное время для консультации или созвона с {business_name}.",
                "business": "Здравствуйте! Добро пожаловать в {business_name}. Выберите нужную услугу и время.",
                "specialist": "Здравствуйте! Выберите услугу и удобное время для записи к специалисту {business_name}.",
                "custom": "Здравствуйте! Это онлайн-запись в {business_name}.",
            }
            data["greeting_text"] = greetings.get(data.get("scenario_type"), greetings["custom"])
        days_text = ", ".join(["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"][i] for i in data["open_days"])
        services_text = "\n".join(
            f"• {esc(item['name'])} — {item['duration_minutes']} мин"
            + (f", {esc(format_price(item.get('price'), data['currency']))}" if item.get("price") else "")
            for item in data["services"]
        )
        owner_text = f"@{esc(data['owner_username'])}" if data.get("owner_username") else "подключится по ссылке активации"
        scenario_names = {
            "blogger_expert": "Блогер / эксперт",
            "business": "Бизнес / компания",
            "specialist": "Мастер / специалист",
            "custom": "Свободный сценарий",
        }
        summary = (
            f"✅ <b>Профиль распознан</b>\n"
            f"Сценарий: {esc(scenario_names.get(data.get('scenario_type'), 'Свободный'))}\n\n"
            f"Название: <b>{esc(data['business_name'])}</b>\n"
            f"Услуги:\n{services_text}\n"
            f"График: {esc(days_text)}, {esc(data['open_time'])}–{esc(data['close_time'])}\n"
            f"Валюта: {esc(data['currency'])}\n"
            f"Часовой пояс: <code>{esc(data['timezone'])}</code>\n"
            f"Куда направлять заявки: <b>{owner_text}</b>\n\n"
        )
        if data.get("greeting_photo_file_id"):
            await send_message(chat_id, summary + "Фото приветствия получено. Создаю проект…")
            await create_business_from_session(chat_id, user_id, data)
            await clear_session(user_id)
            return
        await save_session(user_id, chat_id, "admin_photo", data)
        await send_message(chat_id, summary + "Теперь пришли фото для приветствия или /skip. /edit — изменить описание.")
        return

    if state == "admin_photo":
        if text.lower() == "/edit":
            data.pop("raw_description", None)
            await save_session(user_id, chat_id, "admin_profile", data)
            await send_message(chat_id, "Хорошо, перешли описание проекта заново.")
            return
        photos = message.get("photo") or []
        if photos:
            data["greeting_photo_file_id"] = photos[-1]["file_id"]
            await send_message(chat_id, "Фото получено. Создаю проект и ссылку для блогера…")
            await create_business_from_session(chat_id, user_id, data)
            await clear_session(user_id)
            return
        if text.lower() == "/skip":
            data["greeting_photo_file_id"] = None
            await send_message(chat_id, "Создаю проект без фото…")
            await create_business_from_session(chat_id, user_id, data)
            await clear_session(user_id)
            return
        await send_message(chat_id, "Пришли фото приветствия или /skip.")
        return

    if state == "admin_set_photo":
        photos = message.get("photo") or []
        if photos:
            await db_patch(
                "businesses",
                {"id": f"eq.{data['business_id']}"},
                {"greeting_photo_file_id": photos[-1]["file_id"]},
            )
            await send_message(chat_id, f"✅ Фото приветствия для <b>{esc(data['business_name'])}</b> обновлено.")
            await clear_session(user_id)
            return
        if text.lower() == "/skip":
            await send_message(chat_id, "Изменения отменены.")
            await clear_session(user_id)
            return
        await send_message(chat_id, "Пришли фото или /skip для отмены.")
        return


async def owner_bookings(chat_id: int, user_id: int):
    businesses = await db_get(
        "businesses",
        {"select": "id,name,timezone", "owner_chat_id": f"eq.{user_id}", "is_active": "eq.true"},
    )
    if not businesses:
        await send_message(chat_id, "Пока нет подключённых к этому аккаунту бизнесов.")
        return
    lines = []
    for business in businesses:
        timezone = ZoneInfo(business.get("timezone") or DEFAULT_TIMEZONE)
        today = datetime.now(timezone).date().isoformat()
        bookings = await db_get(
            "bookings",
            {
                "select": "service_name,customer_name,customer_phone,booking_date,booking_time,status",
                "business_id": f"eq.{business['id']}",
                "booking_date": f"gte.{today}",
                "status": "in.(pending,confirmed)",
                "order": "booking_date.asc,booking_time.asc",
                "limit": "10",
            },
        )
        lines.append(f"<b>{esc(business['name'])}</b>")
        if not bookings:
            lines.append("Ближайших записей пока нет.")
        else:
            for item in bookings:
                lines.append(
                    f"• {esc(item['booking_date'])} {esc(str(item['booking_time'])[:5])} — "
                    f"{esc(item['service_name'])}; {esc(item['customer_name'])}; "
                    f"{esc(item['customer_phone'])}"
                )
        lines.append("")
    await send_message(chat_id, "\n".join(lines))


async def admin_businesses(chat_id: int):
    rows = await db_get(
        "businesses",
        {
            "select": "name,slug,timezone,currency,owner_chat_id,is_active,created_at",
            "order": "created_at.desc",
            "limit": "30",
        },
    )
    if not rows:
        await send_message(chat_id, "Пока нет созданных бизнесов.")
        return
    lines = ["<b>Созданные профили:</b>"]
    for row in rows:
        status = "уведомления подключены" if row.get("owner_chat_id") else "владелец ещё не подключил уведомления"
        currency = row.get("currency") or "EUR"
        symbol = CURRENCY_SYMBOLS.get(currency, currency)
        lines.append(f"• <b>{esc(row['name'])}</b> — <code>{esc(row['slug'])}</code>\n  Валюта: {esc(currency)} ({esc(symbol)}) · {esc(status)}")
    await send_message(chat_id, "\n\n".join(lines))


async def handle_message(message: dict):
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    sender = message.get("from") or {}
    user_id = sender.get("id")
    if not chat_id or not user_id:
        return
    if chat.get("type") != "private":
        await send_message(chat_id, "Пожалуйста, используйте бота в личном чате.")
        return

    text = (message.get("text") or message.get("caption") or "").strip()
    command, args = command_parts(text)

    if command == "/myid":
        await send_message(chat_id, f"Ваш Telegram ID: <code>{user_id}</code>")
        return
    if command == "/help":
        await send_message(
            chat_id,
            "CHEV AUTOMATION — онлайн-запись в Telegram.\n\n"
            "Клиентам: откройте персональную ссылку бизнеса.\n"
            "Владельцам: подключите уведомления по ссылке, которую выдал администратор, затем используйте /bookings.\n\n"
            "Команда администратора для создания профиля: /create (описание можно писать своими словами).\n"
            "Обновить фото: /setphoto slug; убрать фото: /removephoto slug.\n"
            "Изменить валюту: /setcurrency slug RUB.\n"
            "Ваш Telegram ID: /myid.",
        )
        return
    if command == "/cancel":
        await clear_session(user_id)
        await send_message(chat_id, "Текущий сценарий отменён.", remove_keyboard())
        return
    if command == "/start":
        payload = args.split()[0] if args else ""
        if payload.startswith("b_"):
            await start_booking(chat_id, user_id, payload[2:])
        elif payload.startswith("o_"):
            await connect_owner(chat_id, user_id, payload[2:], sender.get("username"))
        else:
            await send_message(
                chat_id,
                "Добро пожаловать в <b>CHEV AUTOMATION</b>.\n\n"
                "Чтобы записаться, откройте персональную ссылку нужного бизнеса.\n"
                "Владельцу бизнеса нужна отдельная ссылка подключения уведомлений.\n\n"
                "Свой Telegram ID можно узнать командой /myid.",
            )
        return
    if command == "/create":
        if not is_admin(user_id):
            await send_message(chat_id, "Эта команда доступна только администратору CHEV AUTOMATION.")
            return
        await start_admin_wizard(chat_id, user_id)
        return
    if command == "/businesses":
        if not is_admin(user_id):
            await send_message(chat_id, "Команда доступна только администратору.")
            return
        await admin_businesses(chat_id)
        return
    if command == "/setphoto":
        if not is_admin(user_id):
            await send_message(chat_id, "Команда доступна только администратору.")
            return
        if not args:
            await send_message(chat_id, "Укажи slug бизнеса: /setphoto slug")
            return
        rows = await db_get("businesses", {"select": "id,name,slug", "slug": f"eq.{args.split()[0]}", "limit": "1"})
        if not rows:
            await send_message(chat_id, "Бизнес с таким slug не найден.")
            return
        await save_session(user_id, chat_id, "admin_set_photo", {"business_id": rows[0]["id"], "business_name": rows[0]["name"]})
        await send_message(chat_id, f"Отправь новое фото для приветствия <b>{esc(rows[0]['name'])}</b> или /skip для отмены.")
        return
    if command == "/removephoto":
        if not is_admin(user_id):
            await send_message(chat_id, "Команда доступна только администратору.")
            return
        if not args:
            await send_message(chat_id, "Укажи slug бизнеса: /removephoto slug")
            return
        rows = await db_get("businesses", {"select": "id,name", "slug": f"eq.{args.split()[0]}", "limit": "1"})
        if not rows:
            await send_message(chat_id, "Бизнес с таким slug не найден.")
            return
        await db_patch("businesses", {"id": f"eq.{rows[0]['id']}"}, {"greeting_photo_file_id": None})
        await send_message(chat_id, f"Фото приветствия для <b>{esc(rows[0]['name'])}</b> удалено.")
        return
    if command == "/setcurrency":
        if not is_admin(user_id):
            await send_message(chat_id, "Команда доступна только администратору.")
            return
        parts = args.split(maxsplit=1)
        if len(parts) != 2:
            await send_message(chat_id, "Формат: /setcurrency slug RUB")
            return
        try:
            currency = normalize_currency(parts[1])
        except ValueError as exc:
            await send_message(chat_id, esc(str(exc)))
            return
        rows = await db_get("businesses", {"select": "id,name", "slug": f"eq.{parts[0]}", "limit": "1"})
        if not rows:
            await send_message(chat_id, "Бизнес с таким slug не найден.")
            return
        await db_patch("businesses", {"id": f"eq.{rows[0]['id']}"}, {"currency": currency})
        symbol = CURRENCY_SYMBOLS.get(currency, currency)
        await send_message(chat_id, f"✅ Валюта для <b>{esc(rows[0]['name'])}</b> изменена на {esc(currency)} ({esc(symbol)}).")
        return
    if command == "/bookings":
        await owner_bookings(chat_id, user_id)
        return

    session = await get_session(user_id)
    if not session:
        await send_message(chat_id, "Чтобы начать, откройте персональную ссылку бизнеса или отправьте /help.")
        return

    if session["state"].startswith("admin_"):
        if not is_admin(user_id):
            await clear_session(user_id)
            await send_message(chat_id, "Сценарий администратора недоступен.")
            return
        await handle_admin_step(message, session)
        return

    if session["state"] == "booking_name":
        if len(text) < 2 or len(text) > 80:
            await send_message(chat_id, "Напишите имя длиной от 2 до 80 символов.")
            return
        data = dict(session["data"])
        data["customer_name"] = text
        await save_session(user_id, chat_id, "booking_phone", data)
        await send_message(
            chat_id,
            "Отправьте номер телефона кнопкой ниже или напишите его сообщением.",
            contact_keyboard(),
        )
        return

    if session["state"] == "booking_phone":
        contact = message.get("contact") or {}
        if contact:
            if contact.get("user_id") and int(contact["user_id"]) != int(user_id):
                await send_message(chat_id, "Пожалуйста, отправьте свой собственный номер телефона.")
                return
            phone = parse_phone(contact.get("phone_number", ""))
        else:
            phone = parse_phone(text)
        if not phone:
            await send_message(chat_id, "Не получилось распознать номер. Отправьте телефон ещё раз, например +31612345678.")
            return
        await finish_booking(chat_id, user_id, session, phone)
        return

    await send_message(chat_id, "Продолжите запись с помощью кнопок выше или отправьте /cancel.")


async def handle_callback(callback: dict):
    callback_id = callback.get("id")
    sender = callback.get("from") or {}
    user_id = sender.get("id")
    message = callback.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    data = callback.get("data") or ""
    if callback_id:
        try:
            await telegram_call("answerCallbackQuery", {"callback_query_id": callback_id})
        except Exception:
            pass
    if not user_id or not chat_id:
        return
    if data.startswith("scenario|"):
        if not is_admin(user_id):
            await send_message(chat_id, "Выбор сценария доступен только администратору.")
            return
        scenario = data.split("|", 1)[1]
        scenario_labels = {
            "blogger_expert": "Блогер / эксперт",
            "business": "Бизнес / компания",
            "specialist": "Мастер / специалист",
            "custom": "Свободный сценарий",
        }
        if scenario not in scenario_labels:
            return
        await save_session(user_id, chat_id, "admin_profile", {"scenario_type": scenario, "raw_description": ""})
        prompts = {
            "blogger_expert": "🎙 <b>Сценарий: блогер / эксперт</b>\nПерешли обычным текстом описание блогера: имя, консультации/созвоны, длительность, цены, дни и часы. Если указано «заявки на @username», бот попробует распознать получателя.",
            "business": "🏢 <b>Сценарий: бизнес / компания</b>\nПерешли описание компании: название, список услуг, длительность, цены, рабочие дни и часы, валюта.",
            "specialist": "✂️ <b>Сценарий: мастер / специалист</b>\nПерешли описание мастера: имя/название, процедуры или услуги, сколько длится каждая, цены и график.",
            "custom": "⚙️ <b>Свободный сценарий</b>\nПерешли описание проекта в любом удобном виде. Если парсеру не хватит информации, он попросит добавить её.",
        }
        await send_message(chat_id, prompts[scenario] + "\n\nМожно переслать сообщение или приложить фото. Отмена: /cancel")
        return

    session = await get_session(user_id)
    if not session:
        await send_message(chat_id, "Сессия записи закончилась. Откройте ссылку бизнеса ещё раз.")
        return
    state = session["state"]
    session_data = dict(session.get("data") or {})

    if data.startswith("s|") and state == "booking_service":
        service_id = data.split("|", 1)[1]
        rows = await db_get(
            "services",
            {"select": "id,name,duration_minutes,price", "id": f"eq.{service_id}", "business_id": f"eq.{session_data['business_id']}", "is_active": "eq.true", "limit": "1"},
        )
        if not rows:
            await send_message(chat_id, "Эта услуга больше недоступна.")
            return
        service = rows[0]
        session_data["service_id"] = service["id"]
        session_data["service_name"] = service["name"]
        await save_session(user_id, chat_id, "booking_date", session_data)
        latest = await get_session(user_id)
        await show_dates(chat_id, user_id, latest)
        return

    if data.startswith("d|") and state == "booking_date":
        try:
            selected_day = date.fromisoformat(data.split("|", 1)[1])
        except ValueError:
            return
        session_data["booking_date"] = selected_day.isoformat()
        await save_session(user_id, chat_id, "booking_time", session_data)
        latest = await get_session(user_id)
        await show_times(chat_id, user_id, latest, selected_day)
        return

    if data == "back|dates":
        await save_session(user_id, chat_id, "booking_date", session_data)
        latest = await get_session(user_id)
        await show_dates(chat_id, user_id, latest)
        return

    if data.startswith("t|") and state == "booking_time":
        selected_time = data.split("|", 1)[1]
        if not re.fullmatch(r"\d{2}:\d{2}", selected_time):
            return
        session_data["booking_time"] = selected_time
        await save_session(user_id, chat_id, "booking_name", session_data)
        await send_message(
            chat_id,
            f"Вы выбрали <b>{esc(session_data.get('service_name'))}</b>, "
            f"{esc(session_data.get('booking_date'))} в <b>{esc(selected_time)}</b>.\n\n"
            "Как вас зовут?",
        )


async def handle_update(update: dict):
    try:
        if update.get("message"):
            await handle_message(update["message"])
        elif update.get("callback_query"):
            await handle_callback(update["callback_query"])
    except DatabaseError as exc:
        log.error("Database request error: status=%s", exc.status_code)
        message = update.get("message") or (update.get("callback_query") or {}).get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        if chat_id:
            try:
                await send_message(chat_id, "Не удалось выполнить действие из-за ошибки базы. Попробуйте ещё раз.")
            except Exception:
                pass
    except Exception:
        log.exception("Update handling failed")
        message = update.get("message") or (update.get("callback_query") or {}).get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        if chat_id:
            try:
                await send_message(chat_id, "Произошла ошибка. Попробуйте ещё раз или отправьте /cancel.")
            except Exception:
                pass


@asynccontextmanager
async def lifespan(_: FastAPI):
    global db_http, tg_http, bot_username
    db_http = httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=10.0))
    tg_http = httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=10.0))
    if BOT_TOKEN:
        try:
            me = await telegram_call("getMe", {})
            bot_username = me.get("username")
            if PUBLIC_BASE_URL and WEBHOOK_SECRET:
                await telegram_call(
                    "setWebhook",
                    {
                        "url": f"{PUBLIC_BASE_URL.rstrip('/')}/telegram/webhook",
                        "secret_token": WEBHOOK_SECRET,
                        "allowed_updates": ["message", "callback_query"],
                        "drop_pending_updates": False,
                    },
                )
                log.info("Telegram webhook configured for @%s", bot_username)
            else:
                log.warning("BOT_TOKEN is set, but public URL or webhook secret is missing")
        except Exception:
            log.exception("Telegram startup configuration failed")
    else:
        log.warning("BOT_TOKEN is not set; HTTP health check is active, Telegram updates are disabled")
    try:
        yield
    finally:
        await db_http.aclose()
        await tg_http.aclose()
        db_http = None
        tg_http = None


app = FastAPI(title="CHEV AUTOMATION Booking Bot", version="1.0.0", lifespan=lifespan)

def verify_webapp_init_data(init_data: str) -> dict:
    if not BOT_TOKEN or not init_data:
        raise HTTPException(status_code=401, detail="Откройте запись через Telegram.")
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = pairs.pop("hash", "")
        auth_date = int(pairs.get("auth_date", "0"))
        if not received_hash or abs(datetime.utcnow().timestamp() - auth_date) > 86400:
            raise ValueError("expired")
        data_check_string = "\n".join(f"{key}={value}" for key, value in sorted(pairs.items()))
        secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calculated = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated, received_hash):
            raise ValueError("invalid signature")
        user = json.loads(pairs.get("user", "{}"))
        if not user.get("id"):
            raise ValueError("missing user")
        return user
    except (ValueError, TypeError, json.JSONDecodeError):
        raise HTTPException(status_code=401, detail="Не удалось проверить Telegram. Закройте окно и откройте запись заново.")


MINI_APP_HTML = r"""<!doctype html>
<html lang="ru"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover">
<meta name="theme-color" content="#f7faf4"><title>Онлайн-запись</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{color-scheme:light;--bg:#f7faf4;--white:#fff;--ink:#203126;--muted:#758176;--sage:#86ad7b;--sage-dark:#648b5b;--soft:#e8f2e3;--line:#e6ece2;--shadow:0 12px 34px rgba(37,58,39,.07)}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}html,body{margin:0;min-height:100%;background:var(--bg);color:var(--ink);font:15px/1.45 -apple-system,BlinkMacSystemFont,"SF Pro Display","Segoe UI",sans-serif}
body{background:radial-gradient(ellipse at 92% 0%,rgba(206,231,195,.34),transparent 34%),var(--bg)}
button,input,select{font:inherit}main{max-width:560px;margin:0 auto;padding:calc(18px + env(safe-area-inset-top)) 20px 125px}
.top{display:flex;justify-content:space-between;align-items:center;margin-bottom:32px}.brand{font-size:12px;font-weight:850;letter-spacing:.15em}.mark{display:inline-grid;place-items:center;width:28px;height:28px;margin-right:8px;border-radius:10px;background:var(--soft);color:var(--sage-dark);vertical-align:middle}.secure{font-size:11px;color:var(--muted)}.secure:before{content:"";display:inline-block;width:6px;height:6px;margin-right:6px;border-radius:50%;background:#83b77a}
.eyebrow{display:inline-block;padding:7px 11px;border-radius:99px;background:var(--soft);color:#55764e;font-size:10px;font-weight:850;letter-spacing:.12em;text-transform:uppercase}
h1{font-size:clamp(34px,9vw,47px);line-height:.99;letter-spacing:-.065em;margin:16px 0 11px;font-weight:850}h1 span{color:var(--sage)}.intro{margin:0;color:var(--muted);font-size:14px;line-height:1.55}
.progress{display:flex;gap:6px;margin:24px 0 25px}.progress i{height:4px;flex:1;border-radius:9px;background:#e5ebe1}.progress i.active{background:var(--sage)}
.screen{display:none;animation:enter .22s ease}.screen.active{display:block}@keyframes enter{from{opacity:.35;transform:translateY(7px)}to{opacity:1;transform:translateY(0)}}
.step-title{display:flex;align-items:center;gap:10px;margin-bottom:14px;font-size:17px;font-weight:850;letter-spacing:-.03em}.step-num{display:grid;place-items:center;width:28px;height:28px;border-radius:9px;background:var(--soft);color:#5d8055;font-size:11px}
.hint{font-size:12px;color:var(--muted);margin:-5px 0 15px 38px}
.services{display:grid;gap:10px}.service{width:100%;display:flex;align-items:center;gap:12px;min-height:78px;padding:14px;border:1px solid var(--line);border-radius:19px;background:white;color:var(--ink);text-align:left;cursor:pointer;box-shadow:0 3px 12px rgba(37,58,39,.025)}
.service.selected{border-color:#9cbe91;background:#f4f9f1;box-shadow:0 0 0 2px rgba(134,173,123,.12)}
.service-icon{width:42px;height:42px;flex:0 0 42px;display:grid;place-items:center;border-radius:14px;background:#f0f5ed;color:#64875b;font-size:19px}
.service-copy{min-width:0;flex:1}.service strong{display:block;font-size:14px;line-height:1.25;margin-bottom:5px}.meta{font-size:12px;color:var(--muted)}.price{font-size:13px;font-weight:800;color:#526e4d;white-space:nowrap}.radio{width:19px;height:19px;border:1.5px solid #d5dfd1;border-radius:50%;flex:0 0 19px}.selected .radio{border:6px solid var(--sage-dark)}
.wheel-card{padding:18px 14px 15px;border:1px solid var(--line);border-radius:22px;background:#fff;box-shadow:var(--shadow)}
.wheel-labels,.wheels{display:grid;grid-template-columns:1fr 1.35fr .9fr;gap:8px}.wheel-labels{padding:0 5px 9px;color:#859083;font-size:10px;font-weight:800;text-align:center;text-transform:uppercase;letter-spacing:.09em}
.wheel{position:relative;height:220px;overflow-y:auto;overscroll-behavior:contain;scroll-snap-type:y mandatory;scrollbar-width:none;border-radius:15px;background:#f8faf6;padding:88px 3px}.wheel::-webkit-scrollbar{display:none}
.wheel:before,.wheel:after{content:"";position:sticky;left:0;right:0;display:block;height:0;z-index:2;pointer-events:none}
.wheel-option{height:42px;display:flex;align-items:center;justify-content:center;scroll-snap-align:center;border-radius:11px;color:#929b90;font-size:15px;font-weight:650;white-space:nowrap;cursor:pointer}
.wheel-option.selected{background:#e8f2e3;color:#29452c;font-size:17px;font-weight:850}
.wheel-note{margin-top:12px;text-align:center;font-size:11px;color:var(--muted)}
.month-nav{display:flex;align-items:center;justify-content:space-between;margin-bottom:13px}.month-nav strong{font-size:15px;font-weight:850}.nav-arrow{width:35px;height:35px;border:1px solid var(--line);border-radius:12px;background:white;color:var(--ink);font-size:18px}
.slots{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:9px}.slot{min-height:51px;border:1px solid var(--line);border-radius:15px;background:#fff;color:var(--ink);font-size:14px;font-weight:800;cursor:pointer}.slot.selected{background:#e8f2e3;border-color:#9fbe94;color:#385d35;box-shadow:inset 0 0 0 1px #9fbe94}
.slot-period{font-size:11px;color:var(--muted);font-weight:800;letter-spacing:.08em;text-transform:uppercase;margin:16px 0 9px}
.empty{padding:19px 14px;border:1px dashed #dce5d8;border-radius:17px;color:var(--muted);font-size:13px;text-align:center;background:rgba(255,255,255,.55)}
.form-card{padding:18px;border:1px solid var(--line);border-radius:21px;background:white;box-shadow:var(--shadow)}.field-label{display:block;margin:0 0 8px 2px;font-size:11px;font-weight:800;color:#667366}.field{width:100%;height:53px;padding:0 14px;border:1px solid var(--line);border-radius:14px;background:#f9fbf7;color:var(--ink);outline:none;font-size:15px}.field:focus{border-color:#9cbd91;box-shadow:0 0 0 3px rgba(134,173,123,.14)}.field::placeholder{color:#a1aaa0}
.summary{padding:16px 17px;border-radius:19px;background:#edf5e9;border:1px solid #dcebd5;margin-top:17px}.summary-label{font-size:10px;font-weight:850;letter-spacing:.12em;color:#698663;text-transform:uppercase;margin-bottom:7px}.summary-main{font-size:14px;font-weight:800}.summary-sub{font-size:12px;color:#6e806b;margin-top:3px}
.error{min-height:18px;margin:12px 3px 0;color:#b64b42;font-size:12px}
.bottom{position:fixed;z-index:5;bottom:0;left:0;right:0;padding:13px 20px calc(13px + env(safe-area-inset-bottom));background:linear-gradient(180deg,rgba(247,250,244,0),rgba(247,250,244,.97) 20%,#f7faf4)}.bottom-inner{max-width:520px;margin:auto;display:flex;gap:9px}.primary{width:100%;min-height:56px;border:0;border-radius:18px;background:#c9e6bb;color:#203b25;font-size:15px;font-weight:850;box-shadow:0 8px 20px rgba(117,160,103,.18);cursor:pointer}.primary:disabled{opacity:.42;box-shadow:none;cursor:not-allowed}.back{width:100px;flex:0 0 100px;border:1px solid var(--line);border-radius:18px;background:white;color:var(--ink);font-weight:800}.hidden{display:none!important}
.success{min-height:65vh;display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;padding:30px 8px}.success-icon{width:76px;height:76px;border-radius:26px;background:#e4f1de;color:#5e8b55;display:grid;place-items:center;font-size:35px;margin-bottom:23px}.success h2{font-size:34px;letter-spacing:-.06em;margin:0 0 10px}.success p{color:var(--muted);font-size:14px;line-height:1.6}
@media(min-width:520px){main{padding-left:26px;padding-right:26px}}
</style></head>
<body><main>
<div class="top"><div class="brand"><span class="mark">C</span>CHEV AUTOMATION</div><div class="secure">Безопасная запись</div></div>
<div class="eyebrow">Запись онлайн</div><h1 id="hero">Выберите<br><span>свою услугу.</span></h1><p class="intro" id="intro">Несколько простых шагов — и встреча запланирована.</p>
<div class="progress" id="progress"><i class="active"></i><i></i><i></i><i></i></div>
<div id="booking">
<section class="screen active" data-step="0"><div class="step-title"><span class="step-num">01</span>Что вас интересует?</div><p class="hint">Выберите подходящую услугу</p><div id="services" class="services"><div class="empty">Загружаем услуги…</div></div></section>
<section class="screen" data-step="1"><div class="step-title"><span class="step-num">02</span>Выберите дату</div><p class="hint">Прокручивайте день, месяц и год</p><div class="wheel-card"><div class="wheel-labels"><span>День</span><span>Месяц</span><span>Год</span></div><div class="wheels"><div class="wheel" id="dayWheel"></div><div class="wheel" id="monthWheel"></div><div class="wheel" id="yearWheel"></div></div><div class="wheel-note" id="dateNote">Выберите доступную дату</div></div></section>
<section class="screen" data-step="2"><div class="step-title"><span class="step-num">03</span>Удобное время</div><p class="hint" id="chosenDate"></p><div id="slots"><div class="empty">Загружаем свободное время…</div></div></section>
<section class="screen" data-step="3"><div class="step-title"><span class="step-num">04</span>Как вас зовут?</div><p class="hint">Оставьте имя — подтверждение придёт в Telegram</p><div class="form-card"><label class="field-label" for="name">Ваше имя</label><input id="name" class="field" placeholder="Например, Алексей" maxlength="80" autocomplete="name"></div><div id="summary" class="summary"></div></section>
<div id="error" class="error" role="alert"></div>
</div>
<section id="success" class="success hidden"><div class="success-icon">✓</div><h2>Вы записаны!</h2><p>Детали записи отправлены вам в Telegram.</p><div id="successSummary" class="summary" style="width:100%;text-align:left"></div><button class="primary" onclick="tg?.close()">Вернуться в Telegram</button></section>
</main>
<div class="bottom" id="bottom"><div class="bottom-inner"><button id="back" class="back hidden">← Назад</button><button id="next" class="primary" disabled>Продолжить →</button></div></div>
<script>
const tg=window.Telegram?.WebApp;tg?.ready();tg?.expand();tg?.setHeaderColor?.('#f7faf4');tg?.setBackgroundColor?.('#f7faf4');
const slug=location.pathname.split('/').pop(),initData=tg?.initData||'';const $=id=>document.getElementById(id);
let business=null,services=[],service=null,availableDates=[],day=null,slot=null,step=0,days=[],months=[],years=[],wheelBusy=false;
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
async function api(path,body){const url=body?path:path+(path.includes('?')?'&':'?')+'init_data='+encodeURIComponent(initData);const r=await fetch(url,{method:body?'POST':'GET',headers:{'Content-Type':'application/json'},body:body?JSON.stringify({...body,init_data:initData}):undefined});let d={};try{d=await r.json()}catch(e){}if(!r.ok)throw Error(d.detail||'Не удалось выполнить запрос');return d;}
function dateLabel(v){return new Date(v+'T12:00:00').toLocaleDateString('ru-RU',{weekday:'long',day:'numeric',month:'long',year:'numeric'});}
function haptic(){try{tg?.HapticFeedback?.selectionChanged()}catch(e){}}
function showError(e){$('error').textContent=e.message||'Произошла ошибка. Попробуйте ещё раз.';}
function renderStep(){
 document.querySelectorAll('.screen').forEach(el=>el.classList.toggle('active',Number(el.dataset.step)===step));
 [...$('progress').children].forEach((el,i)=>el.classList.toggle('active',i<=step));
 $('back').classList.toggle('hidden',step===0);
 $('next').textContent=step===3?'Подтвердить запись ✓':'Продолжить →';
 $('error').textContent='';
 if(step===3)renderSummary();
 updateNext();
 window.scrollTo({top:0,behavior:'smooth'});
}
function updateNext(){
 const valid=step===0?!!service:step===1?!!day:step===2?!!slot:$('name').value.trim().length>=2;
 $('next').disabled=!valid;
}
function renderSummary(){
 $('summary').innerHTML='<div class="summary-label">Ваша запись</div><div class="summary-main">'+esc(service.name)+'</div><div class="summary-sub">'+esc(dateLabel(day))+' · '+esc(slot)+'</div>';
}
function setStep(n){step=Math.max(0,Math.min(3,n));renderStep();haptic();}
function monthName(y,m){return new Date(y,m-1,1).toLocaleDateString('ru-RU',{month:'long'});}
function dateFromParts(y,m,d){return y+'-'+String(m).padStart(2,'0')+'-'+String(d).padStart(2,'0');}
function populateWheel(id,items,selected,formatter,onPick){
 const el=$(id);el.innerHTML='';
 items.forEach(item=>{const b=document.createElement('div');b.className='wheel-option'+(item.value===selected?' selected':'');b.dataset.value=item.value;b.textContent=formatter(item);b.onclick=()=>{onPick(item.value);};el.append(b);});
 const active=el.querySelector('.selected');if(active)el.scrollTop=active.offsetTop-el.offsetTop-(el.clientHeight-active.clientHeight)/2;
 el.onscroll=()=>{if(wheelBusy)return;clearTimeout(el._timer);el._timer=setTimeout(()=>{const center=el.getBoundingClientRect().top+el.clientHeight/2;let best=null,dist=Infinity;el.querySelectorAll('.wheel-option').forEach(x=>{const r=x.getBoundingClientRect(),d=Math.abs(r.top+r.height/2-center);if(d<dist){dist=d;best=x;}});if(best&&best.dataset.value!==String(selected))onPick(best.dataset.value,false);},90);};
}
function syncWheelSelection(id,value){$(id).querySelectorAll('.wheel-option').forEach(x=>x.classList.toggle('selected',x.dataset.value===String(value)));}
function buildDateWheel(){
 const parsed=availableDates.map(v=>({v,d:new Date(v+'T12:00:00')}));if(!parsed.length){$('dateNote').textContent='Нет доступных дат в расписании';return;}
 const dateSet=new Set(availableDates);
 let current=day||availableDates[0],parts=current.split('-').map(Number),yy=parts[0],mm=parts[1],dd=parts[2];
 years=[...new Set(parsed.map(x=>x.d.getFullYear()))].sort((a,b)=>a-b);
 function validFor(y,m){return parsed.filter(x=>x.d.getFullYear()===Number(y)&&x.d.getMonth()+1===Number(m)).map(x=>x.d.getDate()).sort((a,b)=>a-b);}
 function updateNote(){day=dateFromParts(yy,mm,dd);$('dateNote').textContent=dateLabel(day);$('next').disabled=false;}
 function pickYear(v,scroll=true){yy=Number(v);let validMonths=[...new Set(parsed.filter(x=>x.d.getFullYear()===yy).map(x=>x.d.getMonth()+1))].sort((a,b)=>a-b);if(!validMonths.includes(mm))mm=validMonths[0];let valid=validFor(yy,mm);if(!valid.includes(dd))dd=valid[0];wheelBusy=true;populateWheel('monthWheel',validMonths.map(v=>({value:v})),mm,x=>monthName(yy,x.value),pickMonth);populateWheel('dayWheel',valid.map(v=>({value:v})),dd,x=>String(x.value),pickDay);populateWheel('yearWheel',years.map(v=>({value:v})),yy,x=>String(x.value),pickYear);wheelBusy=false;updateNote();}
 function pickMonth(v){mm=Number(v);let valid=validFor(yy,mm);if(!valid.includes(dd))dd=valid[0];wheelBusy=true;populateWheel('dayWheel',valid.map(v=>({value:v})),dd,x=>String(x.value),pickDay);syncWheelSelection('monthWheel',mm);wheelBusy=false;updateNote();}
 function pickDay(v){dd=Number(v);syncWheelSelection('dayWheel',dd);updateNote();}
 wheelBusy=true;populateWheel('yearWheel',years.map(v=>({value:v})),yy,x=>String(x.value),pickYear);populateWheel('monthWheel',[...new Set(parsed.filter(x=>x.d.getFullYear()===yy).map(x=>x.d.getMonth()+1))].map(v=>({value:v})),mm,x=>monthName(yy,x.value),pickMonth);populateWheel('dayWheel',validFor(yy,mm).map(v=>({value:v})),dd,x=>String(x.value),pickDay);wheelBusy=false;updateNote();
}
async function loadDates(){
 $('dateNote').textContent='Загружаем доступные даты…';
 const d=await api('/api/miniapp/'+slug+'/dates?service_id='+encodeURIComponent(service.id));availableDates=d.dates||[];day=null;buildDateWheel();
 if(!availableDates.length)throw Error('Для этой услуги пока нет доступных дат.');
}
function renderSlots(slots){
 $('slots').innerHTML='';
 if(!slots.length){$('slots').innerHTML='<div class="empty">На эту дату свободного времени нет. Вернитесь назад и выберите другой день.</div>';return;}
 const groups=[['Утро',slots.filter(x=>Number(x.slice(0,2))<12)],['День',slots.filter(x=>Number(x.slice(0,2))>=12&&Number(x.slice(0,2))<17)],['Вечер',slots.filter(x=>Number(x.slice(0,2))>=17)]];
 groups.forEach(([label,items])=>{if(!items.length)return;const h=document.createElement('div');h.className='slot-period';h.textContent=label;$('slots').append(h);const grid=document.createElement('div');grid.className='slots';items.forEach(t=>{const b=document.createElement('button');b.className='slot'+(slot===t?' selected':'');b.textContent=t;b.onclick=()=>{slot=t;haptic();document.querySelectorAll('.slot').forEach(x=>x.classList.remove('selected'));b.classList.add('selected');updateNext();};grid.append(b);});$('slots').append(grid);});
}
async function loadSlots(){slot=null;$('chosenDate').textContent=dateLabel(day);$('slots').innerHTML='<div class="empty">Ищем свободные интервалы…</div>';const d=await api('/api/miniapp/'+slug+'/slots',{service_id:service.id,date:day});renderSlots(d.slots||[]);updateNext();}
async function boot(){
 try{const d=await api('/api/miniapp/'+slug);business=d.business;services=d.services||[];const sc=business.scenario_type;$('intro').textContent=sc==='blogger_expert'?'Выберите формат консультации и удобное время.':sc==='specialist'?'Выберите процедуру и удобное время.':'Выберите услугу и удобное время.';
 $('services').innerHTML='';if(!services.length){$('services').innerHTML='<div class="empty">Сейчас нет доступных услуг.</div>';return;}
 services.forEach((s,i)=>{const b=document.createElement('button');b.className='service';const icons=['✳','◈','✦','○'];b.innerHTML='<span class="service-icon">'+icons[i%4]+'</span><span class="service-copy"><strong>'+esc(s.name)+'</strong><span class="meta">'+Number(s.duration_minutes)+' минут</span></span>'+(s.price?'<span class="price">'+esc(s.price)+'</span>':'')+'<span class="radio"></span>';b.onclick=async()=>{service=s;document.querySelectorAll('.service').forEach(x=>x.classList.remove('selected'));b.classList.add('selected');haptic();try{await loadDates();setStep(1);}catch(e){showError(e);$('next').disabled=false;}};$('services').append(b);});
 }catch(e){$('booking').innerHTML='<div class="empty">'+esc(e.message)+'</div>';$('bottom').classList.add('hidden');}
}
$('back').onclick=()=>setStep(step-1);
$('next').onclick=async()=>{
 try{
 $('next').disabled=true;$('error').textContent='';
 if(step===0){await loadDates();setStep(1);return;}
 if(step===1){if(!day)throw Error('Выберите доступную дату.');await loadSlots();setStep(2);return;}
 if(step===2){if(!slot)throw Error('Выберите свободное время.');setStep(3);return;}
 const name=$('name').value.trim();if(name.length<2)throw Error('Введите имя — не менее двух символов.');
 $('next').textContent='Сохраняем запись…';
 await api('/api/miniapp/'+slug+'/book',{service_id:service.id,date:day,time:slot,name});
 $('booking').classList.add('hidden');$('bottom').classList.add('hidden');$('successSummary').innerHTML='<div class="summary-label">Подтверждение</div><div class="summary-main">'+esc(service.name)+'</div><div class="summary-sub">'+esc(dateLabel(day))+' · '+esc(slot)+'</div><div class="summary-sub">'+esc(name)+'</div>';$('success').classList.remove('hidden');try{tg?.HapticFeedback?.notificationOccurred('success')}catch(e){}
 }catch(e){showError(e);$('next').disabled=false;try{tg?.HapticFeedback?.notificationOccurred('error')}catch(x){}}
 finally{if(step===3&&!$('success').classList.contains('hidden'))$('next').textContent='Подтвердить запись ✓';else if(step!==3)$('next').textContent='Продолжить →';updateNext();}
};
$('name').addEventListener('input',updateNext);boot();
</script></body></html>"""


async def miniapp_business(slug: str):
    business = await get_business_by_slug(slug)
    if not business:
        raise HTTPException(status_code=404, detail="Страница записи не найдена.")
    return business


@app.get("/app/{slug}", response_class=HTMLResponse)
async def miniapp_page(slug: str):
    await miniapp_business(slug)
    return HTMLResponse(MINI_APP_HTML)


@app.get("/api/miniapp/{slug}")
async def miniapp_config(slug: str, request: Request):
    verify_webapp_init_data(request.query_params.get("init_data", ""))
    business = await miniapp_business(slug)
    services = await get_services(business["id"])
    return {
        "business": {key: business.get(key) for key in ("name", "scenario_type", "currency", "timezone", "open_days", "days_ahead")},
        "services": [{**item, "price": format_price(item.get("price"), business.get("currency")) if item.get("price") else ""} for item in services],
    }


@app.get("/api/miniapp/{slug}/dates")
async def miniapp_dates(slug: str, service_id: str, request: Request):
    verify_webapp_init_data(request.query_params.get("init_data", ""))
    business = await miniapp_business(slug)
    service = await db_get("services", {"select": "id", "id": f"eq.{service_id}", "business_id": f"eq.{business['id']}", "is_active": "eq.true", "limit": "1"})
    if not service:
        raise HTTPException(status_code=404, detail="Услуга не найдена.")
    timezone = ZoneInfo(business.get("timezone") or DEFAULT_TIMEZONE)
    today = datetime.now(timezone).date()
    horizon = max(1, min(int(business.get("days_ahead") or 21), 60))
    dates = [(today + timedelta(days=i)).isoformat() for i in range(horizon) if (today + timedelta(days=i)).weekday() in set(business.get("open_days") or [])]
    return {"dates": dates}


@app.post("/api/miniapp/{slug}/slots")
async def miniapp_slots(slug: str, request: Request):
    body = await request.json()
    user = verify_webapp_init_data(body.get("init_data", ""))
    business = await miniapp_business(slug)
    service_id = str(body.get("service_id", ""))
    day_raw = str(body.get("date", ""))
    try:
        day = date.fromisoformat(day_raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="Некорректная дата.")
    services = await db_get("services", {"select": "id,duration_minutes", "id": f"eq.{service_id}", "business_id": f"eq.{business['id']}", "is_active": "eq.true", "limit": "1"})
    if not services:
        raise HTTPException(status_code=404, detail="Услуга не найдена.")
    timezone = ZoneInfo(business.get("timezone") or DEFAULT_TIMEZONE)
    now_local = datetime.now(timezone)
    if day < now_local.date() or day.weekday() not in set(business.get("open_days") or []):
        raise HTTPException(status_code=400, detail="Эта дата недоступна.")
    existing = await db_get("bookings", {"select": "booking_time,duration_minutes", "business_id": f"eq.{business['id']}", "booking_date": f"eq.{day.isoformat()}", "status": "in.(pending,confirmed)"})
    opening, closing = parse_tg_time(business["open_time"]), parse_tg_time(business["close_time"])
    duration = int(services[0]["duration_minutes"])
    interval = max(5, int(business.get("slot_interval_minutes") or 30))
    cursor, close_dt = datetime.combine(day, opening), datetime.combine(day, closing)
    slots = []
    while cursor + timedelta(minutes=duration) <= close_dt:
        end_dt = cursor + timedelta(minutes=duration)
        conflict = day == now_local.date() and cursor <= now_local.replace(tzinfo=None)
        for booked in existing:
            start = datetime.combine(day, parse_tg_time(booked["booking_time"]))
            if cursor < start + timedelta(minutes=int(booked["duration_minutes"])) and end_dt > start:
                conflict = True
                break
        if not conflict:
            slots.append(cursor.strftime("%H:%M"))
        cursor += timedelta(minutes=interval)
    return {"slots": slots}


@app.post("/api/miniapp/{slug}/book")
async def miniapp_book(slug: str, request: Request):
    body = await request.json()
    user = verify_webapp_init_data(body.get("init_data", ""))
    business = await miniapp_business(slug)
    service_id = str(body.get("service_id", ""))
    services = await db_get("services", {"select": "id,name,duration_minutes,price", "id": f"eq.{service_id}", "business_id": f"eq.{business['id']}", "is_active": "eq.true", "limit": "1"})
    if not services:
        raise HTTPException(status_code=404, detail="Услуга не найдена.")
    name = str(body.get("name", "")).strip()
    if not 2 <= len(name) <= 80:
        raise HTTPException(status_code=400, detail="Введите имя длиной от 2 до 80 символов.")
    day = str(body.get("date", ""))
    selected_time = str(body.get("time", ""))
    try:
        selected_day = date.fromisoformat(day)
    except ValueError:
        raise HTTPException(status_code=400, detail="Некорректная дата.")
    if not re.fullmatch(r"\d{2}:\d{2}", selected_time):
        raise HTTPException(status_code=400, detail="Некорректное время.")
    service = services[0]
    timezone = ZoneInfo(business.get("timezone") or DEFAULT_TIMEZONE)
    now_local = datetime.now(timezone)
    if selected_day < now_local.date() or selected_day.weekday() not in set(business.get("open_days") or []):
        raise HTTPException(status_code=400, detail="Выбранная дата недоступна.")
    # Re-check availability immediately before insert; the database exclusion constraint remains authoritative.
    slots_response = await miniapp_slots_internal(business, service, selected_day)
    if selected_time not in slots_response:
        raise HTTPException(status_code=409, detail="Это время уже заняли. Выберите другой слот.")
    booking = {"business_id": business["id"], "service_id": service["id"], "service_name": service["name"], "service_price": service.get("price") or "", "customer_chat_id": user["id"], "customer_name": name, "customer_phone": "", "booking_date": day, "booking_time": selected_time, "duration_minutes": int(service["duration_minutes"]), "status": "confirmed"}
    try:
        created = await db_post("bookings", booking)
    except DatabaseError as exc:
        if exc.status_code in {409, 422}:
            raise HTTPException(status_code=409, detail="Это время только что заняли. Выберите другое.")
        raise
    price = format_price(service.get("price"), business.get("currency")) if service.get("price") else ""
    if business.get("owner_chat_id"):
        try:
            await send_message(int(business["owner_chat_id"]), f"🔔 <b>Новая запись</b>\n\nБизнес: {esc(business['name'])}\nУслуга: {esc(service['name'])}\nДата и время: <b>{esc(day)} в {esc(selected_time)}</b>\nКлиент: {esc(name)}" + (f"\nСтоимость: {esc(price)}" if price else ""))
        except Exception:
            log.exception("Could not notify business owner from Mini App")
    try:
        await telegram_call("sendMessage", {"chat_id": user["id"], "text": f"✅ Вы записаны в {business['name']}: {service['name']}, {day} в {selected_time}."})
    except Exception:
        log.exception("Could not send Mini App confirmation")
    return {"ok": True}


async def miniapp_slots_internal(business: dict, service: dict, day: date) -> list[str]:
    timezone = ZoneInfo(business.get("timezone") or DEFAULT_TIMEZONE)
    now_local = datetime.now(timezone)
    existing = await db_get("bookings", {"select": "booking_time,duration_minutes", "business_id": f"eq.{business['id']}", "booking_date": f"eq.{day.isoformat()}", "status": "in.(pending,confirmed)"})
    opening, closing = parse_tg_time(business["open_time"]), parse_tg_time(business["close_time"])
    duration, interval = int(service["duration_minutes"]), max(5, int(business.get("slot_interval_minutes") or 30))
    cursor, close_dt = datetime.combine(day, opening), datetime.combine(day, closing)
    slots = []
    while cursor + timedelta(minutes=duration) <= close_dt:
        end_dt = cursor + timedelta(minutes=duration)
        conflict = day == now_local.date() and cursor <= now_local.replace(tzinfo=None)
        for booked in existing:
            start = datetime.combine(day, parse_tg_time(booked["booking_time"]))
            if cursor < start + timedelta(minutes=int(booked["duration_minutes"])) and end_dt > start:
                conflict = True
                break
        if not conflict:
            slots.append(cursor.strftime("%H:%M"))
        cursor += timedelta(minutes=interval)
    return slots





@app.get("/")
async def root():
    return {"service": "CHEV AUTOMATION Booking Bot", "status": "ok"}


@app.get("/healthz")
async def healthz():
    return {
        "status": "ok",
        "database_configured": bool(SUPABASE_URL and SUPABASE_API_KEY and CHEV_DB_API_KEY),
        "telegram_configured": bool(BOT_TOKEN),
        "webhook_configured": bool(BOT_TOKEN and PUBLIC_BASE_URL and WEBHOOK_SECRET),
            }


@app.post("/telegram/webhook")
async def telegram_webhook(request: Request):
    if not BOT_TOKEN:
        raise HTTPException(status_code=503, detail="Telegram bot is not configured")
    if WEBHOOK_SECRET and request.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Invalid webhook secret")
    update = await request.json()
    await handle_update(update)
    return {"ok": True}
