import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import parse_qsl

import aiosqlite
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import (
    Message, WebAppInfo, InlineKeyboardMarkup, InlineKeyboardButton,
    LabeledPrice, PreCheckoutQuery
)
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
import uvicorn

load_dotenv()
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("gift-scanner")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()
DATA_MODE = os.getenv("DATA_MODE", "demo").lower()
DB_PATH = os.getenv("DB_PATH", "gift_scanner.sqlite3")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()}
SCAN_INTERVAL = int(os.getenv("SCAN_INTERVAL_SECONDS", "300"))
MAX_BASE_GIFTS = int(os.getenv("MAX_BASE_GIFTS", "20"))
MAX_PAGES = int(os.getenv("MAX_PAGES_PER_COLLECTION", "2"))
FREE_MAX_FILTERS = int(os.getenv("FREE_MAX_FILTERS", "2"))
ENABLE_STARS_PAYMENTS = os.getenv("ENABLE_STARS_PAYMENTS", "false").lower() == "true"
PRO_PRICE_STARS = int(os.getenv("PRO_PRICE_STARS", "100"))
PRO_DAYS = int(os.getenv("PRO_DAYS", "30"))
ALLOW_DEV_AUTH = os.getenv("ALLOW_DEV_AUTH", "false").lower() == "true"
DEV_USER_ID = int(os.getenv("DEV_USER_ID", "0"))
STATIC_DIR = Path(__file__).parent / "static"

bot = Bot(BOT_TOKEN) if BOT_TOKEN else None
dp = Dispatcher()
api = FastAPI(title="GRAM NFT Gift Scanner", version="1.0.0")

GIFT_CACHE = []
LAST_SCAN = None
SCAN_ERROR = None
provider = None


def utc_now():
    return datetime.now(timezone.utc)


def to_iso(dt):
    return dt.astimezone(timezone.utc).isoformat()


def decimal_or_none(value):
    try:
        if value is None or value == "":
            return None
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            pro_until TEXT
        );
        CREATE TABLE IF NOT EXISTS filters (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            collection TEXT DEFAULT '',
            max_price_ton REAL,
            min_discount REAL DEFAULT 0,
            min_rarity REAL,
            max_rarity REAL,
            model TEXT DEFAULT '',
            backdrop TEXT DEFAULT '',
            symbol TEXT DEFAULT '',
            number_min INTEGER,
            number_max INTEGER,
            enabled INTEGER DEFAULT 1,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS favorites (
            user_id INTEGER NOT NULL,
            gift_slug TEXT NOT NULL,
            PRIMARY KEY (user_id, gift_slug)
        );
        CREATE TABLE IF NOT EXISTS alert_state (
            filter_id INTEGER NOT NULL,
            gift_slug TEXT NOT NULL,
            last_price_ton REAL NOT NULL,
            PRIMARY KEY (filter_id, gift_slug)
        );
        CREATE TABLE IF NOT EXISTS payments (
            charge_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            amount INTEGER NOT NULL,
            currency TEXT NOT NULL,
            paid_at TEXT NOT NULL
        );
        """)
        await db.commit()


def verify_telegram_init_data(init_data: str):
    if not BOT_TOKEN:
        raise HTTPException(503, "BOT_TOKEN is not configured")
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = pairs.pop("hash", None)
        if not received_hash:
            raise ValueError("Missing hash")
        auth_date = int(pairs.get("auth_date", "0"))
        if time.time() - auth_date > 86400 or auth_date > time.time() + 60:
            raise ValueError("Expired initData")
        check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret_key = hmac.new(
            b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256
        ).digest()
        calculated = hmac.new(
            secret_key, check_string.encode(), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(calculated, received_hash):
            raise ValueError("Invalid signature")
        user = json.loads(pairs["user"])
        return {
            "user_id": int(user["id"]),
            "username": user.get("username", "")
        }
    except Exception as exc:
        raise HTTPException(401, f"Telegram authorization failed: {exc}")


async def upsert_user(user):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO users(user_id, username)
            VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET username=excluded.username
        """, (user["user_id"], user.get("username", "")))
        await db.commit()


async def get_current_user(init_data: str | None, dev_user_id: str | None):
    if init_data:
        return verify_telegram_init_data(init_data)
    if ALLOW_DEV_AUTH and dev_user_id and dev_user_id.isdigit():
        return {"user_id": int(dev_user_id), "username": "local-dev"}
    raise HTTPException(401, "Open this app from Telegram to authorize")


async def user_is_pro(user_id):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT pro_until FROM users WHERE user_id=?", (user_id,))
        row = await cur.fetchone()
    if not row or not row[0]:
        return False
    try:
        return datetime.fromisoformat(row[0]) > utc_now()
    except ValueError:
        return False


async def user_is_pro(user_id):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT pro_until FROM users WHERE user_id=?", (user_id,))
        row = await cur.fetchone()
    if not row or not row[0]:
        return False
    try:
        return datetime.fromisoformat(row[0]) > utc_now()
    except ValueError:
        return False


def demo_gifts():
    # Clearly labelled examples; not live marketplace offers.
    rows = [
        ("demo-001", "Plush Pepe", "Plush Pepe", "Frog", "Mint", 3.20, 4.00, 92.0, 1201),
        ("demo-002", "Plush Pepe", "Plush Pepe", "Frog", "Blue", 3.45, 4.00, 88.0, 1320),
        ("demo-003", "Durov's Cap", "Durov's Cap", "Classic", "Gold", 5.10, 6.00, 95.0, 410),
        ("demo-004", "Magic Potion", "Magic Potion", "Purple", "Violet", 1.80, 2.50, 76.0, 809),
        ("demo-005", "Signet Ring", "Signet Ring", "Silver", "Grey", 2.00, 2.40, 81.0, 920),
        ("demo-006", "Vintage Cigar", "Vintage Cigar", "Classic", "Brown", 6.70, 8.00, 97.0, 188),
    ]
    return [{
        "slug": x[0], "collection": x[1], "model": x[2],
        "symbol": x[3], "backdrop": x[4], "price_ton": x[5],
        "floor_ton": x[6], "rarity": x[7], "number": x[8],
        "url": "https://t.me/nft/" + x[0], "demo": True
    } for x in rows]


class DemoProvider:
    async def start(self):
        return

    async def get_gifts(self):
        return demo_gifts()


class TelegramProvider:
    """Read-only MTProto scanner. Telegram resale listing methods are user-only."""
    def __init__(self):
        from telethon import TelegramClient, functions
        self.functions = functions
        api_id = os.getenv("API_ID", "")
        api_hash = os.getenv("API_HASH", "")
        if not api_id or not api_hash:
            raise RuntimeError("Set API_ID and API_HASH for DATA_MODE=telegram")
        self.client = TelegramClient(
            os.getenv("TELETHON_SESSION", "telegram_user_session"),
            int(api_id), api_hash
        )

    async def start(self):
        # First login may ask for the account phone/code in the server terminal.
        await self.client.start()

    @staticmethod
    def ton_amount(gift):
        amounts = getattr(gift, "resell_amount", None) or []
        for amount in amounts:
            cls = type(amount).__name__.lower()
            if "ton" in cls:
                nano = getattr(amount, "amount", None)
                if nano is not None:
                    return float(Decimal(int(nano)) / Decimal(1_000_000_000))
        return None

    @staticmethod
    def attributes(gift):
        result = {"model": "", "backdrop": "", "symbol": "", "rarity": None}
        for attr in (getattr(gift, "attributes", None) or []):
            cls = type(attr).__name__.lower()
            name = (
                getattr(attr, "name", None)
                or getattr(attr, "title", None)
                or getattr(attr, "document_id", None)
                or ""
            )
            if "model" in cls:
                result["model"] = str(name)
            elif "backdrop" in cls:
                result["backdrop"] = str(name)
            elif "pattern" in cls or "symbol" in cls:
                result["symbol"] = str(name)
            rarity = getattr(attr, "rarity_permille", None)
            if rarity is not None:
                result["rarity"] = float(rarity) / 10.0
        return result

    async def get_gifts(self):
        from telethon import functions
        base = await self.client(functions.payments.GetStarGiftsRequest(hash=0))
        gifts_out = []
        base_gifts = list(getattr(base, "gifts", []) or [])[:MAX_BASE_GIFTS]

        for base_gift in base_gifts:
            offset = ""
            collection_rows = []
            for _ in range(MAX_PAGES):
                result = await self.client(
                    functions.payments.GetResaleStarGiftsRequest(
                        sort_by_price=True,
                        gift_id=base_gift.id,
                        offset=offset,
                        limit=100
                    )
                )
                for gift in (getattr(result, "gifts", []) or []):
                    price = self.ton_amount(gift)
                    if price is None or price <= 0:
                        continue
                    attrs = self.attributes(gift)
                    slug = getattr(gift, "slug", "") or str(getattr(gift, "id", ""))
                    collection_rows.append({
                        "slug": slug,
                        "collection": getattr(base_gift, "title", None) or "Telegram Gift",
                        "model": attrs["model"],
                        "symbol": attrs["symbol"],
                        "backdrop": attrs["backdrop"],
                        "price_ton": price,
                        "floor_ton": None,
                        "rarity": attrs["rarity"],
                        "number": getattr(gift, "num", None),
                        "url": f"https://t.me/nft/{slug}",
                        "demo": False
                    })
                offset = getattr(result, "next_offset", None) or ""
                if not offset:
                    break
                await asyncio.sleep(0.25)

            # Approximate floor using fetched listings in the same collection + model.
            floors = {}
            for row in collection_rows:
                key = (row["collection"], row["model"])
                floors[key] = min(floors.get(key, row["price_ton"]), row["price_ton"])
            for row in collection_rows:
                row["floor_ton"] = floors[(row["collection"], row["model"])]
                gifts_out.append(row)
            await asyncio.sleep(0.25)
        return gifts_out


def matches_filter(gift, f):
    def norm(x):
        return str(x or "").strip().casefold()

    if f["collection"] and f["collection"].casefold() not in norm(gift["collection"]):
        return False
    if f["model"] and f["model"].casefold() not in norm(gift["model"]):
        return False
    if f["backdrop"] and f["backdrop"].casefold() not in norm(gift["backdrop"]):
        return False
    if f["symbol"] and f["symbol"].casefold() not in norm(gift["symbol"]):
        return False
    if f["max_price_ton"] is not None and gift["price_ton"] > f["max_price_ton"]:
        return False
    if f["min_rarity"] is not None and (gift["rarity"] is None or gift["rarity"] < f["min_rarity"]):
        return False
    if f["max_rarity"] is not None and (gift["rarity"] is None or gift["rarity"] > f["max_rarity"]):
        return False
    if f["number_min"] is not None and (gift["number"] is None or gift["number"] < f["number_min"]):
        return False
    if f["number_max"] is not None and (gift["number"] is None or gift["number"] > f["number_max"]):
        return False

    floor = gift.get("floor_ton")
    if floor and floor > 0:
        discount = (floor - gift["price_ton"]) / floor * 100
    else:
        discount = 0
    gift["discount_percent"] = round(discount, 2)
    if discount < (f["min_discount"] or 0):
        return False
    return True


class FilterIn(BaseModel):
    name: str = Field(default="Мой поиск", max_length=50)
    collection: str = ""
    max_price_ton: float | None = Field(default=None, ge=0)
    min_discount: float = Field(default=0, ge=0, le=99)
    min_rarity: float | None = Field(default=None, ge=0, le=100)
    max_rarity: float | None = Field(default=None, ge=0, le=100)
    model: str = ""
    backdrop: str = ""
    symbol: str = ""
    number_min: int | None = Field(default=None, ge=1)
    number_max: int | None = Field(default=None, ge=1)


def filter_row(row):
    keys = [
        "id", "user_id", "name", "collection", "max_price_ton", "min_discount",
        "min_rarity", "max_rarity", "model", "backdrop", "symbol",
        "number_min", "number_max", "enabled"
    ]
    return dict(zip(keys, row))


@api.get("/")
async def home():
    return FileResponse(STATIC_DIR / "index.html")


@api.get("/api/me")
async def me(x_telegram_init_data: str | None = Header(default=None),
             x_dev_user_id: str | None = Header(default=None)):
    user = await get_current_user(x_telegram_init_data, x_dev_user_id)
    await upsert_user(user)
    pro = await user_is_pro(user["user_id"])
    return {
        **user, "is_pro": pro,
        "free_filter_limit": FREE_MAX_FILTERS,
        "data_mode": DATA_MODE,
        "last_scan": LAST_SCAN,
        "scan_error": SCAN_ERROR
    }


@api.get("/api/gifts")
async def gifts(x_telegram_init_data: str | None = Header(default=None),
                x_dev_user_id: str | None = Header(default=None),
                q: str = Query(default="", max_length=80)):
    await get_current_user(x_telegram_init_data, x_dev_user_id)
    result = GIFT_CACHE
    if q:
        qn = q.casefold()
        result = [g for g in result if qn in g["collection"].casefold()
                  or qn in g["model"].casefold() or qn in g["slug"].casefold()]
    return {"items": result, "demo": DATA_MODE == "demo",
            "last_scan": LAST_SCAN, "scan_error": SCAN_ERROR}


@api.get("/api/filters")
async def list_filters(x_telegram_init_data: str | None = Header(default=None),
                       x_dev_user_id: str | None = Header(default=None)):
    user = await get_current_user(x_telegram_init_data, x_dev_user_id)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("""
            SELECT id,user_id,name,collection,max_price_ton,min_discount,
                   min_rarity,max_rarity,model,backdrop,symbol,
                   number_min,number_max,enabled
            FROM filters WHERE user_id=? ORDER BY id DESC
        """, (user["user_id"],))
        rows = await cur.fetchall()
    return {"items": [filter_row(r) for r in rows]}


@api.post("/api/filters")
async def save_filter(data: FilterIn,
                      x_telegram_init_data: str | None = Header(default=None),
                      x_dev_user_id: str | None = Header(default=None)):
    user = await get_current_user(x_telegram_init_data, x_dev_user_id)
    await upsert_user(user)
    pro = await user_is_pro(user["user_id"])
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT COUNT(*) FROM filters WHERE user_id=?", (user["user_id"],))
        count = (await cur.fetchone())[0]
        if not pro and count >= FREE_MAX_FILTERS:
            raise HTTPException(402, f"Бесплатный тариф: максимум {FREE_MAX_FILTERS} фильтра. Нужен PRO.")
        await db.execute("""
            INSERT INTO filters(
                user_id,name,collection,max_price_ton,min_discount,min_rarity,max_rarity,
                model,backdrop,symbol,number_min,number_max,created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            user["user_id"], data.name, data.collection, data.max_price_ton,
            data.min_discount, data.min_rarity, data.max_rarity, data.model,
            data.backdrop, data.symbol, data.number_min, data.number_max, to_iso(utc_now())
        ))
        await db.commit()
    return {"ok": True}


@api.delete("/api/filters/{filter_id}")
async def delete_filter(filter_id: int,
                        x_telegram_init_data: str | None = Header(default=None),
                        x_dev_user_id: str | None = Header(default=None)):
    user = await get_current_user(x_telegram_init_data, x_dev_user_id)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM filters WHERE id=? AND user_id=?", (filter_id, user["user_id"]))
        await db.execute("DELETE FROM alert_state WHERE filter_id=?", (filter_id,))
        await db.commit()
    return {"ok": True}


@api.get("/api/favorites")
async def favorites(x_telegram_init_data: str | None = Header(default=None),
                    x_dev_user_id: str | None = Header(default=None)):
    user = await get_current_user(x_telegram_init_data, x_dev_user_id)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT gift_slug FROM favorites WHERE user_id=?", (user["user_id"],))
        rows = await cur.fetchall()
    return {"items": [r[0] for r in rows]}


@api.post("/api/favorites/{slug}")
async def add_favorite(slug: str,
                       x_telegram_init_data: str | None = Header(default=None),
                       x_dev_user_id: str | None = Header(default=None)):
    user = await get_current_user(x_telegram_init_data, x_dev_user_id)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO favorites(user_id,gift_slug) VALUES(?,?)",
                         (user["user_id"], slug))
        await db.commit()
    return {"ok": True}


@api.delete("/api/favorites/{slug}")
async def remove_favorite(slug: str,
                          x_telegram_init_data: str | None = Header(default=None),
                          x_dev_user_id: str | None = Header(default=None)):
    user = await get_current_user(x_telegram_init_data, x_dev_user_id)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM favorites WHERE user_id=? AND gift_slug=?",
                         (user["user_id"], slug))
        await db.commit()
    return {"ok": True}


@api.get("/api/admin/stats")
async def admin_stats(x_telegram_init_data: str | None = Header(default=None),
                      x_dev_user_id: str | None = Header(default=None)):
    user = await get_current_user(x_telegram_init_data, x_dev_user_id)
    if user["user_id"] not in ADMIN_IDS:
        raise HTTPException(403, "Admin only")
    async with aiosqlite.connect(DB_PATH) as db:
        users = (await (await db.execute("SELECT COUNT(*) FROM users")).fetchone())[0]
        filters = (await (await db.execute("SELECT COUNT(*) FROM filters")).fetchone())[0]
        payments = (await (await db.execute("SELECT COUNT(*) FROM payments")).fetchone())[0]
    return {"users": users, "filters": filters, "payments": payments,
            "cached_gifts": len(GIFT_CACHE), "mode": DATA_MODE}


async def notification_loop():
    while True:
        try:
            if provider:
                global GIFT_CACHE, LAST_SCAN, SCAN_ERROR
                GIFT_CACHE = await provider.get_gifts()
                LAST_SCAN = to_iso(utc_now())
                SCAN_ERROR = None
                await process_alerts()
        except Exception as exc:
            SCAN_ERROR = str(exc)[:300]
            log.exception("Scanner error")
        await asyncio.sleep(SCAN_INTERVAL)


async def process_alerts():
    if not bot:
        return
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("""
            SELECT id,user_id,name,collection,max_price_ton,min_discount,min_rarity,max_rarity,
                   model,backdrop,symbol,number_min,number_max,enabled
            FROM filters WHERE enabled=1
        """)
        rows = await cur.fetchall()

    for raw in rows:
        f = filter_row(raw)
        for original in GIFT_CACHE:
            gift = dict(original)
            if not matches_filter(gift, f):
                continue
            async with aiosqlite.connect(DB_PATH) as db:
                cur = await db.execute("""
                    SELECT last_price_ton FROM alert_state
                    WHERE filter_id=? AND gift_slug=?
                """, (f["id"], gift["slug"]))
                prev = await cur.fetchone()
                old_price = prev[0] if prev else None
                should_send = old_price is None or gift["price_ton"] < old_price - 0.000000001
                await db.execute("""
                    INSERT INTO alert_state(filter_id,gift_slug,last_price_ton)
                    VALUES(?,?,?)
                    ON CONFLICT(filter_id,gift_slug)
                    DO UPDATE SET last_price_ton=excluded.last_price_ton
                """, (f["id"], gift["slug"], gift["price_ton"]))
                await db.commit()
            if should_send:
                try:
                    demo_note = "\n⚠️ ДЕМО-ДАННЫЕ" if gift.get("demo") else ""
                    await bot.send_message(
                        f["user_id"],
                        f"🔔 Подходящий подарок найден!{demo_note}\n\n"
                        f"🎁 {gift['collection']}\n"
                        f"Модель: {gift['model'] or '—'}\n"
                        f"Цена: {gift['price_ton']:.4f} TON\n"
                        f"Floor (по загруженным предложениям): {gift['floor_ton']:.4f} TON\n"
                        f"Скидка: {gift.get('discount_percent', 0):.1f}%\n"
                        f"Номер: {gift.get('number') or '—'}\n"
                        f"Ссылка: {gift['url']}"
                    )
                except Exception:
                    log.exception("Could not send alert to %s", f["user_id"])


@dp.message(Command("start"))
async def cmd_start(message: Message):
    if not WEBAPP_URL or "YOUR-DOMAIN" in WEBAPP_URL:
        await message.answer("Сначала укажи публичный HTTPS WEBAPP_URL в .env.")
        return
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Открыть NFT Scanner", web_app=WebAppInfo(url=WEBAPP_URL))
    ]])
    await message.answer(
        "🎁 GRAM NFT Gift Scanner\n\n"
        "Мониторинг коллекционных Telegram-подарков с ценами в TON.\n"
        "Открой Mini App кнопкой ниже.",
        reply_markup=keyboard
    )


@dp.message(Command("pro"))
async def cmd_pro(message: Message):
    if not ENABLE_STARS_PAYMENTS:
        await message.answer("Оплата PRO пока отключена. Владелец должен включить ENABLE_STARS_PAYMENTS после настройки.")
        return
    if not bot:
        return
    payload = f"pro30:{message.from_user.id}:{uuid.uuid4().hex}"
    await bot.send_invoice(
        chat_id=message.chat.id,
        title="Gift Scanner PRO",
        description=f"Доступ PRO на {PRO_DAYS} дней: больше сохранённых фильтров и расширенный мониторинг.",
        payload=payload,
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=f"PRO на {PRO_DAYS} дней", amount=PRO_PRICE_STARS)]
    )


@dp.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery):
    if not ENABLE_STARS_PAYMENTS or not query.invoice_payload.startswith("pro30:"):
        await query.answer(ok=False, error_message="Оплата временно недоступна.")
        return
    try:
        _, target_id, _ = query.invoice_payload.split(":", 2)
        valid = int(target_id) == query.from_user.id and query.currency == "XTR" and query.total_amount == PRO_PRICE_STARS
    except Exception:
        valid = False
    await query.answer(ok=valid, error_message=None if valid else "Платёж не прошёл проверку.")


@dp.message(F.successful_payment)
async def successful_payment(message: Message):
    payment = message.successful_payment
    if not payment.invoice_payload.startswith("pro30:"):
        return
    charge_id = payment.telegram_payment_charge_id
    user_id = message.from_user.id
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT pro_until FROM users WHERE user_id=?", (user_id,))
        row = await cur.fetchone()
        old_until = None
        if row and row[0]:
            try:
                old_until = datetime.fromisoformat(row[0])
            except ValueError:
                pass
        start = old_until if old_until and old_until > utc_now() else utc_now()
        new_until = start + timedelta(days=PRO_DAYS)
        await db.execute("""
            INSERT INTO users(user_id, pro_until) VALUES(?,?)
            ON CONFLICT(user_id) DO UPDATE SET pro_until=excluded.pro_until
        """, (user_id, to_iso(new_until)))
        await db.execute("""
            INSERT OR IGNORE INTO payments(charge_id,user_id,amount,currency,paid_at)
            VALUES(?,?,?,?,?)
        """, (charge_id, user_id, payment.total_amount, payment.currency, to_iso(utc_now())))
        await db.commit()
    await message.answer(f"✅ PRO активирован до {new_until.strftime('%Y-%m-%d %H:%M UTC')}.")


@dp.message(Command("grant"))
async def cmd_grant(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return
    args = message.text.split()
    if len(args) != 3 or not args[1].isdigit() or not args[2].isdigit():
        await message.answer("Формат: /grant USER_ID DAYS")
        return
    uid, days = int(args[1]), int(args[2])
    until = utc_now() + timedelta(days=days)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO users(user_id,pro_until) VALUES(?,?)
            ON CONFLICT(user_id) DO UPDATE SET pro_until=excluded.pro_until
        """, (uid, to_iso(until)))
        await db.commit()
    await message.answer(f"PRO для {uid} активирован на {days} дней.")


@dp.message(Command("stats"))
async def cmd_stats(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return
    async with aiosqlite.connect(DB_PATH) as db:
        users = (await (await db.execute("SELECT COUNT(*) FROM users")).fetchone())[0]
        filters = (await (await db.execute("SELECT COUNT(*) FROM filters")).fetchone())[0]
    await message.answer(f"Пользователей: {users}\nФильтров: {filters}\nПодарков в кэше: {len(GIFT_CACHE)}")


async def main():
    global provider
    if not BOT_TOKEN:
        raise RuntimeError("Заполни BOT_TOKEN в .env")
    await init_db()

    if DATA_MODE == "telegram":
        provider = TelegramProvider()
        await provider.start()
    else:
        provider = DemoProvider()
        await provider.start()

    # Initial scan before serving.
    global GIFT_CACHE, LAST_SCAN
    GIFT_CACHE = await provider.get_gifts()
    LAST_SCAN = to_iso(utc_now())

    config = uvicorn.Config(api, host=os.getenv("HOST", "127.0.0.1"),
                            port=int(os.getenv("PORT", "8000")), log_level="info")
    server = uvicorn.Server(config)

    await asyncio.gather(
        dp.start_polling(bot),
        server.serve(),
        notification_loop()
    )


if __name__ == "__main__":
    asyncio.run(main())
