"""Регрессии сетевой устойчивости бота.

Проверяем две вещи, которые раньше выглядели как поломка чата:

  1. httpx.ReadError (обрыв уже открытого соединения) повторяется общим
     HTTP-клиентом, а не сразу превращается в «модель недоступна»;
     таймауты LLM при этом не повторяются, чтобы не съедать бюджет ответа;
  2. обрыв long-polling соединения с Telegram — не ошибка обработчика:
     PTB перезапускает getUpdates сам, поэтому одиночный ReadError не
     должен слать админу «Ошибка бота (неизвестный чат, )».
"""

import asyncio
import os
import sys
import tempfile
import time
from types import SimpleNamespace

TEST_DB = tempfile.mktemp(suffix=".db")
os.environ["DB_PATH"] = TEST_DB
sys.path.insert(0, ".")

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError, OSError):
        pass

FAILURES: list[str] = []


def check(cond: bool, name: str, detail: str = "") -> None:
    mark = "✅" if cond else "❌"
    print(f"  {mark} {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


class FakeBot:
    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text))


class FakeChat:
    def __init__(self, chat_id=42):
        self.id = chat_id
        self.sent: list[str] = []

    async def send_message(self, text, **kwargs):
        self.sent.append(text)


async def test_read_error_retry() -> None:
    print("1. ReadError повторяется, а не роняет запрос")
    import httpx

    from utils.http_client import with_retry

    attempts = {"n": 0}

    @with_retry(max_retries=2, base_delay=0)
    async def flaky():
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise httpx.ReadError("connection reset")
        return "ok"

    result = await flaky()
    check(result == "ok", "после двух обрывов получен ответ", str(result))
    check(attempts["n"] == 3, "было ровно три попытки", str(attempts["n"]))

    attempts["n"] = 0

    @with_retry(max_retries=1, base_delay=0)
    async def always_broken():
        attempts["n"] += 1
        raise httpx.ReadError("connection reset")

    caught = False
    try:
        await always_broken()
    except httpx.ReadError:
        caught = True
    check(caught, "после исчерпания попыток ошибка доходит наверх")
    check(attempts["n"] == 2, "повторы не бесконечны", str(attempts["n"]))

    # Таймаут LLM не повторяем: повтор зависшей модели съедает общий
    # бюджет ответа, из-за чего фолбэки уже не успевают.
    attempts["n"] = 0

    @with_retry(max_retries=2, base_delay=0, retry_timeouts=False)
    async def always_slow():
        attempts["n"] += 1
        raise httpx.ReadTimeout("model hung")

    caught = False
    try:
        await always_slow()
    except httpx.ReadTimeout:
        caught = True
    check(caught, "таймаут доходит наверх")
    check(attempts["n"] == 1, "таймаут не повторяется", str(attempts["n"]))


async def test_polling_network_error() -> None:
    print("2. Обрыв поллинга не выглядит как ошибка чата")
    import main
    from telegram.error import NetworkError

    old_admin = main.config.admin_chat_id
    main.config.admin_chat_id = "123"
    main._polling_net_state.update(
        count=0, first=0.0, last=0.0, alerted=0.0
    )
    bot = FakeBot()
    context = SimpleNamespace(
        error=NetworkError("httpx.ReadError: "), job=None, bot=bot
    )

    try:
        await main.error_handler(None, context)
        check(not bot.sent, "одиночный обрыв не шлёт алерт админу")

        now = time.time()
        main._polling_net_state.update(
            count=4, first=now - 40, last=now - 1, alerted=0.0
        )
        await main.error_handler(None, context)
        check(len(bot.sent) == 1, "затяжной обрыв даёт один алерт",
              str(bot.sent))
        if bot.sent:
            text = bot.sent[0][1]
            check("Связь с Telegram" in text,
                  "алерт объясняет причину", text)
            check("неизвестный чат" not in text,
                  "в алерте нет «неизвестного чата»", text)

        await main.error_handler(None, context)
        check(len(bot.sent) == 1, "повторный алерт не спамит", str(bot.sent))
    finally:
        main.config.admin_chat_id = old_admin
        main._polling_net_state.update(
            count=0, first=0.0, last=0.0, alerted=0.0
        )


async def test_generic_error_alert_text() -> None:
    print("3. Понятное место ошибки вместо «неизвестный чат, »")
    import main

    old_admin = main.config.admin_chat_id
    main.config.admin_chat_id = "123"
    main._alert_cache.clear()
    bot = FakeBot()
    chat = FakeChat(chat_id=42)
    update = SimpleNamespace(
        effective_chat=chat,
        effective_user=SimpleNamespace(id=7),
    )
    context = SimpleNamespace(error=ValueError("boom"), job=None, bot=bot)

    try:
        await main.error_handler(update, context)
        check(len(bot.sent) == 1, "алерт админу отправлен", str(bot.sent))
        if bot.sent:
            text = bot.sent[0][1]
            check("чат 42" in text and "от 7" in text,
                  "в алерте есть чат и автор", text)
            check("неизвестный чат" not in text,
                  "нет бесполезной подписи", text)
        check(chat.sent and "Что-то сломалось" in chat.sent[0],
              "пользователь получил понятный ответ", str(chat.sent))

        background = SimpleNamespace(
            error=ValueError("background boom"), job=None, bot=bot
        )
        await main.error_handler(None, background)
        check(len(bot.sent) == 2, "фоновая ошибка тоже видна админу",
              str(bot.sent))
        if len(bot.sent) == 2:
            text = bot.sent[1][1]
            check("без апдейта" in text and "неизвестный чат" not in text,
                  "у фоновой ошибки внятное место", text)
    finally:
        main.config.admin_chat_id = old_admin
        main._alert_cache.clear()


async def main() -> int:
    print("=" * 60)
    print("Тесты сетевой устойчивости бота")
    print("=" * 60)

    await test_read_error_retry()
    await test_polling_network_error()
    await test_generic_error_alert_text()

    print()
    if FAILURES:
        print(f"❌ Провалено проверок: {len(FAILURES)}")
        for name in FAILURES:
            print(f"  - {name}")
        return 1
    print("✅ Все проверки пройдены")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    finally:
        try:
            os.unlink(TEST_DB)
        except OSError:
            pass
