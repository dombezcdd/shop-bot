"""Бот-магазин: меню, товары, баланс, пополнение звёздами и USDT (xRocket Pay)."""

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
    BotCommand, CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup,
    KeyboardButton, LabeledPrice, Message, PreCheckoutQuery, ReplyKeyboardMarkup,
)

# ================= НАСТРОЙКИ =================
# Токен бота от @BotFather
BOT_TOKEN = os.getenv("BOT_TOKEN", "ВСТАВЬ_ТОКЕН_БОТА")
# Токен приложения xRocket Pay. Репозиторий с этим файлом держать только приватным!
XROCKET_TOKEN = os.getenv("XROCKET_TOKEN") or "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJhcHBJZCI6IjMxMjM2MSIsImp0aSI6ImFwcDozMTIzNjE6MzI2ZTY2OGYtNjA4OC00MjU5LTg3ZTctZWU5OTJhMWM2Y2Q2IiwiaWF0IjoxNzk2Mzc5NDAyfQ.jAEyG4faBJC9yv6BLLVyMMG7gaV8r3B9vyL91kImlik"
ADMIN_USERNAME = "bloya"
DB_PATH = os.getenv("DB_PATH", "shop.db")
XROCKET_URL = "https://pay.api.xrocket.exchange"
CRYPTO = "USDT"
MEDIA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "media")
# раздел -> файл баннера из папки media (можно заменить командой /banner)
BANNERS = {"menu": None, "catalog": "catalog.mp4", "profile": "balance.mp4",
           "topup": "balance.mp4", "orders": None}
# =============================================

MICRO = 1_000_000  # USDT храним целым числом, чтобы не было ошибок округления
router = Router()
router.message.filter(F.chat.type == "private")

# ---------- база данных ----------
db: sqlite3.Connection


def init_db(path: str = DB_PATH):
    global db
    db = sqlite3.connect(path, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.executescript("""
    CREATE TABLE IF NOT EXISTS users(
        id INTEGER PRIMARY KEY, username TEXT, nick TEXT,
        stars INTEGER NOT NULL DEFAULT 0, usdt INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS products(
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, description TEXT,
        price_stars INTEGER, price_usdt INTEGER, stock INTEGER,
        kind TEXT, file_id TEXT, content TEXT, active INTEGER NOT NULL DEFAULT 1);
    CREATE TABLE IF NOT EXISTS orders(
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, product_id INTEGER,
        currency TEXT, price INTEGER, created INTEGER);
    CREATE TABLE IF NOT EXISTS invoices(
        id TEXT PRIMARY KEY, user_id INTEGER, amount INTEGER, link TEXT,
        status TEXT NOT NULL DEFAULT 'pending', created INTEGER);
    CREATE TABLE IF NOT EXISTS star_payments(
        charge_id TEXT PRIMARY KEY, user_id INTEGER, amount INTEGER, created INTEGER);
    CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
    """)


def touch_user(tg_user) -> sqlite3.Row:
    username = (tg_user.username or "").lower()
    if username:  # юзернейм мог перейти к другому человеку
        db.execute("UPDATE users SET username='' WHERE username=? AND id<>?", (username, tg_user.id))
    db.execute(
        "INSERT INTO users(id, username, nick) VALUES(?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET username=excluded.username",
        (tg_user.id, username, tg_user.full_name))
    return db.execute("SELECT * FROM users WHERE id=?", (tg_user.id,)).fetchone()


def is_admin(tg_user) -> bool:
    """Первый заход @bloya закрепляет админа за его числовым ID."""
    row = db.execute("SELECT value FROM settings WHERE key='admin_id'").fetchone()
    if row:
        return int(row["value"]) == tg_user.id
    if (tg_user.username or "").lower() == ADMIN_USERNAME.lower():
        db.execute("INSERT INTO settings VALUES('admin_id', ?)", (str(tg_user.id),))
        return True
    return False


def parse_amount(text: str, currency: str) -> int | None:
    """Строка -> целые звёзды или микро-USDT. None, если неверно."""
    try:
        value = Decimal(text.strip().replace(",", "."))
    except InvalidOperation:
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
    text = f"{Decimal(amount) / MICRO:f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{text} {CRYPTO}"


def price_line(p) -> str:
    parts = []
    if p["price_stars"]:
        parts.append(fmt(p["price_stars"], "stars"))
    if p["price_usdt"]:
        parts.append(fmt(p["price_usdt"], "usdt"))
    return " или ".join(parts)


def buy(user_id: int, product_id: int, currency: str, shown_price: int):
    """Атомарная покупка. Возвращает (order_id, None) или (None, причина)."""
    column = {"stars": "stars", "usdt": "usdt"}[currency]
    db.execute("BEGIN IMMEDIATE")
    try:
        p = db.execute("SELECT * FROM products WHERE id=? AND active=1", (product_id,)).fetchone()
        if not p or p["stock"] == 0:
            reason = "Товар закончился или удалён."
        elif p[f"price_{column}"] != shown_price:
            reason = "Цена изменилась, открой товар заново."
        else:
            paid = db.execute(
                f"UPDATE users SET {column}={column}-? WHERE id=? AND {column}>=?",
                (shown_price, user_id, shown_price)).rowcount
            if paid:
                db.execute("UPDATE products SET stock=stock-1 WHERE id=? AND stock>0", (product_id,))
                order_id = db.execute(
                    "INSERT INTO orders(user_id, product_id, currency, price, created) VALUES(?,?,?,?,?)",
                    (user_id, product_id, currency, shown_price, int(time.time()))).lastrowid
                db.execute("COMMIT")
                return order_id, None
            reason = "Не хватает баланса. Нажми «💰 Пополнить»."
        db.execute("ROLLBACK")
        return None, reason
    except Exception:
        db.execute("ROLLBACK")
        raise


def credit_stars(charge_id: str, user_id: int, amount: int) -> bool:
    db.execute("BEGIN IMMEDIATE")
    try:
        new = db.execute("INSERT OR IGNORE INTO star_payments VALUES(?,?,?,?)",
                         (charge_id, user_id, amount, int(time.time()))).rowcount
        if new:
            db.execute("UPDATE users SET stars=stars+? WHERE id=?", (amount, user_id))
        db.execute("COMMIT")
        return bool(new)
    except Exception:
        db.execute("ROLLBACK")
        raise


def credit_invoice(invoice_id: str):
    """Зачисляет счёт xRocket только один раз."""
    db.execute("BEGIN IMMEDIATE")
    try:
        inv = db.execute("SELECT * FROM invoices WHERE id=? AND status<>'paid'", (invoice_id,)).fetchone()
        if inv:
            db.execute("UPDATE invoices SET status='paid' WHERE id=?", (invoice_id,))
            db.execute("UPDATE users SET usdt=usdt+? WHERE id=?", (inv["amount"], inv["user_id"]))
        db.execute("COMMIT")
        return inv
    except Exception:
        db.execute("ROLLBACK")
        raise


# ---------- xRocket Pay ----------
async def xrocket(method: str, path: str, **kwargs) -> dict:
    headers = {"Authorization": f"Bearer {XROCKET_TOKEN}"}
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        async with session.request(method, XROCKET_URL + path, **kwargs) as resp:
            body = await resp.text()
            if resp.status != 200:
                raise RuntimeError(f"xRocket {resp.status}: {body[:500]}")
            return await resp.json(content_type=None)


async def create_crypto_invoice(user_id: int, amount: int):
    data = await xrocket("POST", "/api/v1/invoices", json={
        "priceCurrency": CRYPTO,
        "priceAmount": f"{Decimal(amount) / MICRO:f}",
        "numPayments": 1,
        "expiresIn": 3_600_000,  # 1 час, в миллисекундах
        "clientInvoiceId": uuid.uuid4().hex,
        "description": "Пополнение баланса в магазине",
    })
    invoice_id, link = data["id"], data["links"]["telegramBotLink"]
    db.execute("INSERT INTO invoices(id, user_id, amount, link, created) VALUES(?,?,?,?,?)",
               (invoice_id, user_id, amount, link, int(time.time())))
    return invoice_id, link


async def check_invoice(bot: Bot, invoice_id: str) -> str:
    data = await xrocket("GET", "/api/v1/invoice", params={"invoiceId": invoice_id})
    status = data["status"]
    if status == "paid":
        inv = credit_invoice(invoice_id)
        if inv:
            try:
                await bot.send_message(inv["user_id"], f"✅ Баланс пополнен на {fmt(inv['amount'], 'usdt')}")
            except Exception:
                logging.exception("Не удалось уведомить пользователя")
    elif status in ("expired", "cancelled"):
        db.execute("UPDATE invoices SET status=? WHERE id=? AND status='pending'", (status, invoice_id))
    return status


async def invoice_watcher(bot: Bot):
    while True:
        rows = db.execute("SELECT id FROM invoices WHERE status='pending'").fetchall()
        for row in rows:
            try:
                await check_invoice(bot, row["id"])
            except Exception as e:
                logging.warning("Проверка счёта %s: %s", row["id"], e)
            await asyncio.sleep(1)
        await asyncio.sleep(20)


# ---------- клавиатуры ----------
MENU = ReplyKeyboardMarkup(resize_keyboard=True, keyboard=[
    [KeyboardButton(text="🛍 Товары"), KeyboardButton(text="👤 Профиль")],
    [KeyboardButton(text="💰 Пополнить"), KeyboardButton(text="📦 Мои покупки")],
])


def kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, **({"url": d} if d.startswith("http") else {"callback_data": d}))
         for t, d in row] for row in rows])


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


# ---------- баннеры ----------
uploaded: dict[str, str] = {}  # файл -> file_id, чтобы не загружать каждый раз


async def answer_banner(m: Message, section: str, text: str, reply_markup=None):
    """Отвечает текстом с баннером раздела. Если баннер не отправился — просто текстом."""
    row = db.execute("SELECT value FROM settings WHERE key=?", (f"banner_{section}",)).fetchone()
    try:
        if row:
            kind, _, file_id = row["value"].partition(":")
            if kind == "photo":
                return await m.answer_photo(file_id, caption=text, reply_markup=reply_markup)
            if kind == "animation":
                return await m.answer_animation(file_id, caption=text, reply_markup=reply_markup)
            if kind == "video":
                return await m.answer_video(file_id, caption=text, reply_markup=reply_markup)
        elif BANNERS[section]:
            name = BANNERS[section]
            path = os.path.join(MEDIA_DIR, name)
            if name in uploaded or os.path.isfile(path):
                sent = await m.answer_animation(
                    uploaded.get(name) or FSInputFile(path), caption=text, reply_markup=reply_markup)
                if sent.animation:
                    uploaded[name] = sent.animation.file_id
                return sent
    except Exception:
        logging.exception("Не удалось отправить баннер %s", section)
    return await m.answer(text, reply_markup=reply_markup)


# ---------- общие команды ----------
@router.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    u = touch_user(m.from_user)
    text = f"👋 Привет, {html.escape(u['nick'])}!\nВыбирай в меню ниже."
    if is_admin(m.from_user):
        text += "\n\n⚙️ Ты админ: /admin"
    await answer_banner(m, "menu", text, MENU)


@router.message(Command("cancel"))
async def cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Отменено.", reply_markup=MENU)


@router.message(Command("paysupport"))
async def paysupport(m: Message):
    await m.answer(f"Вопросы по оплате: @{ADMIN_USERNAME}")


# Оплата звёздами: должна стоять выше обработчиков диалогов
@router.message(F.successful_payment)
async def paid_stars(m: Message):
    touch_user(m.from_user)
    sp = m.successful_payment
    if sp.currency == "XTR" and credit_stars(sp.telegram_payment_charge_id, m.from_user.id, sp.total_amount):
        await m.answer(f"✅ Баланс пополнен на {sp.total_amount} ⭐")


@router.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    ok = q.currency == "XTR" and q.invoice_payload == f"topup:{q.from_user.id}:{q.total_amount}"
    await q.answer(ok=ok, error_message=None if ok else "Счёт недействителен, создай новый.")


@router.message(F.text == "👤 Профиль")
async def profile(m: Message, state: FSMContext):
    await state.clear()
    u = touch_user(m.from_user)
    await answer_banner(
        m, "profile",
        f"👤 Ник: <b>{html.escape(u['nick'])}</b>\n🆔 <code>{u['id']}</code>\n\n"
        f"⭐ Звёзды: <b>{u['stars']}</b>\n💎 Крипта: <b>{fmt(u['usdt'], 'usdt')}</b>\n\n"
        "Сменить ник: /nick НовыйНик")


@router.message(Command("nick"))
async def change_nick(m: Message, command: CommandObject):
    touch_user(m.from_user)
    nick = (command.args or "").strip()
    if not 1 <= len(nick) <= 32:
        return await m.answer("Напиши так: /nick НовыйНик (до 32 символов)")
    db.execute("UPDATE users SET nick=? WHERE id=?", (nick, m.from_user.id))
    await m.answer(f"✅ Ник: {html.escape(nick)}")


# ---------- товары и покупки ----------
@router.message(F.text == "🛍 Товары")
async def catalog(m: Message, state: FSMContext):
    await state.clear()
    touch_user(m.from_user)
    items = db.execute("SELECT * FROM products WHERE active=1 AND stock<>0 ORDER BY id DESC LIMIT 90").fetchall()
    if not items:
        return await answer_banner(m, "catalog", "Пока товаров нет.")
    await answer_banner(m, "catalog", "🛍 Товары:", kb(
        *[[(f"{p['name']} — {price_line(p)}", f"p:{p['id']}")] for p in items]))


@router.callback_query(F.data.startswith("p:"))
async def product_card(c: CallbackQuery):
    p = db.execute("SELECT * FROM products WHERE id=? AND active=1", (int(c.data[2:]),)).fetchone()
    if not p or p["stock"] == 0:
        return await c.answer("Товара больше нет", show_alert=True)
    rows = []
    for cur in ("stars", "usdt"):
        price = p[f"price_{cur}"]
        if price:
            rows.append([(f"Купить за {fmt(price, cur)}", f"b:{p['id']}:{cur}:{price}")])
    left = "∞" if p["stock"] < 0 else p["stock"]
    await c.bot.send_message(
        c.from_user.id,
        f"<b>{html.escape(p['name'])}</b>\n\n{html.escape(p['description'])}\n\n"
        f"💵 Цена: {price_line(p)}\n📦 В наличии: {left}",
        reply_markup=kb(*rows))
    await c.answer()


async def deliver(bot: Bot, user_id: int, p):
    head = f"📦 {p['name']}"
    if p["kind"] == "text":
        await bot.send_message(user_id, f"{head}\n\n{p['content']}"[:4096], parse_mode=None)
        return
    send = {"photo": bot.send_photo, "video": bot.send_video, "document": bot.send_document}[p["kind"]]
    await send(user_id, p["file_id"], caption=f"{head}\n\n{p['content']}"[:1024], parse_mode=None)


@router.callback_query(F.data.startswith("b:"))
async def confirm_buy(c: CallbackQuery):
    _, pid, cur, price = c.data.split(":")
    await c.bot.send_message(
        c.from_user.id, f"Подтвердить покупку за {fmt(int(price), cur)}?",
        reply_markup=kb([("✅ Да, купить", f"y:{pid}:{cur}:{price}")]))
    await c.answer()


@router.callback_query(F.data.startswith("y:"))
async def do_buy(c: CallbackQuery):
    _, pid, cur, price = c.data.split(":")
    touch_user(c.from_user)
    # убираем кнопку, чтобы не купить дважды случайным нажатием
    try:
        await c.message.delete()
    except Exception:
        return await c.answer("Уже обработано")
    order_id, error = buy(c.from_user.id, int(pid), cur, int(price))
    if error:
        return await c.answer(error, show_alert=True)
    await c.answer("Оплачено ✅")
    p = db.execute("SELECT * FROM products WHERE id=?", (int(pid),)).fetchone()
    try:
        await deliver(c.bot, c.from_user.id, p)
    except Exception:
        logging.exception("Ошибка выдачи")
        await c.bot.send_message(c.from_user.id, "Покупка сохранена. Забери товар в «📦 Мои покупки».")
    admin = db.execute("SELECT value FROM settings WHERE key='admin_id'").fetchone()
    if admin:
        who = f"@{c.from_user.username}" if c.from_user.username else str(c.from_user.id)
        try:
            await c.bot.send_message(int(admin["value"]), f"🛒 Заказ #{order_id}: {who} купил "
                                     f"«{p['name']}» за {fmt(int(price), cur)}", parse_mode=None)
        except Exception:
            logging.exception("Не удалось уведомить админа")


@router.message(F.text == "📦 Мои покупки")
async def my_orders(m: Message, state: FSMContext):
    await state.clear()
    rows = db.execute(
        "SELECT o.id, p.name FROM orders o JOIN products p ON p.id=o.product_id "
        "WHERE o.user_id=? ORDER BY o.id DESC LIMIT 30", (m.from_user.id,)).fetchall()
    if not rows:
        return await answer_banner(m, "orders", "Покупок пока нет.")
    await answer_banner(m, "orders", "Нажми, чтобы получить товар ещё раз:", kb(
        *[[(f"#{r['id']} {r['name']}", f"o:{r['id']}")] for r in rows]))


@router.callback_query(F.data.startswith("o:"))
async def resend(c: CallbackQuery):
    p = db.execute(
        "SELECT p.* FROM orders o JOIN products p ON p.id=o.product_id WHERE o.id=? AND o.user_id=?",
        (int(c.data[2:]), c.from_user.id)).fetchone()
    if not p:
        return await c.answer("Не найдено", show_alert=True)
    await deliver(c.bot, c.from_user.id, p)
    await c.answer()


# ---------- пополнение ----------
@router.message(F.text == "💰 Пополнить")
async def topup_menu(m: Message, state: FSMContext):
    await state.clear()
    touch_user(m.from_user)
    await answer_banner(m, "topup", "Чем пополнить баланс?", kb(
        [("⭐ Звёздами", "t:stars")], [(f"💎 Криптой ({CRYPTO}, xRocket)", "t:usdt")]))


@router.callback_query(F.data.startswith("t:"))
async def topup_choose(c: CallbackQuery, state: FSMContext):
    cur = c.data[2:]
    await state.set_state(TopUp.amount)
    await state.update_data(currency=cur)
    hint = "звёзд (от 1 до 10000)" if cur == "stars" else f"{CRYPTO} (например 1.5)"
    await c.bot.send_message(c.from_user.id, f"Напиши сумму в {hint}.\nОтмена: /cancel")
    await c.answer()


@router.message(TopUp.amount, F.text, ~F.text.startswith("/"))
async def topup_amount(m: Message, state: FSMContext):
    cur = (await state.get_data())["currency"]
    amount = parse_amount(m.text, cur)
    if amount is None or (cur == "stars" and amount > 10000):
        return await m.answer("Неверная сумма, напиши ещё раз или /cancel")
    touch_user(m.from_user)
    await state.clear()
    if cur == "stars":
        return await m.answer_invoice(
            title="Пополнение баланса", description=f"{amount} звёзд на баланс магазина",
            payload=f"topup:{m.from_user.id}:{amount}", currency="XTR", provider_token="",
            prices=[LabeledPrice(label="Пополнение", amount=amount)])
    try:
        invoice_id, link = await create_crypto_invoice(m.from_user.id, amount)
    except Exception as e:
        logging.error("Создание счёта: %s", e)
        text = "Не получилось создать счёт, попробуй позже."
        if is_admin(m.from_user):
            text += f"\n\n{html.escape(str(e)[:600])}"
        return await m.answer(text)
    await m.answer(
        f"Счёт на {fmt(amount, 'usdt')} (действует 1 час).\nПосле оплаты баланс зачислится сам.",
        reply_markup=kb([("💎 Оплатить", link)], [("🔄 Проверить оплату", f"c:{invoice_id}")]))


@router.callback_query(F.data.startswith("c:"))
async def check_button(c: CallbackQuery):
    inv = db.execute("SELECT * FROM invoices WHERE id=? AND user_id=?",
                     (c.data[2:], c.from_user.id)).fetchone()
    if not inv:
        return await c.answer("Счёт не найден", show_alert=True)
    if inv["status"] == "paid":
        return await c.answer("Уже зачислено ✅", show_alert=True)
    try:
        status = await check_invoice(c.bot, inv["id"])
    except Exception as e:
        logging.warning("Проверка счёта: %s", e)
        return await c.answer("xRocket не отвечает, попробуй позже", show_alert=True)
    text = {"paid": "Оплачено ✅", "expired": "Счёт истёк", "cancelled": "Счёт отменён"}
    await c.answer(text.get(status, "Оплата пока не поступила"), show_alert=True)


# ---------- админка ----------
admin_router = Router()
admin_router.message.filter(F.chat.type == "private", lambda m: is_admin(m.from_user))


@admin_router.message(Command("admin"))
async def admin_help(m: Message):
    await m.answer(
        "⚙️ <b>Админка</b>\n\n"
        "/add — добавить товар\n"
        "/list — все товары\n"
        "/del ID — удалить товар\n"
        "/price ID stars 50 — цена в звёздах\n"
        "/price ID usdt 1.5 — цена в крипте\n"
        "(0 вместо цены убирает этот способ)\n"
        "/desc ID текст — новое описание\n\n"
        "/user @ник — профиль человека\n"
        "/balance @ник +100 stars — начислить\n"
        "/balance @ник -2.5 usdt — списать\n"
        "/setnick @ник НовыйНик\n"
        "/banner раздел — картинка/гиф раздела\n"
        "/banner раздел off — убрать картинку\n"
        "/cancel — отменить ввод")


@admin_router.message(Command("add"))
async def add_start(m: Message, state: FSMContext):
    await state.clear()
    await state.set_state(AddProduct.name)
    await m.answer("Название товара? (/cancel — отмена)")


@admin_router.message(AddProduct.name, F.text, ~F.text.startswith("/"))
async def add_name(m: Message, state: FSMContext):
    await state.update_data(name=m.text.strip()[:40])
    await state.set_state(AddProduct.description)
    await m.answer("Описание товара?")


@admin_router.message(AddProduct.description, F.text, ~F.text.startswith("/"))
async def add_description(m: Message, state: FSMContext):
    await state.update_data(description=m.text.strip()[:3000])
    await state.set_state(AddProduct.price_stars)
    await m.answer("Цена в звёздах ⭐? (0 — не продавать за звёзды)")


@admin_router.message(AddProduct.price_stars, F.text, ~F.text.startswith("/"))
async def add_price_stars(m: Message, state: FSMContext):
    price = 0 if m.text.strip() == "0" else parse_amount(m.text, "stars")
    if price is None:
        return await m.answer("Нужно целое число, например 50 или 0")
    await state.update_data(price_stars=price)
    await state.set_state(AddProduct.price_usdt)
    await m.answer(f"Цена в {CRYPTO}? (например 1.5; 0 — не продавать за крипту)")


@admin_router.message(AddProduct.price_usdt, F.text, ~F.text.startswith("/"))
async def add_price_usdt(m: Message, state: FSMContext):
    price = 0 if m.text.strip() == "0" else parse_amount(m.text, "usdt")
    if price is None:
        return await m.answer("Нужно число, например 1.5 или 0")
    if not price and not (await state.get_data())["price_stars"]:
        return await m.answer("Обе цены не могут быть 0. Напиши цену в крипте.")
    await state.update_data(price_usdt=price)
    await state.set_state(AddProduct.stock)
    await m.answer("Сколько штук в наличии? (-1 — бесконечно)")


@admin_router.message(AddProduct.stock, F.text, ~F.text.startswith("/"))
async def add_stock(m: Message, state: FSMContext):
    try:
        stock = int(m.text.strip())
    except ValueError:
        return await m.answer("Нужно число: например 10 или -1")
    if not (stock == -1 or 0 < stock <= 1_000_000):
        return await m.answer("Нужно число больше 0 или -1")
    await state.update_data(stock=stock)
    await state.set_state(AddProduct.content)
    await m.answer("Что получит покупатель после оплаты? Пришли текст, фото, видео или файл.")


@admin_router.message(AddProduct.content, ~F.text.startswith("/"))
async def add_content(m: Message, state: FSMContext):
    if m.text:
        kind, file_id, content = "text", None, m.text
    elif m.photo:
        kind, file_id, content = "photo", m.photo[-1].file_id, m.caption or ""
    elif m.video:
        kind, file_id, content = "video", m.video.file_id, m.caption or ""
    elif m.document:
        kind, file_id, content = "document", m.document.file_id, m.caption or ""
    else:
        return await m.answer("Нужен текст, фото, видео или файл.")
    d = await state.get_data()
    pid = db.execute(
        "INSERT INTO products(name, description, price_stars, price_usdt, stock, kind, file_id, content) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (d["name"], d["description"], d["price_stars"], d["price_usdt"], d["stock"],
         kind, file_id, content)).lastrowid
    await state.clear()
    await m.answer(f"✅ Товар #{pid} добавлен.", reply_markup=MENU)


@admin_router.message(Command("list"))
async def list_products(m: Message):
    rows = db.execute("SELECT * FROM products WHERE active=1 ORDER BY id DESC LIMIT 40").fetchall()
    lines = [f"#{p['id']} {p['name']} — {price_line(p)}, шт: {'∞' if p['stock'] < 0 else p['stock']}"
             for p in rows]
    await m.answer(("\n".join(lines) or "Товаров нет.")[:4096], parse_mode=None)


@admin_router.message(Command("del"))
async def delete_product(m: Message, command: CommandObject):
    arg = (command.args or "").strip()
    if not arg.isdecimal():
        return await m.answer("Пример: /del 3")
    n = db.execute("UPDATE products SET active=0 WHERE id=? AND active=1", (int(arg),)).rowcount
    await m.answer("🗑 Удалён." if n else "Товар не найден.")


@admin_router.message(Command("price"))
async def set_price(m: Message, command: CommandObject):
    parts = (command.args or "").split()
    if len(parts) != 3 or not parts[0].isdecimal() or parts[1].lower() not in ("stars", "usdt"):
        return await m.answer("Пример: /price 3 stars 50  или  /price 3 usdt 1.5")
    pid, cur = int(parts[0]), parts[1].lower()
    price = 0 if parts[2] == "0" else parse_amount(parts[2], cur)
    p = db.execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
    if price is None or not p:
        return await m.answer("Неверная цена или нет такого товара.")
    other = p["price_usdt" if cur == "stars" else "price_stars"]
    if not price and not other:
        return await m.answer("У товара должна остаться хотя бы одна цена.")
    db.execute(f"UPDATE products SET price_{cur}=? WHERE id=?", (price, pid))
    await m.answer("✅ Цена изменена.")


@admin_router.message(Command("desc"))
async def set_description(m: Message, command: CommandObject):
    parts = (command.args or "").split(maxsplit=1)
    if len(parts) != 2 or not parts[0].isdecimal():
        return await m.answer("Пример: /desc 3 Новое описание")
    n = db.execute("UPDATE products SET description=? WHERE id=? AND active=1",
                   (parts[1][:3000], int(parts[0]))).rowcount
    await m.answer("✅ Описание изменено." if n else "Товар не найден.")


def find_user(who: str):
    who = who.lstrip("@").lower()
    if who.isdecimal():
        return db.execute("SELECT * FROM users WHERE id=?", (int(who),)).fetchone()
    return db.execute("SELECT * FROM users WHERE username=? AND username<>''", (who,)).fetchone()


NOT_FOUND = "Пользователь не найден. Он должен сначала нажать /start в боте."


@admin_router.message(Command("user"))
async def user_info(m: Message, command: CommandObject):
    u = find_user((command.args or "").strip())
    if not u:
        return await m.answer(NOT_FOUND)
    await m.answer(f"Ник: {u['nick']}\n@{u['username']}\nID: {u['id']}\n"
                   f"{fmt(u['stars'], 'stars')} | {fmt(u['usdt'], 'usdt')}", parse_mode=None)


@admin_router.message(Command("balance"))
async def change_balance(m: Message, command: CommandObject):
    parts = (command.args or "").split()
    if len(parts) != 3 or parts[1][:1] not in "+-" or parts[2].lower() not in ("stars", "usdt"):
        return await m.answer("Пример: /balance @ник +100 stars  или  /balance @ник -2 usdt")
    cur = parts[2].lower()
    amount = parse_amount(parts[1][1:], cur)
    u = find_user(parts[0])
    if not u:
        return await m.answer(NOT_FOUND)
    if amount is None:
        return await m.answer("Неверная сумма.")
    delta = amount if parts[1][0] == "+" else -amount
    n = db.execute(f"UPDATE users SET {cur}={cur}+? WHERE id=? AND {cur}+?>=0",
                   (delta, u["id"], delta)).rowcount
    if not n:
        return await m.answer("У пользователя не хватает баланса для списания.")
    new = find_user(str(u["id"]))
    await m.answer(f"✅ Новый баланс: {fmt(new[cur], cur)}")


@admin_router.message(Command("setnick"))
async def set_nick(m: Message, command: CommandObject):
    parts = (command.args or "").split(maxsplit=1)
    if len(parts) != 2 or len(parts[1]) > 32:
        return await m.answer("Пример: /setnick @ник НовыйНик")
    u = find_user(parts[0])
    if not u:
        return await m.answer(NOT_FOUND)
    db.execute("UPDATE users SET nick=? WHERE id=?", (parts[1], u["id"]))
    await m.answer("✅ Ник изменён.")


@admin_router.message(Command("banner"))
async def banner_start(m: Message, command: CommandObject, state: FSMContext):
    parts = (command.args or "").lower().split()
    if not parts or parts[0] not in BANNERS or parts[1:] not in ([], ["off"]):
        return await m.answer("Пример: /banner catalog\nРазделы: " + ", ".join(BANNERS))
    await state.clear()
    if parts[1:] == ["off"]:
        db.execute("INSERT OR REPLACE INTO settings VALUES(?, 'off:')", (f"banner_{parts[0]}",))
        return await m.answer("✅ Картинка убрана.")
    await state.set_state(Banner.media)
    await state.update_data(section=parts[0])
    await m.answer("Пришли фото, гиф или видео. Отмена: /cancel")


@admin_router.message(Banner.media, ~F.text.startswith("/"))
async def banner_save(m: Message, state: FSMContext):
    if m.animation:
        value = f"animation:{m.animation.file_id}"
    elif m.video:
        value = f"video:{m.video.file_id}"
    elif m.photo:
        value = f"photo:{m.photo[-1].file_id}"
    else:
        return await m.answer("Нужно фото, гиф или видео (не файлом). Отмена: /cancel")
    section = (await state.get_data())["section"]
    db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (f"banner_{section}", value))
    await state.clear()
    await m.answer("✅ Картинка сохранена.")


# ---------- запуск ----------
async def main():
    logging.basicConfig(level=logging.INFO)
    if ":" not in BOT_TOKEN:
        raise SystemExit("Задай переменную окружения BOT_TOKEN")
    init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher()
    # общий роутер первым: /start, /cancel и оплата; админские диалоги — во втором
    dp.include_routers(router, admin_router)
    await bot.set_my_commands([BotCommand(command="start", description="Меню"),
                               BotCommand(command="paysupport", description="Помощь с оплатой")])
    watcher = asyncio.create_task(invoice_watcher(bot))
    try:
        await dp.start_polling(bot)
    finally:
        watcher.cancel()


if __name__ == "__main__":
    asyncio.run(main())
