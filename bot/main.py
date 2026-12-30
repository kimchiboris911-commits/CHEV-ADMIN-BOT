import html
import logging
import os
import re
import secrets
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from fastapi import FastAPI, HTTPException, Request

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


def parse_services(raw: str) -> list[dict]:
    services = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [part.strip() for part in line.split("|", 2)]
        if len(parts) < 2:
            raise ValueError("Каждая услуга должна быть в формате: Название | минуты | цена")
        name = parts[0]
        try:
            duration = int(parts[1])
        except ValueError as exc:
            raise ValueError(f"Не понял длительность услуги «{name}». Укажи число минут.") from exc
        if not name or not 5 <= duration <= 480:
            raise ValueError("Название обязательно, а длительность должна быть от 5 до 480 минут.")
        price = parts[2] if len(parts) == 3 else ""
        services.append(
            {
                "name": name[:100],
                "duration_minutes": duration,
                "price": price[:40],
                "is_active": True,
                "sort_order": len(services),
            }
        )
    if not services:
        raise ValueError("Добавь хотя бы одну услугу.")
    if len(services) > 30:
        raise ValueError("За один раз можно добавить не более 30 услуг.")
    return services


def parse_hours(raw: str) -> tuple[str, str]:
    match = re.fullmatch(r"\s*(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})\s*", raw)
    if not match:
        raise ValueError("Формат времени: 09:00-18:00.")
    try:
        opening = datetime.strptime(match.group(1), "%H:%M").time()
        closing = datetime.strptime(match.group(2), "%H:%M").time()
    except ValueError as exc:
        raise ValueError("Время должно быть в формате 00:00–23:59.") from exc
    if opening >= closing:
        raise ValueError("Время закрытия должно быть позже времени открытия.")
    return opening.strftime("%H:%M"), closing.strftime("%H:%M")


def parse_days(raw: str) -> list[int]:
    value = raw.strip().lower().replace("ё", "е")
    if value in {"каждый день", "ежедневно", "все дни", "7/7"}:
        return [0, 1, 2, 3, 4, 5, 6]
    if value in {"будни", "по будням", "пн-пт", "пн–пт"}:
        return [0, 1, 2, 3, 4]
    names = {
        "пн": 0, "понедельник": 0,
        "вт": 1, "вторник": 1,
        "ср": 2, "среда": 2,
        "чт": 3, "четверг": 3,
        "пт": 4, "пятница": 4,
        "сб": 5, "суббота": 5,
        "вс": 6, "воскресенье": 6,
    }
    tokens = [token.strip() for token in re.split(r"[,;\s]+", value) if token.strip()]
    days = set()
    for token in tokens:
        if token in names:
            days.add(names[token])
        elif token.isdigit() and 1 <= int(token) <= 7:
            days.add(int(token) - 1)
        else:
            raise ValueError("Укажи дни цифрами 1–7 или сокращениями пн, вт, ср, чт, пт, сб, вс.")
    if not days:
        raise ValueError("Нужно выбрать хотя бы один рабочий день.")
    return sorted(days)


def parse_phone(raw: str) -> str | None:
    value = re.sub(r"[^\d+]", "", raw or "")
    digits = re.sub(r"\D", "", value)
    if 7 <= len(digits) <= 15:
        return value[:25]
    return None


def parse_tg_time(raw: str) -> time:
    return datetime.strptime(str(raw)[:5], "%H:%M").time()


def date_label(day: date) -> str:
    weekdays = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    return f"{weekdays[day.weekday()]}, {day.strftime('%d.%m')}"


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
    services = await get_services(business["id"])
    if not services:
        await send_message(chat_id, "У этого бизнеса пока нет доступных услуг.")
        return
    rows = []
    for service in services:
        label = f"{service['name']} · {service['duration_minutes']} мин"
        if service.get("price"):
            label += f" · {service['price']}"
        rows.append([button(label[:60], f"s|{service['id']}")])
    await save_session(
        user_id,
        chat_id,
        "booking_service",
        {"business_id": business["id"], "business_name": business["name"]},
    )
    await send_message(
        chat_id,
        f"Здравствуйте! Это онлайн-запись в <b>{esc(business['name'])}</b>.\n\nВыберите услугу:",
        inline_keyboard(rows),
    )


async def connect_owner(chat_id: int, user_id: int, token: str):
    rows = await db_get(
        "businesses",
        {
            "select": "id,name",
            "owner_connect_token": f"eq.{token}",
            "is_active": "eq.true",
            "limit": "1",
        },
    )
    if not rows:
        await send_message(chat_id, "Ссылка подключения уже использована или недействительна.")
        return
    business = rows[0]
    await db_patch(
        "businesses",
        {"id": f"eq.{business['id']}"},
        {
            "owner_chat_id": user_id,
            "owner_connect_token": None,
            "owner_connected_at": datetime.utcnow().isoformat() + "Z",
        },
    )
    await send_message(
        chat_id,
        f"Готово! Уведомления о новых записях для <b>{esc(business['name'])}</b> будут приходить сюда.\n\nКоманда /bookings покажет ближайшие записи.",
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
        {"select": "id,name,owner_chat_id,timezone", "id": f"eq.{data['business_id']}", "limit": "1"},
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
        "customer_phone": phone,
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
    price = f"\nСтоимость: {esc(service['price'])}" if service.get("price") else ""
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
                f"Услуга: {esc(service['name'])}\n"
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
        "slot_interval_minutes": 30,
        "days_ahead": 21,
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

    base = f"https://t.me/{bot_username}"
    booking_url = f"{base}?start=b_{slug}"
    owner_url = f"{base}?start=o_{owner_token}"
    days = ", ".join(["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"][i] for i in data["open_days"])
    service_lines = [
        f"• {esc(item['name'])} — {item['duration_minutes']} мин"
        + (f", {esc(item['price'])}" if item.get("price") else "")
        for item in data["services"]
    ]
    await send_message(
        chat_id,
        f"✅ <b>Профиль бизнеса создан!</b>\n\n"
        f"<b>{esc(data['business_name'])}</b>\n"
        f"Рабочее время: {esc(data['open_time'])}–{esc(data['close_time'])}\n"
        f"Дни: {esc(days)}\n"
        f"Часовой пояс: <code>{esc(data['timezone'])}</code>\n\n"
        f"<b>Услуги:</b>\n" + "\n".join(service_lines) + "\n\n"
        f"<b>Ссылка для клиентов:</b>\n{booking_url}\n\n"
        f"<b>Ссылка владельца для подключения уведомлений:</b>\n{owner_url}\n\n"
        "Отправьте владельцу вторую ссылку, чтобы он подключил уведомления. Первую ссылку разместите в профиле или отправляйте клиентам.",
    )


async def start_admin_wizard(chat_id: int, user_id: int):
    await save_session(user_id, chat_id, "admin_name", {})
    await send_message(
        chat_id,
        "Создаём профиль нового бизнеса.\n\n"
        "1/5. Напишите название бизнеса или имя специалиста.\n\n"
        "Отмена: /cancel",
    )


async def handle_admin_step(message: dict, session: dict):
    chat_id = message["chat"]["id"]
    user_id = message["from"]["id"]
    text = (message.get("text") or "").strip()
    state = session["state"]
    data = dict(session.get("data") or {})

    if state == "admin_name":
        if len(text) < 2 or len(text) > 100:
            await send_message(chat_id, "Название должно быть от 2 до 100 символов. Попробуйте ещё раз.")
            return
        data["business_name"] = text
        await save_session(user_id, chat_id, "admin_services", data)
        await send_message(
            chat_id,
            "2/5. Отправьте услуги — каждая с новой строки в формате:\n\n"
            "<code>Название | минуты | цена</code>\n\n"
            "Например:\n"
            "<code>Консультация | 60 | 50 €\n"
            "Повторная консультация | 30 | 25 €</code>\n\n"
            "Цену можно оставить пустой: <code>Название | 30</code>.",
        )
        return

    if state == "admin_services":
        try:
            data["services"] = parse_services(text)
        except ValueError as exc:
            await send_message(chat_id, esc(str(exc)))
            return
        await save_session(user_id, chat_id, "admin_hours", data)
        await send_message(chat_id, "3/5. Укажите рабочее время, например: <code>09:00-18:00</code>.")
        return

    if state == "admin_hours":
        try:
            data["open_time"], data["close_time"] = parse_hours(text)
        except ValueError as exc:
            await send_message(chat_id, esc(str(exc)))
            return
        await save_session(user_id, chat_id, "admin_days", data)
        await send_message(
            chat_id,
            "4/5. Укажите рабочие дни цифрами (1 — Пн, 7 — Вс) или сокращениями.\n\n"
            "Примеры: <code>1,2,3,4,5</code>, <code>пн,вт,ср,чт,пт,сб</code>, <code>каждый день</code>.",
        )
        return

    if state == "admin_days":
        try:
            data["open_days"] = parse_days(text)
        except ValueError as exc:
            await send_message(chat_id, esc(str(exc)))
            return
        await save_session(user_id, chat_id, "admin_timezone", data)
        await send_message(
            chat_id,
            "5/5. Укажите часовой пояс бизнеса из базы IANA, например <code>Europe/Amsterdam</code>.\n\n"
            f"По умолчанию: <code>{esc(DEFAULT_TIMEZONE)}</code>. Отправьте /skip, чтобы оставить его.",
        )
        return

    if state == "admin_timezone":
        timezone = DEFAULT_TIMEZONE if text.lower() == "/skip" else text
        try:
            ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError):
            await send_message(chat_id, "Не распознал часовой пояс. Пример: <code>Europe/Amsterdam</code> или /skip.")
            return
        data["timezone"] = timezone
        await send_message(chat_id, "Создаю профиль и ссылки…")
        await create_business_from_session(chat_id, user_id, data)
        await clear_session(user_id)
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
            "select": "name,slug,timezone,owner_chat_id,is_active,created_at",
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
        lines.append(f"• <b>{esc(row['name'])}</b> — <code>{esc(row['slug'])}</code>\n  {esc(status)}")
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

    text = (message.get("text") or "").strip()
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
            "Команда администратора для создания профиля: /create.\n"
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
            await connect_owner(chat_id, user_id, payload[2:])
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
