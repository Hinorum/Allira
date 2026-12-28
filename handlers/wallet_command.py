import asyncio
import io
import logging
from collections import OrderedDict
from datetime import datetime
from telegram import InputFile, Update
from telegram.ext import ContextTypes

from tasks.marketapp_reports import (
    collect_rent_events,
    sync_rent_from_blockchain,
    _format_ton,
    _nano_to_ton,
    _ts_days_ago,
    userfriendly_to_raw,
    MAX_SYNC_PAGES,
    LINKAGE_REPORT_BUDGET,
    LINKAGE_BUSY,
    RENT_CATEGORIES,
    MSK,
    MARKETAPP_API_URL,
)
from utils.common import escape_html
from utils.database import get_all_rent_events, get_db, get_linkage_feed
from utils.http_client import get_client

logger = logging.getLogger(__name__)

# Чаты, у которых уже идёт тяжёлая операция и её описание. Без этого повторный
# /marketapprent (или /marketappgifts) во время долгого сканирования запускал бы
# второй параллельный прогон: двойная нагрузка на API и дубли в ответах.
_sync_in_progress: dict[int, str] = {}


def _is_creator_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Пишет ли создатель бота — та же проверка, что в личке.

    Нужна, чтобы чужой пользователь не получил по умолчанию отчёт по
    кошельку создателя: без адреса «свой» кошелёк есть только у него.
    Если CREATOR_USER_IDS/CREATOR_USERNAME пусты, ограничения нет — как и
    в message_handler._is_creator.
    """
    user = getattr(update, "effective_user", None)
    if user is None:
        return False
    creator_ids = context.bot_data.get("CREATOR_USER_IDS") or ()
    creator_username = (
        context.bot_data.get("CREATOR_USERNAME") or ""
    ).strip().lstrip("@").lower()
    if not creator_ids and not creator_username:
        return True
    if user.id in creator_ids:
        return True
    return bool(creator_username and (user.username or "").lower() == creator_username)


async def _resolve_wallet(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    command: str,
    args: list[str] | None = None,
    usage: str | None = None,
) -> tuple[str, bool] | None:
    """Разбор адреса кошелька из аргументов/конфига и проверка владельца.

    Было продублировано в marketapprent_command и marketappgifts_command.
    Возвращает (wallet, is_owner) либо None — тогда юзеру уже ответили.

    args — уже разобранные аргументы (по умолчанию context.args): у /marketapptop
    первый аргумент — число дней, и адрес кошелька остаётся вторым.
    usage — подсказка использования, если у команды есть ещё и другие аргументы.
    """
    if args is None:
        args = context.args
    if usage is None:
        usage = f"Использование: /{command} <адрес кошелька>"
    wallet = ""
    if args:
        candidate = args[0].strip()
        if userfriendly_to_raw(candidate).startswith("0:"):
            wallet = candidate
        else:
            await update.message.reply_text(
                "Неверный адрес кошелька.\n" + usage
            )
            return None
    if not wallet:
        # Без адреса отчёт по умолчанию есть только у создателя: его
        # MARKETAPP_WALLET — единственный «свой» кошелёк в конфиге. Чужому
        # показывать чужой отчёт нельзя, поэтому просим адрес.
        if not _is_creator_user(update, context):
            await update.message.reply_text(
                "Укажи адрес своего TON-кошелька.\n" + usage
            )
            return None
        wallet = context.bot_data.get("MARKETAPP_WALLET", "")

    if not wallet:
        await update.message.reply_text(
            "Кошелёк не передан и MARKETAPP_WALLET не настроен.\n" + usage
        )
        return None

    owner_wallet = context.bot_data.get("MARKETAPP_WALLET", "")
    is_owner = bool(owner_wallet and userfriendly_to_raw(owner_wallet) == userfriendly_to_raw(wallet))
    return wallet, is_owner


def _dedupe_events(events: list) -> list:
    """Убрать дубли, не склеивая разные платежи в одну секунду.

    Раньше ключом были (ts, src, dst): два разных перевода от одного
    отправителя в ту же секунду схлопывались в один, и часть дохода
    пропадала из отчёта. Основной ключ — tx_hash; составной остаётся
    только для старых/неполных строк без хеша.
    """
    seen_hashes: dict[str, int] = {}
    seen_other = set()
    unique = []
    for ev in events:
        tx_hash = (ev.get("tx_hash") or "").strip().lower()
        if tx_hash:
            idx = seen_hashes.get(tx_hash)
            if idx is not None:
                # Дубль того же платежа: если одна копия привязана к
                # подарку, а другая нет — оставляем привязанную.
                prev = unique[idx]
                if not (prev.get("nft_address") or "").strip() \
                        and (ev.get("nft_address") or "").strip():
                    unique[idx] = ev
                continue
            seen_hashes[tx_hash] = len(unique)
        else:
            key = (
                int(ev.get("ts", 0) or 0),
                (ev.get("src") or "").strip().lower(),
                (ev.get("dst") or "").strip().lower(),
                int(ev.get("price_nano", 0) or 0),
            )
            if key in seen_other:
                continue
            seen_other.add(key)
        unique.append(ev)
    return unique


def _total_nano(events: list, since_ts: int = 0) -> int:
    return sum(int(ev["price_nano"] or 0) for ev in events if ev["ts"] >= since_ts)


async def marketapprent_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    logger.info(f"/marketapprent вызван, args={context.args}")
    resolved = await _resolve_wallet(update, context, "marketapprent")
    if resolved is None:
        return
    wallet, is_owner = resolved
    api_token = context.bot_data.get("MARKETAPP_API_KEY")

    chat_id = update.message.chat_id
    if chat_id in _sync_in_progress:
        await update.message.reply_text(
            f"Уже выполняется: {_sync_in_progress[chat_id]}. Подожди готовый отчёт."
        )
        return
    _sync_in_progress[chat_id] = "синхронизация аренды"

    await update.message.reply_text(
        "Синхронизация запущена в фоне — чат не блокирую, отвечу с готовым отчётом.\n"
        f"Кошелёк: <code>{escape_html(wallet)}</code>",
        parse_mode="HTML"
    )
    asyncio.create_task(
        _rent_sync_task(context.bot, chat_id, wallet, api_token, is_owner)
    )


async def _rent_sync_task(bot, chat_id: int, wallet: str, api_token: str, is_owner: bool):
    """Долгий синк кошелька в фоне.

    Раньше он выполнялся прямо внутри хендлера: сканирование блокчейна
    (до 1000 страниц) вставало между апдейтами и подвешивало весь бот.
    """
    try:
        await _run_rent_sync(bot, chat_id, wallet, api_token, is_owner)
    except Exception as e:
        logger.error(f"/marketapprent: фоновая синхронизация упала: {e}", exc_info=True)
        try:
            await bot.send_message(chat_id, "Синхронизация прервалась из-за ошибки. Попробуй позже.")
        except Exception:
            pass
    finally:
        _sync_in_progress.pop(chat_id, None)


async def _run_rent_sync(bot, chat_id: int, wallet: str, api_token: str, is_owner: bool):
    api_saved = 0
    blockchain_saved = 0
    api_busy = False
    api_failed = False

    await bot.send_message(chat_id, "Сканирую полную историю из блокчейна...")
    blockchain_saved = await sync_rent_from_blockchain(wallet, max_pages=MAX_SYNC_PAGES, from_scratch=True)
    logger.info(f"/marketapprent: блокчейн-синк завершён, сохранено={blockchain_saved}")

    if api_token and is_owner:
        if LINKAGE_BUSY["running"]:
            # Фоновая джоба уже читает ленту и обогащает порции платежей.
            # Второй прогон затёр бы её курсор, поэтому не дублируем и
            # честно говорим, что привязка идёт в фоне.
            api_busy = True
            await bot.send_message(
                chat_id,
                "Привязка Marketapp уже догоняет историю в фоне — соберу отчёт "
                "по текущей базе, метаданные подтянутся по мере догона.",
            )
        else:
            await bot.send_message(chat_id, "Дополняю метаданными из Marketapp...")
            try:
                api_saved = await collect_rent_events(api_token, wallet)
            except Exception as e:
                api_failed = True
                logger.error(f"Marketapp API дополнение: {e}", exc_info=True)

    events = _dedupe_events(await get_all_rent_events(wallet))
    sorted_events = sorted(events, key=lambda e: e["ts"], reverse=True)

    now_ts = int(datetime.now(MSK).timestamp())
    day_ts = now_ts - 86400
    week_ts = now_ts - 604800
    month_ts = now_ts - 2592000

    total_ops = len(sorted_events)
    linked_ops = _count_linked(sorted_events)
    day_income = _total_nano(sorted_events, day_ts) / 1_000_000_000
    week_income = _total_nano(sorted_events, week_ts) / 1_000_000_000
    month_income = _total_nano(sorted_events, month_ts) / 1_000_000_000
    total_income = _total_nano(sorted_events, 0) / 1_000_000_000

    if sorted_events:
        first_ts = sorted_events[-1]["ts"]
        last_ts = sorted_events[0]["ts"]
        period_text = (
            f"{datetime.fromtimestamp(first_ts, MSK).strftime('%d.%m.%Y')} — "
            f"{datetime.fromtimestamp(last_ts, MSK).strftime('%d.%m.%Y')}"
        )
    else:
        period_text = "нет данных"

    lines = [
        "<b>Прибыль с аренды NFT:</b>\n",
        f"Сутки (24ч): <b>{_format_ton(day_income)} TON</b>",
        f"Неделя: <b>{_format_ton(week_income)} TON</b>",
        f"Месяц (30д): <b>{_format_ton(month_income)} TON</b>",
        f"За всё время: <b>{_format_ton(total_income)} TON</b>",
        f"\nПериод сбора: {period_text}",
        f"Операций в базе: <b>{total_ops}</b>",
    ]
    if sorted_events:
        lines.append(
            f"Привязано к подаркам: <b>{linked_ops}</b> из <b>{total_ops}</b>"
        )

    if api_saved or blockchain_saved or api_busy:
        parts = []
        if blockchain_saved:
            parts.append(f"блокчейн: +{blockchain_saved} платежей")
        if api_saved:
            parts.append(f"привязано к подаркам: +{api_saved}")
        if api_busy:
            parts.append("привязка Marketapp ещё идёт в фоне")
        lines.append("Сохранено: " + ", ".join(parts))
    elif LINKAGE_BUSY["running"]:
        lines.append("Сохранено: новых записей нет; привязка Marketapp ещё идёт в фоне")
    elif api_failed:
        lines.append("Сохранено: новых записей нет; Marketapp сейчас не ответил")
    elif sorted_events:
        lines.append("Сохранено: новых записей нет")
    else:
        lines.append("Сохранено: ничего (оба источника не вернули данные)")

    if sorted_events:
        lines.append("\n<b>Разбивка по месяцам:</b>")
        monthly = OrderedDict()
        for ev in sorted_events:
            key = datetime.fromtimestamp(ev["ts"], MSK).strftime("%m.%Y")
            monthly[key] = monthly.get(key, 0) + int(ev["price_nano"] or 0)

        for key in sorted(monthly.keys()):
            lines.append(f"{key}: <b>{_format_ton(monthly[key] / 1_000_000_000)} TON</b>")

    try:
        if api_token and is_owner:
            client = await get_client()
            response = await client.get(
                f"{MARKETAPP_API_URL}/v1/rent/my-rented/",
                headers={"Authorization": api_token, "User-Agent": "AlliraBot/1.0"},
                timeout=15.0
            )
            if response.status_code == 200:
                rented = response.json().get("items", [])
                if rented:
                    lines.append(f"\nАктивных аренд: {len(rented)}")
                    for item in rented[:5]:
                        name = escape_html(item.get("nft_name", "?"))
                        price = _nano_to_ton(item.get("price_per_day", "0"))
                        lines.append(f"  - {name}: {_format_ton(price)} TON/день")
    except Exception:
        pass

    lines.append(f"\n<i>{datetime.now(MSK).strftime('%d.%m.%Y %H:%M')}</i>")
    await bot.send_message(chat_id, "\n".join(lines), parse_mode="HTML")

    if sorted_events:
        await send_rent_history(bot, chat_id, sorted_events)


async def send_rent_history(bot, chat_id: int, events: list):
    lines = [f"Сдачи в аренду — всего {len(events)} событий:\n"]
    for ev in events:
        amount = _format_ton(_nano_to_ton(ev["price_nano"]))
        line = (
            f"{datetime.fromtimestamp(ev['ts'], MSK).strftime('%d.%m.%Y %H:%M')} — "
            f"+{amount} TON"
        )
        name = (ev.get("nft_name") or "").strip()
        nft_addr = (ev.get("nft_address") or "").strip()
        if name:
            line += f" — {name}"
        lines.append(line)
        if nft_addr:
            lines.append(f"  https://getgems.io/nft/{nft_addr}")

    payload = "\n".join(lines).encode("utf-8")
    await bot.send_document(
        chat_id=chat_id,
        document=InputFile(io.BytesIO(payload), filename="rent_history.txt"),
        caption=f"Все сдачи в аренду: <b>{len(events)}</b> событий, "
                f"+{_format_ton(_nano_to_ton(sum(int(ev['price_nano'] or 0) for ev in events)))} TON",
        parse_mode="HTML",
    )


async def _enrich_by_price(api_token: str, wallet: str) -> int:
    from tasks.marketapp_reports import fetch_my_rented

    rented = await fetch_my_rented(api_token)
    if not rented:
        logger.info("_enrich_by_price: нет данных от my-rented")
        return 0

    nfts = []
    for item in rented:
        price = int(item.get("price_per_day", "0") or 0)
        if price > 0:
            nfts.append({
                "address": item.get("nft_address", ""),
                "name": item.get("nft_name", ""),
                "price": price,
            })

    logger.info(f"_enrich_by_price: {len(nfts)} NFT с ценами")
    if not nfts:
        return 0

    events = await get_all_rent_events(wallet)
    unmatched = [e for e in events if not (e.get("nft_address") or "").strip()]
    logger.info(f"_enrich_by_price: {len(unmatched)} событий без привязки к NFT")

    if not unmatched:
        return 0

    def _do_enrich():
        enriched = 0
        with get_db() as conn:
            for ev in unmatched:
                value = int(ev.get("price_nano", "0") or 0)
                if value <= 0:
                    continue

                best_nft = None
                best_diff = float("inf")
                for nft in nfts:
                    for days in range(1, 31):
                        expected = nft["price"] * days
                        diff = abs(value - expected)
                        if diff < best_diff:
                            best_diff = diff
                            best_nft = nft

                if best_nft and best_diff / max(value, 1) < 0.05:
                    conn.execute(
                        "UPDATE marketapp_rent_events "
                        "SET nft_address=?, nft_name=?, source='price_match' WHERE id=?",
                        (best_nft["address"], best_nft["name"], ev["id"]),
                    )
                    enriched += 1
        return enriched

    return await asyncio.to_thread(_do_enrich)


def _count_linked(events: list) -> int:
    """Сколько платежей привязано к конкретному подарку (есть nft_address)."""
    return sum(1 for e in events if (e.get("nft_address") or "").strip())


async def _linkage_covered(wallet: str) -> bool:
    """Дочитана ли лента Marketapp до окна блокчейна по всем категориям.

    Пока глубина истории ещё догоняется, примерка по цене не должна
    угадывать подарки для старых платежей: лента скоро даст точную
    привязку, а совпадение по цене может приписать платёж чужому подарку.
    Исчерпанная проба пустой категории тоже считается покрытием — там
    записей этого кошелька нет.
    """
    try:
        feed = await get_linkage_feed(wallet)
    except Exception as e:
        logger.warning(f"_linkage_covered: не прочитано состояние ленты: {e}")
        return False
    if not feed:
        return False
    for category in RENT_CATEGORIES:
        st = feed.get(category) or {}
        if st.get("done"):
            continue
        probe_exhausted = (
            "probe_left" in st
            and int(st.get("probe_left") or 0) <= 0
            and int(st.get("hits", 0) or 0) == 0
        )
        if not probe_exhausted:
            return False
    return True


async def _ensure_rent_data(bot, chat_id: int, wallet: str, api_token: str, is_owner: bool) -> list:
    """События аренды с гарантией, что база заполнена и платежи привязаны к NFT.

    Free-план Render не даёт постоянного диска: SQLite стирается при каждом
    деплое. Фоновые джобы добывают только новые платежи «сверху» истории, а
    полную историю делает только from_scratch-синк — раньше его запускал
    исключительно /marketapprent, поэтому /marketapptop и /marketappgifts
    после деплоя отвечали «нет данных». Теперь отчёты сами запускают тот же
    синк и привязку, что и ручная команда.
    """
    events = _dedupe_events(await get_all_rent_events(wallet))

    if not events:
        await bot.send_message(
            chat_id,
            "База пуста (Render стирает её при каждом деплое) — запускаю полную "
            "синхронизацию истории, это займёт до нескольких минут.\n"
            "Отвечу с готовым отчётом, команду не перезапускай.",
        )
        try:
            saved = await sync_rent_from_blockchain(
                wallet, max_pages=MAX_SYNC_PAGES, from_scratch=True
            )
            logger.info(f"_ensure_rent_data: полный синк завершён, сохранено={saved}")
        except Exception as e:
            logger.error(f"_ensure_rent_data: синк упал: {e}", exc_info=True)
            await bot.send_message(
                chat_id,
                "Синхронизация из блокчейна не удалась: "
                f"<code>{escape_html(str(e)[:200])}</code>",
                parse_mode="HTML",
            )
        events = _dedupe_events(await get_all_rent_events(wallet))
        if not events:
            return events

    unlinked = len(events) - _count_linked(events)
    if events and unlinked > 0 and api_token:
        # Привязка через ленту Marketapp работает для любого кошелька:
        # лента платформенная, а записи фильтруются по src/dst. Раньше
        # здесь стояло api_token and is_owner, поэтому /marketapptop по
        # чужому адресу не мог разложить доход по подаркам и показывал
        # «привязка доступна только для своего».
        # Запускаем (и продолжаем) привязку при любом остатке непривязанных,
        # а не только когда привязано 0: иначе частично разобранная история
        # застревала навсегда — глубина ленты больше не догонялась.
        linkage_ran = False
        matched = 0
        if LINKAGE_BUSY["running"]:
            logger.info(
                f"_ensure_rent_data: прогон привязки идёт — пропускаю "
                f"(не привязано {unlinked} из {len(events)})"
            )
        else:
            await bot.send_message(chat_id, "Привязываю платежи к подаркам через Marketapp...")
            try:
                matched = await collect_rent_events(
                    api_token, wallet, page_budget=LINKAGE_REPORT_BUDGET
                )
                linkage_ran = True
                logger.info(f"_ensure_rent_data: marketapp-привязка, совпало={matched}")
            except Exception as e:
                logger.error(f"_ensure_rent_data: marketapp-привязка упала: {e}", exc_info=True)
                await bot.send_message(
                    chat_id,
                    "Привязка через Marketapp не удалась: "
                    f"<code>{escape_html(str(e)[:200])}</code>",
                    parse_mode="HTML",
                )
        events = _dedupe_events(await get_all_rent_events(wallet))

        if events and _count_linked(events) < len(events) and is_owner \
                and linkage_ran and matched == 0 \
                and not LINKAGE_BUSY["running"] \
                and await _linkage_covered(wallet):
            # Часть платежей ещё не привязана, лента уже дочитана до окна,
            # а точный матч не сработал — примеряем остаток по цене аренды
            # (медленный перебор events × nfts × 30 дней, но зато без
            # истории). Это запасной путь только для своего кошелька:
            # my-rented отдаёт список аренд владельца API-ключа, а не чужого
            # кошелька. Пока глубина ленты ещё догоняется, не угадываем —
            # лента даст точную привязку. Строки с заполненным nft_address
            # не трогаются.
            try:
                enriched = await _enrich_by_price(api_token, wallet)
                if enriched:
                    events = _dedupe_events(await get_all_rent_events(wallet))
                    logger.info(f"_ensure_rent_data: enrich по цене привязал {enriched}")
            except Exception as e:
                logger.error(f"_ensure_rent_data: enrich по цене упал: {e}", exc_info=True)
                await bot.send_message(
                    chat_id,
                    "Привязка по цене аренды не удалась: "
                    f"<code>{escape_html(str(e)[:200])}</code>",
                    parse_mode="HTML",
                )

    return events


def _no_linkage_reason(api_token: str) -> str:
    """Почему платежи нельзя разложить по подаркам — для сообщения юзеру."""
    if not api_token:
        return "не задан MARKETAPP_API_KEY"
    if LINKAGE_BUSY["running"]:
        return (
            "фоновая привязка Marketapp ещё идёт — история ленты догоняется, "
            "попробуй отчёт через несколько минут"
        )
    return "Marketapp не вернул совпадений по этому кошельку (подробности в логах Render)"


async def _send_no_linkage(bot, chat_id: int, events: list, api_token: str):
    total = _format_ton(_nano_to_ton(str(sum(int(e.get("price_nano", 0) or 0) for e in events))))
    await bot.send_message(
        chat_id,
        f"В базе {len(events)} платежей на {total} TON, но ни один не привязан к подарку:\n"
        f"{_no_linkage_reason(api_token)}.\n\n"
        "Без привязки к NFT разложить доход по подаркам нельзя — суммы по кошельку "
        "смотри в /marketapprent.",
        parse_mode="HTML",
    )


async def marketappgifts_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    logger.info(f"/marketappgifts вызван, args={context.args}")
    resolved = await _resolve_wallet(update, context, "marketappgifts")
    if resolved is None:
        return
    wallet, is_owner = resolved

    api_token = context.bot_data.get("MARKETAPP_API_KEY")
    logger.info(
        f"/marketappgifts: api_token={'есть' if api_token else 'НЕТ'} is_owner={is_owner}"
    )

    chat_id = update.message.chat_id
    if chat_id in _sync_in_progress:
        await update.message.reply_text(
            f"Уже выполняется: {_sync_in_progress[chat_id]}. Подожди готовый отчёт."
        )
        return
    _sync_in_progress[chat_id] = "отчёт по подаркам"

    await update.message.reply_text(
        "Собираю отчёт по подаркам в фоне — чат не блокирую, отвечу с готовым."
    )
    asyncio.create_task(_gifts_report_task(context.bot, chat_id, wallet, api_token, is_owner))


async def _gifts_report_task(bot, chat_id: int, wallet: str, api_token: str, is_owner: bool):
    """Обогащение платежей по ценам NFT — самый тяжёлый шаг отчёта.

    Цикл events × nfts × 30 дней считается в потоке, но всё равно держал
    апдейт: сейчас идёт в фоне, как и синк аренды.
    """
    try:
        await _run_gifts_report(bot, chat_id, wallet, api_token, is_owner)
    except Exception as e:
        logger.error(f"/marketappgifts: фоновый отчёт упал: {e}", exc_info=True)
        try:
            await bot.send_message(chat_id, "Отчёт прервался из-за ошибки. Попробуй позже.")
        except Exception:
            pass
    finally:
        _sync_in_progress.pop(chat_id, None)


REPORT_CHUNK_LIMIT = 3900  # с запасом до лимита Telegram в 4096
_GIFTS_CONTINUATION = "<b>Продолжение списка подарков</b>\n"
_GIFT_NAME_LIMIT = 120


def _gift_report_line(addr: str, gift: dict) -> str:
    name_raw = (gift.get("name") or "").strip()
    if name_raw:
        if len(name_raw) > _GIFT_NAME_LIMIT:
            name_raw = name_raw[: _GIFT_NAME_LIMIT - 1] + "…"
        name = escape_html(name_raw)
    else:
        name = "без названия"
    ton = _format_ton(_nano_to_ton(str(gift["nano"])))
    return (
        f"<a href=\"https://getgems.io/nft/{addr}\">"
        f"{name}</a> — <b>{ton} TON</b> ({gift['count']} сд.)"
    )


def _build_gifts_report_messages(
    wallet: str,
    per_gift: dict,
    total_nano: int,
    unlinked_nano: int,
    unlinked_count: int,
    api_token: str,
    linkage_reason: str | None = None,
) -> list[str]:
    """Разбить отчёт по подаркам на сообщения без повтора шапки.

    Раньше порог считался по len(name)+60, а не по фактической длине
    HTML-строки, и полный header повторялся в каждом сообщении — отчёт
    уходил 11+ кусками с одинаковой шапкой. Теперь каждая часть считается
    целиком, продолжение помечается короткой строкой, а причина остатка
    непривязанных платежей показана явно.
    """
    gifts_nano = sum(g["nano"] for g in per_gift.values())
    linked_count = sum(g["count"] for g in per_gift.values())
    total_count = linked_count + unlinked_count
    total_ton = _format_ton(_nano_to_ton(str(total_nano)))

    summary_line = f"Всего платежей: {total_ton} TON · {total_count} плат."
    note_lines: list[str] = []
    if unlinked_count:
        unlinked_ton = _format_ton(_nano_to_ton(str(unlinked_nano)))
        share = (unlinked_nano / total_nano * 100) if total_nano > 0 else 0.0
        summary_line += (
            f" — не привязано {unlinked_count} плат. "
            f"на {unlinked_ton} TON ({share:.0f}%)"
        )
        reason = linkage_reason
        if reason is None:
            if not api_token:
                reason = "не задан MARKETAPP_API_KEY"
            elif LINKAGE_BUSY["running"]:
                reason = "фоновая привязка ещё идёт — история Marketapp догоняется"
            else:
                reason = (
                    "Marketapp пока не отдал остальные записи истории; "
                    "привязка продолжится при следующих запусках"
                )
        note_lines.append(f"<i>Не привязанные платежи: {escape_html(reason)}.</i>")

    header_lines = [
        f"<b>Доход по подаркам</b> ({wallet[:10]}...): "
        f"{len(per_gift)} NFT / {_format_ton(_nano_to_ton(str(gifts_nano)))} TON",
        summary_line,
    ]
    header_lines.extend(note_lines)
    current = "\n".join(header_lines)
    messages: list[str] = []

    for addr, gift in sorted(per_gift.items(), key=lambda kv: kv[1]["nano"], reverse=True):
        line = _gift_report_line(addr, gift)
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > REPORT_CHUNK_LIMIT and current:
            messages.append(current)
            current = _GIFTS_CONTINUATION + line
        else:
            current = candidate

    if current:
        messages.append(current)
    return messages


async def _run_gifts_report(bot, chat_id: int, wallet: str, api_token: str, is_owner: bool):
    # Сами наполняем базу при деплое-обнулении и привязываем платежи к NFT
    events = await _ensure_rent_data(bot, chat_id, wallet, api_token, is_owner)
    logger.info(f"/marketappgifts: событий в БД={len(events)}, с-подарком={_count_linked(events)}")
    if not events:
        await bot.send_message(
            chat_id,
            f"Платежей по кошельку <code>{escape_html(wallet)}</code> нет даже после "
            "полной синхронизации.\n"
            "Проверь адрес кошелька и запусти /marketapprent — он покажет период сбора.",
            parse_mode="HTML",
        )
        return

    per_gift = OrderedDict()
    for ev in events:
        addr = (ev.get("nft_address") or "").strip()
        if not addr:
            continue
        name = (ev.get("nft_name") or "").strip()
        entry = per_gift.setdefault(addr, {"name": name, "nano": 0, "count": 0})
        entry["nano"] += int(ev["price_nano"] or 0)
        entry["count"] += 1

    total_nano = sum(int(e.get("price_nano", 0) or 0) for e in events)
    gifts_nano = sum(g["nano"] for g in per_gift.values())
    linked_count = sum(g["count"] for g in per_gift.values())
    unlinked_nano = total_nano - gifts_nano
    unlinked_count = len(events) - linked_count

    total_ton = _format_ton(_nano_to_ton(str(total_nano)))

    if not per_gift:
        no_link_reason = _no_linkage_reason(api_token)
        if api_token and not LINKAGE_BUSY["running"] \
                and not await _linkage_covered(wallet):
            no_link_reason = (
                "история Marketapp ещё не дочитана до старых платежей — "
                "привязка продолжится при следующих запусках"
            )
        await bot.send_message(
            chat_id,
            f"Общий доход: <b>{total_ton} TON</b> ({len(events)} событий)\n\n"
            f"Причина: {no_link_reason}.\n"
            "Платежи не привязаны к конкретным подаркам — разложить доход по ним нельзя, "
            "суммы по кошельку смотри в /marketapprent.",
            parse_mode="HTML",
        )
        return

    linkage_reason = None
    if unlinked_count and api_token:
        if LINKAGE_BUSY["running"]:
            linkage_reason = (
                "фоновая привязка ещё идёт — история Marketapp догоняется"
            )
        elif await _linkage_covered(wallet):
            linkage_reason = (
                "Marketapp не отдал записи для остатка — это старые или "
                "служебные платежи либо переводы без записи на платформе"
            )
        else:
            linkage_reason = (
                "история Marketapp ещё не дочитана до старых платежей; "
                "привязка продолжится при следующих запусках"
            )
    for message in _build_gifts_report_messages(
        wallet, per_gift, total_nano, unlinked_nano, unlinked_count,
        api_token, linkage_reason=linkage_reason,
    ):
        await bot.send_message(chat_id, message, parse_mode="HTML")


# --- /marketapptop: топ подарков по сумме и доходности ---

TOP_LIMIT = 10


def _parse_top_days(args: list[str]) -> tuple[int | None, list[str]]:
    """Разбирает /marketapptop [дней] [адрес].

    Возвращает (days, оставшиеся аргументы). days=None — за всё время.
    Первый аргумент считается периодом, только если это чисто число (или
    «всё»): адреса TON начинаются с EQ/UQ/0:, поэтому не пересекаются.
    """
    if not args:
        return None, []
    raw = args[0].strip().lower()
    if raw in ("всё", "все", "all", "*"):
        return None, args[1:]
    if raw.isdigit():
        days = int(raw)
        if not 1 <= days <= 3650:
            raise ValueError("период должен быть от 1 до 3650 дней")
        return days, args[1:]
    return None, args


def _format_rate(value: float) -> str:
    """TON/сут: два знака дают «0.00» у мелких подарков — показываем точнее."""
    if value >= 10:
        return f"{value:.2f}"
    if value >= 1:
        return f"{value:.3f}"
    text = f"{value:.4f}".rstrip("0").rstrip(".")
    return text or "0"


def _top_rows(events: list, since_ts: int) -> tuple[list, dict]:
    """Группировка платежей за период по NFT: строки топа и сводка.

    Платежи без привязки к NFT в топ не попадают (нельзя понять, какой
    подарок заработал), но считаются в сводке — чтобы суммы сходились.
    """
    per_gift = OrderedDict()
    summary = {
        "total_nano": 0,
        "count": 0,
        "unlinked_nano": 0,
        "unlinked_count": 0,
        "first_ts": 0,
        "last_ts": 0,
    }

    for ev in events:
        ts = int(ev.get("ts", 0) or 0)
        if ts < since_ts:
            continue
        nano = int(ev.get("price_nano", 0) or 0)
        summary["total_nano"] += nano
        summary["count"] += 1
        if not summary["first_ts"] or ts < summary["first_ts"]:
            summary["first_ts"] = ts
        if ts > summary["last_ts"]:
            summary["last_ts"] = ts

        addr = (ev.get("nft_address") or "").strip()
        if not addr:
            summary["unlinked_count"] += 1
            summary["unlinked_nano"] += nano
            continue
        name = (ev.get("nft_name") or "").strip()
        entry = per_gift.setdefault(addr, {"name": name, "nano": 0, "count": 0, "days": 0})
        entry["nano"] += nano
        entry["count"] += 1
        # Срок аренды: API отдаёт duration в СЕКУНДАХ (86400 = 1 день,
        # максимум в проде — 12096000 = 140 дней). Иные значения считаем
        # мусором и молча откатываемся к доходности по дням периода.
        duration = int(ev.get("duration", 0) or 0)
        if 86_400 <= duration <= 31_536_000:
            entry["days"] += duration / 86400

    rows = sorted(per_gift.items(), key=lambda kv: kv[1]["nano"], reverse=True)
    return rows, summary


def _build_top_report(wallet: str, rows: list, summary: dict, days: int | None) -> str:
    """HTML-сообщение с топом: сумма за период + доходность TON/сут.

    Знаменатель один для всех строк (дни периода), чтобы рейтинг по сумме и
    по доходности были сравнимы между собой, а не завышали разовые платежи.
    """
    now_ts = int(datetime.now(MSK).timestamp())
    if days:
        period_days = float(days)
    else:
        period_days = max(1.0, (now_ts - summary["first_ts"]) / 86400)

    title = f"за {days} дн." if days else "за всё время"
    total = _format_ton(_nano_to_ton(str(summary["total_nano"])))
    # Доход за период и доход, разложенный по подаркам, — разные числа:
    # непривязанные платежи считаются в общем итоге, но в топ не попадают.
    linked_nano = summary["total_nano"] - summary["unlinked_nano"]
    linked_count = summary["count"] - summary["unlinked_count"]
    lines = [
        f"<b>ТОП подарков {title}</b>",
        f"Кошелёк: <code>{escape_html(wallet)}</code>",
        f"Период: {datetime.fromtimestamp(summary['first_ts'], MSK).strftime('%d.%m.%Y')} — "
        f"{datetime.fromtimestamp(summary['last_ts'], MSK).strftime('%d.%m.%Y')} "
        f"({period_days:.0f} дн.)",
        f"Доход за период: <b>{total} TON</b> · {summary['count']} плат.",
        f"Привязано к подаркам: <b>{_format_ton(_nano_to_ton(str(linked_nano)))} TON</b> · "
        f"{linked_count} плат. · {len(rows)} подарков",
        f"Топ-{min(TOP_LIMIT, len(rows))} по сумме, доходность = сумма ÷ срок аренды:\n",
    ]

    period_fallback = False
    for i, (addr, gift) in enumerate(rows[:TOP_LIMIT], 1):
        ton_value = _nano_to_ton(str(gift["nano"]))
        name = escape_html(gift["name"]) if gift["name"] else "без названия"
        days = float(gift.get("days", 0) or 0)
        if days:
            # Реальный срок аренды: 3.00 TON за 30 дней = 0.100 TON/сут.
            rate = ton_value / days
            term = f"{gift['count']} плат., {days:g} дн."
            mark = ""
        else:
            # Срока в данных нет — считаем от периода и помечаем, чтобы
            # число можно было воспроизвести, а не гадать, откуда оно.
            rate = ton_value / period_days
            term = f"{gift['count']} плат."
            mark = "*"
            period_fallback = True
        lines.append(
            f"{i}. <a href=\"https://getgems.io/nft/{addr}\">{name}</a> — "
            f"<b>{_format_ton(ton_value)} TON</b> ({term}) · "
            f"{_format_rate(rate)} TON/сут{mark}"
        )

    if period_fallback:
        lines.append(
            f"\n* срок аренды неизвестен — доходность таких строк отнесена "
            f"к дням периода ({period_days:.0f} дн.)"
        )

    if summary["unlinked_count"]:
        unlinked = _format_ton(_nano_to_ton(str(summary["unlinked_nano"])))
        lines.append(
            f"\nНе привязано к NFT: {summary['unlinked_count']} плат. на {unlinked} TON — "
            "в топ не попали."
        )

    lines.append(f"\n<i>{datetime.now(MSK).strftime('%d.%m.%Y %H:%M')}</i>")
    return "\n".join(lines)


async def marketapptop_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    logger.info(f"/marketapptop вызван, args={context.args}")
    try:
        days, rest = _parse_top_days(context.args)
    except ValueError as e:
        await update.message.reply_text(
            f"Неверный период: {e}.\n"
            "Использование: /marketapptop [дней] [адрес кошелька]\n"
            "Примеры: /marketapptop — за всё время, /marketapptop 7 — за 7 дней."
        )
        return

    resolved = await _resolve_wallet(
        update,
        context,
        "marketapptop",
        rest,
        usage=(
            "Использование: /marketapptop [дней] [адрес кошелька]\n"
            "Примеры: /marketapptop — за всё время, /marketapptop 7 — за 7 дней."
        ),
    )
    if resolved is None:
        return
    wallet, is_owner = resolved

    api_token = context.bot_data.get("MARKETAPP_API_KEY")
    chat_id = update.message.chat_id
    if chat_id in _sync_in_progress:
        await update.message.reply_text(
            f"Уже выполняется: {_sync_in_progress[chat_id]}. Подожди готовый отчёт."
        )
        return
    _sync_in_progress[chat_id] = "топ подарков"

    await update.message.reply_text(
        "Собираю топ подарков в фоне — чат не блокирую, отвечу с готовым."
    )
    asyncio.create_task(
        _top_report_task(context.bot, chat_id, wallet, api_token, is_owner, days)
    )


async def _top_report_task(bot, chat_id: int, wallet: str, api_token: str,
                           is_owner: bool, days: int | None):
    """Фоновый топ: обогащение NFT по ценам — тот же тяжёлый шаг, что и в отчёте."""
    try:
        await _run_top_report(bot, chat_id, wallet, api_token, is_owner, days)
    except Exception as e:
        logger.error(f"/marketapptop: фоновый топ упал: {e}", exc_info=True)
        try:
            await bot.send_message(chat_id, "Топ прервался из-за ошибки. Попробуй позже.")
        except Exception:
            pass
    finally:
        _sync_in_progress.pop(chat_id, None)


async def _run_top_report(bot, chat_id: int, wallet: str, api_token: str,
                          is_owner: bool, days: int | None):
    # Сами наполняем базу при деплое-обнулении и привязываем платежи к NFT
    events = await _ensure_rent_data(bot, chat_id, wallet, api_token, is_owner)
    logger.info(f"/marketapptop: событий в БД={len(events)}, "
                f"с-подарком={_count_linked(events)}, days={days}")
    if not events:
        await bot.send_message(
            chat_id,
            f"Платежей по кошельку <code>{escape_html(wallet)}</code> нет даже после "
            "полной синхронизации.\n"
            "Проверь адрес кошелька и запусти /marketapprent — он покажет период сбора.",
            parse_mode="HTML",
        )
        return

    since_ts = _ts_days_ago(days) if days else 0
    rows, summary = _top_rows(events, since_ts)

    if not summary["count"]:
        await bot.send_message(chat_id, "За этот период платежей не было.")
        return

    if not rows:
        period_events = [e for e in events if int(e.get("ts", 0) or 0) >= since_ts]
        await _send_no_linkage(bot, chat_id, period_events, api_token)
        return

    await bot.send_message(
        chat_id, _build_top_report(wallet, rows, summary, days), parse_mode="HTML"
    )