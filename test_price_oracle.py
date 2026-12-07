"""Тесты резервных источников исторических цен.

Бесплатный CoinGecko отдаёт историю только за последние 365 дней. Для
отчёта за прошлый налоговый год цена берётся из публичных дневных свечей
Binance → Bybit spot → Bybit linear, а RUB считается по курсу ЦБ.

Проверяется:

  1. Границы UTC-суток в миллисекундах.
  2. Разбор ответа Binance (open дневной свечи).
  3. Разбор ответа Bybit: нужная свеча в диапазоне, spot и linear.
  4. Порядок fallback и кэш: Binance → Bybit spot → Bybit linear.
  5. Старая дата сразу идёт в биржи, CoinGecko не дёргается.
  6. Стабильный токен считается по курсу ЦБ без свечей.
  7. Если все источники молчат, цена — None, а не ноль.
"""

import asyncio
import os
import sys
import tempfile
from datetime import datetime, timezone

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


async def main() -> int:
    import utils.database as db

    db.DB_PATH = TEST_DB
    db.init_db()

    import utils.price_oracle as oracle

    # ------------------------------------------------ 1. Границы суток
    print("1. Границы UTC-суток")
    bounds = oracle._day_bounds_ms("2025-06-10")
    expected = int(datetime(2025, 6, 10, tzinfo=timezone.utc).timestamp() * 1000)
    check(bounds == (expected, expected + 86400 * 1000),
          "00:00–24:00 UTC", str(bounds))
    check(oracle._day_bounds_ms("ерунда") is None,
          "плохая дата — None")

    # ------------------------------------------------ 2. Binance
    print("2. Binance: open дневной свечи")
    original_kline = oracle._kline_json
    calls: list[tuple[str, dict]] = []

    async def fake_kline(url, params):
        calls.append((url, params))
        return [[1749600000000, "110280.5", "110399.7", "108060.2",
                 "108640.5", "8590.9"]]

    oracle._kline_json = fake_kline
    try:
        price = await oracle._binance_usd_price("BTC", "2025-06-10")
    finally:
        oracle._kline_json = original_kline
    check(price == 110280.5, "цена open", str(price))
    check(bool(calls) and calls[0][1]["symbol"] == "BTCUSDT",
          "пара BTCUSDT", str(calls))

    async def empty_kline(url, params):
        return None

    oracle._kline_json = empty_kline
    try:
        check(await oracle._binance_usd_price("BTC", "2025-06-10") is None,
              "пустой ответ — None")
    finally:
        oracle._kline_json = original_kline

    # ------------------------------------------------ 3. Bybit
    print("3. Bybit: свеча внутри диапазона")
    bybit_calls: list[dict] = []

    async def fake_bybit_kline(url, params):
        bybit_calls.append(params)
        day = oracle._day_bounds_ms("2025-06-10")
        return {
            "retCode": 0,
            "result": {"list": [
                [str(day[0] - 86400000), "100000", "0", "0", "0", "0"],
                [str(day[0]), "110000.5", "0", "0", "0", "0"],
            ]},
        }

    oracle._kline_json = fake_bybit_kline
    try:
        spot = await oracle._bybit_usd_price("BTC", "2025-06-10", "spot")
        linear = await oracle._bybit_usd_price("TON", "2025-06-10", "linear")
    finally:
        oracle._kline_json = original_kline
    check(spot == 110000.5, "взята свеча нужного дня", str(spot))
    check(linear == 110000.5, "linear тоже читается", str(linear))
    check(bybit_calls and bybit_calls[0]["category"] == "spot",
          "категория spot", str(bybit_calls[:1]))
    check(bybit_calls and bybit_calls[1]["category"] == "linear",
          "категория linear", str(bybit_calls[1:2]))

    # ------------------------------------------------ 4. Порядок fallback
    print("4. Fallback: Binance → Bybit spot → Bybit linear + кэш")
    original_binance = oracle._binance_usd_price
    original_bybit = oracle._bybit_usd_price
    attempts: list[str] = []

    async def no_binance(symbol, date_iso):
        attempts.append("binance")
        return None

    async def only_linear(symbol, date_iso, category):
        attempts.append(category)
        return 3.35 if category == "linear" else None

    oracle._binance_usd_price = no_binance
    oracle._bybit_usd_price = only_linear
    try:
        first = await oracle._exchange_usd_price("TONX", "2025-05-01")
        second = await oracle._exchange_usd_price("TONX", "2025-05-01")
    finally:
        oracle._binance_usd_price = original_binance
        oracle._bybit_usd_price = original_bybit
    check(first == 3.35 and second == 3.35, "цена найдена", str((first, second)))
    check(attempts == ["binance", "spot", "linear"],
          "источники опрошены по порядку и кэш сработал", str(attempts))

    # ------------------------------------------------ 5. Старая дата
    print("5. Старая дата: CoinGecko не дёргается")
    original_resolve = oracle._resolve_coingecko
    original_exchange = oracle._exchange_usd_price
    original_usd_rub = oracle.get_usd_rub_rate
    original_cg = oracle.get_coingecko_price
    called_cg = False

    async def fake_resolve(symbol):
        return ("bitcoin", 8)

    async def fake_exchange(symbol, date_iso):
        return 110000.0

    async def fake_usd_rub(date_iso):
        return 79.0

    async def fake_cg(*args, **kwargs):
        nonlocal called_cg
        called_cg = True
        return 1.0

    oracle._resolve_coingecko = fake_resolve
    oracle._exchange_usd_price = fake_exchange
    oracle.get_usd_rub_rate = fake_usd_rub
    oracle.get_coingecko_price = fake_cg
    try:
        price = await oracle.get_asset_price_rub(
            "BTC", int(datetime(2025, 6, 10, tzinfo=timezone.utc).timestamp()))
    finally:
        oracle._resolve_coingecko = original_resolve
        oracle._exchange_usd_price = original_exchange
        oracle.get_usd_rub_rate = original_usd_rub
        oracle.get_coingecko_price = original_cg
    check(price == 110000.0 * 79.0, "USD × курс ЦБ", str(price))
    check(not called_cg, "CoinGecko не вызывался для старой даты")

    # ------------------------------------------------ 6. Стабильный токен
    print("6. Стабильный токен: только курс ЦБ")
    original_exchange = oracle._exchange_usd_price

    async def fail_exchange(symbol, date_iso):
        raise AssertionError("для стейблкоина биржи не нужны")

    oracle._exchange_usd_price = fail_exchange
    oracle.get_usd_rub_rate = fake_usd_rub
    try:
        stable = await oracle.get_asset_price_rub(
            "USDT", int(datetime(2025, 6, 10, tzinfo=timezone.utc).timestamp()))
    finally:
        oracle._exchange_usd_price = original_exchange
        oracle.get_usd_rub_rate = original_usd_rub
    check(stable == 79.0, "USDT = USD→RUB", str(stable))

    # ------------------------------------------------ 7. Нет источников
    print("7. Все источники молчат — None")
    async def none_exchange(symbol, date_iso):
        return None

    async def none_cg(*args, **kwargs):
        return None

    oracle._resolve_coingecko = fake_resolve
    oracle._exchange_usd_price = none_exchange
    oracle.get_usd_rub_rate = fake_usd_rub
    oracle.get_coingecko_price = none_cg
    try:
        missing = await oracle.get_asset_price_rub(
            "BTC", int(datetime(2025, 6, 10, tzinfo=timezone.utc).timestamp()))
    finally:
        oracle._resolve_coingecko = original_resolve
        oracle._exchange_usd_price = original_exchange
        oracle.get_usd_rub_rate = original_usd_rub
        oracle.get_coingecko_price = original_cg
    check(missing is None, "None, а не ноль", str(missing))

    print()
    if FAILURES:
        print(f"❌ Провалено проверок: {len(FAILURES)}")
        for name in FAILURES:
            print(f"   • {name}")
        return 1
    print("✅ Все проверки пройдены")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
