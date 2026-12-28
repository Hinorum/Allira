"""Тесты привязки платежей Marketapp и вывода /marketappgifts.

Проверяется:
  1. Частично привязанная история продолжает привязываться при новом
     запуске отчёта, а не только когда привязано 0 платежей.
  2. Граничные страницы ленты не выбрасываются целиком: записи выше
     границы перечитывания и внутри окна блокчейна сохраняются.
  3. Флаг done переоткрывается, когда окно блокчейна расширилось назад.
  4. collect_rent_events защищён от параллельного запуска и снимает флаг
     при ошибке.
  5. Матчинг в БД отдаёт приоритет ближайшему по времени и непривязанному
     платежу, не перезаписывает чужой подарок и идемпотентен при повторном
     чтении ленты.
  6. Дедупликация событий не склеивает разные платежи в одну секунду.
  7. Отчёт /marketappgifts не повторяет шапку в каждом сообщении и
     укладывается в лимит Telegram.
"""

import asyncio
import os
import sys
import tempfile
from collections import OrderedDict
from copy import deepcopy

TEST_DB = tempfile.mktemp(suffix=".db")
os.environ["DB_PATH"] = TEST_DB
sys.path.insert(0, ".")

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError, OSError):
        pass

FAILURES: list[str] = []

WALLET = "0:" + "a" * 64
SENDER = "0:" + "b" * 64
RENTER = "0:" + "c" * 64
GIFT1 = "0:" + "1" * 64
GIFT2 = "0:" + "2" * 64
GIFT_OLD = "0:" + "3" * 64
GIFT_NEW = "0:" + "4" * 64
GIFT_NEW2 = "0:" + "5" * 64


def check(cond: bool, name: str, detail: str = "") -> None:
    mark = "✅" if cond else "❌"
    print(f"  {mark} {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


class FakeBot:
    def __init__(self):
        self.messages: list[str] = []

    async def send_message(self, chat_id, text, **kwargs):
        self.messages.append(text)


def rent_item(ts: int, nano: str, address: str = GIFT1, name: str = "Gift",
              tx_hash: str = "", src: str = WALLET, dst: str = SENDER) -> dict:
    return {
        "tx_hash": tx_hash,
        "address": address,
        "name": name,
        "collection_address": "",
        "is_extend": False,
        "duration": 86400,
        "ts": ts,
        "src": src,
        "dst": dst,
        "price_nano": nano,
        "price": str(int(nano) / 1_000_000_000),
    }


async def test_partial_relink():
    print("1. Частичная привязка продолжается при новом отчёте")
    import handlers.wallet_command as wcmd

    orig = {
        "get_all_rent_events": wcmd.get_all_rent_events,
        "collect_rent_events": wcmd.collect_rent_events,
        "_enrich_by_price": wcmd._enrich_by_price,
        "sync_rent_from_blockchain": wcmd.sync_rent_from_blockchain,
        "_linkage_covered": wcmd._linkage_covered,
    }
    original_busy = wcmd.LINKAGE_BUSY["running"]
    covered_state = {"ok": False}

    async def fake_covered(wallet):
        return covered_state["ok"]

    try:
        wcmd.LINKAGE_BUSY["running"] = False
        wcmd._linkage_covered = fake_covered
        rows = [
            {"ts": 1000, "src": SENDER, "dst": WALLET, "price_nano": "1000000000",
             "nft_address": GIFT1, "nft_name": "Gift1", "tx_hash": "t1"},
            {"ts": 2000, "src": SENDER, "dst": WALLET, "price_nano": "2000000000",
             "nft_address": "", "nft_name": "", "tx_hash": "t2"},
        ]

        async def fake_get(wallet):
            return [dict(r) for r in rows]

        calls = []

        async def fake_collect(token, wallet, page_budget=None):
            calls.append((token, wallet, page_budget))
            rows[1]["nft_address"] = GIFT2
            rows[1]["nft_name"] = "Gift2"
            return 1

        async def fake_enrich(token, wallet):
            raise AssertionError("для не-владельца примерка по цене не нужна")

        wcmd.get_all_rent_events = fake_get
        wcmd.collect_rent_events = fake_collect
        wcmd._enrich_by_price = fake_enrich
        wcmd.sync_rent_from_blockchain = fake_raise_sync

        bot = FakeBot()
        events = await wcmd._ensure_rent_data(bot, 1, WALLET, "token", is_owner=False)
        check(len(calls) == 1, "лента вызвана при 1 привязанном из 2",
              str(calls))
        check(all(e.get("nft_address") for e in events),
              "второй платёж привязан", str(events))
        check(any("Привязываю" in m for m in bot.messages),
              "пользователь предупреждён о привязке", str(bot.messages))

        # Владелец: остаток тоже пробуем примерять по цене.
        rows[1]["nft_address"] = ""
        enrich_calls = []

        async def fake_collect_zero(token, wallet, page_budget=None):
            calls.append((token, wallet, page_budget))
            return 0

        async def fake_enrich_owner(token, wallet):
            enrich_calls.append(wallet)
            rows[1]["nft_address"] = GIFT2
            return 1

        calls.clear()
        wcmd.collect_rent_events = fake_collect_zero
        wcmd._enrich_by_price = fake_enrich_owner
        covered_state["ok"] = False
        bot = FakeBot()
        events = await wcmd._ensure_rent_data(bot, 2, WALLET, "token", is_owner=True)
        check(len(calls) == 1, "владельцу лента тоже вызвана", str(calls))
        check(not enrich_calls,
              "пока лента не дочитана, примерка по цене не угадывает",
              str(enrich_calls))
        check(not events[1].get("nft_address"),
              "непривязанный остался без догадки", str(events))

        covered_state["ok"] = True
        bot = FakeBot()
        events = await wcmd._ensure_rent_data(bot, 3, WALLET, "token", is_owner=True)
        check(enrich_calls == [WALLET],
              "примерка по цене работает после догона ленты",
              str(enrich_calls))
        check(all(e.get("nft_address") for e in events),
              "остаток владельца привязан", str(events))
    finally:
        for name, value in orig.items():
            setattr(wcmd, name, value)
        wcmd.LINKAGE_BUSY["running"] = original_busy


async def fake_raise_sync(*args, **kwargs):
    raise AssertionError("синхронизация не должна запускаться")


async def test_dedupe():
    print("2. Дедупликация по tx_hash не склеивает разные платежи")
    import handlers.wallet_command as wcmd

    same_sec = [
        {"ts": 1700000000, "src": SENDER, "dst": WALLET,
         "price_nano": "1000000000", "tx_hash": "hash-a"},
        {"ts": 1700000000, "src": SENDER, "dst": WALLET,
         "price_nano": "1000000000", "tx_hash": "hash-b"},
        {"ts": 1700000000, "src": SENDER, "dst": WALLET,
         "price_nano": "1000000000", "tx_hash": "hash-a"},
    ]
    result = wcmd._dedupe_events(same_sec)
    check(len(result) == 2, "два разных хеша в одну секунду сохранены",
          str(len(result)))
    check({e["tx_hash"] for e in result} == {"hash-a", "hash-b"},
          "остались оба платежа", str(result))

    no_hash = [
        {"ts": 1700000000, "src": SENDER, "dst": WALLET, "price_nano": "1000000000"},
        {"ts": 1700000000, "src": SENDER, "dst": WALLET, "price_nano": "2000000000"},
        {"ts": 1700000000, "src": SENDER, "dst": WALLET, "price_nano": "1000000000"},
    ]
    result = wcmd._dedupe_events(no_hash)
    check(len(result) == 2, "фолбэк без хеша учитывает сумму", str(len(result)))

    linked_dup = [
        {"ts": 1700000000, "src": SENDER, "dst": WALLET,
         "price_nano": "1000000000", "tx_hash": "hash-c", "nft_address": ""},
        {"ts": 1700000000, "src": SENDER, "dst": WALLET,
         "price_nano": "1000000000", "tx_hash": "hash-c", "nft_address": GIFT1,
         "nft_name": "Gift1"},
    ]
    result = wcmd._dedupe_events(linked_dup)
    check(len(result) == 1 and result[0].get("nft_address") == GIFT1,
          "дубль с привязкой вытесняет непривязанную копию", str(result))


async def test_collect_boundaries():
    print("3. Границы ленты Marketapp обрабатываются поштучно")
    import tasks.marketapp_reports as mr

    orig = {
        "RENT_CATEGORIES": mr.RENT_CATEGORIES,
        "fetch_rent_history": mr.fetch_rent_history,
        "get_all_rent_events": mr.get_all_rent_events,
        "get_linkage_feed": mr.get_linkage_feed,
        "set_linkage_feed": mr.set_linkage_feed,
        "enrich_blockchain_events": mr.enrich_blockchain_events,
        "sleep": mr.asyncio.sleep,
        "LINKAGE_FLUSH_PAGES": mr.LINKAGE_FLUSH_PAGES,
        "LINKAGE_FLUSH_RECORDS": mr.LINKAGE_FLUSH_RECORDS,
        "LINKAGE_FLUSH_SECONDS": mr.LINKAGE_FLUSH_SECONDS,
    }
    original_busy = mr.LINKAGE_BUSY["running"]
    try:
        mr.RENT_CATEGORIES = ["gifts"]
        mr.LINKAGE_BUSY["running"] = False

        async def no_sleep(_seconds):
            return None

        mr.asyncio.sleep = no_sleep

        # --- 3a. Верхняя граница: страница пересекает prev_top - сутки.
        prev_top = 1_760_000_000
        feed_saved = {}

        async def fake_set_feed(wallet, feed):
            feed_saved.clear()
            feed_saved.update(deepcopy(feed))

        async def fake_get_known(wallet):
            return [{"ts": prev_top - 10 * 86400}]

        async def fake_get_feed(wallet):
            return {
                "gifts": {
                    "top_ts": prev_top,
                    "depth_ts": prev_top - 10 * 86400,
                    "deep_cursor": "c0",
                    "done": True,
                    "feed_end": True,
                    "hits": 10,
                }
            }

        fetched = []
        pages = {
            None: (
                [
                    rent_item(prev_top + 1000, "1000000000", name="new", tx_hash="h-new"),
                    rent_item(prev_top - 100, "2000000000", name="reread", tx_hash="h-re"),
                    rent_item(prev_top - 86401, "3000000000", name="old", tx_hash="h-old"),
                ],
                "cursor-old",
            ),
            "cursor-old": ([rent_item(prev_top - 200000, "4000000000")], None),
        }

        async def fake_fetch_top(api_token, category, limit=None, cursor=None):
            fetched.append(cursor)
            return pages[cursor]

        enriched = []

        async def fake_enrich(events, wallet=""):
            enriched.extend(events)
            return len(events)

        mr.get_all_rent_events = fake_get_known
        mr.get_linkage_feed = fake_get_feed
        mr.set_linkage_feed = fake_set_feed
        mr.fetch_rent_history = fake_fetch_top
        mr.enrich_blockchain_events = fake_enrich

        await mr.collect_rent_events("token", WALLET)
        names = [e.get("name") for e in enriched]
        check(fetched == [None], "после граничной страницы глубже не листаем",
              str(fetched))
        check(names == ["new", "reread"],
              "записи выше границы не потеряны", str(names))
        check(feed_saved["gifts"]["top_ts"] == prev_top + 1000,
              "top_ts сдвинулся на самую новую запись",
              str(feed_saved))
        check(feed_saved["gifts"].get("done") is True,
              "инкрементальный режим сохранён", str(feed_saved))

        # --- 3b. Граница окна: страница пересекает window_start.
        min_ts = 1_760_000_000
        window_start = min_ts - 604800
        feed_saved.clear()
        fetched.clear()
        enriched.clear()

        async def fake_get_feed_window(wallet):
            return {
                "gifts": {
                    "top_ts": 0,
                    "depth_ts": 0,
                    "deep_cursor": "deep-cursor",
                    "done": False,
                    "hits": 1,
                }
            }

        async def fake_fetch_window(api_token, category, limit=None, cursor=None):
            fetched.append(cursor)
            if cursor == "deep-cursor":
                return (
                    [
                        # ts в миллисекундах — API иногда отдаёт так.
                        rent_item((window_start + 100) * 1000, "1000000000",
                                  name="inside", tx_hash="h-in"),
                        rent_item(window_start - 100, "2000000000", name="below1"),
                        rent_item(window_start - 500, "3000000000", name="below2"),
                    ],
                    "older-cursor",
                )
            return ([rent_item(window_start - 900, "1", name="deeper")], None)

        async def fake_get_known_min(wallet):
            return [{"ts": min_ts}]

        mr.get_linkage_feed = fake_get_feed_window
        mr.fetch_rent_history = fake_fetch_window
        mr.get_all_rent_events = fake_get_known_min

        await mr.collect_rent_events("token", WALLET)
        names = [e.get("name") for e in enriched]
        check(fetched == ["deep-cursor"],
              "после пересечения окна глубже не листаем", str(fetched))
        check(names == ["inside"],
              "запись внутри окна сохранена, старые отброшены", str(names))
        check(enriched and enriched[0]["ts"] == window_start + 100,
              "миллисекунды переведены в секунды", str(enriched))
        state = feed_saved["gifts"]
        check(state.get("done") is True and state.get("feed_end") is False,
              "done без feed_end: окно покрыто, лента не исчерпана", str(state))
        check(int(state.get("depth_ts", 0)) <= window_start,
              "глубина покрывает границу окна", str(state))
        check(state.get("deep_cursor") == "deep-cursor",
              "курсор граничной страницы сохранён для переоткрытия", str(state))

        # --- 3c. Окно блокчейна расширилось назад — done переоткрывается.
        feed_saved.clear()
        fetched.clear()
        enriched.clear()
        older_known_ts = min_ts - 30 * 86400
        new_window_start = older_known_ts - 604800

        async def fake_get_known_older(wallet):
            return [{"ts": older_known_ts}]

        legacy_feed = {
            "gifts": {
                "top_ts": min_ts,
                "depth_ts": window_start,
                "deep_cursor": "deep-cursor",
                "done": True,  # без feed_end — как в старом состоянии
                "hits": 1,
            }
        }

        async def fake_get_feed_reopen(wallet):
            return deepcopy(legacy_feed)

        async def fake_fetch_reopen(api_token, category, limit=None, cursor=None):
            fetched.append(cursor)
            if cursor is None:
                return (
                    [
                        rent_item(min_ts + 50, "1000000000", name="fresh",
                                  tx_hash="h-fresh"),
                        rent_item(min_ts - 100000, "1", name="below-top",
                                  tx_hash="h-below-top"),
                    ],
                    "next",
                )
            if cursor == "deep-cursor":
                return (
                    [
                        rent_item(window_start - 500, "2000000000",
                                  name="now-inside", tx_hash="h-old-inside"),
                        rent_item(new_window_start - 100, "3000000000",
                                  name="too-old", tx_hash="h-too-old"),
                    ],
                    "older2",
                )
            return ([], None)

        mr.get_all_rent_events = fake_get_known_older
        mr.get_linkage_feed = fake_get_feed_reopen
        mr.fetch_rent_history = fake_fetch_reopen

        await mr.collect_rent_events("token", WALLET)
        names = [e.get("name") for e in enriched]
        check("now-inside" in names,
              "после расширения окна старый платёж снова в окне",
              str(names))
        check("too-old" not in names,
              "записи старее нового окна отброшены", str(names))
        check(None in fetched and "deep-cursor" in fetched,
              "прочитаны и верх, и глубина", str(fetched))
        state = feed_saved["gifts"]
        check(int(state.get("depth_ts", 0)) <= new_window_start,
              "глубина продвинулась до нового окна", str(state))

        # --- 3e. Пустой ответ на верху в инкрементальном режиме не должен
        # объявлять ленту исчерпанной (это может быть сбой API).
        feed_saved.clear()
        fetched.clear()
        enriched.clear()

        async def fake_get_feed_inc(wallet):
            return {
                "gifts": {
                    "top_ts": prev_top,
                    "depth_ts": prev_top - 30 * 86400,
                    "deep_cursor": "c0",
                    "done": True,
                    "hits": 10,
                }
            }

        async def fake_fetch_empty(api_token, category, limit=None, cursor=None):
            fetched.append(cursor)
            return [], None

        mr.get_all_rent_events = fake_get_known
        mr.get_linkage_feed = fake_get_feed_inc
        mr.fetch_rent_history = fake_fetch_empty

        await mr.collect_rent_events("token", WALLET)
        state = feed_saved.get("gifts", {})
        check(state.get("done") is True and not state.get("feed_end"),
              "пустой верх не помечает ленту исчерпанной", str(state))
        check(state.get("top_ts") == prev_top,
              "граница top_ts не сдвинулась на пустом ответе", str(state))

        # --- 3f. Перечитывание суток не откатывает top_ts назад.
        feed_saved.clear()
        fetched.clear()
        enriched.clear()

        async def fake_fetch_oldtop(api_token, category, limit=None, cursor=None):
            fetched.append(cursor)
            if cursor is None:
                return (
                    [rent_item(prev_top - 100, "1000000000", name="reread-ok",
                               tx_hash="h-re-ok")],
                    "c1",
                )
            return (
                [rent_item(prev_top - 86401, "2000000000", name="below",
                           tx_hash="h-below")],
                None,
            )

        mr.fetch_rent_history = fake_fetch_oldtop
        await mr.collect_rent_events("token", WALLET)
        names = [e.get("name") for e in enriched]
        state = feed_saved.get("gifts", {})
        check(names == ["reread-ok"], "запись в окне перечитывания взята",
              str(names))
        check(state.get("top_ts") == prev_top,
              "top_ts не откатился к более старой записи", str(state))

        # --- 3g. Длинный прогон обогащает порции до конца чтения ленты.
        feed_saved.clear()
        fetched.clear()
        enriched.clear()
        mr.LINKAGE_FLUSH_PAGES = 1
        mr.LINKAGE_FLUSH_RECORDS = 50
        order = []

        async def fake_get_feed_deep(wallet):
            return {
                "gifts": {
                    "top_ts": 0,
                    "depth_ts": 0,
                    "deep_cursor": "start",
                    "done": False,
                    "hits": 1,
                }
            }

        async def fake_fetch_two(api_token, category, limit=None, cursor=None):
            order.append(f"fetch:{cursor}")
            fetched.append(cursor)
            if cursor == "start":
                return (
                    [rent_item(prev_top + 10, "1000000000", name="p1",
                               tx_hash="h-p1")],
                    "c1",
                )
            return (
                [rent_item(prev_top + 20, "1000000000", name="p2",
                           tx_hash="h-p2")],
                None,
            )

        async def fake_enrich_order(events, wallet=""):
            order.append("enrich:" + ",".join(e.get("name", "") for e in events))
            enriched.extend(events)
            return len(events)

        mr.get_all_rent_events = fake_get_known
        mr.get_linkage_feed = fake_get_feed_deep
        mr.fetch_rent_history = fake_fetch_two
        mr.enrich_blockchain_events = fake_enrich_order

        result = await mr.collect_rent_events("token", WALLET)
        check(result == 2, "итог привязки посчитан по всем порциям", str(result))
        check(order.index("enrich:p1") < order.index("fetch:c1"),
              "первая порция привязана до чтения следующей страницы",
              str(order))
        check([e.get("name") for e in enriched] == ["p1", "p2"],
              "обе порции дошли до обогащения", str(enriched))

        # --- 3d. Флаг занятости и сброс при ошибке.
        mr.LINKAGE_BUSY["running"] = True
        fetched.clear()

        async def fail_fetch(*args, **kwargs):
            raise AssertionError("при занятости fetch не должен вызываться")

        mr.fetch_rent_history = fail_fetch
        mr.get_all_rent_events = fake_get_known
        result = await mr.collect_rent_events("token", WALLET)
        check(result == 0 and mr.LINKAGE_BUSY["running"] is True,
              "занятый прогон пропускается и чужой флаг не сбрасывает",
              f"result={result} busy={mr.LINKAGE_BUSY['running']}")

        mr.LINKAGE_BUSY["running"] = False

        async def raising_known(wallet):
            raise RuntimeError("boom")

        mr.get_all_rent_events = raising_known
        raised = False
        try:
            await mr.collect_rent_events("token", WALLET)
        except RuntimeError:
            raised = True
        check(raised and mr.LINKAGE_BUSY["running"] is False,
              "после ошибки флаг занятости снят",
              f"raised={raised} busy={mr.LINKAGE_BUSY['running']}")
    finally:
        mr.RENT_CATEGORIES = orig["RENT_CATEGORIES"]
        mr.fetch_rent_history = orig["fetch_rent_history"]
        mr.get_all_rent_events = orig["get_all_rent_events"]
        mr.get_linkage_feed = orig["get_linkage_feed"]
        mr.set_linkage_feed = orig["set_linkage_feed"]
        mr.enrich_blockchain_events = orig["enrich_blockchain_events"]
        mr.asyncio.sleep = orig["sleep"]
        mr.LINKAGE_FLUSH_PAGES = orig["LINKAGE_FLUSH_PAGES"]
        mr.LINKAGE_FLUSH_RECORDS = orig["LINKAGE_FLUSH_RECORDS"]
        mr.LINKAGE_FLUSH_SECONDS = orig["LINKAGE_FLUSH_SECONDS"]
        mr.LINKAGE_BUSY["running"] = original_busy


def _reset_events(db):
    with db.get_db() as conn:
        conn.execute("DELETE FROM marketapp_rent_events")


def _insert_chain_event(db, tx_hash, ts, src, dst, price_nano,
                        nft_address="", nft_name="", wallet=WALLET):
    with db.get_db() as conn:
        conn.execute(
            "INSERT INTO marketapp_rent_events "
            "(tx_hash, ts, src, dst, price_nano, source, wallet, nft_address, nft_name) "
            "VALUES (?, ?, ?, ?, ?, 'blockchain', ?, ?, ?)",
            (tx_hash, ts, src, dst, price_nano, wallet, nft_address, nft_name),
        )


def _fetch_events(db):
    with db.get_db() as conn:
        return {
            row["tx_hash"]: dict(row)
            for row in conn.execute("SELECT * FROM marketapp_rent_events").fetchall()
        }


def _app_event(ts, src, dst, price_nano, address, name="Gift", tx_hash=""):
    return {
        "tx_hash": tx_hash,
        "category": "gifts",
        "address": address,
        "name": name,
        "collection_address": "",
        "is_extend": False,
        "duration": 86400,
        "ts": ts,
        "src": src,
        "dst": dst,
        "price_nano": price_nano,
    }


def test_db_matching():
    print("4. Матчинг платежей в БД")
    import utils.database as db

    db.init_db()
    _reset_events(db)

    # Два платежа одного отправителя в пределах 5 минут.
    _insert_chain_event(db, "chain-1", 1000, SENDER, WALLET, "1000000000")
    _insert_chain_event(db, "chain-2", 1300, SENDER, WALLET, "2000000000")
    exact_events = [
        _app_event(1000, SENDER, WALLET, "1000000000", GIFT1, "Gift1", "app-1"),
        _app_event(1300, SENDER, WALLET, "2000000000", GIFT2, "Gift2", "app-2"),
    ]
    matched = db._sync_enrich_blockchain_events(exact_events, WALLET)
    rows = _fetch_events(db)
    check(matched == 2, "оба события точного матча привязались", str(matched))
    check(rows["chain-1"]["nft_address"] == GIFT1,
          "первый платёж получил свой подарок", str(rows["chain-1"]))
    check(rows["chain-2"]["nft_address"] == GIFT2,
          "второй платёж получил свой подарок", str(rows["chain-2"]))
    check(rows["chain-1"]["price_nano"] == "1000000000"
          and rows["chain-2"]["price_nano"] == "2000000000",
          "суммы blockchain не перезаписаны ценой Marketapp", str(rows))

    # Повторное чтение той же записи ленты не должно занимать соседнюю.
    db._sync_enrich_blockchain_events(
        [_app_event(1000, SENDER, WALLET, "1000000000", GIFT1, "Gift1", "app-1")],
        WALLET,
    )
    rows = _fetch_events(db)
    check(rows["chain-2"]["nft_address"] == GIFT2,
          "повторное чтение не перезаписало второй платёж",
          str(rows["chain-2"]))

    # Перевёрнутая пара src/dst (Marketapp отдаёт направление иначе).
    _insert_chain_event(db, "chain-3", 2000, WALLET, RENTER, "3000000000")
    db._sync_enrich_blockchain_events(
        [_app_event(2000, RENTER, WALLET, "3000000000", GIFT2, "Gift2", "app-3")],
        WALLET,
    )
    rows = _fetch_events(db)
    check(rows["chain-3"]["nft_address"] == GIFT2,
          "перевёрнутая пара src/dst привязана", str(rows["chain-3"]))

    # Ценовой матч: свободная строка предпочтительнее уже привязанной.
    _reset_events(db)
    _insert_chain_event(db, "linked-old", 5000, SENDER, WALLET, "1000000000",
                        nft_address=GIFT_OLD, nft_name="Old")
    _insert_chain_event(db, "free-one", 5100, RENTER, WALLET, "1000000000")
    event_new = _app_event(
        5050, WALLET, "0:" + "9" * 64, "1000000000", GIFT_NEW, "New", "app-4"
    )
    db._sync_enrich_blockchain_events([event_new], WALLET)
    rows = _fetch_events(db)
    check(rows["free-one"]["nft_address"] == GIFT_NEW,
          "ценовой матч занял свободную строку", str(rows["free-one"]))
    check(rows["linked-old"]["nft_address"] == GIFT_OLD,
          "ценовой матч не перекрасил чужой подарок", str(rows["linked-old"]))

    # Если свободных строк нет — чужую привязку не трогаем.
    event_new2 = _app_event(
        5050, WALLET, "0:" + "9" * 64, "1000000000", GIFT_NEW2, "New2", "app-5"
    )
    db._sync_enrich_blockchain_events([event_new2], WALLET)
    rows = _fetch_events(db)
    check(rows["linked-old"]["nft_address"] == GIFT_OLD,
          "повторный ценовой матч не перезаписал привязанную строку",
          str(rows["linked-old"]))
    check(rows["free-one"]["nft_address"] == GIFT_NEW,
          "и свободная строка осталась со своим подарком", str(rows["free-one"]))

    # Матч по хешу TONAPI вида hash:lt тоже работает.
    _reset_events(db)
    with db.get_db() as conn:
        conn.execute(
            "INSERT INTO marketapp_rent_events "
            "(tx_hash, ts, src, dst, price_nano, source, wallet) "
            "VALUES (?, ?, ?, ?, ?, 'blockchain', ?)",
            (db._canonical_tx_hash("aa" * 32 + ":123"), 7000, SENDER, WALLET,
             "900000000", WALLET),
        )
    db._sync_enrich_blockchain_events(
        [_app_event(7000, SENDER, WALLET, "900000000", GIFT1, "Gift1", "app-6")],
        WALLET,
    )
    rows = _fetch_events(db)
    check(any(r["nft_address"] == GIFT1 for r in rows.values()),
          "матч по каноническому хешу привязал подарок", str(rows))


async def test_gifts_report_format():
    print("5. Формат /marketappgifts")
    import handlers.wallet_command as wcmd

    per_gift = OrderedDict()
    for i in range(120):
        addr = "0:" + format(i + 1, "064x")
        per_gift[addr] = {
            "name": f"Очень длинное название подарка номер {i} " + "x" * 150,
            "nano": (120 - i) * 17_000_000,
            "count": 1 + i % 3,
        }
    gifts_nano = sum(g["nano"] for g in per_gift.values())
    unlinked_nano = 253_960_000_000
    unlinked_count = 1628
    total_nano = gifts_nano + unlinked_nano
    messages = wcmd._build_gifts_report_messages(
        WALLET, per_gift, total_nano, unlinked_nano, unlinked_count, "token"
    )
    check(len(messages) >= 2, "длинный список разбит на несколько сообщений",
          str(len(messages)))
    check(all(len(m) <= 4096 for m in messages),
          "каждое сообщение укладывается в лимит Telegram",
          str([len(m) for m in messages]))
    check("Всего платежей" in messages[0]
          and "не привязано 1628 плат." in messages[0],
          "в первой шапке есть сводка и остаток", messages[0][:300])
    check("253.96 TON" in messages[0] and "67%" in messages[0],
          "показаны сумма и доля непривязанных", messages[0][:400])
    check("Marketapp" in messages[0],
          "показана причина непривязанных", messages[0][:400])
    check(all("Всего платежей" not in m for m in messages[1:]),
          "сводная шапка не повторяется в продолжениях",
          str([m[:80] for m in messages[1:]]))
    check(all(m.startswith(wcmd._GIFTS_CONTINUATION) for m in messages[1:]),
          "продолжения помечены короткой строкой",
          str([m[:60] for m in messages[1:]]))
    joined = "\n".join(messages)
    check(all(addr in joined for addr in per_gift),
          "все подарки попали в вывод")
    check(joined.count("Очень длинное название подарка номер 0 ") == 1,
          "имя подарка не продублировано между частями")

    # Интеграционно: _run_gifts_report использует новый формат.
    original_ensure = wcmd._ensure_rent_data

    async def fake_ensure(bot, chat_id, wallet, api_token, is_owner):
        events = []
        for i, (addr, gift) in enumerate(list(per_gift.items())[:40]):
            events.append({
                "ts": 1_760_000_000 + i,
                "price_nano": str(gift["nano"]),
                "nft_address": addr,
                "nft_name": gift["name"],
                "tx_hash": f"t{i}",
            })
        events.append({
            "ts": 1_759_999_999,
            "price_nano": str(unlinked_nano),
            "nft_address": "",
            "nft_name": "",
            "tx_hash": "unlinked",
        })
        return events

    wcmd._ensure_rent_data = fake_ensure
    try:
        bot = FakeBot()
        await wcmd._run_gifts_report(bot, 1, WALLET, "token", False)
        check(len(bot.messages) >= 2,
              "_run_gifts_report отправил несколько частей",
              str(len(bot.messages)))
        check(all("Всего платежей" not in m for m in bot.messages[1:]),
              "в реальной отправке шапка не дублируется",
              str([m[:80] for m in bot.messages[1:]]))
    finally:
        wcmd._ensure_rent_data = original_ensure


async def test_linkage_messages():
    print("6. Сообщения о привязке честно показывают её состояние")
    import handlers.wallet_command as wcmd
    import tasks.marketapp_reports as mr

    orig = {
        "sync_rent_from_blockchain": wcmd.sync_rent_from_blockchain,
        "get_all_rent_events": wcmd.get_all_rent_events,
        "collect_rent_events": wcmd.collect_rent_events,
        "send_rent_history": wcmd.send_rent_history,
        "get_client": wcmd.get_client,
        "_ensure_rent_data": wcmd._ensure_rent_data,
        "_linkage_covered": wcmd._linkage_covered,
    }
    original_busy = mr.LINKAGE_BUSY["running"]
    unlinked_event = {
        "ts": 1_760_000_000,
        "src": SENDER,
        "dst": WALLET,
        "price_nano": "1000000000",
        "tx_hash": "msg-1",
        "nft_address": "",
        "nft_name": "",
    }

    async def fake_sync(*args, **kwargs):
        return 0

    async def fake_get(wallet):
        return [dict(unlinked_event)]

    async def fake_history(*args, **kwargs):
        return None

    async def fake_no_client():
        raise RuntimeError("сеть не нужна в тесте")

    async def fake_collect_zero(api_token, wallet, page_budget=None):
        return 0

    try:
        wcmd.sync_rent_from_blockchain = fake_sync
        wcmd.get_all_rent_events = fake_get
        wcmd.send_rent_history = fake_history
        wcmd.get_client = fake_no_client

        # 6a. Фоновая привязка уже идёт: не врём, что источники пусты.
        mr.LINKAGE_BUSY["running"] = True
        bot = FakeBot()
        await wcmd._run_rent_sync(bot, 1, WALLET, "token", True)
        report = bot.messages[-1]
        check("оба источника не вернули данные" not in report,
              "при занятой привязке нет сообщения о пустых источниках", report)
        check("Привязано к подаркам: <b>0</b> из <b>1</b>" in report,
              "в отчёте видно, сколько платежей привязано", report)
        check("привязка Marketapp ещё идёт в фоне" in report,
              "отчёт говорит, что привязка идёт в фоне", report)
        check(any("уже догоняет историю в фоне" in m for m in bot.messages),
              "пользователь предупреждён о фоновой привязке",
              str(bot.messages))
        reason_busy = wcmd._no_linkage_reason("token")
        check("фоновая привязка" in reason_busy
              and "Marketapp не вернул" not in reason_busy,
              "причина без привязки учитывает фоновый прогон", reason_busy)

        # 6b. Привязка отработала, но новых записей нет: база не «пустая».
        mr.LINKAGE_BUSY["running"] = False
        wcmd.collect_rent_events = fake_collect_zero
        bot = FakeBot()
        await wcmd._run_rent_sync(bot, 2, WALLET, "token", True)
        report = bot.messages[-1]
        check("оба источника не вернули данные" not in report,
              "при существующей базе нет сообщения о пустых источниках",
              report)
        check("Сохранено: новых записей нет" in report,
              "отчёт показывает отсутствие новых записей", report)

        # 6c. /marketappgifts без привязки: различаем «идёт» и «не дочитано».
        async def fake_ensure(bot, chat_id, wallet, api_token, is_owner):
            return [dict(unlinked_event)]

        async def fake_covered_false(wallet):
            return False

        wcmd._ensure_rent_data = fake_ensure
        wcmd._linkage_covered = fake_covered_false

        mr.LINKAGE_BUSY["running"] = True
        bot = FakeBot()
        await wcmd._run_gifts_report(bot, 3, WALLET, "token", True)
        text = "\n".join(bot.messages)
        check("фоновая привязка" in text
              and "Marketapp не вернул совпадений" not in text,
              "отчёт по подаркам при фоновой привязке не обвиняет Marketapp",
              text)

        mr.LINKAGE_BUSY["running"] = False
        bot = FakeBot()
        await wcmd._run_gifts_report(bot, 4, WALLET, "token", True)
        text = "\n".join(bot.messages)
        check("история Marketapp ещё не дочитана" in text
              and "Marketapp не вернул совпадений" not in text,
              "отчёт по подаркам различает недогнанную историю", text)
    finally:
        for name, value in orig.items():
            setattr(wcmd, name, value)
        mr.LINKAGE_BUSY["running"] = original_busy


async def main() -> int:
    print("=" * 60)
    print("Тест привязки Marketapp и отчёта по подаркам")
    print("=" * 60)

    await test_partial_relink()
    await test_dedupe()
    await test_collect_boundaries()
    test_db_matching()
    await test_gifts_report_format()
    await test_linkage_messages()

    print()
    if FAILURES:
        print(f"❌ Провалено проверок: {len(FAILURES)}")
        for name in FAILURES:
            print(f"   • {name}")
        return 1
    print("✅ Все проверки пройдены")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
