import time
import logging
import json
import sys
import uuid
import asyncio
from datetime import datetime
from dotenv import load_dotenv

# .env нужно прочитать ДО импорта utils.database: DB_PATH вычисляется на
# импорте модуля, и вызов load_dotenv() в конце блока импортов оставлял
# локальный DB_PATH из .env без эффекта.
load_dotenv()

from telegram import (
    Update,
    InlineQueryResultArticle,
    InputTextMessageContent,
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeChat,
)
from telegram.error import Conflict, NetworkError, TimedOut
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    TypeHandler,
    filters,
    ContextTypes,
    CallbackQueryHandler,
    InlineQueryHandler,
)
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from cachetools import TTLCache

from utils.common import setup_logging, escape_html
from utils.database import (
    init_db, close_all, prune_live_states, get_rent_events_stats, get_db,
)
from utils.config import BotConfig
from utils.crypto_db import seed_tax_settings
from utils.http_client import close_client
from prompts.loader import preload_all_prompts
from handlers.start_command import (
    start_command, help_command, show_help_callback, register_menu_handlers,
)
from handlers.wallet_command import marketapprent_command, marketappgifts_command, marketapptop_command
from handlers.message_handler import (
    handle_message,
    handle_private_message,
    market_command,
    mark_activity,
    reset_dialog,
    LAST_SEEN_KEY,
)
from handlers.backup_command import backup_command
from handlers.stats_command import stats_command, history_command, leaderboard_command
from handlers.moderation import ban_command, kick_command, unban_command
from handlers.dice_tournament import (
    restore_tournaments,
    start_persist_task,
    stop_persist_task,
    start_dice_tournament_registration,
    register_for_tournament,
    end_registration_and_start_round,
    make_tournament_roll,
    stop_tournament_command,
    set_tournament_mode,
    start_tournament_from_menu,
)
from handlers.crypto_ledger import (
    wallet_add_command, wallet_list_command, wallet_del_command,
    addtx_command, airdrop_command,
    tx_list_command, tx_del_command, tx_action_callback,
    balance_command, rate_command, import_command,
)
from handlers.crypto_tax import (
    tax_setup_command,
    tax_command, tax_export_callback,
    tax_pdf_command, tax_xlsx_command, tax_csv_command,
    tax_setup_callback, tax_setup_text_handler,
    tax_cost_command, tax_cost_del_command,
)
from handlers.tx_wizard import bulk_callback, wizard_callback, wizard_text_handler
from handlers.cex_command import cex_status_command, cex_sync_command
from handlers.auto_import import (auto_import_command, auto_import_callback,
                                  wallet_bulk_text)
from handlers.reconcile_command import reconcile_command, reconcile_xlsx_command
from handlers.admin_menu import admin_command, admin_menu_callback
from utils import bot_admin, web_panel
from utils.log_buffer import setup_log_buffer
from utils.llm_queue import llm_queue
from tasks.autoposting import setup_autoposting
from tasks.marketapp_reports import setup_marketapp_jobs
from tasks.crypto_sync import setup_crypto_sync_jobs
from tasks.cex_sync import setup_cex_sync_jobs
from tasks.reconcile_sync import setup_reconcile_jobs

setup_logging()

logger = logging.getLogger(__name__)

config = BotConfig.from_env()
BOT_START_TIME = time.time()

_inline_rate_limit = TTLCache(maxsize=200, ttl=60)


def _build_health_payload() -> dict:
    """Минимальный ответ для Render/UptimeRobot.

    Раньше /health на каждый пинг считал несколько GROUP BY по базе аренды
    и отдавал наружу число пользователей, тексты ошибок и состояние синков.
    Публичной ручке это не нужно: подробная диагностика живёт в
    /admin/api/status под токеном. Здесь только жизнь процесса и дешёвый
    SELECT 1, чтобы не уронить health-check таймаутом.
    """
    try:
        with get_db() as conn:
            conn.execute("SELECT 1").fetchone()
    except Exception as e:
        # /health обязан всегда отдавать 200: на Render провал этой ручки
        # считается падением сервиса и вызывает рестарт. Причину пишем в лог.
        logger.warning(f"/health: проверка БД не удалась: {e}")
    return {"status": "ok"}


class HealthHandler(BaseHTTPRequestHandler):
    """Ручка живости на stdlib.

    Раньше здесь был Flask и его dev-сервер (gunicorn стоял в requirements,
    но не использовался). Flask нужен был ровно для двух маршрутов, поэтому
    заменён на встроенный сервер — без лишней зависимости.
    """

    server_version = "Allira/1.0"

    def _respond(self, code: int, body: str, content_type: str = "text/plain; charset=utf-8"):
        payload = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path == "/health":
            try:
                body = json.dumps(_build_health_payload())
            except Exception as e:
                logging.getLogger(__name__).warning(f"/health: {e}")
                body = json.dumps({"status": "ok"})
            self._respond(200, body, "application/json")
            return
        if path == "/":
            self._respond(200, "Allira Bot is running!")
            return
        # Веб-панель управления (/admin, /admin/api/*) — расширяем
        # health-сервер, чтобы не поднимать второй порт.
        try:
            from utils import web_panel
            if web_panel.handle_get(self):
                return
        except Exception as e:
            logging.getLogger(__name__).error(f"web panel GET: {e}", exc_info=True)
            self._respond(500, "panel error")
            return
        self._respond(404, "not found")

    def do_POST(self):
        try:
            from utils import web_panel
            if web_panel.handle_post(self):
                return
        except Exception as e:
            logging.getLogger(__name__).error(f"web panel POST: {e}", exc_info=True)
            self._respond(500, "panel error")
            return
        self._respond(404, "not found")

    def log_message(self, fmt, *args):
        # Иначе каждый пинг UptimeRobot сыплет в лог отдельной строкой.
        logging.getLogger(__name__).debug("health: " + fmt, *args)


USER_DATA_TTL = 7 * 86400


async def purge_stale_user_data(context: ContextTypes.DEFAULT_TYPE):
    """Убирает user_data юзеров, которые не активны больше недели.

    Память диалога живёт в user_data и без этой задачи копилась бы вечно —
    процесс на бесплатном инстансе держится неделями и расползается.

    Записи без LAST_SEEN_KEY не трогаем. Раньше отсутствие метки считалось
    «активность в 1970-м», и первый же прогон сносил начатый мастер или
    ожидание списка адресов: эти состояния создаются командами и кнопками,
    а метку ставил только обычный текст.
    """
    now = time.time()
    removed = 0
    for user_id, data in list(context.application.user_data.items()):
        if not isinstance(data, dict):
            continue
        last_seen = data.get(LAST_SEEN_KEY)
        if not isinstance(last_seen, (int, float)) or last_seen <= 0:
            continue
        if now - last_seen > USER_DATA_TTL:
            # application.user_data — read-only MappingProxyType начиная с PTB 20.
            # Удалять записи нужно через публичный drop_user_data(), иначе
            # каждый час падало с AttributeError: 'mappingproxy' object has no attribute 'pop'.
            context.application.drop_user_data(user_id)
            removed += 1
    if removed:
        logger.info(f"Очищено неактивных профилей памяти: {removed}")


def run_health_server():
    server = ThreadingHTTPServer(("0.0.0.0", config.port), HealthHandler)
    server.daemon_threads = True
    server.serve_forever()


# Команды для выпадающего меню "/" — их же Telegram подсказывает при наборе.
# Ограничения API: до 100 команд, имя до 32 символов (без "/"), подпись до 256.
#
# Порядок — по смыслу и по частоте: сперва то, чем пользуются чаще всего,
# потом редкие вещи. Раньше список начинался с команд аренды подарков, а
# /balance — прятался в середине: в выпадающем меню это первое, куда
# смотрят, и нужная команда была не на виду.
BOT_COMMANDS: list[tuple[str, str]] = [
    # Главное
    ("start", "Меню: портфель, операции, отчёты, игра"),
    ("help", "Как мной пользоваться"),
    ("market", "Срез рынка: топ, рост, падение, TON"),
    ("clear", "Забыть контекст разговора"),
    # Портфель и деньги
    ("balance", "Портфель: что есть и сколько заработано"),
    ("rate", "Текущий курс актива в RUB"),
    ("wallet_list", "Мои кошельки и остатки"),
    ("wallet_add", "Добавить кошелёк"),
    ("wallet_del", "Архивировать кошелёк"),
    # Операции
    ("autoimport", "Автоимпорт: кошельки и выписки"),
    ("tx_list", "История операций"),
    ("addtx", "Записать операцию"),
    ("airdrop", "Быстрый ввод аирдропа"),
    ("tx_del", "Удалить операцию"),
    ("import", "Импорт CSV (реплай на файл)"),
    # Отчётность. Выгрузки PDF/XLSX/CSV и сверка — кнопками в /tax.
    # Прямые команды выгрузок остались для скриптов, но не в меню.
    ("tax", "Сводка 3-НДФЛ: расчёт, P&L и выгрузки"),
    ("tax_setup", "Настроить ИНН/ФИО/статус (без аргументов — показать)"),
    ("tax_cost", "Расходы по ст. 221 НК"),
    ("tax_cost_del", "Удалить расход"),
    # Аренда подарков
    ("marketapptop", "ТОП подарков: сумма и доходность (TON/сут)"),
    ("marketappgifts", "Доход по каждому подарку отдельно"),
    ("marketapprent", "Отчёт по аренде кошелька"),
    # Игра
    ("start_tournament", "Запустить турнир на кубиках"),
    ("stop_tournament", "Остановить турнир"),
    ("history", "Последние турниры"),
    ("leaderboard", "Таблица лидеров"),
    # Синхронизация и сверка
    ("reconcile", "Сверка дебет-кредит + балансы"),
    ("reconcile_xlsx", "XLSX-выгрузка сверки"),
    ("cex_status", "Статус подключения к биржам"),
    ("cex_sync", "Синк сделок с бирж"),
    ("stats", "Статистика бота"),
    # Владелец
    ("admin", "Сервис управления (владелец)"),
    ("backup", "Скачать резервную копию базы"),
]

ADMIN_COMMANDS: list[tuple[str, str]] = [
    ("ban", "Забанить юзера (реплаем или с его id)"),
    ("unban", "Разбанить юзера"),
    ("kick", "Забанить навсегда и удалить все его сообщения"),
]

# Меню «/» в групповом чате. Здесь только то, что уместно при всех:
# поговорить, глянуть рынок, сыграть. Бухгалтерия, налоги, кошельки и
# модерация — личные вещи, в общем чате они засоряли подсказки при наборе
# «/», а часть из них ещё и не работает без данных владельца.
GROUP_COMMANDS: list[tuple[str, str]] = [
    ("start", "Меню и знакомство"),
    ("help", "Как мной пользоваться"),
    ("market", "Срез рынка: топ, рост, падение, TON"),
    ("clear", "Забыть контекст разговора"),
    ("history", "Последние турниры"),
    ("leaderboard", "Таблица лидеров"),
]


def _as_bot_commands(pairs: list[tuple[str, str]]) -> list[BotCommand]:
    return [BotCommand(name, description) for name, description in pairs]


async def setup_bot_commands(bot) -> None:
    """Команды в меню "/": полный список в личке, короткий — в группах.

    Telegram выбирает самый конкретный scope, а не складывает их: у групп
    свой список, у лички админа — полный плюс /ban, /unban и /kick. Без
    этого в общем чате при наборе "/" всплывали все три десятка команд —
    от /tax_pdf до /marketapptop.
    """
    try:
        await bot.set_my_commands(_as_bot_commands(BOT_COMMANDS))
        await bot.set_my_commands(
            _as_bot_commands(GROUP_COMMANDS),
            scope=BotCommandScopeAllGroupChats(),
        )
    except Exception as e:
        logger.warning(f"Не удалось задать команды меню: {e}")
        return

    admins = list(config.admin_user_ids)
    if not admins:
        return
    # У BotCommandScopeChat один chat_id (мульти-чат у Telegram в этом scope нет),
    # поэтому каждому админу отправляем свой список отдельным вызовом.
    for admin_id in admins:
        try:
            await bot.set_my_commands(
                _as_bot_commands(BOT_COMMANDS + ADMIN_COMMANDS),
                scope=BotCommandScopeChat(chat_id=admin_id),
            )
        except Exception as e:
            logger.warning(f"Не удалось задать админ-команды для {admin_id}: {e}")


async def post_init(application: Application):
    logger.info("Инициализация бота...")

    # Сервис управления: главный loop для запуска корутин из потоков
    # веб-панели + кольцевой буфер последних логов.
    bot_admin.MAIN_LOOP = asyncio.get_running_loop()
    setup_log_buffer()
    web_panel.configure(
        config, application, BOT_START_TIME, config.admin_panel_token
    )

    init_db()
    if config.crypto_owner_id:
        # COST_BASIS_METHOD/TAX_STATUS/TAXPAYER_INN — только начальные
        # значения для новой базы. Ручные настройки из /tax_setup и панели
        # seed_tax_settings не перезаписывает.
        method = (config.cost_basis_method or "fifo").strip().lower()
        if method not in ("fifo", "wac"):
            method = "fifo"
        status = (config.tax_status or "resident").strip().lower()
        if status not in ("resident", "miner", "nonresident"):
            status = "resident"
        try:
            seed_tax_settings(
                config.crypto_owner_id,
                taxpayer_inn=config.taxpayer_inn,
                tax_status=status,
                cost_basis=method,
            )
        except Exception as e:
            logger.warning(f"Не удалось применить настройки ФНС из env: {e}")
    preload_all_prompts()

    await restore_tournaments()
    start_persist_task()
    try:
        removed = await prune_live_states(max_age_hours=24)
        if removed:
            logger.info(f"Убрано зависших записей турниров: {removed}")
    except Exception as e:
        logger.warning(f"Прунинг турниров не удался: {e}")

    application.job_queue.run_repeating(
        purge_stale_user_data, interval=3600, first=1800, name="purge_user_data"
    )

    try:
        bot_info = await application.bot.get_me()
        config.bot_username = bot_info.username
        config.bot_id = bot_info.id
        application.bot_data["bot_username"] = bot_info.username
        application.bot_data["bot_id"] = bot_info.id
        logger.info(f"Бот @{bot_info.username} запущен")
    except Exception as e:
        logger.error(f"Ошибка получения информации о боте: {e}")
        bot_info = None

    # Команды в меню "/" — ставим сразу после get_me, чтобы подсказки появились
    # у всех пользователей, а не после остальной инициализации.
    await setup_bot_commands(application.bot)

    if config.admin_chat_id and bot_info is not None:
        try:
            await application.bot.send_message(
                config.admin_chat_id,
                f"Бот @{bot_info.username} запущен (uptime сброшен)"
            )
        except Exception as e:
            logger.warning(f"Не удалось отправить стартовое уведомление: {e}")
    else:
        logger.warning("ADMIN_CHAT_ID не задан — алерты об ошибках не придут в Telegram")

    if config.admin_chat_id and not config.admin_chat_id.lstrip("-").isdigit():
        # @username Телеграм принимает только для публичных супергрупп. Для
        # личного чата нужен numeric id, иначе алерты молча не приходят.
        logger.error(
            f"ADMIN_CHAT_ID={config.admin_chat_id!r} не похож на числовой ID. "
            f"Алерты придут, только если это публичный @username супергруппы. "
            f"Для личного чата возьми ID через @userinfobot."
        )

    application.bot_data.update({
        "DEFAULT_MODEL": config.default_model,
        "LANE_MODEL": config.lane_model,
        "VISION_MODEL": config.vision_model,
        "IMAGE_PROMPT_MODEL": config.image_prompt_model,
        "FALLBACK_MODEL": config.fallback_model,
        "OPENROUTER_API_KEY": config.openrouter_api_key,
        "NEWS_CHANNEL_ID": config.news_channel_id,
        "MARKETAPP_API_KEY": config.marketapp_api_key,
        "MARKETAPP_WALLET": config.marketapp_wallet,
        "TONAPI_API_KEY": config.tonapi_api_key,
        # NFT-коллекции для автопостинга: имя → адрес
        "NFT_COLLECTIONS": config.nft_collections,
        "ADMIN_USER_IDS": config.admin_user_ids,
        "CREATOR_USER_IDS": config.creator_user_ids,
        "CREATOR_USERNAME": config.creator_username,
        # Крипто-бухгалтерия
        "CRYPTO_OWNER_ID": config.crypto_owner_id,
        "BOT_CONFIG": config,
        # Для статуса в админ-меню и веб-панели
        "BOT_START_TIME": BOT_START_TIME,
    })
    if not config.admin_user_ids:
        logger.warning(
            "ADMIN_USER_IDS не задан — команды /ban, /unban и /kick никому не доступны"
        )
    if not config.creator_user_ids and not config.creator_username:
        logger.warning(
            "CREATOR_USER_IDS и CREATOR_USERNAME не заданы — в ЛС отвечает всем"
        )

    # Сразу видно в логах Render, откуда берутся данные отчётов: базу аренды
    # free-план стирает при каждом деплое, и без этой строки непонятно,
    # «нет данных» — это пустой кошелёк или деплой обнулил SQLite.
    rent_stats = await get_rent_events_stats()
    last_event = (
        datetime.fromtimestamp(rent_stats["last_ts"]).strftime("%d.%m.%Y %H:%M")
        if rent_stats["last_ts"] else "-"
    )
    logger.info(
        "Состояние данных: событий аренды %s (привязано к NFT %s), последнее от %s | "
        "MARKETAPP_WALLET=%s MARKETAPP_API_KEY=%s синк-джобы=%s | "
        "TONAPI=%s TONCENTER=%s админов=%s",
        rent_stats["total"], rent_stats["linked"], last_event,
        "да" if config.marketapp_wallet else "НЕТ",
        "да" if config.marketapp_api_key else "НЕТ",
        "да" if (config.marketapp_api_key and config.marketapp_wallet) else "НЕТ",
        "да" if config.tonapi_api_key else "НЕТ",
        "да" if config.toncenter_api_key else "НЕТ",
        len(config.admin_user_ids),
    )

    try:
        await application.bot.delete_webhook(drop_pending_updates=False)
        logger.info("Вебхук снят (pending updates сохранены)")
    except Exception as e:
        logger.warning(f"Ошибка удаления вебхука: {e}")

    if config.news_channel_id:
        setup_autoposting(application)
        logger.info(f"Автопостинг настроен для {config.news_channel_id}")

    if config.marketapp_api_key and config.marketapp_wallet:
        setup_marketapp_jobs(application)
        logger.info("Marketapp отчеты настроены")

    if config.crypto_owner_id:
        setup_crypto_sync_jobs(application)
        setup_cex_sync_jobs(application)
        setup_reconcile_jobs(application)
        logger.info(f"Крипто-скан настроен для owner_id={config.crypto_owner_id}")

    logger.info(
        "Веб-панель управления: %s (/admin)",
        f"включена, порт {config.port}" if config.admin_panel_token
        else "выключена (нет ADMIN_PANEL_TOKEN)",
    )


async def post_shutdown(application: Application):
    logger.info("Завершаю работу...")
    await stop_persist_task()
    # Воркеры очереди LLM: без остановки они остаются pending-задачами и
    # при перезапуске процесса Python ругается «Task was destroyed».
    await llm_queue.shutdown()
    await close_client()
    close_all()
    logger.info("Бот остановлен")



async def handle_inline_query(update: Update, context: ContextTypes.DEFAULT_TYPE):
    inline = update.inline_query
    query = inline.query.strip()

    # Любой ранний выход обязан закрывать запрос, иначе у пользователя
    # остаётся вечный спиннер "загрузка..." до таймаута клиента.
    if not query:
        await inline.answer([], cache_time=0, is_personal=True)
        return

    user_id = inline.from_user.id
    now = time.time()
    last_call = _inline_rate_limit.get(user_id, 0)
    if now - last_call < 3.0:
        await inline.answer([], cache_time=0, is_personal=True)
        return
    _inline_rate_limit[user_id] = now

    from utils.ai_responses import decide_speaker, get_llm_response, is_service_error
    from utils.answer_length import direct, plan_for
    from prompts.loader import load_prompt

    speaker = decide_speaker(query)
    model = context.bot_data["LANE_MODEL"] if speaker == "lane" else context.bot_data["DEFAULT_MODEL"]

    # Режиссура длины: инлайн-ответ — это одна реплика в чате, а не
    # статья. Тот же сценарий и та же директива, что и в личке.
    plan = plan_for(query)

    try:
        response = await get_llm_response(
            user_prompt=query,
            system_prompt=f"{load_prompt(speaker)}\n\n{plan.directive}",
            model=model,
            api_key=context.bot_data["OPENROUTER_API_KEY"]
        )
    except Exception as e:
        logger.error(f"Inline error: {e}")
        await inline.answer([], cache_time=0, is_personal=True)
        return

    # Заглушки ("Все модели недоступны", "Сервис недоступен"...) в чат не идут.
    if is_service_error(response):
        await inline.answer([], cache_time=0, is_personal=True)
        return

    response, _overflow = direct(response, plan)

    if len(response) > 1000:
        response = response[:997] + "..."

    results = [
        InlineQueryResultArticle(
            id=str(uuid.uuid4()),
            title=f"⚡ {speaker.title()}",
            description=response[:100],
            input_message_content=InputTextMessageContent(
                # HTML вместо Markdown: текст модели в Markdown-разметке
                # падал с BadRequest на первом же невинном символе.
                message_text=f"<b>{speaker.title()}:</b> {escape_html(response)}",
                parse_mode="HTML"
            )
        )
    ]
    try:
        await inline.answer(results, cache_time=300, is_personal=True)
    except Exception as e:
        logger.error(f"Inline answer error: {e}")


# Дедупликация и backoff алертов: в момент деплоя одна и та же ошибка
# прилетает пачкой (PTB ретраит поллинг), и админ получал четыре одинаковых
# сообщения. Повтор той же ошибки не спамит каждые 10 минут: 5 мин → 30 мин
# → 2 ч → 12 ч. Ключ включает место (задачу/чат), чтобы падения разных
# джоб не схлопывались в один счётчик.
_ALERT_DELAYS = (300, 1800, 7200, 43200)
_alert_cache: TTLCache = TTLCache(maxsize=256, ttl=_ALERT_DELAYS[-1])

# Ошибки getUpdates приходят в error_handler с update=None: это не падение
# обработчика, а обрыв long-polling соединения. PTB повторяет такой запрос
# сам, поэтому одиночный ReadError не должен выглядеть как «бот сломался».
# Админу пишем только если обрывы идут дольше полуминуты, и не чаще раза в час.
_POLLING_ALERT_AFTER = 30.0
_POLLING_ALERT_REPEAT = 3600.0
_POLLING_RESET_AFTER = 120.0
_polling_net_state = {"count": 0, "first": 0.0, "last": 0.0, "alerted": 0.0}


def _polling_net_alert(now: float) -> bool:
    """Учесть обрыв поллинга и решить, пора ли тревожить админа.

    Счётчик сбрасывается, если предыдущая ошибка была давно: это уже новый
    эпизод, а не продолжение старого. Время последнего алерта не сбрасываем,
    чтобы затяжной флап не присылал сообщение каждый час заново.
    """
    state = _polling_net_state
    if state["last"] and now - state["last"] > _POLLING_RESET_AFTER:
        state["count"] = 0
        state["first"] = 0.0

    state["count"] += 1
    state["last"] = now
    if not state["first"]:
        state["first"] = now

    if (now - state["first"] >= _POLLING_ALERT_AFTER
            and now - state["alerted"] >= _POLLING_ALERT_REPEAT):
        state["alerted"] = now
        return True
    return False


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    """Ловит необработанные исключения: пишет в лог и сообщает админу.

    Раньше исключение уходило только в лог, и пользователь видел тишину —
    поэтому поломки приходилось диагностировать вслепую.
    """
    error = context.error

    # Conflict = второй поллер на том же токене. При деплое на Render это
    # штатно: старый инстанс ещё держит getUpdates, пока новый поднимается.
    # Алертить им админа бессмысленно — он самоизлечивается за секунды.
    if isinstance(error, Conflict):
        logger.warning(f"Конфликт поллинга (другой инстанс): {error}")
        return

    job = getattr(context, "job", None)

    # Сеть Telegram: PTB уже перезапускает getUpdates с backoff. Это не
    # ошибка чата и не повод писать «неизвестный чат» — только лог, а при
    # затяжном обрыве один понятный алерт админу.
    if (update is None and job is None
            and isinstance(error, (NetworkError, TimedOut))):
        logger.warning(f"Сбой сети Telegram при получении апдейтов: {error}")
        if config.admin_chat_id and _polling_net_alert(time.time()):
            try:
                await context.bot.send_message(
                    config.admin_chat_id,
                    "Связь с Telegram нестабильна: идут обрывы при получении "
                    "апдейтов. Бот повторяет попытки сам; если сообщения не "
                    "приходят — проверь сервис на Render."
                )
            except Exception as e:
                logger.error(f"Не удалось отправить алерт админу: {e}")
        return

    # У ошибок JobQueue нет апдейта, зато есть context.job — по его имени
    # видно, какая фоновая задача упала.
    if job is not None:
        logger.error(f"Необработанная ошибка в задаче {job.name}", exc_info=error)
    else:
        logger.error("Необработанная ошибка при обработке апдейта", exc_info=error)

    chat = getattr(update, "effective_chat", None)
    user = getattr(update, "effective_user", None)
    where_parts: list[str] = []
    if chat is not None:
        where_parts.append(f"чат {getattr(chat, 'id', '?')}")
    elif job is not None:
        where_parts.append(f"задача {job.name}")
    else:
        where_parts.append("без апдейта")
    if user is not None:
        where_parts.append(f"от {getattr(user, 'id', '?')}")
    where = ", ".join(where_parts)
    detail = (f"{type(error).__name__}: {error}" if str(error)
              else type(error).__name__)
    alert_key = f"{where}|{detail[:200]}"
    try:
        record = _alert_cache.get(alert_key)
        now = time.time()
        if config.admin_chat_id and (record is None or now >= record[1]):
            count = 1 if record is None else record[0] + 1
            delay = _ALERT_DELAYS[min(count - 1, len(_ALERT_DELAYS) - 1)]
            _alert_cache[alert_key] = (count, now + delay)
            await context.bot.send_message(
                config.admin_chat_id,
                f"Ошибка бота ({where}):\n{detail}"[:1000]
            )
    except Exception as e:
        logger.error(f"Не удалось отправить алерт админу: {e}")

    if chat is not None:
        try:
            await chat.send_message("Что-то сломалось на моей стороне, попробуй ещё раз.")
        except Exception:
            pass


async def clear_context_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    turns = reset_dialog(context)
    if turns:
        await update.message.reply_text(
            f"=> Контекст сброшен, забыто {turns} реплик. Начинай с чистого листа."
        )
    else:
        await update.message.reply_text("=> Контекст и так пустой. С чего начнём?")


def build_application() -> Application:
    """Собирает приложение: билдер, все хендлеры, error handler.

    Вынесено из main(), чтобы сборку можно было проверить тестом: ошибки в
    сигнатурах PTB (например, лишний аргумент run_polling) иначе всплывают
    только на проде при старте и роняют бота в бесконечный рестарт.
    """
    # Без этого PTB обрабатывает апдейты строго последовательно: один долгий
    # LLM-запрос или синк кошелька останавливал бы бота для всех юзеров.
    # Ограниченный семафор — чтобы всплеск не выжег free-лимиты OpenRouter.
    # В PTB 21.1.1 этот флаг есть только у билдера, у run_polling его нет.
    # Пул на 8 соединений вместо одного: при четырёх параллельных апдейтах
    # и фоновых задачах общий пул в один сокет заставлял ответы ждать друг
    # друга. Таймауты мягче дефолтных (5 с): Render иногда отвечает медленно,
    # и пяти секунд не хватало даже на sendMessage.
    application = Application.builder() \
        .token(config.bot_token) \
        .concurrent_updates(4) \
        .connection_pool_size(8) \
        .connect_timeout(10.0) \
        .read_timeout(20.0) \
        .write_timeout(20.0) \
        .pool_timeout(10.0) \
        .get_updates_connect_timeout(10.0) \
        .get_updates_read_timeout(10.0) \
        .get_updates_pool_timeout(10.0) \
        .post_init(post_init) \
        .post_shutdown(post_shutdown) \
        .build()

    # Метка активности на любом апдейте: команда, кнопка, инлайн-запрос,
    # начало мастера. Иначе purge_stale_user_data не знает, что человек
    # жив, и удаляет начатое состояние. Группа -10 — раньше всех остальных,
    # но без ApplicationHandlerStop: обработка продолжается как обычно.
    application.add_handler(TypeHandler(Update, mark_activity), group=-10)

    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("market", market_command))
    application.add_handler(CommandHandler("start_tournament", start_dice_tournament_registration))
    application.add_handler(CommandHandler("stop_tournament", stop_tournament_command))
    application.add_handler(CommandHandler("stats", stats_command))
    application.add_handler(CommandHandler("history", history_command))
    application.add_handler(CommandHandler("leaderboard", leaderboard_command))
    application.add_handler(CommandHandler("clear", clear_context_command))
    application.add_handler(CommandHandler("marketapprent", marketapprent_command))
    application.add_handler(CommandHandler("marketappgifts", marketappgifts_command))
    application.add_handler(CommandHandler("marketapptop", marketapptop_command))
    application.add_handler(CommandHandler("ban", ban_command))
    application.add_handler(CommandHandler("unban", unban_command))
    application.add_handler(CommandHandler("kick", kick_command))

    # Крипто-бухгалтерия
    application.add_handler(CommandHandler("wallet_add", wallet_add_command))
    application.add_handler(CommandHandler("wallet_list", wallet_list_command))
    application.add_handler(CommandHandler("wallet_del", wallet_del_command))
    application.add_handler(CommandHandler("addtx", addtx_command))
    application.add_handler(CommandHandler("airdrop", airdrop_command))
    application.add_handler(CommandHandler("tx_list", tx_list_command))
    application.add_handler(CommandHandler("tx_del", tx_del_command))
    application.add_handler(CommandHandler("balance", balance_command))
    # Старые псевдонимы: /pnl сводится к /tax, /tax_setup_status — к
    # /tax_setup без аргументов. Оставлены, чтобы не ломать закреплённые
    # сообщения и привычку, но в меню «/» их больше нет.
    application.add_handler(CommandHandler("pnl", tax_command))
    application.add_handler(CommandHandler("rate", rate_command))
    application.add_handler(CommandHandler("import", import_command))
    application.add_handler(CommandHandler("tax", tax_command))
    application.add_handler(CommandHandler("tax_setup", tax_setup_command))
    application.add_handler(CommandHandler("tax_setup_status", tax_setup_command))
    application.add_handler(CommandHandler("tax_cost", tax_cost_command))
    application.add_handler(CommandHandler("tax_cost_del", tax_cost_del_command))
    application.add_handler(CommandHandler("tax_pdf", tax_pdf_command))
    application.add_handler(CommandHandler("tax_xlsx", tax_xlsx_command))
    application.add_handler(CommandHandler("tax_csv", tax_csv_command))
    application.add_handler(CommandHandler("cex_status", cex_status_command))
    application.add_handler(CommandHandler("cex_sync", cex_sync_command))
    application.add_handler(CommandHandler("autoimport", auto_import_command))
    application.add_handler(CallbackQueryHandler(
        auto_import_callback, pattern="^ai:"
    ))
    application.add_handler(CommandHandler("reconcile", reconcile_command))
    application.add_handler(CommandHandler("reconcile_xlsx", reconcile_xlsx_command))

    # Сервис управления (Telegram-интерфейс; веб-панель — /admin на порту).
    application.add_handler(CommandHandler("admin", admin_command))
    application.add_handler(CommandHandler("backup", backup_command))
    application.add_handler(CallbackQueryHandler(
        admin_menu_callback, pattern="^adm:"
    ))

    application.add_handler(CallbackQueryHandler(
        show_help_callback, pattern="^show_help$"
    ))
    # Главное меню: разделы и быстрые действия.
    register_menu_handlers(application)
    application.add_handler(CallbackQueryHandler(
        start_tournament_from_menu, pattern="^start_tournament_from_menu$"
    ))
    application.add_handler(CallbackQueryHandler(
        register_for_tournament, pattern="^register_for_tournament$"
    ))
    application.add_handler(CallbackQueryHandler(
        make_tournament_roll, pattern="^make_tournament_roll$"
    ))
    application.add_handler(CallbackQueryHandler(
        end_registration_and_start_round, pattern="^end_registration_and_start_round$"
    ))
    application.add_handler(CallbackQueryHandler(
        set_tournament_mode, pattern="^set_tournament_mode:"
    ))
    application.add_handler(CallbackQueryHandler(
        tax_export_callback, pattern="^tax(pdf|xlsx|csvi|csvs|recon|year):"
    ))
    application.add_handler(CallbackQueryHandler(
        tx_action_callback, pattern="^tx(set|del):"
    ))
    # Мастер записи операций: кнопки и пошаговая форма.
    application.add_handler(CallbackQueryHandler(
        wizard_callback, pattern=r"^wiz:(?!bulk_)"
    ))
    application.add_handler(CallbackQueryHandler(
        bulk_callback, pattern=r"^wiz:bulk_"
    ))
    application.add_handler(CallbackQueryHandler(
        tax_setup_callback, pattern=r"^taxsetup:"
    ))

    application.add_handler(InlineQueryHandler(handle_inline_query))

    application.add_error_handler(error_handler)

    # Фильтр контента: текст, подписи к медиа и сами вложения (фото, гифки,
    # стикеры, файлы). COMMAND отсекает только текстовые команды — у подписей
    # свои caption_entities, но команды в подписи никто не шлёт.
    content = (filters.TEXT | filters.CAPTION | filters.ATTACHMENT) & ~filters.COMMAND

    # Мастера (запись операции, настройка ФНС, список адресов) перехватывают
    # обычный текст до того, как он уйдёт в ИИ-чат. Группы -3, -2 и -1 —
    # раньше основной: в одной группе срабатывает только первый подходящий
    # обработчик, а мастеров несколько, и все должны получить шанс. Тот,
    # кто действительно принял текст, поднимает ApplicationHandlerStop.
    application.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE,
        wallet_bulk_text,
    ), group=-3)
    application.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE,
        wizard_text_handler,
    ), group=-2)
    application.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE,
        tax_setup_text_handler,
    ), group=-1)

    if config.news_channel_id:
        application.add_handler(MessageHandler(
            content & filters.Chat(chat_id=config.news_channel_id),
            handle_message
        ))

    application.add_handler(MessageHandler(
        content & filters.ChatType.GROUPS,
        handle_message
    ))

    application.add_handler(MessageHandler(
        content & filters.ChatType.PRIVATE,
        handle_private_message
    ))

    return application


def main():
    if not config.bot_token:
        logger.critical("BOT_TOKEN не найден!")
        # Явный ненулевой код: иначе Render считает деплой успешным, а бот
        # просто завершился и не отвечает.
        sys.exit(1)

    Thread(target=run_health_server, daemon=True).start()
    logger.info(f"Health-check сервер запущен на порту {config.port}")

    application = build_application()
    logger.info("Запуск в режиме polling")
    application.run_polling(
        allowed_updates=Update.ALL_TYPES,
    )


if __name__ == "__main__":
    main()
