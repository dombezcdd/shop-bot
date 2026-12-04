"""Telegram-магазин: каталог, товары, баланс, Stars и xRocket Pay.

Переменные окружения:
  BOT_TOKEN       — токен Telegram-бота
  XROCKET_TOKEN   — токен xRocket Pay (обязательно)
  ADMIN_ID        — твой числовой Telegram ID (обязательно)
  DB_PATH         — путь к SQLite (необязательно, по умолчанию shop.db)
"""

import asyncio
import html
import logging
import os
import sqlite3
import time
import uuid
from decimal import Decimal, InvalidOperation

import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand, CallbackQuery, FSInputFile, KeyboardButton, LabeledPrice, Message,
    PreCheckoutQuery, ReplyKeyboardMarkup,
    BotCommandScopeDefault, BotCommandScopeChat,
)

# -------------------- CONFIG --------------------

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
XROCKET_TOKEN = os.getenv("XROCKET_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0").strip() or "0")
ADMIN_USERNAME = "bloya"  # контакт для вопросов по оплате
# bothost сохраняет при перезапуске только /app/data
DATA_DIR = os.getenv("DATA_DIR") or ("/app/data" if os.path.isdir("/app/data") else ".")
DB_PATH = os.getenv("DB_PATH") or os.path.join(DATA_DIR, "shop.db")
XROCKET_URL = "https://pay.api.xrocket.exchange"
CRYPTO = "USDT"
MICRO = 1_000_000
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
    """Администратор определяется только по числовому Telegram ID из ADMIN_ID."""
    return bool(ADMIN_ID and tg_user and tg_user.id == ADMIN_ID)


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

def buy(user_id: int, product_id: int, currency: str, shown_price: int):
    column = {"stars": "stars", "usdt": "usdt"}[currency]
    db.execute("BEGIN IMMEDIATE")
    try:
        product = db.execute(
            "SELECT * FROM products WHERE id=? AND active=1", (product_id,)
        ).fetchone()

        if not product or product["stock"] == 0:
            reason = "Товар закончился или удалён."
        elif product[f"price_{column}"] != shown_price:
            reason = "Цена изменилась. Открой товар заново."
        else:
            paid = db.execute(
                f"""UPDATE users SET {column}={column}-?
                WHERE id=? AND {column}>=?""",
                (shown_price, user_id, shown_price),
            ).rowcount

            if paid:
                if product["stock"] > 0:
                    db.execute(
                        "UPDATE products SET stock=stock-1 WHERE id=? AND stock>0",
                        (product_id,),
                    )
                order_id = db.execute(
                    """INSERT INTO orders
                    (user_id,product_id,currency,price,created)
                    VALUES(?,?,?,?,?)""",
                    (user_id, product_id, currency, shown_price, int(time.time())),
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


async def create_crypto_invoice(user_id: int, amount: int):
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
                        {"url": destination}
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
    name = State()
    description = State()
    price_stars = State()
    price_usdt = State()
    stock = State()
    content = State()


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


def catalog_page(page: int):
    """Клавиатура страницы каталога. None, если товаров нет."""
    total = db.execute(
        "SELECT COUNT(*) FROM products WHERE active=1 AND stock<>0"
    ).fetchone()[0]
    if not total:
        return None
    pages = (total + PAGE_SIZE - 1) // PAGE_SIZE
    page %= pages  # листание по кругу
    products = db.execute(
        """SELECT * FROM products WHERE active=1 AND stock<>0
        ORDER BY id DESC LIMIT ? OFFSET ?""",
        (PAGE_SIZE, page * PAGE_SIZE),
    ).fetchall()
    rows = [[(f"{p['name']} — {price_line(p)}", f"p:{p['id']}")] for p in products]
    if pages > 1:
        rows.append([
            ("◀️", f"pg:{(page - 1) % pages}"),
            (f"{page + 1} / {pages}", "pg:noop"),
            ("▶️", f"pg:{(page + 1) % pages}"),
        ])
    return inline_kb(*rows)


@router.message(F.text == "🛍 Товары")
async def catalog(message: Message, state: FSMContext):
    await state.clear()
    touch_user(message.from_user)
    keyboard = catalog_page(0)
    if not keyboard:
        return await answer_banner(message, "catalog", "Пока товаров нет.")
    await answer_banner(message, "catalog", "🛍 Выбери товар:", keyboard)


@router.callback_query(F.data.startswith("pg:"))
async def turn_page(callback: CallbackQuery):
    value = callback.data[3:]
    if not value.isdecimal():
        return await callback.answer()
    keyboard = catalog_page(int(value))
    if not keyboard:
        return await callback.answer("Товаров больше нет", show_alert=True)
    try:
        # меняем только кнопки, гифка и текст остаются на месте
        await callback.message.edit_reply_markup(reply_markup=keyboard)
    except Exception:
        log.warning("Не удалось перелистнуть каталог", exc_info=True)
        return await callback.answer("Открой каталог заново")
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

    stock_text = "∞" if product["stock"] < 0 else str(product["stock"])
    await callback.bot.send_message(
        callback.from_user.id,
        f"<b>{html.escape(product['name'])}</b>\n\n"
        f"{html.escape(product['description'])}\n\n"
        f"💵 Цена: {price_line(product)}\n"
        f"📦 В наличии: {stock_text}",
        reply_markup=inline_kb(*rows),
    )
    await callback.answer()


async def deliver(bot: Bot, user_id: int, product):
    caption = f"📦 {product['name']}\n\n{product['content']}"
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


@router.callback_query(F.data.startswith("b:"))
async def confirm_buy(callback: CallbackQuery):
    try:
        _, product_id, currency, price = callback.data.split(":")
        if currency not in ("stars", "usdt"):
            raise ValueError
        int(product_id)
        int(price)
    except ValueError:
        return await callback.answer("Некорректные данные", show_alert=True)

    await callback.bot.send_message(
        callback.from_user.id,
        f"Подтвердить покупку за {fmt(int(price), currency)}?",
        reply_markup=inline_kb(
            [("✅ Да, купить", f"y:{product_id}:{currency}:{price}")]
        ),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("y:"))
async def do_buy(callback: CallbackQuery):
    try:
        _, product_id, currency, price = callback.data.split(":")
        product_id, price = int(product_id), int(price)
        if currency not in ("stars", "usdt"):
            raise ValueError
    except ValueError:
        return await callback.answer("Некорректные данные", show_alert=True)

    touch_user(callback.from_user)
    order_id, error = buy(
        callback.from_user.id, product_id, currency, price
    )
    if error:
        return await callback.answer(error, show_alert=True)

    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    await callback.answer("Оплачено ✅")
    product = db.execute(
        "SELECT * FROM products WHERE id=?", (product_id,)
    ).fetchone()

    try:
        await deliver(callback.bot, callback.from_user.id, product)
    except Exception:
        log.exception("Не удалось выдать товар после заказа #%s", order_id)
        await callback.bot.send_message(
            callback.from_user.id,
            "Покупка сохранена, но автоматическая выдача не удалась. "
            "Напиши администратору.",
        )

    if ADMIN_ID:
        who = (
            f"@{callback.from_user.username}"
            if callback.from_user.username
            else str(callback.from_user.id)
        )
        try:
            await callback.bot.send_message(
                ADMIN_ID,
                f"🛒 Заказ #{order_id}: {who} купил "
                f"«{product['name']}» за {fmt(price, currency)}",
                parse_mode=None,
            )
        except Exception:
            log.exception("Не удалось уведомить администратора")


@router.message(F.text == "📦 Мои покупки")
async def my_orders(message: Message, state: FSMContext):
    await state.clear()
    orders = db.execute(
        """SELECT o.id, p.name FROM orders o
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
                [(f"#{row['id']} {row['name']}", f"o:{row['id']}")]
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
        """SELECT p.* FROM orders o
        JOIN products p ON p.id=o.product_id
        WHERE o.id=? AND o.user_id=?""",
        (order_id, callback.from_user.id),
    ).fetchone()

    if not product:
        return await callback.answer("Заказ не найден", show_alert=True)

    try:
        await deliver(callback.bot, callback.from_user.id, product)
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
            [("⭐ Звёздами", "t:stars")],
            [(f"💎 Криптой ({CRYPTO}, xRocket)", "t:usdt")],
        ),
    )


@router.callback_query(F.data.startswith("t:"))
async def topup_choose(callback: CallbackQuery, state: FSMContext):
    currency = callback.data[2:]
    if currency not in ("stars", "usdt"):
        return await callback.answer("Неизвестный способ оплаты", show_alert=True)

    await state.set_state(TopUp.amount)
    await state.update_data(currency=currency)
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
            message.from_user.id, amount
        )
    except Exception:
        log.exception("Не удалось создать xRocket invoice")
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
        "/add — добавить товар\n"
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
    await state.set_state(AddProduct.name)
    await message.answer("Название товара? (/cancel — отмена)")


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
        (name,description,price_stars,price_usdt,stock,kind,file_id,content)
        VALUES(?,?,?,?,?,?,?,?)""",
        (
            data["name"], data["description"], data["price_stars"],
            data["price_usdt"], data["stock"], kind, file_id, content,
        ),
    ).lastrowid

    await state.clear()
    await message.answer(
        f"✅ Товар #{product_id} добавлен.",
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


# -------------------- MAIN --------------------

async def main():
    if not BOT_TOKEN or ":" not in BOT_TOKEN:
        raise SystemExit("Ошибка: задай корректную переменную BOT_TOKEN.")
    if not ADMIN_ID:
        raise SystemExit("Ошибка: задай числовую переменную окружения ADMIN_ID.")
    if not XROCKET_TOKEN:
        raise SystemExit(
            "Ошибка: задай XROCKET_TOKEN в переменных окружения Bothost."
        )

    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    init_db()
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
            BotCommand(command="paysupport", description="Помощь с оплатой"),
        ],
        scope=BotCommandScopeDefault(),
    )

    # Админские команды видны только в личном чате с владельцем.
    if ADMIN_ID:
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="Открыть меню"),
                BotCommand(command="paysupport", description="Помощь с оплатой"),
                BotCommand(command="admin", description="Админ-панель"),
                BotCommand(command="add", description="Добавить товар"),
                BotCommand(command="list", description="Список товаров"),
            ],
            scope=BotCommandScopeChat(chat_id=ADMIN_ID),
        )
    else:
        log.warning("ADMIN_ID не задан: админские команды недоступны.")

    watcher = asyncio.create_task(invoice_watcher(bot))
    try:
        await dispatcher.start_polling(bot)
    finally:
        watcher.cancel()
        await bot.session.close()
        db.close()


if __name__ == "__main__":
    asyncio.run(main())
