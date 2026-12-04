# shop-bot

Telegram-бот-магазин: товары, баланс, пополнение звёздами и USDT (xRocket Pay).

## Переменные окружения
- `BOT_TOKEN` — токен от @BotFather
- `XROCKET_TOKEN` — необязательно, токен xRocket Pay уже есть в коде

В коде лежит токен xRocket: не делай репозиторий публичным.

## Запуск
    pip install -r requirements.txt
    python shop_bot.py

Данные хранятся в `shop.db` (путь можно задать через `DB_PATH`).
