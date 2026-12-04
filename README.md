# shop-bot

Telegram-бот-магазин: товары, баланс, пополнение звёздами и USDT (xRocket Pay).

## Переменные окружения
- `BOT_TOKEN` — токен от @BotFather
- `XROCKET_TOKEN` — токен приложения xRocket Pay

Не записывай токены в код.

## Запуск
    pip install -r requirements.txt
    python shop_bot.py

Данные хранятся в `shop.db` (путь можно задать через `DB_PATH`).
