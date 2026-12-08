"""Telegram-магазин: каталог, товары, баланс, Stars и xRocket Pay.

Переменные окружения:
  BOT_TOKEN       — токен Telegram-бота
  XROCKET_TOKEN   — токен xRocket Pay (обязательно)
  ADMIN_ID        — твой числовой Telegram ID (обязательно)
  DB_PATH         — путь к SQLite (необязательно, по умолчанию shop.db)
"""

import asyncio
import hashlib
import hmac
import html
import io
import ipaddress
import json
import types
import logging
import os
import sqlite3
import time
import uuid
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qsl

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand, BufferedInputFile, CallbackQuery, FSInputFile, MenuButtonWebApp,
    WebAppInfo, InputMediaAnimation, InputMediaPhoto,
    InputMediaVideo, KeyboardButton, LabeledPrice, Message,
    PreCheckoutQuery, ReplyKeyboardMarkup,
    BotCommandScopeDefault, BotCommandScopeChat,
)

# -------------------- CONFIG --------------------

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
XROCKET_TOKEN = os.getenv("XROCKET_TOKEN", "").strip()
CRYPTOPAY_TOKEN = os.getenv("CRYPTOPAY_TOKEN", "").strip()  # токен Crypto Pay (@send)
CRYPTOPAY_URL = "https://pay.crypt.bot"
ADMIN_ID = int(os.getenv("ADMIN_ID", "0").strip() or "0")
EXTRA_ADMINS = {8792004325}  # дополнительные админы (числовые Telegram ID)
ADMIN_USERNAME = "bloya"  # контакт для вопросов по оплате
# bothost сохраняет при перезапуске только /app/data
DATA_DIR = os.getenv("DATA_DIR") or ("/app/data" if os.path.isdir("/app/data") else ".")
DB_PATH = os.getenv("DB_PATH") or os.path.join(DATA_DIR, "shop.db")
XROCKET_URL = "https://pay.api.xrocket.exchange"
CRYPTO = "USDT"
MICRO = 1_000_000
MAX_QUANTITY = 99
# Мини-апп: публичный https-адрес бота (домен на bothost) и порт веб-сервера
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://bot-1796382317-2485-bloya.bothost.tech").strip().rstrip("/")
WEB_PORT = int(os.getenv("PORT") or os.getenv("WEB_PORT") or "8080")
WEBAPP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webapp")
MEDIA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "media")
# раздел -> файл баннера из папки media (можно заменить командой /banner)
BANNERS = {"menu": None, "catalog": "catalog.mp4", "profile": "balance.mp4",
           "topup": "balance.mp4", "orders": None}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("shop")

router = Router()
router.message.filter(F.chat.type == "private")


# -------------------- DATABASE --------------------

db: sqlite3.Connection


def init_db():
    global db
    db = sqlite3.connect(DB_PATH, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS users(
        id INTEGER PRIMARY KEY,
        username TEXT,
        nick TEXT,
        stars INTEGER NOT NULL DEFAULT 0,
        usdt INTEGER NOT NULL DEFAULT 0
    );

    CREATE TABLE IF NOT EXISTS products(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        price_stars INTEGER NOT NULL DEFAULT 0,
        price_usdt INTEGER NOT NULL DEFAULT 0,
        stock INTEGER NOT NULL DEFAULT -1,
        kind TEXT NOT NULL DEFAULT 'text',
        file_id TEXT,
        content TEXT NOT NULL DEFAULT '',
        active INTEGER NOT NULL DEFAULT 1
    );

    CREATE TABLE IF NOT EXISTS orders(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        product_id INTEGER NOT NULL,
        currency TEXT NOT NULL,
        price INTEGER NOT NULL,
        created INTEGER NOT NULL
    );

    CREATE TABLE IF NOT EXISTS invoices(
        id TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        amount INTEGER NOT NULL,
        link TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        created INTEGER NOT NULL
    );

    CREATE TABLE IF NOT EXISTS star_payments(
        charge_id TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        amount INTEGER NOT NULL,
        created INTEGER NOT NULL
    );

    CREATE TABLE IF NOT EXISTS settings(
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    """)


def migrate_db():
    """Добавляет каталоги и превью в базу, не трогая старые данные."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS catalogs(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            preview TEXT NOT NULL DEFAULT '',
            active INTEGER NOT NULL DEFAULT 1)"""
    )
    columns = {row[1] for row in db.execute("PRAGMA table_info(products)")}
    if "category_id" not in columns:
        db.execute("ALTER TABLE products ADD COLUMN category_id INTEGER NOT NULL DEFAULT 0")
    if "preview" not in columns:
        db.execute("ALTER TABLE products ADD COLUMN preview TEXT NOT NULL DEFAULT ''")
    order_columns = {row[1] for row in db.execute("PRAGMA table_info(orders)")}
    if "quantity" not in order_columns:
        db.execute("ALTER TABLE orders ADD COLUMN quantity INTEGER NOT NULL DEFAULT 1")


def touch_user(tg_user):
    username = (tg_user.username or "").lower()
    if username:
        db.execute(
            "UPDATE users SET username='' WHERE username=? AND id<>?",
            (username, tg_user.id),
        )
    db.execute(
        """INSERT INTO users(id, username, nick) VALUES(?,?,?)
        ON CONFLICT(id) DO UPDATE SET username=excluded.username""",
        (tg_user.id, username, tg_user.full_name),
    )
    return db.execute("SELECT * FROM users WHERE id=?", (tg_user.id,)).fetchone()


def is_admin(tg_user) -> bool:
    """Админы определяются только по числовому ID: ADMIN_ID и EXTRA_ADMINS."""
    return bool(tg_user) and tg_user.id in ({ADMIN_ID} | EXTRA_ADMINS) - {0}


def parse_amount(raw: str, currency: str):
    try:
        value = Decimal(raw.strip().replace(",", "."))
    except (InvalidOperation, AttributeError):
        return None
    if not value.is_finite() or value <= 0 or value > 1_000_000:
        return None
    scaled = value if currency == "stars" else value * MICRO
    if scaled != scaled.to_integral_value():
        return None
    return int(scaled)


def fmt(amount: int, currency: str) -> str:
    if currency == "stars":
        return f"{amount} ⭐"
    value = f"{Decimal(amount) / MICRO:f}"
    if "." in value:
        value = value.rstrip("0").rstrip(".")
    return f"{value} {CRYPTO}"


def price_line(product) -> str:
    parts = []
    if product["price_stars"]:
        parts.append(fmt(product["price_stars"], "stars"))
    if product["price_usdt"]:
        parts.append(fmt(product["price_usdt"], "usdt"))
    return " или ".join(parts) or "Цена не задана"


def find_user(who: str):
    who = who.strip().lstrip("@").lower()
    if who.isdecimal():
        return db.execute(
            "SELECT * FROM users WHERE id=?", (int(who),)
        ).fetchone()
    return db.execute(
        "SELECT * FROM users WHERE username=? AND username<>''", (who,)
    ).fetchone()


NOT_FOUND = "Пользователь не найден. Сначала он должен нажать /start."


# -------------------- BALANCE / ORDERS --------------------

def buy(user_id: int, product_id: int, currency: str, shown_total: int, quantity: int = 1):
    """Покупка нескольких штук одним заказом. shown_total — сумма, которую видел покупатель."""
    column = {"stars": "stars", "usdt": "usdt"}[currency]
    if not 1 <= quantity <= MAX_QUANTITY:
        return None, "Некорректное количество."
    db.execute("BEGIN IMMEDIATE")
    try:
        product = db.execute(
            "SELECT * FROM products WHERE id=? AND active=1", (product_id,)
        ).fetchone()

        if not product or product["stock"] == 0:
            reason = "Товар закончился или удалён."
        elif 0 < product["stock"] < quantity:
            reason = f"В наличии только {product['stock']} шт."
        elif product[f"price_{column}"] * quantity != shown_total or not shown_total:
            reason = "Цена изменилась. Открой товар заново."
        else:
            paid = db.execute(
                f"""UPDATE users SET {column}={column}-?
                WHERE id=? AND {column}>=?""",
                (shown_total, user_id, shown_total),
            ).rowcount

            if paid:
                if product["stock"] > 0:
                    db.execute(
                        "UPDATE products SET stock=stock-? WHERE id=? AND stock>=?",
                        (quantity, product_id, quantity),
                    )
                order_id = db.execute(
                    """INSERT INTO orders
                    (user_id,product_id,currency,price,created,quantity)
                    VALUES(?,?,?,?,?,?)""",
                    (user_id, product_id, currency, shown_total, int(time.time()), quantity),
                ).lastrowid
                db.execute("COMMIT")
                return order_id, None

            reason = "Недостаточно средств. Нажми «💰 Пополнить»."

        db.execute("ROLLBACK")
        return None, reason
    except Exception:
        db.execute("ROLLBACK")
        raise


def credit_stars(charge_id: str, user_id: int, amount: int) -> bool:
    db.execute("BEGIN IMMEDIATE")
    try:
        inserted = db.execute(
            "INSERT OR IGNORE INTO star_payments VALUES(?,?,?,?)",
            (charge_id, user_id, amount, int(time.time())),
        ).rowcount
        if inserted:
            db.execute(
                "UPDATE users SET stars=stars+? WHERE id=?",
                (amount, user_id),
            )
        db.execute("COMMIT")
        return bool(inserted)
    except Exception:
        db.execute("ROLLBACK")
        raise


def credit_invoice(invoice_id: str):
    """Зачисляет один оплаченный счёт не более одного раза."""
    db.execute("BEGIN IMMEDIATE")
    try:
        invoice = db.execute(
            "SELECT * FROM invoices WHERE id=? AND status='pending'",
            (invoice_id,),
        ).fetchone()
        if invoice:
            db.execute(
                "UPDATE invoices SET status='paid' WHERE id=? AND status='pending'",
                (invoice_id,),
            )
            db.execute(
                "UPDATE users SET usdt=usdt+? WHERE id=?",
                (invoice["amount"], invoice["user_id"]),
            )
        db.execute("COMMIT")
        return invoice
    except Exception:
        db.execute("ROLLBACK")
        raise


# -------------------- XROCKET PAY --------------------

async def xrocket(method: str, path: str, **kwargs) -> dict:
    if not XROCKET_TOKEN:
        raise RuntimeError("Не задана переменная окружения XROCKET_TOKEN")

    headers = {"Authorization": f"Bearer {XROCKET_TOKEN}"}
    timeout = aiohttp.ClientTimeout(total=25)

    async with aiohttp.ClientSession(
        timeout=timeout, headers=headers
    ) as session:
        async with session.request(
            method, XROCKET_URL + path, **kwargs
        ) as response:
            body = await response.text()

            # 201 Created — успешное создание счёта, как и любой 2xx.
            if not 200 <= response.status < 300:
                raise RuntimeError(
                    f"xRocket HTTP {response.status}: {body[:700]}"
                )

            try:
                result = await response.json(content_type=None)
            except Exception as exc:
                raise RuntimeError(
                    f"xRocket вернул не JSON: {body[:500]}"
                ) from exc

            if not isinstance(result, dict):
                raise RuntimeError("xRocket вернул неожиданный формат ответа")
            return result


async def cryptopay(method: str, **params) -> dict:
    """Запрос к Crypto Pay API (Send / @send, бывший CryptoBot)."""
    timeout = aiohttp.ClientTimeout(total=25)
    async with aiohttp.ClientSession(
        timeout=timeout, headers={"Crypto-Pay-API-Token": CRYPTOPAY_TOKEN}
    ) as session:
        async with session.post(
            f"{CRYPTOPAY_URL}/api/{method}", json=params
        ) as response:
            body = await response.text()
            try:
                data = await response.json(content_type=None)
            except Exception as exc:
                raise RuntimeError(f"Send вернул не JSON: {body[:400]}") from exc
            if not isinstance(data, dict) or not data.get("ok"):
                raise RuntimeError(f"Send API ошибка: {body[:500]}")
            return data["result"]


async def create_crypto_invoice(user_id: int, amount: int, provider: str = "xrocket"):
    if provider == "send" and CRYPTOPAY_TOKEN:
        result = await cryptopay(
            "createInvoice",
            currency_type="crypto",
            asset=CRYPTO,
            amount=f"{Decimal(amount) / MICRO:f}",
            description="Пополнение баланса в магазине",
            expires_in=3600,
        )
        link = result.get("bot_invoice_url") or result.get("pay_url")
        if not result.get("invoice_id") or not link:
            raise RuntimeError(f"Send не вернул счёт: {str(result)[:500]}")
        invoice_id = f"cp_{result['invoice_id']}"
        db.execute(
            """INSERT INTO invoices(id,user_id,amount,link,created)
            VALUES(?,?,?,?,?)""",
            (invoice_id, user_id, amount, link, int(time.time())),
        )
        return invoice_id, link

    result = await xrocket(
        "POST",
        "/api/v1/invoices",
        json={
            "priceCurrency": CRYPTO,
            "priceAmount": f"{Decimal(amount) / MICRO:f}",
            "numPayments": 1,
            "expiresIn": 3_600_000,
            "clientInvoiceId": uuid.uuid4().hex,
            "description": "Пополнение баланса в магазине",
        },
    )

    # API в ответе создания возвращает id и links.telegramBotLink.
    invoice_id = result.get("id")
    links = result.get("links") or {}
    link = links.get("telegramBotLink")

    if not invoice_id or not link:
        raise RuntimeError(
            f"xRocket не вернул id или telegramBotLink: {str(result)[:500]}"
        )

    db.execute(
        """INSERT INTO invoices(id,user_id,amount,link,created)
        VALUES(?,?,?,?,?)""",
        (str(invoice_id), user_id, amount, link, int(time.time())),
    )
    return str(invoice_id), link


async def check_invoice(bot: Bot, invoice_id: str) -> str:
    if invoice_id.startswith("cp_"):
        if not CRYPTOPAY_TOKEN:
            return "active"
        items = await cryptopay("getInvoices", invoice_ids=invoice_id[3:])
        items = items.get("items") if isinstance(items, dict) else items
        status = (items or [{}])[0].get("status")
        status = {"active": "active", "paid": "paid", "expired": "expired"}.get(status)
        if not status:
            raise RuntimeError("Send не вернул статус счёта")
    else:
        result = await xrocket(
            "GET",
            "/api/v1/invoice",
            params={"invoiceId": invoice_id},
        )
        status = result.get("status")
    if not status:
        raise RuntimeError(
            f"xRocket не вернул статус счёта: {str(result)[:500]}"
        )

    if status == "paid":
        invoice = credit_invoice(invoice_id)
        if invoice:
            try:
                await bot.send_message(
                    invoice["user_id"],
                    f"✅ Баланс пополнен на {fmt(invoice['amount'], 'usdt')}",
                )
            except Exception:
                log.exception("Не удалось уведомить пользователя об оплате")

    elif status in ("expired", "cancelled"):
        db.execute(
            """UPDATE invoices SET status=?
            WHERE id=? AND status='pending'""",
            (status, invoice_id),
        )

    return status


async def invoice_watcher(bot: Bot):
    while True:
        try:
            rows = db.execute(
                "SELECT id FROM invoices WHERE status='pending'"
            ).fetchall()
            for row in rows:
                try:
                    await check_invoice(bot, row["id"])
                except Exception:
                    log.exception("Ошибка проверки счёта %s", row["id"])
                await asyncio.sleep(1)
        except Exception:
            log.exception("Ошибка фоновой проверки счетов")
        await asyncio.sleep(20)


# -------------------- KEYBOARDS / STATES --------------------

MENU = ReplyKeyboardMarkup(
    resize_keyboard=True,
    keyboard=[
        [KeyboardButton(text="🛍 Товары"), KeyboardButton(text="👤 Профиль")],
        [KeyboardButton(text="💰 Пополнить"), KeyboardButton(text="📦 Мои покупки")],
    ],
)


def inline_kb(*rows):
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=label,
                    **(
                        {"web_app": WebAppInfo(url=destination[7:])}
                        if destination.startswith("webapp:")
                        else {"url": destination}
                        if destination.startswith("https://")
                        else {"callback_data": destination}
                    ),
                )
                for label, destination in row
            ]
            for row in rows
        ]
    )


class AddProduct(StatesGroup):
    catalog = State()
    name = State()
    description = State()
    price_stars = State()
    price_usdt = State()
    stock = State()
    content = State()


class CatalogForm(StatesGroup):
    name = State()
    preview = State()


class EditProduct(StatesGroup):
    value = State()


class Pars(StatesGroup):
    password = State()
    wait = State()


class Preview(StatesGroup):
    media = State()


class Banner(StatesGroup):
    media = State()


class TopUp(StatesGroup):
    amount = State()


# -------------------- BANNERS --------------------

uploaded: dict = {}  # файл -> file_id, чтобы не загружать каждый раз


async def answer_banner(message: Message, section: str, text: str, reply_markup=None):
    """Отвечает с гифкой раздела. Если она не отправилась — просто текстом."""
    row = db.execute(
        "SELECT value FROM settings WHERE key=?", (f"banner_{section}",)
    ).fetchone()
    try:
        if row:
            kind, _, file_id = row["value"].partition(":")
            send = {
                "photo": message.answer_photo,
                "animation": message.answer_animation,
                "video": message.answer_video,
            }.get(kind)
            if send:
                return await send(file_id, caption=text, reply_markup=reply_markup)
        elif BANNERS[section]:
            name = BANNERS[section]
            path = os.path.join(MEDIA_DIR, name)
            if name in uploaded or os.path.isfile(path):
                sent = await message.answer_animation(
                    uploaded.get(name) or FSInputFile(path),
                    caption=text, reply_markup=reply_markup,
                )
                if sent.animation:
                    uploaded[name] = sent.animation.file_id
                return sent
    except Exception:
        log.exception("Не удалось отправить баннер %s", section)
    return await message.answer(text, reply_markup=reply_markup)


# -------------------- MEDIA CARDS --------------------

def pick_media(preview: str):
    """(тип, источник, имя файла) для своего превью или гифки раздела «каталог»."""
    if not preview:
        row = db.execute("SELECT value FROM settings WHERE key='banner_catalog'").fetchone()
        if row:
            preview = row["value"]
        else:
            name = BANNERS["catalog"]
            path = os.path.join(MEDIA_DIR, name)
            if name in uploaded:
                return "animation", uploaded[name], None
            if os.path.isfile(path):
                return "animation", FSInputFile(path), name
            return None
    kind, _, file_id = preview.partition(":")
    if kind in ("animation", "photo", "video") and file_id:
        return kind, file_id, None
    return None


def remember_upload(sent, name):
    if name and getattr(sent, "animation", None):
        uploaded[name] = sent.animation.file_id


async def send_card(bot: Bot, chat_id: int, media, text: str, keyboard):
    if media:
        kind, source, name = media
        send = {"animation": bot.send_animation, "photo": bot.send_photo,
                "video": bot.send_video}[kind]
        try:
            sent = await send(chat_id, source, caption=text, reply_markup=keyboard)
            remember_upload(sent, name)
            return
        except Exception:
            log.exception("Не удалось отправить превью")
    await bot.send_message(chat_id, text, reply_markup=keyboard)


async def show_card(callback: CallbackQuery, media, text: str, keyboard):
    """Меняет текущее сообщение; если нельзя — присылает новое вместо него."""
    message = callback.message
    has_media = bool(
        getattr(message, "animation", None)
        or getattr(message, "photo", None)
        or getattr(message, "video", None)
    )
    try:
        if media and has_media:
            kind, source, name = media
            wrapper = {"animation": InputMediaAnimation, "photo": InputMediaPhoto,
                       "video": InputMediaVideo}[kind]
            sent = await message.edit_media(
                wrapper(media=source, caption=text), reply_markup=keyboard
            )
            remember_upload(sent, name)
            return
        if not media and not has_media:
            await message.edit_text(text, reply_markup=keyboard)
            return
    except Exception as exc:
        if "message is not modified" in str(exc):
            return
        log.warning("Не удалось изменить сообщение: %s", exc)
    await send_card(callback.bot, callback.from_user.id, media, text, keyboard)
    try:
        await message.delete()
    except Exception:
        pass


# -------------------- START / PROFILE --------------------

@router.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    user = touch_user(message.from_user)
    text = f"👋 Привет, {html.escape(user['nick'])}!\nВыбирай нужный раздел в меню."
    if is_admin(message.from_user):
        text += "\n\n⚙️ Ты администратор. Команда /admin"
    await answer_banner(message, "menu", text, MENU)


@router.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Действие отменено.", reply_markup=MENU)


@router.message(Command("paysupport"))
async def paysupport(message: Message):
    await message.answer(f"Вопросы по оплате: @{ADMIN_USERNAME}")


@router.message(F.successful_payment)
async def successful_stars_payment(message: Message):
    touch_user(message.from_user)
    payment = message.successful_payment
    if payment.currency == "XTR":
        added = credit_stars(
            payment.telegram_payment_charge_id,
            message.from_user.id,
            payment.total_amount,
        )
        if added:
            await message.answer(
                f"✅ Баланс пополнен на {payment.total_amount} ⭐"
            )


@router.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery):
    valid = (
        query.currency == "XTR"
        and query.invoice_payload.startswith(f"topup:{query.from_user.id}:")
    )
    await query.answer(
        ok=valid,
        error_message=None if valid else "Счёт недействителен. Создай новый.",
    )


@router.message(F.text == "👤 Профиль")
async def profile(message: Message, state: FSMContext):
    await state.clear()
    user = touch_user(message.from_user)
    await answer_banner(
        message, "profile",
        f"👤 Ник: <b>{html.escape(user['nick'])}</b>\n"
        f"🆔 <code>{user['id']}</code>\n\n"
        f"⭐ Звёзды: <b>{user['stars']}</b>\n"
        f"💎 Крипта: <b>{fmt(user['usdt'], 'usdt')}</b>\n\n"
        "Сменить ник: /nick НовыйНик"
    )


@router.message(Command("nick"))
async def change_nick(message: Message, command: CommandObject):
    touch_user(message.from_user)
    nick = (command.args or "").strip()
    if not 1 <= len(nick) <= 32:
        return await message.answer(
            "Использование: /nick НовыйНик (до 32 символов)"
        )
    db.execute(
        "UPDATE users SET nick=? WHERE id=?",
        (nick, message.from_user.id),
    )
    await message.answer(f"✅ Ник изменён на {html.escape(nick)}")


# -------------------- CATALOG / PURCHASES --------------------

PAGE_SIZE = 5  # товаров на одной странице каталога
OTHER = "📁 Разное"  # товары без каталога
AVAILABLE = "active=1 AND stock<>0"
NO_CATALOG = "category_id NOT IN (SELECT id FROM catalogs WHERE active=1)"


def products_filter(catalog_id: int):
    if catalog_id:
        return f"{AVAILABLE} AND category_id=?", (catalog_id,)
    return f"{AVAILABLE} AND {NO_CATALOG}", ()


def count_products(catalog_id: int) -> int:
    where, args = products_filter(catalog_id)
    return db.execute(f"SELECT COUNT(*) FROM products WHERE {where}", args).fetchone()[0]


def get_catalog(catalog_id: int):
    return db.execute(
        "SELECT * FROM catalogs WHERE id=? AND active=1", (catalog_id,)
    ).fetchone()


def shop_catalogs():
    """Все каталоги по порядку; «Разное» — только если там есть товары."""
    items = [
        (row["id"], row["name"], row["preview"])
        for row in db.execute("SELECT * FROM catalogs WHERE active=1 ORDER BY id")
    ]
    if count_products(0):
        items.append((0, OTHER, ""))
    return items


def catalog_card(index: int):
    """(превью, текст, кнопки) одного каталога. None, если витрина пуста."""
    items = shop_catalogs()
    if not items:
        return None
    total = len(items)
    index %= total  # листание по кругу
    catalog_id, name, preview = items[index]
    amount = count_products(catalog_id)
    rows = [[(f"📂 Открыть ({amount})", f"co:{catalog_id}:0")]]
    if WEBAPP_URL:
        rows.append([("✨ Открыть магазин", f"webapp:{WEBAPP_URL}/")])
    if total > 1:
        rows.append([
            ("◀️", f"ct:{(index - 1) % total}"),
            (f"{index + 1} / {total}", "ct:noop"),
            ("▶️", f"ct:{(index + 1) % total}"),
        ])
    text = f"🛍 <b>{html.escape(name)}</b>\nТоваров: {amount}"
    return pick_media(preview), text, inline_kb(*rows)


def catalog_products(catalog_id: int, page: int):
    """(превью, текст, кнопки) со списком товаров. None, если каталога нет."""
    catalog_row = get_catalog(catalog_id) if catalog_id else None
    if catalog_id and not catalog_row:
        return None
    name = catalog_row["name"] if catalog_row else OTHER
    preview = catalog_row["preview"] if catalog_row else ""
    total = count_products(catalog_id)
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page %= pages
    where, args = products_filter(catalog_id)
    products = db.execute(
        f"SELECT * FROM products WHERE {where} ORDER BY id DESC LIMIT ? OFFSET ?",
        (*args, PAGE_SIZE, page * PAGE_SIZE),
    ).fetchall()
    rows = [[(f"{p['name']} — {price_line(p)}", f"p:{p['id']}")] for p in products]
    if pages > 1:
        rows.append([
            ("◀️", f"co:{catalog_id}:{(page - 1) % pages}"),
            (f"{page + 1} / {pages}", "ct:noop"),
            ("▶️", f"co:{catalog_id}:{(page + 1) % pages}"),
        ])
    ids = [item[0] for item in shop_catalogs()]
    back = ids.index(catalog_id) if catalog_id in ids else 0
    rows.append([("⬅️ К каталогам", f"ct:{back}")])
    hint = "Выбери товар:" if products else "Здесь пока пусто."
    text = f"📂 <b>{html.escape(name)}</b>\n{hint}"
    return pick_media(preview), text, inline_kb(*rows)


@router.message(F.text == "🛍 Товары")
async def catalog(message: Message, state: FSMContext):
    await state.clear()
    touch_user(message.from_user)
    card = catalog_card(0)
    if not card:
        return await answer_banner(message, "catalog", "Пока товаров нет.")
    await send_card(message.bot, message.chat.id, *card)


@router.callback_query(F.data.startswith("ct:"))
async def turn_catalog(callback: CallbackQuery):
    value = callback.data[3:]
    if not value.isdecimal():
        return await callback.answer()
    card = catalog_card(int(value))
    if not card:
        return await callback.answer("Товаров пока нет", show_alert=True)
    await show_card(callback, *card)
    await callback.answer()


@router.callback_query(F.data.startswith("co:"))
async def open_catalog(callback: CallbackQuery):
    try:
        _, catalog_id, page = callback.data.split(":")
        card = catalog_products(int(catalog_id), int(page))
    except ValueError:
        return await callback.answer()
    if not card:
        return await callback.answer("Каталог удалён", show_alert=True)
    await show_card(callback, *card)
    await callback.answer()


@router.callback_query(F.data.startswith("p:"))
async def product_card(callback: CallbackQuery):
    try:
        product_id = int(callback.data[2:])
    except ValueError:
        return await callback.answer("Некорректный товар", show_alert=True)

    product = db.execute(
        "SELECT * FROM products WHERE id=? AND active=1",
        (product_id,),
    ).fetchone()

    if not product or product["stock"] == 0:
        return await callback.answer("Товара больше нет", show_alert=True)

    rows = []
    for currency in ("stars", "usdt"):
        price = product[f"price_{currency}"]
        if price:
            rows.append(
                [
                    (
                        f"Купить за {fmt(price, currency)}",
                        f"b:{product['id']}:{currency}:{price}",
                    )
                ]
            )

    catalog_row = get_catalog(product["category_id"])
    catalog_id = catalog_row["id"] if catalog_row else 0
    rows.append([("⬅️ Назад", f"co:{catalog_id}:0")])
    preview = product["preview"] or (catalog_row["preview"] if catalog_row else "")
    media = pick_media(preview)

    description = product["description"]
    if media and len(description) > 750:  # подпись к медиа ограничена 1024 символами
        description = description[:750] + "…"
    stock_text = "∞" if product["stock"] < 0 else str(product["stock"])
    text = (
        f"✨ <b>{html.escape(product['name'])}</b>\n"
        "━━━━━━━━━━━━━━\n"
        f"{html.escape(description)}\n"
        "━━━━━━━━━━━━━━\n"
        f"💵 <b>{price_line(product)}</b>\n"
        f"📦 В наличии: {stock_text}"
    )
    await show_card(callback, media, text, inline_kb(*rows))
    await callback.answer()


async def deliver(bot: Bot, user_id: int, product, quantity: int = 1):
    amount = f" × {quantity}" if quantity > 1 else ""
    caption = f"📦 {product['name']}{amount}\n\n{product['content']}"
    if product["kind"] == "text":
        await bot.send_message(
            user_id, caption[:4096], parse_mode=None
        )
    elif product["kind"] == "photo":
        await bot.send_photo(
            user_id, product["file_id"],
            caption=caption[:1024], parse_mode=None,
        )
    elif product["kind"] == "video":
        await bot.send_video(
            user_id, product["file_id"],
            caption=caption[:1024], parse_mode=None,
        )
    elif product["kind"] == "document":
        await bot.send_document(
            user_id, product["file_id"],
            caption=caption[:1024], parse_mode=None,
        )
    else:
        raise RuntimeError("Неизвестный тип товара")


async def after_purchase(bot: Bot, tg_user, order_id, product_id, currency, quantity, total):
    """Выдаёт товар покупателю и сообщает админу. Общий код бота и мини-аппа."""
    product = db.execute(
        "SELECT * FROM products WHERE id=?", (product_id,)
    ).fetchone()
    try:
        await deliver(bot, tg_user.id, product, quantity)
    except Exception:
        log.exception("Не удалось выдать товар после заказа #%s", order_id)
        await bot.send_message(
            tg_user.id,
            "Покупка сохранена, но автоматическая выдача не удалась. "
            "Напиши администратору.",
        )
    if ADMIN_ID:
        who = f"@{tg_user.username}" if tg_user.username else str(tg_user.id)
        try:
            await bot.send_message(
                ADMIN_ID,
                f"🛒 Заказ #{order_id}: {who} купил "
                f"«{product['name']}» × {quantity} за {fmt(total, currency)}",
                parse_mode=None,
            )
        except Exception:
            log.exception("Не удалось уведомить администратора")


def quantity_view(product, currency: str, quantity: int, balance: int):
    """(медиа, текст, кнопки) выбора количества."""
    unit = product[f"price_{currency}"]
    limit = product["stock"] if product["stock"] > 0 else MAX_QUANTITY
    limit = min(limit, MAX_QUANTITY)
    quantity = max(1, min(quantity, limit))
    pid = product["id"]

    def step(label, delta):
        return (label, f"q:{pid}:{currency}:{max(1, min(quantity + delta, limit))}")

    total = unit * quantity
    enough = balance >= total
    rows = [
        [step("➖", -1), (f"{quantity} шт", "ct:noop"), step("➕", 1)],
        [step("−5", -5), step("+5", 5), step("+10", 10), (f"Макс {limit}", f"q:{pid}:{currency}:{limit}")],
        [(f"✅ Купить за {fmt(total, currency)}", f"y:{pid}:{currency}:{quantity}:{total}")],
        [("⬅️ Назад", f"p:{pid}")],
    ]
    text = (
        f"🛒 <b>{html.escape(product['name'])}</b>\n"
        "━━━━━━━━━━━━━━\n"
        f"Цена за шт: {fmt(unit, currency)}\n"
        f"Количество: <b>{quantity}</b>\n"
        f"Итого: <b>{fmt(total, currency)}</b>\n"
        "━━━━━━━━━━━━━━\n"
        f"Твой баланс: {fmt(balance, currency)}"
        + ("" if enough else "\n⚠️ Не хватает средств, пополни баланс")
    )
    catalog_row = get_catalog(product["category_id"])
    preview = product["preview"] or (catalog_row["preview"] if catalog_row else "")
    return pick_media(preview), text, inline_kb(*rows)


async def show_quantity(callback: CallbackQuery, product_id: int, currency: str, quantity: int):
    product = db.execute(
        "SELECT * FROM products WHERE id=? AND active=1", (product_id,)
    ).fetchone()
    if not product or product["stock"] == 0 or not product[f"price_{currency}"]:
        return await callback.answer("Товара больше нет", show_alert=True)
    user = touch_user(callback.from_user)
    await show_card(callback, *quantity_view(product, currency, quantity, user[currency]))
    await callback.answer()


@router.callback_query(F.data.startswith("b:"))
async def choose_quantity(callback: CallbackQuery):
    try:
        _, product_id, currency, _price = callback.data.split(":")
        if currency not in ("stars", "usdt"):
            raise ValueError
        product_id = int(product_id)
    except ValueError:
        return await callback.answer("Некорректные данные", show_alert=True)
    await show_quantity(callback, product_id, currency, 1)


@router.callback_query(F.data.startswith("q:"))
async def change_quantity(callback: CallbackQuery):
    try:
        _, product_id, currency, quantity = callback.data.split(":")
        if currency not in ("stars", "usdt"):
            raise ValueError
        product_id, quantity = int(product_id), int(quantity)
    except ValueError:
        return await callback.answer("Некорректные данные", show_alert=True)
    await show_quantity(callback, product_id, currency, quantity)


@router.callback_query(F.data.startswith("y:"))
async def do_buy(callback: CallbackQuery):
    try:
        parts = callback.data.split(":")
        if len(parts) == 4:  # старые кнопки: y:товар:валюта:цена
            parts.insert(3, "1")
        _, product_id, currency, quantity, total = parts
        product_id, quantity, total = int(product_id), int(quantity), int(total)
        if currency not in ("stars", "usdt"):
            raise ValueError
    except ValueError:
        return await callback.answer("Некорректные данные", show_alert=True)

    touch_user(callback.from_user)
    order_id, error = buy(
        callback.from_user.id, product_id, currency, total, quantity
    )
    if error:
        return await callback.answer(error, show_alert=True)

    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    await callback.answer("Оплачено ✅")
    await after_purchase(
        callback.bot, callback.from_user, order_id, product_id, currency, quantity, total
    )


@router.message(F.text == "📦 Мои покупки")
async def my_orders(message: Message, state: FSMContext):
    await state.clear()
    orders = db.execute(
        """SELECT o.id, p.name, o.quantity FROM orders o
        JOIN products p ON p.id=o.product_id
        WHERE o.user_id=? ORDER BY o.id DESC LIMIT 30""",
        (message.from_user.id,),
    ).fetchall()

    if not orders:
        return await answer_banner(message, "orders", "Покупок пока нет.")

    await answer_banner(
        message, "orders",
        "Нажми на заказ, чтобы получить товар повторно:",
        reply_markup=inline_kb(
            *[
                [(f"#{row['id']} {row['name']}" + (f" × {row['quantity']}" if row["quantity"] > 1 else ""),
                  f"o:{row['id']}")]
                for row in orders
            ]
        ),
    )


@router.callback_query(F.data.startswith("o:"))
async def resend_order(callback: CallbackQuery):
    try:
        order_id = int(callback.data[2:])
    except ValueError:
        return await callback.answer("Некорректный заказ", show_alert=True)

    product = db.execute(
        """SELECT p.*, o.quantity AS order_quantity FROM orders o
        JOIN products p ON p.id=o.product_id
        WHERE o.id=? AND o.user_id=?""",
        (order_id, callback.from_user.id),
    ).fetchone()

    if not product:
        return await callback.answer("Заказ не найден", show_alert=True)

    try:
        await deliver(callback.bot, callback.from_user.id, product, product["order_quantity"])
        await callback.answer("Товар отправлен")
    except Exception:
        log.exception("Ошибка повторной выдачи заказа #%s", order_id)
        await callback.answer("Не удалось отправить товар", show_alert=True)


# -------------------- TOP UPS --------------------

@router.message(F.text == "💰 Пополнить")
async def topup_menu(message: Message, state: FSMContext):
    await state.clear()
    touch_user(message.from_user)
    await answer_banner(
        message, "topup",
        "Чем пополнить баланс?",
        reply_markup=inline_kb(
            *([[(f"💎 Через Send ({CRYPTO})", "t:send")]] if CRYPTOPAY_TOKEN else []),
            *([[(f"🚀 Через xRocket ({CRYPTO})", "t:usdt")]]
              if XROCKET_TOKEN or not CRYPTOPAY_TOKEN else []),
        ),
    )


@router.callback_query(F.data.startswith("t:"))
async def topup_choose(callback: CallbackQuery, state: FSMContext):
    currency = callback.data[2:]
    provider = "send" if currency == "send" else "xrocket"
    if currency == "send":
        currency = "usdt"
    if currency not in ("stars", "usdt"):
        return await callback.answer("Неизвестный способ оплаты", show_alert=True)

    await state.set_state(TopUp.amount)
    await state.update_data(currency=currency, provider=provider)
    hint = (
        "звёзд (целое число от 1 до 10000)"
        if currency == "stars"
        else f"{CRYPTO} (например 1.5)"
    )
    await callback.bot.send_message(
        callback.from_user.id,
        f"Напиши сумму в {hint}.\nОтмена: /cancel",
    )
    await callback.answer()


@router.message(TopUp.amount, F.text, ~F.text.startswith("/"))
async def topup_amount(message: Message, state: FSMContext):
    data = await state.get_data()
    currency = data.get("currency")
    amount = parse_amount(message.text, currency)

    if amount is None or (
        currency == "stars" and amount > 10000
    ):
        return await message.answer(
            "Неверная сумма. Напиши ещё раз или /cancel."
        )

    touch_user(message.from_user)
    await state.clear()

    if currency == "stars":
        return await message.answer_invoice(
            title="Пополнение баланса",
            description=f"{amount} звёзд на баланс магазина",
            payload=f"topup:{message.from_user.id}:{amount}",
            currency="XTR",
            provider_token="",
            prices=[LabeledPrice(label="Пополнение", amount=amount)],
        )

    try:
        invoice_id, link = await create_crypto_invoice(
            message.from_user.id, amount, data.get("provider", "xrocket")
        )
    except Exception:
        log.exception("Не удалось создать счёт")
        return await message.answer(
            "Не получилось создать счёт. Попробуй позже. "
            "Если ошибка повторяется, обратись к администратору."
        )

    await message.answer(
        f"Счёт на {fmt(amount, 'usdt')} создан и действует 1 час.\n"
        "После оплаты баланс зачислится автоматически.",
        reply_markup=inline_kb(
            [("💎 Оплатить", link)],
            [("🔄 Проверить оплату", f"c:{invoice_id}")],
        ),
    )


@router.callback_query(F.data.startswith("c:"))
async def check_button(callback: CallbackQuery):
    invoice_id = callback.data[2:]
    invoice = db.execute(
        "SELECT * FROM invoices WHERE id=? AND user_id=?",
        (invoice_id, callback.from_user.id),
    ).fetchone()

    if not invoice:
        return await callback.answer("Счёт не найден", show_alert=True)
    if invoice["status"] == "paid":
        return await callback.answer("Уже зачислено ✅", show_alert=True)
    if invoice["status"] in ("expired", "cancelled"):
        return await callback.answer("Счёт больше не действует", show_alert=True)

    try:
        status = await check_invoice(callback.bot, invoice_id)
    except Exception:
        log.exception("Ошибка ручной проверки счёта %s", invoice_id)
        return await callback.answer(
            "Не удалось проверить оплату. Попробуй позже.",
            show_alert=True,
        )

    messages = {
        "paid": "Оплачено и зачислено ✅",
        "expired": "Срок действия счёта истёк",
        "cancelled": "Счёт отменён",
    }
    await callback.answer(
        messages.get(status, "Оплата пока не поступила"),
        show_alert=True,
    )


# -------------------- ADMIN --------------------

admin_router = Router()
admin_router.message.filter(
    F.chat.type == "private",
    lambda message: is_admin(message.from_user),
)


@admin_router.message(Command("admin"))
async def admin_help(message: Message):
    await message.answer(
        "⚙️ <b>Админ-панель</b>\n\n"
        "<b>Каталоги</b>\n"
        "/addcat — новый каталог с превью\n"
        "/cats — список каталогов\n"
        "/renamecat ID название\n"
        "/catpreview ID — заменить превью\n"
        "/delcat ID — удалить (товары уйдут в «Разное»)\n\n"
        "<b>Товары</b>\n"
        "/edit — изменить товар: каталог → товар → кнопки\n"
        "\n<b>Проверка прокси</b>\n"
        "/parspass пароль — пароль для клиентов\n"
        "/parsusers — кто получил доступ\n"
        "/parsrevoke ID — забрать доступ\n"
        "/pars — открыть панель\n"
        "/add — добавить товар\n"
        "/rename ID название — изменить название\n"
        "/preview ID — превью товара\n"
        "/move ID_товара ID_каталога\n"
        "/list — список товаров\n"
        "/del ID — скрыть товар\n"
        "/price ID stars 50 — цена в звёздах\n"
        "/price ID usdt 1.5 — цена в USDT\n"
        "/desc ID текст — изменить описание\n\n"
        "/user @ник — профиль пользователя\n"
        "/balance @ник +100 stars — начислить звёзды\n"
        "/balance @ник -2.5 usdt — списать USDT\n"
        "/setnick @ник НовыйНик\n"
        "/banner раздел — заменить гифку раздела\n"
        "/banner раздел off — убрать гифку\n\n"
        "/cancel — отменить ввод"
    )


@admin_router.message(Command("add"))
async def add_start(message: Message, state: FSMContext):
    await state.clear()
    catalogs = db.execute("SELECT * FROM catalogs WHERE active=1 ORDER BY id").fetchall()
    if not catalogs:
        await state.set_state(AddProduct.name)
        return await message.answer(
            "Каталогов пока нет (создать: /addcat), товар попадёт в «Разное».\n"
            "Название товара? (/cancel — отмена)"
        )
    await state.set_state(AddProduct.catalog)
    rows = [[(row["name"], f"ac:{row['id']}")] for row in catalogs[:90]]
    rows.append([(OTHER, "ac:0")])
    await message.answer("В какой каталог добавить товар?", reply_markup=inline_kb(*rows))


@admin_router.callback_query(AddProduct.catalog, F.data.startswith("ac:"))
async def add_choose_catalog(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user):
        return await callback.answer()
    value = callback.data[3:]
    if not value.isdecimal() or (int(value) and not get_catalog(int(value))):
        return await callback.answer("Такого каталога нет", show_alert=True)
    await state.update_data(category_id=int(value))
    await state.set_state(AddProduct.name)
    await callback.bot.send_message(callback.from_user.id, "Название товара? (/cancel — отмена)")
    await callback.answer()


def media_value(message: Message):
    """'тип:file_id' из присланного гиф/видео/фото или None."""
    if message.animation:
        return f"animation:{message.animation.file_id}"
    if message.video:
        return f"video:{message.video.file_id}"
    if message.photo:
        return f"photo:{message.photo[-1].file_id}"
    return None


@admin_router.message(Command("addcat"))
async def addcat_start(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(CatalogForm.name)
    await message.answer("Название каталога? (/cancel — отмена)")


@admin_router.message(CatalogForm.name, F.text, ~F.text.startswith("/"))
async def addcat_name(message: Message, state: FSMContext):
    name = message.text.strip()[:40]
    if not name:
        return await message.answer("Напиши название.")
    await state.update_data(name=name)
    await state.set_state(CatalogForm.preview)
    await message.answer("Пришли превью: гиф, фото или видео. Без превью: /skip")


@admin_router.message(CatalogForm.preview)
async def addcat_preview(message: Message, state: FSMContext):
    preview = "" if message.text == "/skip" else media_value(message)
    if preview is None:
        return await message.answer("Нужны гиф, фото или видео. Или /skip")
    name = (await state.get_data())["name"]
    catalog_id = db.execute(
        "INSERT INTO catalogs(name, preview) VALUES(?,?)", (name, preview)
    ).lastrowid
    await state.clear()
    await message.answer(
        f"✅ Каталог #{catalog_id} создан. Добавить в него товар: /add", reply_markup=MENU
    )


@admin_router.message(Command("cats"))
async def list_catalogs(message: Message):
    rows = db.execute("SELECT * FROM catalogs WHERE active=1 ORDER BY id").fetchall()
    lines = [
        f"#{r['id']} {r['name']} — товаров: {count_products(r['id'])}"
        f"{'' if r['preview'] else ' (без своего превью)'}"
        for r in rows
    ]
    await message.answer(("\n".join(lines) or "Каталогов нет. /addcat")[:4096], parse_mode=None)


@admin_router.message(Command("renamecat"))
async def rename_catalog(message: Message, command: CommandObject):
    parts = (command.args or "").split(maxsplit=1)
    if len(parts) != 2 or not parts[0].isdecimal():
        return await message.answer("Пример: /renamecat 1 Новое название")
    changed = db.execute(
        "UPDATE catalogs SET name=? WHERE id=? AND active=1",
        (parts[1].strip()[:40], int(parts[0])),
    ).rowcount
    await message.answer("✅ Переименован." if changed else "Каталог не найден.")


@admin_router.message(Command("delcat"))
async def delete_catalog(message: Message, command: CommandObject):
    value = (command.args or "").strip()
    if not value.isdecimal() or not get_catalog(int(value)):
        return await message.answer("Пример: /delcat 1 (номера: /cats)")
    db.execute("UPDATE catalogs SET active=0 WHERE id=?", (int(value),))
    db.execute("UPDATE products SET category_id=0 WHERE category_id=?", (int(value),))
    await message.answer("🗑 Каталог удалён, его товары теперь в «Разное».")


@admin_router.message(Command("rename"))
async def rename_product(message: Message, command: CommandObject):
    parts = (command.args or "").split(maxsplit=1)
    if len(parts) != 2 or not parts[0].isdecimal():
        return await message.answer("Пример: /rename 3 Новое название (номера: /list)")
    changed = db.execute(
        "UPDATE products SET name=? WHERE id=? AND active=1",
        (parts[1].strip()[:40], int(parts[0])),
    ).rowcount
    await message.answer("✅ Название изменено." if changed else "Товар не найден. /list")


# --- редактирование товара: каталог -> товар -> действие ---

admin_router.callback_query.filter(lambda callback: is_admin(callback.from_user))
EDIT_PAGE = 8
PROMPTS = {
    "name": "Напиши новое название (до 40 символов).",
    "description": "Напиши новое описание.",
    "price_stars": "Новая цена в звёздах (0 — не продавать за звёзды).",
    "price_usdt": "Новая цена в USDT, например 1.5 (0 — не продавать за крипту).",
    "stock": "Сколько штук в наличии? (-1 — бесконечно, 0 — нет в наличии)",
}


def edit_catalogs():
    """(текст, кнопки) выбора каталога. None, если товаров и каталогов нет."""
    rows = [
        [(row["name"], f"ec:{row['id']}:0")]
        for row in db.execute("SELECT * FROM catalogs WHERE active=1 ORDER BY id LIMIT 90")
    ]
    if db.execute(f"SELECT 1 FROM products WHERE active=1 AND {NO_CATALOG}").fetchone():
        rows.append([(OTHER, "ec:0:0")])
    if not rows:
        return None
    return "✏️ Выбери каталог:", inline_kb(*rows)


def edit_list(catalog_id: int, page: int):
    where, args = ("category_id=?", (catalog_id,)) if catalog_id else (NO_CATALOG, ())
    products = db.execute(
        f"SELECT * FROM products WHERE active=1 AND {where} ORDER BY id DESC", args
    ).fetchall()
    pages = max(1, (len(products) + EDIT_PAGE - 1) // EDIT_PAGE)
    page %= pages
    rows = [
        [(p["name"], f"ep:{p['id']}")]
        for p in products[page * EDIT_PAGE:(page + 1) * EDIT_PAGE]
    ]
    if pages > 1:
        rows.append([
            ("◀️", f"ec:{catalog_id}:{(page - 1) % pages}"),
            (f"{page + 1} / {pages}", "ct:noop"),
            ("▶️", f"ec:{catalog_id}:{(page + 1) % pages}"),
        ])
    if catalog_id:
        rows.append([("🖼 Сменить картинку каталога", f"ecp:{catalog_id}")])
    rows.append([("⬅️ К каталогам", "el")])
    text = "✏️ Выбери товар:" if products else "В этом каталоге нет товаров. /add"
    return text, inline_kb(*rows)


def edit_card(product_id: int):
    p = db.execute("SELECT * FROM products WHERE id=? AND active=1", (product_id,)).fetchone()
    if not p:
        return None
    catalog_id = p["category_id"] if get_catalog(p["category_id"]) else 0
    stock = "∞" if p["stock"] < 0 else p["stock"]
    text = (
        f"✏️ <b>{html.escape(p['name'])}</b>\n\n"
        f"{html.escape(p['description'][:1500])}\n\n"
        f"💵 {price_line(p)}\n📦 В наличии: {stock}"
    )
    i = p["id"]
    return text, inline_kb(
        [("Название", f"ef:{i}:name"), ("Описание", f"ef:{i}:description")],
        [("Цена ⭐", f"ef:{i}:price_stars"), ("Цена USDT", f"ef:{i}:price_usdt")],
        [("Количество", f"ef:{i}:stock"), ("Превью", f"ef:{i}:preview")],
        [("🗑 Удалить", f"ed:{i}")],
        [("⬅️ Назад", f"ec:{catalog_id}:0")],
    )


async def show_edit(callback: CallbackQuery, view):
    if not view:
        return await callback.answer("Уже удалено. Открой /edit заново", show_alert=True)
    try:
        await callback.message.edit_text(view[0], reply_markup=view[1])
    except Exception as exc:
        if "message is not modified" not in str(exc):
            await callback.bot.send_message(callback.from_user.id, view[0], reply_markup=view[1])
    await callback.answer()


@admin_router.message(Command("edit"))
async def edit_start(message: Message, state: FSMContext):
    await state.clear()
    view = edit_catalogs()
    if not view:
        return await message.answer("Пока нечего менять. /addcat, /add")
    await message.answer(view[0], reply_markup=view[1])


@admin_router.callback_query(F.data == "el")
async def edit_back(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await show_edit(callback, edit_catalogs())


@admin_router.callback_query(F.data.startswith("ec:"))
async def edit_open_catalog(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    _, catalog_id, page = callback.data.split(":")
    await show_edit(callback, edit_list(int(catalog_id), int(page)))


@admin_router.callback_query(F.data.startswith("ecp:"))
async def edit_catalog_preview(callback: CallbackQuery, state: FSMContext):
    catalog_id = int(callback.data[4:])
    if not db.execute("SELECT 1 FROM catalogs WHERE id=? AND active=1", (catalog_id,)).fetchone():
        return await callback.answer("Каталог не найден", show_alert=True)
    await state.clear()
    await state.set_state(Preview.media)
    await state.update_data(table="catalogs", item_id=catalog_id)
    await callback.bot.send_message(
        callback.from_user.id,
        "Пришли новую гифку, фото или видео для каталога. Убрать: /skip\nОтмена: /cancel",
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("ep:"))
async def edit_open_product(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await show_edit(callback, edit_card(int(callback.data[3:])))


@admin_router.callback_query(F.data.startswith("ef:"))
async def edit_field(callback: CallbackQuery, state: FSMContext):
    _, product_id, field = callback.data.split(":")
    if (field != "preview" and field not in PROMPTS) or not edit_card(int(product_id)):
        return await callback.answer("Открой /edit заново", show_alert=True)
    await state.clear()
    if field == "preview":
        await state.set_state(Preview.media)
        await state.update_data(table="products", item_id=int(product_id))
        prompt = "Пришли гиф, фото или видео. Убрать превью: /skip"
    else:
        await state.set_state(EditProduct.value)
        await state.update_data(item_id=int(product_id), field=field)
        prompt = PROMPTS[field]
    await callback.bot.send_message(callback.from_user.id, f"{prompt}\nОтмена: /cancel")
    await callback.answer()


@admin_router.message(EditProduct.value, F.text, ~F.text.startswith("/"))
async def edit_save(message: Message, state: FSMContext):
    data = await state.get_data()
    field, product_id, raw = data["field"], data["item_id"], message.text.strip()
    product = db.execute(
        "SELECT * FROM products WHERE id=? AND active=1", (product_id,)
    ).fetchone()
    if not product or field not in PROMPTS:
        await state.clear()
        return await message.answer("Товар уже удалён.")
    if field in ("name", "description"):
        value = raw[:40 if field == "name" else 3000]
        if not value:
            return await message.answer(PROMPTS[field])
    elif field == "stock":
        try:
            value = int(raw)
        except ValueError:
            value = -2
        if not -1 <= value <= 1_000_000:
            return await message.answer("Нужно целое число: -1, 0 или больше.")
    else:
        currency = "stars" if field == "price_stars" else "usdt"
        value = 0 if raw == "0" else parse_amount(raw, currency)
        if value is None:
            return await message.answer("Неверная цена, напиши ещё раз.")
        other = product["price_usdt" if currency == "stars" else "price_stars"]
        if not value and not other:
            return await message.answer("Должна остаться хотя бы одна цена.")
    # field проверен по списку PROMPTS выше
    db.execute(f"UPDATE products SET {field}=? WHERE id=?", (value, product_id))
    await state.clear()
    text, keyboard = edit_card(product_id)
    await message.answer("✅ Сохранено.")
    await message.answer(text, reply_markup=keyboard)


@admin_router.callback_query(F.data.startswith("ed:"))
async def edit_delete_ask(callback: CallbackQuery):
    product_id = int(callback.data[3:])
    if not edit_card(product_id):
        return await callback.answer("Уже удалено", show_alert=True)
    await show_edit(callback, ("Точно удалить товар?", inline_kb(
        [("🗑 Да, удалить", f"ey:{product_id}")], [("⬅️ Нет", f"ep:{product_id}")]
    )))


@admin_router.callback_query(F.data.startswith("ey:"))
async def edit_delete(callback: CallbackQuery):
    db.execute("UPDATE products SET active=0 WHERE id=?", (int(callback.data[3:]),))
    await show_edit(callback, edit_catalogs() or ("🗑 Удалено. Товаров больше нет.", inline_kb()))


@admin_router.message(Command("move"))
async def move_product(message: Message, command: CommandObject):
    parts = (command.args or "").split()
    if len(parts) != 2 or not all(p.isdecimal() for p in parts):
        return await message.answer("Пример: /move 3 1 (товар 3 в каталог 1; 0 — «Разное»)")
    product_id, catalog_id = map(int, parts)
    if catalog_id and not get_catalog(catalog_id):
        return await message.answer("Каталог не найден. /cats")
    changed = db.execute(
        "UPDATE products SET category_id=? WHERE id=? AND active=1", (catalog_id, product_id)
    ).rowcount
    await message.answer("✅ Перемещён." if changed else "Товар не найден. /list")


async def ask_preview(message: Message, command: CommandObject, state: FSMContext, table: str):
    value = (command.args or "").strip()
    found = value.isdecimal() and db.execute(
        f"SELECT 1 FROM {table} WHERE id=? AND active=1", (int(value),)
    ).fetchone()
    if not found:
        return await message.answer(
            f"Пример: /{command.command} 1 (номера: {'/cats' if table == 'catalogs' else '/list'})"
        )
    await state.clear()
    await state.set_state(Preview.media)
    await state.update_data(table=table, item_id=int(value))
    await message.answer("Пришли гиф, фото или видео. Убрать превью: /skip, отмена: /cancel")


@admin_router.message(Command("catpreview"))
async def catalog_preview(message: Message, command: CommandObject, state: FSMContext):
    await ask_preview(message, command, state, "catalogs")


@admin_router.message(Command("preview"))
async def product_preview(message: Message, command: CommandObject, state: FSMContext):
    await ask_preview(message, command, state, "products")


@admin_router.message(Preview.media)
async def save_preview(message: Message, state: FSMContext):
    preview = "" if message.text == "/skip" else media_value(message)
    if preview is None:
        return await message.answer("Нужны гиф, фото или видео. /skip — убрать, /cancel — отмена")
    data = await state.get_data()
    table = "catalogs" if data["table"] == "catalogs" else "products"
    db.execute(f"UPDATE {table} SET preview=? WHERE id=?", (preview, data["item_id"]))
    await state.clear()
    await message.answer("✅ Превью сохранено." if preview else "✅ Превью убрано.")


@admin_router.message(AddProduct.name, F.text, ~F.text.startswith("/"))
async def add_name(message: Message, state: FSMContext):
    name = message.text.strip()
    if not name:
        return await message.answer("Название не может быть пустым.")
    await state.update_data(name=name[:40])
    await state.set_state(AddProduct.description)
    await message.answer("Описание товара?")


@admin_router.message(AddProduct.description, F.text, ~F.text.startswith("/"))
async def add_description(message: Message, state: FSMContext):
    await state.update_data(description=message.text.strip()[:3000])
    await state.set_state(AddProduct.price_stars)
    await message.answer("Цена в звёздах ⭐? (0 — отключить)")


@admin_router.message(AddProduct.price_stars, F.text, ~F.text.startswith("/"))
async def add_price_stars(message: Message, state: FSMContext):
    raw = message.text.strip()
    price = 0 if raw == "0" else parse_amount(raw, "stars")
    if price is None:
        return await message.answer("Укажи целое число, например 50 или 0.")
    await state.update_data(price_stars=price)
    await state.set_state(AddProduct.price_usdt)
    await message.answer(f"Цена в {CRYPTO}? Например 1.5; 0 — отключить.")


@admin_router.message(AddProduct.price_usdt, F.text, ~F.text.startswith("/"))
async def add_price_usdt(message: Message, state: FSMContext):
    raw = message.text.strip()
    price = 0 if raw == "0" else parse_amount(raw, "usdt")
    if price is None:
        return await message.answer("Укажи число, например 1.5 или 0.")

    data = await state.get_data()
    if not price and not data.get("price_stars"):
        return await message.answer("Обе цены не могут быть 0.")

    await state.update_data(price_usdt=price)
    await state.set_state(AddProduct.stock)
    await message.answer("Сколько штук в наличии? -1 означает безлимитно.")


@admin_router.message(AddProduct.stock, F.text, ~F.text.startswith("/"))
async def add_stock(message: Message, state: FSMContext):
    try:
        stock = int(message.text.strip())
    except ValueError:
        return await message.answer("Укажи целое число: например 10 или -1.")

    if not (stock == -1 or 0 < stock <= 1_000_000):
        return await message.answer("Укажи число больше 0 или -1.")

    await state.update_data(stock=stock)
    await state.set_state(AddProduct.content)
    await message.answer(
        "Что получит покупатель после оплаты? Пришли текст, фото, видео или документ."
    )


@admin_router.message(AddProduct.content)
async def add_content(message: Message, state: FSMContext):
    if message.text and not message.text.startswith("/"):
        kind, file_id, content = "text", None, message.text
    elif message.photo:
        kind, file_id, content = "photo", message.photo[-1].file_id, message.caption or ""
    elif message.video:
        kind, file_id, content = "video", message.video.file_id, message.caption or ""
    elif message.document:
        kind, file_id, content = "document", message.document.file_id, message.caption or ""
    else:
        return await message.answer(
            "Пришли текст, фото, видео или документ. /cancel — отмена."
        )

    data = await state.get_data()
    product_id = db.execute(
        """INSERT INTO products
        (name,description,price_stars,price_usdt,stock,kind,file_id,content,category_id)
        VALUES(?,?,?,?,?,?,?,?,?)""",
        (
            data["name"], data["description"], data["price_stars"],
            data["price_usdt"], data["stock"], kind, file_id, content,
            data.get("category_id", 0),
        ),
    ).lastrowid

    await state.clear()
    await message.answer(
        f"✅ Товар #{product_id} добавлен. Своё превью: /preview {product_id}",
        reply_markup=MENU,
    )


@admin_router.message(Command("list"))
async def list_products(message: Message):
    products = db.execute(
        "SELECT * FROM products ORDER BY id DESC LIMIT 60"
    ).fetchall()
    lines = [
        f"#{p['id']} {p['name']} — {price_line(p)}, "
        f"остаток: {'∞' if p['stock'] < 0 else p['stock']}, "
        f"{'активен' if p['active'] else 'скрыт'}"
        for p in products
    ]
    await message.answer(
        ("\n".join(lines) or "Товаров пока нет.")[:4096],
        parse_mode=None,
    )


@admin_router.message(Command("del"))
async def delete_product(message: Message, command: CommandObject):
    raw = (command.args or "").strip()
    if not raw.isdecimal():
        return await message.answer("Пример: /del 3")
    changed = db.execute(
        "UPDATE products SET active=0 WHERE id=? AND active=1",
        (int(raw),),
    ).rowcount
    await message.answer("🗑 Товар скрыт." if changed else "Товар не найден.")


@admin_router.message(Command("price"))
async def set_price(message: Message, command: CommandObject):
    parts = (command.args or "").split()
    if (
        len(parts) != 3
        or not parts[0].isdecimal()
        or parts[1].lower() not in ("stars", "usdt")
    ):
        return await message.answer(
            "Пример: /price 3 stars 50 или /price 3 usdt 1.5"
        )

    product_id = int(parts[0])
    currency = parts[1].lower()
    raw = parts[2]
    price = 0 if raw == "0" else parse_amount(raw, currency)
    product = db.execute(
        "SELECT * FROM products WHERE id=? AND active=1",
        (product_id,),
    ).fetchone()

    if price is None or not product:
        return await message.answer("Неверная цена или товар не найден.")

    other_price = product[
        "price_usdt" if currency == "stars" else "price_stars"
    ]
    if not price and not other_price:
        return await message.answer("У товара должна остаться хотя бы одна цена.")

    db.execute(
        f"UPDATE products SET price_{currency}=? WHERE id=?",
        (price, product_id),
    )
    await message.answer("✅ Цена изменена.")


@admin_router.message(Command("desc"))
async def set_description(message: Message, command: CommandObject):
    parts = (command.args or "").split(maxsplit=1)
    if len(parts) != 2 or not parts[0].isdecimal():
        return await message.answer("Пример: /desc 3 Новое описание")

    changed = db.execute(
        "UPDATE products SET description=? WHERE id=? AND active=1",
        (parts[1][:3000], int(parts[0])),
    ).rowcount
    await message.answer(
        "✅ Описание изменено." if changed else "Товар не найден."
    )


@admin_router.message(Command("user"))
async def user_info(message: Message, command: CommandObject):
    user = find_user((command.args or "").strip())
    if not user:
        return await message.answer(NOT_FOUND)

    username = f"@{user['username']}" if user["username"] else "нет"
    await message.answer(
        f"Ник: {user['nick']}\n"
        f"Username: {username}\n"
        f"ID: {user['id']}\n"
        f"{fmt(user['stars'], 'stars')} | {fmt(user['usdt'], 'usdt')}",
        parse_mode=None,
    )


@admin_router.message(Command("balance"))
async def change_balance(message: Message, command: CommandObject):
    parts = (command.args or "").split()
    if (
        len(parts) != 3
        or parts[1][:1] not in ("+", "-")
        or parts[2].lower() not in ("stars", "usdt")
    ):
        return await message.answer(
            "Пример: /balance @ник +100 stars или /balance @ник -2.5 usdt"
        )

    currency = parts[2].lower()
    amount = parse_amount(parts[1][1:], currency)
    user = find_user(parts[0])

    if not user:
        return await message.answer(NOT_FOUND)
    if amount is None:
        return await message.answer("Неверная сумма.")

    delta = amount if parts[1][0] == "+" else -amount
    changed = db.execute(
        f"""UPDATE users SET {currency}={currency}+?
        WHERE id=? AND {currency}+?>=0""",
        (delta, user["id"], delta),
    ).rowcount

    if not changed:
        return await message.answer("Недостаточно средств для списания.")

    updated = find_user(str(user["id"]))
    await message.answer(
        f"✅ Новый баланс: {fmt(updated[currency], currency)}"
    )


@admin_router.message(Command("setnick"))
async def set_nick(message: Message, command: CommandObject):
    parts = (command.args or "").split(maxsplit=1)
    if len(parts) != 2 or not 1 <= len(parts[1]) <= 32:
        return await message.answer("Пример: /setnick @ник НовыйНик")

    user = find_user(parts[0])
    if not user:
        return await message.answer(NOT_FOUND)

    db.execute(
        "UPDATE users SET nick=? WHERE id=?",
        (parts[1], user["id"]),
    )
    await message.answer("✅ Ник изменён.")


@admin_router.message(Command("banner"))
async def banner_start(message: Message, command: CommandObject, state: FSMContext):
    parts = (command.args or "").lower().split()
    if not parts or parts[0] not in BANNERS or parts[1:] not in ([], ["off"]):
        return await message.answer(
            "Пример: /banner catalog\nРазделы: " + ", ".join(BANNERS)
        )
    await state.clear()
    if parts[1:] == ["off"]:
        db.execute(
            "INSERT OR REPLACE INTO settings VALUES(?, 'off:')",
            (f"banner_{parts[0]}",),
        )
        return await message.answer("✅ Гифка убрана.")
    await state.set_state(Banner.media)
    await state.update_data(section=parts[0])
    await message.answer("Пришли гиф, фото или видео. Отмена: /cancel")


@admin_router.message(Banner.media)
async def banner_save(message: Message, state: FSMContext):
    if message.animation:
        value = f"animation:{message.animation.file_id}"
    elif message.video:
        value = f"video:{message.video.file_id}"
    elif message.photo:
        value = f"photo:{message.photo[-1].file_id}"
    else:
        return await message.answer("Нужны гиф, фото или видео. Отмена: /cancel")
    section = (await state.get_data())["section"]
    db.execute(
        "INSERT OR REPLACE INTO settings VALUES(?,?)",
        (f"banner_{section}", value),
    )
    await state.clear()
    await message.answer("✅ Гифка сохранена.")


# -------------------- PROXY CHECKER (/pars) --------------------

PARS_MAX_PROXIES = 1000
PARS_MAX_FILE = 1_000_000  # байт
PARS_TIMEOUT = 10  # секунд на один прокси
PARS_CONCURRENCY = 50
PARS_TEST_URL = "http://api.ipify.org"
PARS_BLOCKED = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
    "172.16.0.0/12", "192.168.0.0/16", "224.0.0.0/3",
)]
pars_attempts: dict = {}  # user_id -> (число ошибок, время блокировки)
pars_running: set = set()  # у кого сейчас идёт проверка
pars_slots = asyncio.Semaphore(PARS_CONCURRENCY)


def pars_hash(password: str) -> str:
    return hashlib.sha256(("pars:" + password).encode()).hexdigest()


def has_pars_access(user_id: int) -> bool:
    if user_id in ({ADMIN_ID} | EXTRA_ADMINS):
        return True
    return db.execute(
        "SELECT 1 FROM settings WHERE key=?", (f"pars_user_{user_id}",)
    ).fetchone() is not None


def parse_proxies(text: str):
    """(список прокси ip:port[:user:pass], число плохих строк)."""
    good, seen, bad = [], set(), 0
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(":")
        try:
            if len(parts) not in (2, 4):
                raise ValueError
            ip = ipaddress.ip_address(parts[0])
            port = int(parts[1])
            if not 1 <= port <= 65535 or ip.version != 4:
                raise ValueError
            if any(ip in net for net in PARS_BLOCKED):
                raise ValueError  # не проверяем внутренние адреса
            if len(parts) == 4 and not (parts[2] and parts[3]):
                raise ValueError
        except ValueError:
            bad += 1
            continue
        if line not in seen:
            seen.add(line)
            good.append(line)
    return good, bad


async def check_proxy(line: str):
    """(прокси, True/False, миллисекунды). Только HTTP-прокси."""
    parts = line.split(":")
    auth = f"{parts[2]}:{parts[3]}@" if len(parts) == 4 else ""
    url = f"http://{auth}{parts[0]}:{parts[1]}"
    started = time.monotonic()
    async with pars_slots:
        try:
            timeout = aiohttp.ClientTimeout(total=PARS_TIMEOUT)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(PARS_TEST_URL, proxy=url) as response:
                    answer = (await response.text()).strip()
                    ok = response.status == 200 and bool(answer)
        except Exception:
            ok = False
    return line, ok, int((time.monotonic() - started) * 1000)


PARS_HELP = (
    "🔎 <b>Проверка прокси</b>\n\n"
    "Пришли файл .txt (или сообщение) с прокси, по одному в строке:\n"
    "<code>ip:port:логин:пароль</code> или <code>ip:port</code>\n\n"
    f"До {PARS_MAX_PROXIES} штук. Проверяются HTTP-прокси.\n"
    "Выход: /cancel"
)


async def open_pars(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(Pars.wait)
    await message.answer(PARS_HELP)


@router.message(Command("pars"))
async def pars_start(message: Message, state: FSMContext):
    touch_user(message.from_user)
    if has_pars_access(message.from_user.id):
        return await open_pars(message, state)
    if not db.execute("SELECT 1 FROM settings WHERE key='pars_password'").fetchone():
        return await message.answer("Панель пока закрыта.")
    await state.clear()
    await state.set_state(Pars.password)
    await message.answer("Введи пароль. Отмена: /cancel")


@router.message(Pars.password, F.text, ~F.text.startswith("/"))
async def pars_password(message: Message, state: FSMContext):
    user_id = message.from_user.id
    fails, until = pars_attempts.get(user_id, (0, 0))
    if until > time.time():
        return await message.answer("Слишком много попыток. Подожди 10 минут.")
    row = db.execute("SELECT value FROM settings WHERE key='pars_password'").fetchone()
    entered = pars_hash(message.text.strip())
    try:
        await message.delete()  # пароль не должен оставаться в чате
    except Exception:
        pass
    if row and hmac.compare_digest(entered, row["value"]):
        pars_attempts.pop(user_id, None)
        db.execute("INSERT OR REPLACE INTO settings VALUES(?, ?)",
                   (f"pars_user_{user_id}", str(int(time.time()))))
        who = f"@{message.from_user.username}" if message.from_user.username else str(user_id)
        if ADMIN_ID:
            try:
                await message.bot.send_message(
                    ADMIN_ID, f"🔎 {who} получил доступ к панели проверки прокси",
                    parse_mode=None)
            except Exception:
                pass
        return await open_pars(message, state)
    fails += 1
    pars_attempts[user_id] = (fails, time.time() + 600 if fails >= 5 else 0)
    await message.answer("Неверный пароль.")


@router.message(Pars.wait)
async def pars_receive(message: Message, state: FSMContext):
    user_id = message.from_user.id
    if not has_pars_access(user_id):
        await state.clear()
        return await message.answer("Доступ закрыт.")
    if message.text and message.text.startswith("/"):
        return await message.answer("Пришли прокси или /cancel")
    if user_id in pars_running:
        return await message.answer("Предыдущая проверка ещё идёт, дождись результата.")
    if message.document:
        if (message.document.file_size or 0) > PARS_MAX_FILE:
            return await message.answer("Файл слишком большой (до 1 МБ).")
        buffer = io.BytesIO()
        await message.bot.download(message.document, destination=buffer)
        text = buffer.getvalue().decode("utf-8", errors="ignore")
    elif message.text:
        text = message.text
    else:
        return await message.answer("Нужен файл .txt или текст с прокси.")

    proxies, bad = parse_proxies(text)
    if not proxies:
        return await message.answer(
            "Не нашёл прокси в нужном формате.\n" + "Пример: 1.2.3.4:8080:логин:пароль")
    if len(proxies) > PARS_MAX_PROXIES:
        return await message.answer(f"Слишком много: максимум {PARS_MAX_PROXIES} за раз.")

    pars_running.add(user_id)
    await message.answer(
        f"⏳ Проверяю {len(proxies)} прокси"
        + (f" (пропущено строк с ошибкой: {bad})" if bad else "")
        + ". Это займёт пару минут, пришлю результат.")
    try:
        results = await asyncio.gather(*(check_proxy(p) for p in proxies))
    finally:
        pars_running.discard(user_id)
    working = sorted((r for r in results if r[1]), key=lambda r: r[2])
    report = (
        "📊 Результат проверки\n\n"
        f"Проверено: {len(results)}\nРабочих: {len(working)}\n"
        f"Нерабочих: {len(results) - len(working)}\n"
        + (f"Самый быстрый: {working[0][2]} мс" if working else "")
    )
    await message.answer(report)
    if working:
        data = "\n".join(r[0] for r in working).encode()
        await message.answer_document(BufferedInputFile(data, "working_proxies.txt"),
                                      caption="Рабочие прокси, от быстрых к медленным")
    await state.clear()


@admin_router.message(Command("parspass"))
async def set_pars_password(message: Message, command: CommandObject):
    password = (command.args or "").strip()
    try:
        await message.delete()
    except Exception:
        pass
    if len(password) < 6:
        return await message.answer("Пример: /parspass МойПароль123 (минимум 6 символов)")
    db.execute("INSERT OR REPLACE INTO settings VALUES('pars_password', ?)", (pars_hash(password),))
    await message.answer("✅ Пароль для клиентов установлен. Твоё сообщение с ним удалено.")


@admin_router.message(Command("parsusers"))
async def pars_users(message: Message):
    rows = db.execute(
        """SELECT u.id, u.username, u.nick FROM settings s
        LEFT JOIN users u ON s.key='pars_user_'||u.id
        WHERE s.key LIKE 'pars_user_%'"""
    ).fetchall()
    lines = [f"{r['id']} @{r['username'] or '-'} {r['nick'] or ''}" for r in rows if r["id"]]
    await message.answer(("\n".join(lines) or "Никто пока не заходил.")[:4096], parse_mode=None)


@admin_router.message(Command("parsrevoke"))
async def pars_revoke(message: Message, command: CommandObject):
    value = (command.args or "").strip()
    if not value.isdecimal():
        return await message.answer("Пример: /parsrevoke 123456 (ID из /parsusers)")
    changed = db.execute("DELETE FROM settings WHERE key=?", (f"pars_user_{int(value)}",)).rowcount
    await message.answer("✅ Доступ закрыт." if changed else "Такого пользователя нет.")


# -------------------- MINI APP (веб-сервер) --------------------

media_cache: dict = {}  # file_id -> (content-type, байты), чтобы не качать каждый раз
MEDIA_CACHE_LIMIT = 64


def check_init_data(init_data: str):
    """Проверяет подпись Telegram и возвращает данные пользователя или None."""
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
        received = pairs.pop("hash", "")
        check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calculated = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not received or not hmac.compare_digest(calculated, received):
            return None
        if time.time() - int(pairs.get("auth_date", "0")) > 86400:
            return None
        user = json.loads(pairs["user"])
        return user if isinstance(user.get("id"), int) else None
    except (ValueError, KeyError, TypeError):
        return None


def web_user(request):
    return check_init_data(request.headers.get("X-Init-Data", ""))


def web_resolve(preview: str):
    """('local', путь) или (тип, file_id) для превью; None, если картинки нет."""
    if not preview:
        row = db.execute("SELECT value FROM settings WHERE key='banner_catalog'").fetchone()
        if row and row["value"].startswith("off:"):
            return None
        preview = row["value"] if row else ""
    kind, _, file_id = preview.partition(":")
    if kind in ("animation", "photo", "video") and file_id:
        return kind, file_id
    path = os.path.join(MEDIA_DIR, BANNERS["catalog"] or "")
    return ("local", path) if BANNERS["catalog"] and os.path.isfile(path) else None


def media_type(resolved) -> str:
    if not resolved:
        return ""
    return "image" if resolved[0] == "photo" else "video"


def web_shop(user_id: int) -> dict:
    user = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    catalogs = []
    for catalog_id, name, preview in shop_catalogs():
        where, args = products_filter(catalog_id)
        products = db.execute(
            f"SELECT * FROM products WHERE {where} ORDER BY id DESC LIMIT 200", args
        ).fetchall()
        catalogs.append({
            "id": catalog_id, "name": name,
            "mt": media_type(web_resolve(preview)),
            "products": [{
                "id": p["id"], "name": p["name"], "description": p["description"],
                "stars": p["price_stars"], "usdt": p["price_usdt"] / MICRO,
                "stock": p["stock"],
                "mt": media_type(web_resolve(
                    p["preview"] or (get_catalog(p["category_id"]) or {"preview": ""})["preview"]
                )),
            } for p in products],
        })
    return {
        "user": {"nick": user["nick"] if user else "", "stars": user["stars"] if user else 0,
                 "usdt": (user["usdt"] if user else 0) / MICRO},
        "catalogs": catalogs, "max_quantity": MAX_QUANTITY, "crypto": CRYPTO,
    }


def page_version() -> str:
    try:
        with open(os.path.join(WEBAPP_DIR, "index.html"), "rb") as f:
            return hashlib.md5(f.read()).hexdigest()[:8]
    except OSError:
        return "нет файла"


async def web_index(request):
    return web.FileResponse(os.path.join(WEBAPP_DIR, "index.html"),
                            headers={"Cache-Control": "no-cache"})


async def web_api_shop(request):
    user = web_user(request)
    if not user:
        return web.json_response({"error": "auth"}, status=401)
    touch_user(types.SimpleNamespace(
        id=user["id"], username=user.get("username"),
        full_name=(user.get("first_name", "") + " " + user.get("last_name", "")).strip() or "User",
    ))
    data = web_shop(user["id"])
    data["admin"] = user["id"] in ({ADMIN_ID} | EXTRA_ADMINS) - {0}
    return web.json_response(data, headers={"Cache-Control": "no-store"})


async def web_api_media(request):
    if not web_user(request):
        return web.Response(status=401)
    which, ident = request.match_info["which"], request.match_info["id"]
    if not ident.isdecimal() or which not in ("c", "p"):
        return web.Response(status=404)
    ident = int(ident)
    if which == "c":
        row = get_catalog(ident) if ident else None
        preview = row["preview"] if row else ""
    else:
        row = db.execute("SELECT * FROM products WHERE id=? AND active=1", (ident,)).fetchone()
        if not row:
            return web.Response(status=404)
        catalog_row = get_catalog(row["category_id"])
        preview = row["preview"] or (catalog_row["preview"] if catalog_row else "")
    resolved = web_resolve(preview)
    if not resolved:
        return web.Response(status=404)
    if resolved[0] == "local":
        return web.FileResponse(resolved[1], headers={"Cache-Control": "private, max-age=3600"})
    kind, file_id = resolved
    if file_id not in media_cache:
        bot = request.app["bot"]
        try:
            info = await bot.get_file(file_id)
            buffer = io.BytesIO()
            await bot.download_file(info.file_path, destination=buffer)
        except Exception:
            log.warning("Не удалось скачать превью", exc_info=True)
            return web.Response(status=404)
        if len(media_cache) >= MEDIA_CACHE_LIMIT:
            media_cache.pop(next(iter(media_cache)))
        media_cache[file_id] = ("image/jpeg" if kind == "photo" else "video/mp4", buffer.getvalue())
    content_type, body = media_cache[file_id]
    return web.Response(body=body, content_type=content_type,
                        headers={"Cache-Control": "private, max-age=3600"})


MAX_UPLOAD = 20 * 1024 * 1024


async def web_api_preview(request):
    """Админ меняет картинку каталога или товара прямо из мини-аппа."""
    user = web_user(request)
    if not user:
        return web.json_response({"ok": False, "error": "auth"}, status=401)
    if user["id"] not in ({ADMIN_ID} | EXTRA_ADMINS) - {0}:
        return web.json_response({"ok": False, "error": "Только для админа"}, status=403)

    fields, body, content_type = {}, b"", ""
    try:
        reader = await request.multipart()
        async for part in reader:
            if part.name == "file":
                content_type = part.headers.get("Content-Type", "")
                while True:
                    chunk = await part.read_chunk(256 * 1024)
                    if not chunk:
                        break
                    body += chunk
                    if len(body) > MAX_UPLOAD:
                        return web.json_response({"ok": False, "error": "Файл больше 20 МБ"})
            elif part.name in ("which", "id", "remove"):
                fields[part.name] = (await part.text()).strip()
    except Exception:
        return web.json_response({"ok": False, "error": "Не удалось принять файл"})

    which, ident = fields.get("which"), fields.get("id", "")
    table = {"c": "catalogs", "p": "products"}.get(which)
    if not table or not ident.isdecimal() or not db.execute(
        f"SELECT 1 FROM {table} WHERE id=? AND active=1", (int(ident),)
    ).fetchone():
        return web.json_response({"ok": False, "error": "Не найдено"})

    if fields.get("remove") == "1":
        db.execute(f"UPDATE {table} SET preview='' WHERE id=?", (int(ident),))
        return web.json_response({"ok": True})

    if not body or not content_type.startswith(("image/", "video/")):
        return web.json_response({"ok": False, "error": "Нужна картинка, гиф или видео"})

    bot, chat = request.app["bot"], user["id"]
    try:
        if content_type == "image/gif":
            sent = await bot.send_animation(chat, BufferedInputFile(body, "preview.gif"))
            value = f"animation:{sent.animation.file_id}"
        elif content_type.startswith("video/"):
            sent = await bot.send_video(chat, BufferedInputFile(body, "preview.mp4"))
            value = f"video:{sent.video.file_id}"
        else:
            sent = await bot.send_photo(chat, BufferedInputFile(body, "preview.jpg"))
            value = f"photo:{sent.photo[-1].file_id}"
        try:
            await bot.delete_message(chat, sent.message_id)
        except Exception:
            pass
    except Exception:
        log.warning("Не удалось загрузить превью из мини-аппа", exc_info=True)
        return web.json_response({"ok": False, "error": "Telegram не принял файл"})

    db.execute(f"UPDATE {table} SET preview=? WHERE id=?", (value, int(ident)))
    return web.json_response({"ok": True})


async def web_api_buy(request):
    user = web_user(request)
    if not user:
        return web.json_response({"ok": False, "error": "Открой магазин из Telegram"}, status=401)
    try:
        data = await request.json()
        product_id, quantity, total = int(data["product_id"]), int(data["quantity"]), int(data["total"])
        currency = data["currency"]
        if currency not in ("stars", "usdt"):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        return web.json_response({"ok": False, "error": "Некорректные данные"}, status=400)
    tg_user = types.SimpleNamespace(
        id=user["id"], username=user.get("username"),
        full_name=(user.get("first_name", "") + " " + user.get("last_name", "")).strip() or "User",
    )
    touch_user(tg_user)
    order_id, error = buy(tg_user.id, product_id, currency, total, quantity)
    if error:
        return web.json_response({"ok": False, "error": error})
    await after_purchase(request.app["bot"], tg_user, order_id, product_id, currency, quantity, total)
    payload = web_shop(tg_user.id)
    return web.json_response({"ok": True, "user": payload["user"]})


async def start_web(bot: Bot):
    app = web.Application()
    app["bot"] = bot
    app.router.add_get("/", web_index)
    app.router.add_get("/health", lambda request: web.Response(text="ok " + page_version()))
    app.router.add_get("/api/shop", web_api_shop)
    app.router.add_get("/media/{which}/{id}", web_api_media)
    app.router.add_post("/api/buy", web_api_buy)
    app.router.add_post("/api/preview", web_api_preview)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", WEB_PORT).start()
    log.info("Мини-апп: %s (порт %s), версия страницы %s", WEBAPP_URL, WEB_PORT, page_version())
    return runner


@router.message(Command("shop"))
async def open_shop(message: Message):
    touch_user(message.from_user)
    if not WEBAPP_URL:
        return await message.answer("Магазин-приложение пока не подключено. Используй меню ниже.")
    await message.answer(
        "✨ Открой магазин кнопкой ниже:",
        reply_markup=inline_kb([("🛍 Открыть магазин", f"webapp:{WEBAPP_URL}/")]),
    )


# -------------------- MAIN --------------------

async def main():
    if not BOT_TOKEN or ":" not in BOT_TOKEN:
        raise SystemExit("Ошибка: задай корректную переменную BOT_TOKEN.")
    if not ADMIN_ID:
        raise SystemExit("Ошибка: задай числовую переменную окружения ADMIN_ID.")
    if not (XROCKET_TOKEN or CRYPTOPAY_TOKEN):
        raise SystemExit(
            "Ошибка: задай CRYPTOPAY_TOKEN (Send) или XROCKET_TOKEN в переменных окружения Bothost."
        )

    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    init_db()
    migrate_db()
    logging.info("База: %s", DB_PATH)
    bot = Bot(
        BOT_TOKEN,
        default=DefaultBotProperties(parse_mode="HTML"),
    )
    dispatcher = Dispatcher()
    dispatcher.include_routers(router, admin_router)

    # Обычным пользователям показываем только общие команды.
    await bot.set_my_commands(
        [
            BotCommand(command="start", description="Открыть меню"),
            BotCommand(command="shop", description="Открыть магазин"),
            BotCommand(command="paysupport", description="Помощь с оплатой"),
        ],
        scope=BotCommandScopeDefault(),
    )

    # Админские команды видны только в личных чатах админов.
    for admin_id in ({ADMIN_ID} | EXTRA_ADMINS) - {0}:
        try:
            await bot.set_my_commands(
                [
                    BotCommand(command="start", description="Открыть меню"),
                    BotCommand(command="paysupport", description="Помощь с оплатой"),
                    BotCommand(command="admin", description="Админ-панель"),
                    BotCommand(command="addcat", description="Новый каталог"),
                    BotCommand(command="cats", description="Список каталогов"),
                    BotCommand(command="add", description="Добавить товар"),
                    BotCommand(command="edit", description="Изменить товар"),
                    BotCommand(command="pars", description="Проверка прокси"),
                    BotCommand(command="list", description="Список товаров"),
                ],
                scope=BotCommandScopeChat(chat_id=admin_id),
            )
        except Exception as exc:  # админ ещё не нажимал /start
            log.warning("Меню команд для %s не установлено: %s", admin_id, exc)

    runner = None
    if WEBAPP_URL:
        try:
            runner = await start_web(bot)
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
                text="Магазин", web_app=WebAppInfo(url=WEBAPP_URL + "/")))
        except Exception:
            log.exception("Мини-апп не запустился, бот работает без него")

    watcher = asyncio.create_task(invoice_watcher(bot))
    try:
        await dispatcher.start_polling(bot)
    finally:
        if runner:
            await runner.cleanup()
        watcher.cancel()
        await bot.session.close()
        db.close()


if __name__ == "__main__":
    asyncio.run(main())
