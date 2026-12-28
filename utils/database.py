import sqlite3
import logging
import os
import time
import asyncio
import threading
import base64
import json
from contextlib import contextmanager
from datetime import datetime

from utils.common import normalize_ton_address

logger = logging.getLogger(__name__)

# Путь задаётся снаружи: на Render с постоянным диском — /var/data/allira.db,
# локально — файл рядом с кодом. Пустая переменная означает дефолт, иначе
# `DB_PATH=` в .env молча создал бы файл с пустым именем.
DB_PATH = (os.getenv("DB_PATH", "") or "").strip() or "allira.db"
_local = threading.local()

# Реестр открытых соединений: один на все потоки, защищён замком. Нужен, чтобы
# close_all() закрывал не только своё соединение, а все — иначе дескрипторы
# рабочих потоков (asyncio.to_thread) висели бы до выхода из процесса.
_all_conns: list[sqlite3.Connection] = []
_conns_lock = threading.Lock()


def get_connection() -> sqlite3.Connection:
    conn = getattr(_local, "conn", None)
    if conn is not None:
        try:
            conn.execute("SELECT 1").fetchone()
        except sqlite3.Error:
            # Соединение уже закрыли из другого потока — переоткрываем.
            conn = None
    if conn is None:
        conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        _local.conn = conn
        with _conns_lock:
            _all_conns.append(conn)
    return conn


@contextmanager
def get_db():
    conn = get_connection()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def close_all():
    """Закрывает соединения всех потоков, а не только текущего."""
    with _conns_lock:
        conns = list(_all_conns)
        _all_conns.clear()

    for conn in conns:
        try:
            conn.close()
        except Exception:
            pass

    if getattr(_local, "conn", None) is not None:
        _local.conn = None


def _migration_done(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM schema_migrations WHERE name = ?", (name,)
    ).fetchone() is not None


def _mark_migration(conn: sqlite3.Connection, name: str):
    conn.execute("INSERT OR IGNORE INTO schema_migrations (name) VALUES (?)", (name,))


def init_db():
    with get_db() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                message_count INTEGER DEFAULT 0,
                is_banned INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                chat_id INTEGER,
                chat_type TEXT,
                speaker TEXT,
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                tokens_used INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS tournaments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER,
                admin_id INTEGER,
                started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                ended_at TIMESTAMP,
                winner_id INTEGER,
                winner_name TEXT,
                mode TEXT,
                total_rounds INTEGER DEFAULT 0,
                total_players INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS tournament_players (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tournament_id INTEGER,
                user_id INTEGER,
                username TEXT,
                total_score INTEGER DEFAULT 0,
                eliminated_round INTEGER,
                final_position INTEGER,
                FOREIGN KEY (tournament_id) REFERENCES tournaments(id)
            );

            CREATE TABLE IF NOT EXISTS rate_limits (
                user_id INTEGER,
                chat_id INTEGER,
                last_response_time REAL DEFAULT 0,
                message_count_minute INTEGER DEFAULT 0,
                minute_start REAL DEFAULT 0,
                PRIMARY KEY (user_id, chat_id)
            );

            CREATE INDEX IF NOT EXISTS idx_messages_timestamp ON messages(timestamp);

            CREATE INDEX IF NOT EXISTS idx_users_last_seen ON users(last_seen);

            CREATE TABLE IF NOT EXISTS bot_stats (
                key TEXT PRIMARY KEY,
                value INTEGER DEFAULT 0,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS marketapp_profit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                period TEXT NOT NULL,
                profit_ton REAL NOT NULL,
                recorded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                raw_response TEXT
            );

            CREATE TABLE IF NOT EXISTS marketapp_rent_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tx_hash TEXT UNIQUE,
                category TEXT,
                nft_address TEXT,
                nft_name TEXT,
                collection_address TEXT,
                ts INTEGER NOT NULL,
                src TEXT,
                dst TEXT,
                price_nano TEXT,
                currency TEXT DEFAULT 'GRAM',
                is_extend INTEGER DEFAULT 0,
                duration INTEGER DEFAULT 0,
                source TEXT DEFAULT 'marketapp',
                wallet TEXT DEFAULT '',
                comment TEXT DEFAULT '',
                recorded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS tournament_live_state (
                chat_id INTEGER PRIMARY KEY,
                state TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS blockchain_sync_state (
                address TEXT PRIMARY KEY,
                last_synced_lt TEXT,
                last_synced_hash TEXT,
                last_synced_utime INTEGER DEFAULT 0,
                last_sync_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            -- Границы прочитанной ленты Marketapp (JSON по категориям):
            -- без них каждый прогон привязки листал платформенную ленту
            -- с самой новой записи до старта окна блокчейна (~450 запросов,
            -- из них две трети — пустые категории).
            CREATE TABLE IF NOT EXISTS linkage_feed_state (
                address TEXT PRIMARY KEY,
                feed TEXT DEFAULT '',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS schema_migrations (
                name TEXT PRIMARY KEY,
                applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS idx_tournament_live_updated ON tournament_live_state(updated_at);

            CREATE INDEX IF NOT EXISTS idx_messages_user ON messages(user_id);
            CREATE INDEX IF NOT EXISTS idx_tournaments_chat ON tournaments(chat_id);
            CREATE INDEX IF NOT EXISTS idx_tournament_players_tid ON tournament_players(tournament_id);
            CREATE INDEX IF NOT EXISTS idx_marketapp_profit_period ON marketapp_profit(period, recorded_at);
            CREATE INDEX IF NOT EXISTS idx_rent_events_ts ON marketapp_rent_events(ts);
            CREATE INDEX IF NOT EXISTS idx_rent_events_wallet ON marketapp_rent_events(wallet);
        """)

        # === Крипто-бухгалтерия (3-НДФЛ, НК РФ ред. 418-ФЗ) ===
        # Каталог активов: единое место для символа, decimals, идентификатора в
        # CoinGecko и TON-контракта для Jetton. fiat_symbol — к какой фиатной
        # валюте приводим прайс по умолчанию (для РФ — RUB).
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS crypto_assets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                chain TEXT NOT NULL DEFAULT 'sqlite',
                decimals INTEGER NOT NULL DEFAULT 9,
                coingecko_id TEXT,
                contract TEXT,
                kind TEXT NOT NULL DEFAULT 'coin',
                fiat_symbol TEXT NOT NULL DEFAULT 'RUB',
                is_active INTEGER DEFAULT 1,
                notes TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            -- Кошельки, по которым ведём учёт. address — нормализованный raw
            -- (для TON 0:hex, для EVM 0x…). Несколько кошельков на одного
            -- владельца: типичная история «холодный + биржа».
            CREATE TABLE IF NOT EXISTS crypto_wallets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL,
                label TEXT DEFAULT '',
                chain TEXT NOT NULL,
                address TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'own',
                is_active INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (chain, address)
            );

            -- Все операции по крипте. type — закрытый справочник (см.
            -- utils/crypto_db.TxType): income/disposal важны для налоговой,
            -- остальные — справочно. amount хранится в МИНИМАЛЬНЫХ единицах
            -- (нано/satoshi), отображаемое количество — amount / 10^decimals.
            CREATE TABLE IF NOT EXISTS crypto_transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL,
                ts INTEGER NOT NULL,
                wallet_id INTEGER,
                asset_id INTEGER NOT NULL,
                tx_type TEXT NOT NULL,
                direction TEXT NOT NULL,
                amount_raw TEXT NOT NULL,
                -- Фиатная стоимость всей операции на дату ts в RUB (для РФ).
                -- Для прихода это и есть «доход» по ст. 214 НК; для расхода
                -- используется в формуле «доход минус расход».
                fiat_value_rub TEXT,
                -- Себестоимость (документально подтверждённые расходы на
                -- приобретение) в RUB. Заполняется при списании через FIFO.
                cost_basis_rub TEXT,
                -- Произвольный комментарий / источник (хэш tx, ссылка на
                -- биржу, ID ордера).
                note TEXT DEFAULT '',
                source TEXT DEFAULT 'manual',
                external_id TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (asset_id) REFERENCES crypto_assets(id),
                FOREIGN KEY (wallet_id) REFERENCES crypto_wallets(id) ON DELETE SET NULL
            );

            -- Лоты (FIFO/WAC): сколько единиц актива числятся на балансе с
            -- какой себестоимостью и датой прихода. Реализация выбытия идёт
            -- по этим лотам; после реализации лот гасится, баланс
            -- пересчитывается. wallet_id нужен для /wallet_list: без него
            -- запрос по кошелькам показывал общий остаток владельца в каждом.
            CREATE TABLE IF NOT EXISTS tax_lots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL,
                asset_id INTEGER NOT NULL,
                acquired_ts INTEGER NOT NULL,
                acquired_tx_id INTEGER NOT NULL,
                wallet_id INTEGER,
                qty_remaining TEXT NOT NULL,
                cost_per_unit_rub TEXT NOT NULL,
                source TEXT DEFAULT 'manual',
                FOREIGN KEY (asset_id) REFERENCES crypto_assets(id),
                FOREIGN KEY (acquired_tx_id) REFERENCES crypto_transactions(id) ON DELETE CASCADE,
                FOREIGN KEY (wallet_id) REFERENCES crypto_wallets(id) ON DELETE SET NULL
            );

            -- Исторические курсы в RUB: на дату операции и в текущий момент.
            -- Источник — CoinGecko (для крипты) + ЦБ РФ (для USD→RUB).
            -- Без ключа работает, но RUB-курс будет рассчитан через USD.
            CREATE TABLE IF NOT EXISTS fiat_rates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                base_symbol TEXT NOT NULL,
                quote_symbol TEXT NOT NULL,
                rate TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'coingecko',
                fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (date, base_symbol, quote_symbol)
            );

            -- Настройки плательщика для отчёта 3-НДФЛ.
            CREATE TABLE IF NOT EXISTS tax_settings (
                owner_id INTEGER PRIMARY KEY,
                taxpayer_inn TEXT DEFAULT '',
                taxpayer_name TEXT DEFAULT '',
                tax_status TEXT NOT NULL DEFAULT 'resident',
                cost_basis TEXT NOT NULL DEFAULT 'fifo',
                reporting_currency TEXT NOT NULL DEFAULT 'RUB',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            -- Кэш последних сгенерированных отчётов (снапшоты расчёта,
            -- чтобы /tax повторно не пересчитывал десятки тысяч лотов).
            -- cost_basis хранится вместе с payload: после переключения
            -- FIFO ↔ WAC старый снапшот нельзя выдавать за новый расчёт.
            CREATE TABLE IF NOT EXISTS tax_reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL, year INTEGER NOT NULL,
                cost_basis TEXT NOT NULL DEFAULT 'fifo',
                payload TEXT NOT NULL,
                generated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (owner_id, year)
            );

            -- Прочие документально подтверждённые расходы за год: электричество
            -- у пула, комиссии бирж, амортизация оборудования. Уменьшают
            -- налоговую базу (ст. 221 НК РФ — расходы, уменьшающие доход).
            -- Сюда же попадают расходы майнера: без них база считалась бы
            -- завышенной на всю сумму добычи.
            CREATE TABLE IF NOT EXISTS tax_expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL,
                year INTEGER NOT NULL,
                amount_rub TEXT NOT NULL,
                category TEXT DEFAULT '',
                note TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS idx_tax_expenses_owner_year
                ON tax_expenses(owner_id, year);

            CREATE INDEX IF NOT EXISTS idx_crypto_tx_owner_ts
                ON crypto_transactions(owner_id, ts);
            CREATE INDEX IF NOT EXISTS idx_crypto_tx_asset
                ON crypto_transactions(asset_id, ts);
            CREATE INDEX IF NOT EXISTS idx_crypto_tx_type
                ON crypto_transactions(tx_type);
            CREATE INDEX IF NOT EXISTS idx_crypto_tx_external
                ON crypto_transactions(source, external_id);
            CREATE INDEX IF NOT EXISTS idx_tax_lots_owner_asset
                ON tax_lots(owner_id, asset_id, acquired_ts);
            CREATE INDEX IF NOT EXISTS idx_fiat_rates_lookup
                ON fiat_rates(base_symbol, quote_symbol, date);
            CREATE INDEX IF NOT EXISTS idx_crypto_wallets_owner
                ON crypto_wallets(owner_id);
        """)

        cols = [row["name"] for row in conn.execute("PRAGMA table_info(marketapp_rent_events)")]
        if "wallet" not in cols:
            conn.execute("ALTER TABLE marketapp_rent_events ADD COLUMN wallet TEXT DEFAULT ''")
            logger.info("Миграция: добавлена колонка wallet в marketapp_rent_events")

        # Перемещение активов ВНУТРИ отслеживаемого периметра: свой кошелёк ↔
        # биржа, биржа ↔ биржа. Экономики нет — актив тот же самый, только
        # лежит в другом месте. Такая проводка не открывает и не гасит
        # FIFO-лот и не попадает в расчётный остаток, иначе один и тот же
        # актив учитывался бы дважды (лот от покупки на бирже + лот от
        # зачисления на кошелёк).
        tx_cols = [row["name"] for row in conn.execute(
            "PRAGMA table_info(crypto_transactions)")]
        if "is_internal" not in tx_cols:
            conn.execute(
                "ALTER TABLE crypto_transactions "
                "ADD COLUMN is_internal INTEGER DEFAULT 0"
            )
            logger.info(
                "Миграция: добавлена колонка is_internal в crypto_transactions"
            )
        # Операция подтверждена пользователем: её вид и тип проверены
        # глазами, в список на проверку она больше не попадает.
        if "is_confirmed" not in tx_cols:
            conn.execute(
                "ALTER TABLE crypto_transactions "
                "ADD COLUMN is_confirmed INTEGER DEFAULT 0"
            )
            logger.info(
                "Миграция: добавлена колонка is_confirmed в crypto_transactions"
            )

        # Комментарий транзакции — единственный признак, по которому в отчёт
        # попадает именно аренда: остальные входящие переводы сюда фильтруются
        # маркерами, а без текста разобраться, какие переводы лишние, нельзя.
        if "comment" not in cols:
            conn.execute("ALTER TABLE marketapp_rent_events ADD COLUMN comment TEXT DEFAULT ''")
            logger.info("Миграция: добавлена колонка comment в marketapp_rent_events")

        # Привязка лота к кошельку: /wallet_list больше не должен показывать
        # общий остаток владельца в каждом кошельке. Старые лоты привязываем
        # к кошельку операции, по которой они были открыты.
        lot_cols = [row["name"] for row in conn.execute(
            "PRAGMA table_info(tax_lots)")]
        if "wallet_id" not in lot_cols:
            conn.execute("ALTER TABLE tax_lots ADD COLUMN wallet_id INTEGER")
            logger.info("Миграция: добавлена колонка wallet_id в tax_lots")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tax_lots_wallet "
            "ON tax_lots(owner_id, wallet_id, asset_id)"
        )
        if not _migration_done(conn, "backfill_tax_lot_wallet"):
            conn.execute(
                """
                UPDATE tax_lots
                SET wallet_id = (
                    SELECT t.wallet_id FROM crypto_transactions t
                    WHERE t.id = tax_lots.acquired_tx_id
                )
                WHERE wallet_id IS NULL
                """
            )
            _mark_migration(conn, "backfill_tax_lot_wallet")

        # В старых снапшотах отчёта не было метода расчёта. После смены
        # FIFO ↔ WAC их нельзя считать актуальными, поэтому чистим один раз:
        # отчёт — производные данные, он пересобирается из операций.
        report_cols = [row["name"] for row in conn.execute(
            "PRAGMA table_info(tax_reports)")]
        if "cost_basis" not in report_cols:
            conn.execute(
                "ALTER TABLE tax_reports "
                "ADD COLUMN cost_basis TEXT NOT NULL DEFAULT 'fifo'"
            )
            conn.execute("DELETE FROM tax_reports")
            logger.info(
                "Миграция: добавлена колонка cost_basis в tax_reports; "
                "старые снапшоты удалены"
            )

        # Раньше эти два UPDATE по всей таблице аренды гонялись на КАЖДОМ старте
        # и замедляли деплой по мере роста данных. Одноразовый бэкфилл.
        if not _migration_done(conn, "backfill_rent_wallet"):
            conn.execute(
                "UPDATE marketapp_rent_events SET wallet = dst WHERE wallet = '' AND dst <> ''"
            )
            conn.execute(
                "UPDATE marketapp_rent_events SET wallet = dst "
                "WHERE wallet <> '' AND wallet <> dst AND dst <> '' AND dst LIKE '0:%'"
            )
            _mark_migration(conn, "backfill_rent_wallet")

        # Старые quote-ноги продаж писались без себестоимости. Из-за этого
        # последующая продажа полученного USDT облагалась второй раз.
        # Чиним уже накопленные данные один раз: себестоимость quote-ноги
        # равна рублёвой выручке парной продажи. Кэш отчётов сбрасываем —
        # в нём лежат цифры, посчитанные по старым данным.
        if "external_id" in tx_cols and not _migration_done(
            conn, "backfill_quote_leg_cost"
        ):
            fixed = conn.execute(
                """
                UPDATE crypto_transactions
                SET cost_basis_rub = (
                    SELECT b.fiat_value_rub
                    FROM crypto_transactions b
                    WHERE b.owner_id = crypto_transactions.owner_id
                      AND b.external_id = substr(
                          crypto_transactions.external_id, 1,
                          length(crypto_transactions.external_id) - 6
                      )
                      AND b.tx_type = 'sell'
                      AND b.fiat_value_rub IS NOT NULL
                      AND b.fiat_value_rub <> ''
                )
                WHERE tx_type = 'trade_in'
                  AND external_id LIKE '%:quote'
                  AND (cost_basis_rub IS NULL OR cost_basis_rub = '')
                  AND EXISTS (
                      SELECT 1
                      FROM crypto_transactions b
                      WHERE b.owner_id = crypto_transactions.owner_id
                        AND b.external_id = substr(
                            crypto_transactions.external_id, 1,
                            length(crypto_transactions.external_id) - 6
                        )
                        AND b.tx_type = 'sell'
                        AND b.fiat_value_rub IS NOT NULL
                        AND b.fiat_value_rub <> ''
                  )
                """
            )
            if fixed.rowcount:
                conn.execute("DELETE FROM tax_reports")
            _mark_migration(conn, "backfill_quote_leg_cost")
            logger.info(
                "Миграция: себестоимость quote-ног восстановлена "
                f"у {max(fixed.rowcount, 0)} операций"
            )

    logger.info("База данных инициализирована")


def _sync_init_db():
    init_db()


def _sync_upsert_user(user_id: int, username: str = None, first_name: str = None):
    with get_db() as conn:
        conn.execute("""
            INSERT INTO users (user_id, username, first_name, last_seen, message_count)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP, 1)
            ON CONFLICT(user_id) DO UPDATE SET
                username = COALESCE(excluded.username, users.username),
                first_name = COALESCE(excluded.first_name, users.first_name),
                last_seen = CURRENT_TIMESTAMP,
                message_count = users.message_count + 1
        """, (user_id, username, first_name))


def _maybe_prune(conn: sqlite3.Connection, now: float):
    """Периодическая чистка служебных таблиц, не чаще раза в 5 минут.

    messages мы чистим по возрасту, а rate_limits — по неактивности: раньше
    таблица росла на каждую пару (user_id, chat_id) и не удалялась никогда.
    """
    last = getattr(_local, "last_prune", 0.0)
    if now - last <= 300:
        return
    _local.last_prune = now
    conn.execute(
        "DELETE FROM messages WHERE timestamp < datetime('now', '-30 days')"
    )
    conn.execute(
        "DELETE FROM rate_limits WHERE last_response_time < ? AND minute_start < ?",
        (now - 3600, now - 3600),
    )


def _sync_log_message(user_id: int, chat_id: int, chat_type: str, speaker: str):
    with get_db() as conn:
        conn.execute("""
            INSERT INTO messages (user_id, chat_id, chat_type, speaker)
            VALUES (?, ?, ?, ?)
        """, (user_id, chat_id, chat_type, speaker))
        _sync_increment_stat("total_messages")
        # Таблица messages росла без прунинга. /stats и get_active_users
        # считают по ней, поэтому на бесплатном инстансе со временем запросы
        # деградировали. Чистим раз в ~1000 записей, не чаще раза в 5 минут.
        _maybe_prune(conn, time.time())


def _sync_check_rate_limit(user_id: int, chat_id: int, cooldown: float = 3.0, max_per_minute: int = 5) -> bool:
    now = time.time()
    with get_db() as conn:
        _maybe_prune(conn, now)
        row = conn.execute(
            "SELECT last_response_time, message_count_minute, minute_start FROM rate_limits WHERE user_id=? AND chat_id=?",
            (user_id, chat_id)
        ).fetchone()

        if not row:
            conn.execute(
                "INSERT INTO rate_limits (user_id, chat_id, last_response_time, message_count_minute, minute_start) VALUES (?, ?, ?, 1, ?)",
                (user_id, chat_id, now, now)
            )
            return True

        last_time = row["last_response_time"]
        count = row["message_count_minute"]
        minute_start = row["minute_start"]

        if now - last_time < cooldown:
            return False

        if now - minute_start > 60:
            count = 0
            minute_start = now

        if count >= max_per_minute:
            return False

        conn.execute("""
            UPDATE rate_limits SET last_response_time=?, message_count_minute=?, minute_start=?
            WHERE user_id=? AND chat_id=?
        """, (now, count + 1, minute_start, user_id, chat_id))
        return True


async def upsert_user(user_id: int, username: str = None, first_name: str = None):
    await asyncio.to_thread(_sync_upsert_user, user_id, username, first_name)


async def log_message(user_id: int, chat_id: int, chat_type: str, speaker: str):
    await asyncio.to_thread(_sync_log_message, user_id, chat_id, chat_type, speaker)


async def check_rate_limit(user_id: int, chat_id: int, cooldown: float = 3.0, max_per_minute: int = 5) -> bool:
    return await asyncio.to_thread(_sync_check_rate_limit, user_id, chat_id, cooldown, max_per_minute)


def _sync_save_tournament(chat_id: int, admin_id: int, mode: str, total_rounds: int,
                     total_players: int, winner_id: int = None, winner_name: str = None) -> int:
    with get_db() as conn:
        cursor = conn.execute("""
            INSERT INTO tournaments (chat_id, admin_id, ended_at, winner_id, winner_name, mode, total_rounds, total_players)
            VALUES (?, ?, CURRENT_TIMESTAMP, ?, ?, ?, ?, ?)
        """, (chat_id, admin_id, winner_id, winner_name, mode, total_rounds, total_players))
        return cursor.lastrowid


def _sync_save_tournament_players(tournament_id: int, players: dict):
    with get_db() as conn:
        for user_id, data in players.items():
            conn.execute("""
                INSERT INTO tournament_players (tournament_id, user_id, username, total_score, eliminated_round, final_position)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (
                tournament_id, user_id, data.get("username", ""),
                data.get("total_score", 0),
                data.get("eliminated_round"),
                data.get("final_position")
            ))


async def save_tournament(chat_id: int, admin_id: int, mode: str, total_rounds: int,
                     total_players: int, winner_id: int = None, winner_name: str = None) -> int:
    return await asyncio.to_thread(_sync_save_tournament, chat_id, admin_id, mode, total_rounds, total_players, winner_id, winner_name)


async def save_tournament_players(tournament_id: int, players: dict):
    await asyncio.to_thread(_sync_save_tournament_players, tournament_id, players)


def _sync_get_tournament_history(limit: int = 10) -> list:
    with get_db() as conn:
        rows = conn.execute("""
            SELECT t.*, 
                   (SELECT COUNT(*) FROM tournament_players WHERE tournament_id=t.id) as player_count
            FROM tournaments t
            ORDER BY t.ended_at DESC
            LIMIT ?
        """, (limit,)).fetchall()
        return [dict(r) for r in rows]


def _sync_get_tournament_leaderboard(limit: int = 10) -> list:
    with get_db() as conn:
        rows = conn.execute("""
            SELECT username, 
                   COUNT(*) as wins,
                   SUM(total_players) as total_participants
            FROM tournaments t
            JOIN tournament_players tp ON tp.tournament_id = t.id
            WHERE tp.user_id = t.winner_id AND t.winner_id IS NOT NULL
            GROUP BY t.winner_id
            ORDER BY wins DESC
            LIMIT ?
        """, (limit,)).fetchall()
        return [dict(r) for r in rows]


def _sync_get_top_speakers(limit: int = 10) -> list:
    with get_db() as conn:
        rows = conn.execute("""
            SELECT speaker, COUNT(*) as count
            FROM messages
            WHERE timestamp > datetime('now', '-7 days')
            GROUP BY speaker
            ORDER BY count DESC
            LIMIT ?
        """, (limit,)).fetchall()
        return [dict(r) for r in rows]


def _sync_get_active_users(days: int = 7, limit: int = 10) -> list:
    """Топ активных игроков за указанный период.

    Раньше сортировка шла по users.message_count — накопительному счётчику за
    всё время, из-за чего подпись «за 30 дней» в /stats не соответствовала
    ответу. Считаем по журналу messages (он чистится старше 30 дней).
    """
    with get_db() as conn:
        rows = conn.execute("""
            SELECT u.username, u.first_name, COUNT(m.id) AS message_count
            FROM users u
            JOIN messages m ON m.user_id = u.user_id
            WHERE m.timestamp > datetime('now', ?)
            GROUP BY u.user_id
            ORDER BY message_count DESC
            LIMIT ?
        """, (f"-{days} days", limit)).fetchall()
        if rows:
            return [dict(r) for r in rows]

        # Журнал пуст (свежая база или сообщения ещё не логировались) —
        # откатываемся на накопительный счётчик из users.
        rows = conn.execute("""
            SELECT username, first_name, message_count
            FROM users
            WHERE last_seen > datetime('now', ?)
            ORDER BY message_count DESC
            LIMIT ?
        """, (f"-{days} days", limit)).fetchall()
        return [dict(r) for r in rows]


def _sync_load_live_states() -> dict[int, dict]:
    with get_db() as conn:
        rows = conn.execute("SELECT chat_id, state FROM tournament_live_state").fetchall()
    out = {}
    for row in rows:
        try:
            out[int(row["chat_id"])] = json.loads(row["state"])
        except (ValueError, TypeError):
            logger.warning(f"Битое состояние турнира для чата {row['chat_id']}, пропускаю")
    return out


def _sync_save_live_state(chat_id: int, state: dict):
    payload = json.dumps(state, ensure_ascii=False, default=list)
    with get_db() as conn:
        conn.execute("""
            INSERT INTO tournament_live_state (chat_id, state, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(chat_id) DO UPDATE SET
                state = excluded.state,
                updated_at = CURRENT_TIMESTAMP
        """, (chat_id, payload))


def _sync_delete_live_state(chat_id: int):
    with get_db() as conn:
        conn.execute("DELETE FROM tournament_live_state WHERE chat_id=?", (chat_id,))


def _sync_prune_live_states(max_age_hours: int = 24) -> int:
    with get_db() as conn:
        cur = conn.execute(
            "DELETE FROM tournament_live_state WHERE updated_at < datetime('now', ?)",
            (f"-{max_age_hours} hours",)
        )
        return cur.rowcount


async def load_live_states() -> dict[int, dict]:
    return await asyncio.to_thread(_sync_load_live_states)


async def save_live_state(chat_id: int, state: dict):
    return await asyncio.to_thread(_sync_save_live_state, chat_id, state)


async def delete_live_state(chat_id: int):
    return await asyncio.to_thread(_sync_delete_live_state, chat_id)


async def prune_live_states(max_age_hours: int = 24) -> int:
    return await asyncio.to_thread(_sync_prune_live_states, max_age_hours)


async def get_tournament_history(limit: int = 10) -> list:
    return await asyncio.to_thread(_sync_get_tournament_history, limit)


async def get_tournament_leaderboard(limit: int = 10) -> list:
    return await asyncio.to_thread(_sync_get_tournament_leaderboard, limit)


async def get_top_speakers(limit: int = 10) -> list:
    return await asyncio.to_thread(_sync_get_top_speakers, limit)


async def get_active_users(days: int = 7, limit: int = 10) -> list:
    return await asyncio.to_thread(_sync_get_active_users, days, limit)


def _sync_increment_stat(key: str, amount: int = 1):
    with get_db() as conn:
        conn.execute("""
            INSERT INTO bot_stats (key, value, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET
                value = bot_stats.value + ?,
                updated_at = CURRENT_TIMESTAMP
        """, (key, amount, amount))


async def increment_stat(key: str, amount: int = 1):
    return await asyncio.to_thread(_sync_increment_stat, key, amount)


def _sync_get_stat(key: str) -> int:
    with get_db() as conn:
        row = conn.execute("SELECT value FROM bot_stats WHERE key=?", (key,)).fetchone()
        return row["value"] if row else 0


async def get_stat(key: str) -> int:
    return await asyncio.to_thread(_sync_get_stat, key)


def _sync_set_stat(key: str, value: int):
    """Записать абсолютное значение счётчика (не приращение)."""
    with get_db() as conn:
        conn.execute("""
            INSERT INTO bot_stats (key, value, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = CURRENT_TIMESTAMP
        """, (key, int(value)))


async def set_stat(key: str, value: int):
    return await asyncio.to_thread(_sync_set_stat, key, value)


def _sync_get_total_users() -> int:
    with get_db() as conn:
        row = conn.execute("SELECT COUNT(*) as cnt FROM users").fetchone()
        return row["cnt"] if row else 0


async def get_total_users() -> int:
    return await asyncio.to_thread(_sync_get_total_users)


def _sync_get_total_tournaments() -> int:
    with get_db() as conn:
        row = conn.execute("SELECT COUNT(*) as cnt FROM tournaments").fetchone()
        return row["cnt"] if row else 0


async def get_total_tournaments() -> int:
    return await asyncio.to_thread(_sync_get_total_tournaments)


def _sync_get_messages_today() -> int:
    with get_db() as conn:
        row = conn.execute(
            "SELECT COUNT(*) as cnt FROM messages WHERE timestamp > datetime('now', 'start of day')"
        ).fetchone()
        return row["cnt"] if row else 0


async def get_messages_today() -> int:
    return await asyncio.to_thread(_sync_get_messages_today)


def _sync_is_user_banned(user_id: int) -> bool:
    with get_db() as conn:
        row = conn.execute("SELECT is_banned FROM users WHERE user_id=?", (user_id,)).fetchone()
        return bool(row["is_banned"]) if row else False


def _sync_set_user_banned(user_id: int, banned: bool):
    with get_db() as conn:
        # UPSERT: юзер мог ещё ни разу не писать (бан по id из списка),
        # тогда UPDATE не затронул бы ни одной строки.
        conn.execute("""
            INSERT INTO users (user_id, username, first_name, message_count, is_banned)
            VALUES (?, NULL, NULL, 0, ?)
            ON CONFLICT(user_id) DO UPDATE SET is_banned = excluded.is_banned
        """, (user_id, 1 if banned else 0))


async def is_user_banned(user_id: int) -> bool:
    return await asyncio.to_thread(_sync_is_user_banned, user_id)


async def set_user_banned(user_id: int, banned: bool):
    await asyncio.to_thread(_sync_set_user_banned, user_id, banned)


def _sync_save_marketapp_profit(period: str, profit_ton: float, raw_response: str = None):
    with get_db() as conn:
        conn.execute("""
            INSERT INTO marketapp_profit (period, profit_ton, raw_response)
            VALUES (?, ?, ?)
        """, (period, profit_ton, raw_response))


def _sync_get_profit_for_period(period: str, days_back: int) -> list:
    with get_db() as conn:
        rows = conn.execute("""
            SELECT profit_ton, recorded_at
            FROM marketapp_profit
            WHERE period = ? AND recorded_at > datetime('now', ?)
            ORDER BY recorded_at DESC
        """, (period, f"-{days_back} days")).fetchall()
        return [dict(r) for r in rows]


def _sync_get_previous_profit(period: str) -> dict | None:
    with get_db() as conn:
        row = conn.execute("""
            SELECT profit_ton, recorded_at
            FROM marketapp_profit
            WHERE period = ?
            ORDER BY recorded_at DESC
            LIMIT 1 OFFSET 1
        """, (period,)).fetchone()
        return dict(row) if row else None


async def save_marketapp_profit(period: str, profit_ton: float, raw_response: str = None):
    await asyncio.to_thread(_sync_save_marketapp_profit, period, profit_ton, raw_response)


async def get_profit_for_period(period: str, days_back: int) -> list:
    return await asyncio.to_thread(_sync_get_profit_for_period, period, days_back)


async def get_previous_profit(period: str) -> dict | None:
    return await asyncio.to_thread(_sync_get_previous_profit, period)


# Единый нормализатор TON-адресов (см. utils.common.normalize_ton_address).
_normalize_addr = normalize_ton_address


def _decode_hash(value: str) -> str | None:
    """Хеш в hex, если строка декодируется ровно в 32 байта (hex или base64)."""
    v = value[2:] if value.startswith("0x") else value
    raw = None
    if len(v) == 64:
        try:
            raw = bytes.fromhex(v)
        except ValueError:
            raw = None
    if raw is None:
        b = v.replace("-", "+").replace("_", "/")
        b += "=" * ((4 - len(b) % 4) % 4)
        try:
            raw = base64.b64decode(b)
        except Exception:
            raw = None
    if raw is not None and len(raw) == 32:
        return raw.hex()
    return None


def _canonical_tx_hash(tx_hash: str) -> str:
    """Хеш транзакции в каноничном виде (hex).

    Источники отдают его по-разному: hex, base64, «0x…», а TONAPI —
    event_id вида «<hash>:<lt>». Перебираем кандидатов (целиком и по
    частям через двоеточие) и берём первый, что декодируется в 32 байта.
    Без этого хеш TONAPI никогда не совпадал с хешем TON Center, и вся
    привязка уходила в запасную ветку «по цене в окне ±2ч».
    """
    h = (tx_hash or "").strip()
    if not h:
        return ""
    candidates = [h]
    if ":" in h:
        candidates.extend(p for p in h.split(":") if p)
    for cand in candidates:
        got = _decode_hash(cand)
        if got:
            return got
    return h.lower()


def _sync_find_rent_event(conn, ts: int, src: str, dst: str, wallet: str = "",
                          nft_address: str = ""):
    """Найти блокчейн-платёж под запись Marketapp по ts±300 и src/dst.

    Раньше выборка была `LIMIT 1` без порядка: при нескольких платежах
    одного отправителя в пятиминутном окне всегда возвращалась одна и та же
    строка. Вторая запись Marketapp перезаписывала её (или обновляла уже
    привязанную), а соседний платёж навсегда оставался без подарка.
    Теперь предпочтение — строке с тем же подарком или ещё не привязанной,
    затем ближайшей по времени. Если задан подарок, чужие привязки не
    трогаем: запись не должна перекрашивать уже привязанный платёж.
    """
    norm_src = _normalize_addr(src)
    norm_dst = _normalize_addr(dst)
    try:
        ts = int(ts)
    except (TypeError, ValueError):
        ts = 0
    if ts > 10_000_000_000:  # миллисекунды -> секунды
        ts //= 1000
    rows = conn.execute(
        "SELECT id, wallet, price_nano, nft_address, ts FROM marketapp_rent_events "
        "WHERE ts BETWEEN ? AND ? AND src=? AND dst=?",
        (ts - 300, ts + 300, norm_src, norm_dst)
    ).fetchall()
    if not rows:
        return None
    norm_nft = (nft_address or "").strip()
    if norm_nft:
        # Строки, привязанные к другому подарку, не кандидаты: иначе новая
        # запись перезаписала бы чужую привязку вместо свободного платежа.
        allowed = [
            r for r in rows
            if not (r["nft_address"] or "").strip()
            or (r["nft_address"] or "").strip() == norm_nft
        ]
        if not allowed:
            return None
        rows = allowed

    def _rank(row):
        linked = (row["nft_address"] or "").strip()
        same_or_free = 0 if (not linked or linked == norm_nft) else 1
        try:
            row_ts = int(row["ts"] or 0)
        except (TypeError, ValueError):
            row_ts = 0
        return (same_or_free, abs(row_ts - ts), int(row["id"]))

    row = min(rows, key=_rank)
    norm_wallet = _normalize_addr(wallet)
    if row["wallet"] != norm_wallet:
        conn.execute(
            "UPDATE marketapp_rent_events SET wallet=? WHERE id=?",
            (norm_wallet, row["id"]),
        )
    return row


# Каким способом привязался последний батч: по хешу транзакции (точно),
# по точному совпадению src/dst/ts или по цене в окне ±2ч (эвристика).
# Разбивка видна в /health — по ней отличим надёжную привязку от угадывания.
LAST_MATCH_PATHS: dict = {"hash": 0, "exact": 0, "price_tight": 0, "price": 0}


def _sync_enrich_blockchain_event(conn, event: dict, wallet: str = "") -> int:
    tx_hash = event.get("tx_hash")
    canon_hash = _canonical_tx_hash(tx_hash) if tx_hash else None
    ts = int(event.get("ts", 0) or 0)
    src = _normalize_addr(event.get("src", ""))
    dst = _normalize_addr(event.get("dst", ""))
    if ts > 10_000_000_000:  # миллисекунды -> секунды
        ts //= 1000
    price = int(float(event.get("price_nano") or 0))
    nft_address = (event.get("address") or "").strip()

    def _same_or_free(row) -> bool:
        linked = (row["nft_address"] or "").strip()
        return not linked or not nft_address or linked == nft_address

    existing = None
    path = ""
    if canon_hash:
        rows = conn.execute(
            "SELECT id, price_nano, nft_address, ts FROM marketapp_rent_events "
            "WHERE tx_hash=?",
            (canon_hash,),
        ).fetchall()
        if rows:
            # По хешу транзакция одна; если строк несколько (дубли) —
            # выбираем ту, что уже относится к этому подарку или свободна.
            preferred = [r for r in rows if _same_or_free(r)] or rows
            existing = preferred[0]
            path = "hash"
    if existing is None:
        existing = _sync_find_rent_event(
            conn, ts, src, dst, wallet, nft_address=nft_address
        )
        if existing is not None:
            path = "exact"
    # У Marketapp src/dst записаны с другой стороны (в /health это видно:
    # direction = out, то есть в их записи мы — отправитель). Сверяем и
    # перевёрнутую пару: это то же точное совпадение, а не подбор по цене.
    if existing is None:
        existing = _sync_find_rent_event(
            conn, ts, dst, src, wallet, nft_address=nft_address
        )
        if existing is not None:
            path = "exact"

    # Робастный матч: ts-окно + цена с допуском + кошелёк в src|dst
    if existing is None and ts:
        norm_wallet = _normalize_addr(wallet)
        if price > 0:
            # Окно сужаем от ±300 секунд к ±2 часам: запись Marketapp и
            # платёж — одна операция (цена и время совпадают), но src/dst
            # у API другие, а хеш может быть закодирован иначе. Часовое
            # окно раньше было единственным, что работало, — и оно же
            # могло приписать платёж соседнему по цене переводу.
            for window, label in ((300, "price_tight"), (7200, "price")):
                rows = conn.execute(
                    "SELECT id, src, dst, price_nano, nft_address, ts "
                    "FROM marketapp_rent_events "
                    "WHERE (src=? OR dst=?) AND ts BETWEEN ? AND ?",
                    (norm_wallet, norm_wallet, ts - window, ts + window),
                ).fetchall()
                candidates = []
                for r in rows:
                    if not _same_or_free(r):
                        continue
                    row_price = int(float(r["price_nano"] or 0))
                    if row_price > 0:
                        diff = abs(row_price - price)
                        if diff / max(row_price, price, 1) < 0.05:
                            candidates.append(r)
                if candidates:
                    # Ближайший по времени платёж важнее совпадения цены:
                    # повторное чтение той же записи ленты находит ту же
                    # строку, а соседний платёж — свою свободную.
                    existing = min(
                        candidates,
                        key=lambda r: (
                            abs(int(float(r["ts"] or 0)) - ts),
                            abs(int(float(r["price_nano"] or 0)) - price),
                            0 if not (r["nft_address"] or "").strip() else 1,
                            int(r["id"]),
                        ),
                    )
                    path = label
                    break

    if existing is None:
        return 0
    if path:
        LAST_MATCH_PATHS[path] = LAST_MATCH_PATHS.get(path, 0) + 1

    # Деньги считаем по блокчейну: price_nano хранит реально полученную
    # сумму, а Marketapp отдаёт свою цену аренды — после обогащения доход
    # разъезжался с поступлениями (проверено: +0.31 TON на 63 записях).
    # Их ценой заполняем только пустое поле.
    stored_price = ""
    if "price_nano" in existing.keys():
        stored_price = str(existing["price_nano"] or "")
    price_value = stored_price if stored_price not in ("", "0", "0.0") \
        else str(event.get("price_nano", "0"))
    stored_nft = ""
    if "nft_address" in existing.keys():
        stored_nft = (existing["nft_address"] or "").strip()

    conn.execute("""
        UPDATE marketapp_rent_events
        SET category=?, nft_address=?, nft_name=?, collection_address=?,
            price_nano=?, is_extend=?, duration=?, wallet=?, source='marketapp'
        WHERE id=?
    """, (
        event.get("category", ""),
        nft_address or stored_nft,
        event.get("name", ""),
        event.get("collection_address", ""),
        price_value,
        1 if event.get("is_extend") else 0,
        int(event.get("duration", 0) or 0),
        _normalize_addr(wallet),
        existing["id"],
    ))
    return 1


def _sync_enrich_blockchain_events(events: list, wallet: str = "") -> int:
    LAST_MATCH_PATHS.update({"hash": 0, "exact": 0, "price_tight": 0, "price": 0})
    with get_db() as conn:
        saved = 0
        for event in events:
            saved += _sync_enrich_blockchain_event(conn, event, wallet)
        return saved


def _sync_save_blockchain_rent_events(events: list, wallet: str = "") -> int:
    with get_db() as conn:
        saved = 0
        for ev in events:
            tx_hash = ev.get("tx_hash")
            if not tx_hash:
                continue
            canon_hash = _canonical_tx_hash(tx_hash)
            ts = int(ev.get("ts", 0) or 0)
            src = _normalize_addr(ev.get("src", ""))
            dst = _normalize_addr(ev.get("dst", ""))
            wallet = _normalize_addr(wallet)
            if canon_hash:
                existing = conn.execute(
                    "SELECT id, wallet FROM marketapp_rent_events WHERE tx_hash=? LIMIT 1", (canon_hash,)
                ).fetchone()
                if existing:
                    if existing["wallet"] != wallet:
                        conn.execute(
                            "UPDATE marketapp_rent_events SET wallet=? WHERE id=?",
                            (wallet, existing["id"]),
                        )
                    continue
            if _sync_find_rent_event(conn, ts, src, dst, wallet):
                continue
            cursor = conn.execute("""
                INSERT OR IGNORE INTO marketapp_rent_events
                    (tx_hash, ts, src, dst, price_nano, source, wallet, comment)
                VALUES (?, ?, ?, ?, ?, 'blockchain', ?, ?)
            """, (
                canon_hash or tx_hash,
                ts,
                src,
                dst,
                str(ev.get("value_nano", "0")),
                wallet,
                (ev.get("comment") or "")[:200],
            ))
            saved += cursor.rowcount
        return saved


def _sync_get_sync_state(address: str) -> dict | None:
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM blockchain_sync_state WHERE address = ?", (address,)
        ).fetchone()
        return dict(row) if row else None


def _sync_set_sync_state(address: str, lt: str, hash_val: str, utime: int):
    with get_db() as conn:
        conn.execute("""
            INSERT INTO blockchain_sync_state (address, last_synced_lt, last_synced_hash, last_synced_utime, last_sync_at)
            VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(address) DO UPDATE SET
                last_synced_lt = excluded.last_synced_lt,
                last_synced_hash = excluded.last_synced_hash,
                last_synced_utime = excluded.last_synced_utime,
                last_sync_at = CURRENT_TIMESTAMP
        """, (address, lt, hash_val, utime))


def _sync_get_linkage_feed(address: str) -> dict:
    """Границы прочитанной ленты Marketapp по категориям (JSON).

    Формат: {"gifts": {"top_ts": <ts самой новой записи на прошлом прогоне>,
    "depth_ts": <самая старая прочитанная ts>}}. Хранится отдельно от
    blockchain_sync_state: та таблица — чекпоинт скана, и лишняя строка в
    ней сломала бы логику «нет чекпоинта -> полный синк» после деплоя.
    """
    with get_db() as conn:
        row = conn.execute(
            "SELECT feed FROM linkage_feed_state WHERE address = ?",
            (_normalize_addr(address),)
        ).fetchone()
        if not row or not row["feed"]:
            return {}
        try:
            data = json.loads(row["feed"])
        except (TypeError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}


def _sync_set_linkage_feed(address: str, feed: dict) -> None:
    with get_db() as conn:
        conn.execute("""
            INSERT INTO linkage_feed_state (address, feed)
            VALUES (?, ?)
            ON CONFLICT(address) DO UPDATE SET
                feed = excluded.feed,
                updated_at = CURRENT_TIMESTAMP
        """, (_normalize_addr(address), json.dumps(feed, ensure_ascii=False)))


def _sync_get_all_rent_events(wallet: str = "") -> list:
    # Без LIMIT выборка держала в памяти ВСЮ таблицу аренды — на free-инстансе
    # с десятками тысяч платежей это прямой путь к OOM. Держим свежие 50k
    # (записи отсортированы по времени), итоги считаются по ним же.
    with get_db() as conn:
        if wallet:
            rows = conn.execute(
                "SELECT * FROM marketapp_rent_events WHERE wallet=? "
                "ORDER BY ts DESC LIMIT 50000",
                (_normalize_addr(wallet),)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM marketapp_rent_events ORDER BY ts DESC LIMIT 50000"
            ).fetchall()
        return [dict(r) for r in rows]


async def save_blockchain_rent_events(events: list, wallet: str = "") -> int:
    return await asyncio.to_thread(_sync_save_blockchain_rent_events, events, wallet)


async def get_sync_state(address: str) -> dict | None:
    return await asyncio.to_thread(_sync_get_sync_state, address)


async def set_sync_state(address: str, lt: str, hash_val: str, utime: int):
    return await asyncio.to_thread(_sync_set_sync_state, address, lt, hash_val, utime)


async def get_linkage_feed(address: str) -> dict:
    return await asyncio.to_thread(_sync_get_linkage_feed, address)


async def set_linkage_feed(address: str, feed: dict) -> None:
    return await asyncio.to_thread(_sync_set_linkage_feed, address, feed)


async def get_all_rent_events(wallet: str = "") -> list:
    return await asyncio.to_thread(_sync_get_all_rent_events, wallet)


def _sync_get_rent_events_stats() -> dict:
    """Счётчики базы аренды для /health и диагностики.

    Render (free) не даёт постоянного диска: SQLite стирается при каждом
    деплое, и без этих чисел «нет данных» в отчётах приходится выяснять
    вслепую по логам и репликам бота.
    """
    with get_db() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS total, "
            "COUNT(DISTINCT tx_hash) AS distinct_hash, "
            "COALESCE(SUM(CASE WHEN nft_address IS NOT NULL AND nft_address <> '' "
            "THEN 1 ELSE 0 END), 0) AS linked, "
            "COALESCE(MAX(ts), 0) AS last_ts, "
            "COALESCE(MIN(ts), 0) AS oldest_ts "
            "FROM marketapp_rent_events"
        ).fetchone()
        by_source = {
            (r["source"] or "-"): int(r["n"])
            for r in conn.execute(
                "SELECT COALESCE(NULLIF(source, ''), '-') AS source, COUNT(*) AS n "
                "FROM marketapp_rent_events GROUP BY source"
            ).fetchall()
        }
        # Проверка единиц duration: API отдаёт секунды (86400..31536000 =
        # 1..365 дн.). Сумма платежей на сумму сроков даёт среднюю дневную
        # ставку — правдоподобное значение подтверждает, что доходность
        # по сроку считается верно.
        dur = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(duration), 0) AS secs, "
            "COALESCE(SUM(CAST(price_nano AS REAL)), 0) AS nano "
            "FROM marketapp_rent_events WHERE duration BETWEEN 86400 AND 31536000"
        ).fetchone()
        # Сырые значения duration > 0, включая невпавшие в диапазон: по min/max
        # видно, в каких единицах приходит срок (дни/часы/секунды) и приходит ли.
        dur_raw = conn.execute(
            "SELECT COUNT(*) AS n, MIN(duration) AS mn, MAX(duration) AS mx "
            "FROM marketapp_rent_events WHERE duration > 0"
        ).fetchone()
        dur_days = (dur["secs"] or 0) / 86400
        dur_ton = (dur["nano"] or 0) / 1_000_000_000
        # Структура комментариев: платежи аренды помечены в блокчейне текстом,
        # и по top-12 видно, что реально попало в «доход» и сколько TON на
        # каждую подпись приходится. linked — сколько из этих платежей
        # подтверждены записью самого Marketapp (привязка к NFT).
        cmts = conn.execute(
            "SELECT comment, COUNT(*) AS n, "
            "COALESCE(SUM(CASE WHEN nft_address IS NOT NULL AND nft_address <> '' "
            "THEN 1 ELSE 0 END), 0) AS linked, "
            "COALESCE(SUM(CAST(price_nano AS REAL)), 0) AS nano "
            "FROM marketapp_rent_events "
            "WHERE comment IS NOT NULL AND comment <> '' "
            "GROUP BY comment ORDER BY n DESC LIMIT 12"
        ).fetchall()
        no_comment = conn.execute(
            "SELECT COUNT(*) AS n FROM marketapp_rent_events "
            "WHERE comment IS NULL OR comment = ''"
        ).fetchone()
        return {
            "total": int(row["total"] or 0),
            # Дубли по хешу = один платёж, записанный дважды: total при
            # существенно меньшем distinct_hash означает раздутый «доход».
            "distinct_hash": int(row["distinct_hash"] or 0),
            "linked": int(row["linked"] or 0),
            "last_ts": int(row["last_ts"] or 0),
            # Глубина истории: если скан оборвался, oldest_ts встаёт на
            # последние дни, и «доход за период» молча недосчитывает.
            "oldest_ts": int(row["oldest_ts"] or 0),
            "span_days": (
                round((int(row["last_ts"] or 0) - int(row["oldest_ts"] or 0)) / 86400, 1)
                if row["oldest_ts"] else 0
            ),
            "by_source": by_source,
            "duration": {
                "nonzero": int(dur_raw["n"] or 0),
                "min": int(dur_raw["mn"] or 0),
                "max": int(dur_raw["mx"] or 0),
                "events": int(dur["n"] or 0),
                "days": round(dur_days, 2),
                "ton": round(dur_ton, 4),
                "ton_per_day": round(dur_ton / dur_days, 6) if dur_days else None,
            },
            "comments": {
                "no_comment": int(no_comment["n"] or 0),
                "top": [
                    {
                        "comment": r["comment"],
                        "n": int(r["n"] or 0),
                        "linked": int(r["linked"] or 0),
                        "ton": round((r["nano"] or 0) / 1_000_000_000, 4),
                    }
                    for r in cmts
                ],
            },
        }


async def get_rent_events_stats() -> dict:
    return await asyncio.to_thread(_sync_get_rent_events_stats)


async def enrich_blockchain_events(events: list, wallet: str = "") -> int:
    return await asyncio.to_thread(_sync_enrich_blockchain_events, events, wallet)
