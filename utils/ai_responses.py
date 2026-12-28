import logging
import re
import time
import uuid
from datetime import datetime

import httpx
from cachetools import TTLCache
from prompts.loader import load_post_prompt
from utils.http_client import get_client, with_retry
from utils.llm_queue import QueueFull, QueueTimeout, llm_queue

logger = logging.getLogger(__name__)

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

FALLBACK_MODELS = [
    "nvidia/nemotron-3-super-120b-a12b:free",
    "nvidia/nemotron-3-ultra-550b-a55b:free",
    "google/gemma-4-31b-it:free",
    "z-ai/glm-5.2:free",
    "nvidia/nemotron-3.5-lightning:free",
]

# Цепочка для запросов с изображениями: обычные текстовые модели отклоняют
# image_url (400), поэтому у неё свой список — только те, что едят картинки.
VISION_FALLBACK_MODELS = [
    "google/gemma-4-31b-it:free",
    "qwen/qwen3.8-27b:free",
]

_model_failures: dict[str, int] = {}
_model_last_failure: dict[str, float] = {}
CIRCUIT_BREAKER_THRESHOLD = 3
CIRCUIT_BREAKER_RESET = 300

# Рассуждения reasoning-моделей — внутренний монолог, а не ответ.
# В OpenRouter они приходят в полях reasoning/reasoning_content, но некоторые
# модели пишут «Here's a thinking process: ...» прямо в content. Ни то, ни
# другое нельзя показывать пользователю или публиковать в канал.
_STRUCTURED_REASONING_KEYS = ("reasoning", "reasoning_content")

# Нуль-байт как разделитель: промпты склеиваются однозначно, без риска коллизии
# вида "ab" + "c" == "a" + "bc".
_CACHE_SEP = "\x00"


def _cache_source(user_prompt: str, system_prompt: str) -> str:
    return user_prompt + _CACHE_SEP + system_prompt

# Явные заголовки служебных рассуждений. Строки сверяются с начала строки,
# чтобы не вырезать обычный текст, где эти слова встретились в предложении.
_REASONING_START_RE = re.compile(
    r"(?im)^\s*(?:#{1,6}\s*)?(?:\*\*|__)?\s*(?:"
    r"here(?:'s| is) (?:a |my )?(?:thinking|thought) process|"
    r"thinking process|thought process|reasoning process|"
    r"let me think|let'?s think|chain[- ]of[- ]thought|"
    r"analyze (?:the )?user input|analysis:|reasoning:|"
    r"сначала разберу|давайте разберём|анализ запроса|"
    r"ход мысли|внутренние размышления|план (?:ответа|поста)"
    r")(?=\s|:|$)"
)

# Мета-поля промпта, которые модель пересказывает в рассуждениях
# («Role/Persona», «Channel Style Guidelines», «Current Data»...).
_REASONING_META_RE = re.compile(
    r"(?im)^\s*(?:[-*•]\s*)?(?:\d+[.)]\s*)?(?:\*\*|__)?\s*(?:"
    r"role\s*/\s*persona|channel style guidelines|task format|"
    r"current data:|user input:|target audience:|"
    r"role:|persona:|theme:|"
    r"роль\s*/\s*персона|стиль (?:для )?канала|требования к формату|"
    r"целевая аудитория"
    r")"
)

_REASONING_STEP_RE = re.compile(
    r"(?im)^\s*\d+[.)]\s*(?:analyze|analysis|draft|plan|determine|identify|"
    r"check|rewrite|format|apply|compose|structure|understand|write|create|"
    r"consider|review|parse|extract|select|keep|avoid|ensure|анализ|"
    r"разбор|план|провер|черновик|собер|сформул)\w*"
)

# Блоки <think>...</think> в content.
_THINK_BLOCK_RE = re.compile(
    r"<(think|thinking|reasoning)>[\s\S]*?(?:</\1>|$)",
    re.IGNORECASE,
)

# Явная граница готового ответа после рассуждений.
_FINAL_ANSWER_RE = re.compile(
    r"(?im)^\s*(?:#{1,6}\s*)?(?:\*\*|__)?\s*(?:"
    r"final answer|final response|final post|"
    r"итоговый ответ|финальный ответ|финальный вариант|"
    r"готовый пост|итоговый пост|финальный текст|"
    r"текст поста|пост"
    r")\s*:\s*(?:\*\*|__)?\s*"
)

# Признаки служебного планирования в смешанном ответе (рассуждение + пост).
# Используются только когда рассуждения уже найдены, чтобы не резать обычный
# текст пользователя.
_PLANNING_HINT_RE = re.compile(
    r"(?i)(?:thinking process|thought process|analyze (?:the )?(?:user|request|prompt)|"
    r"role\s*/\s*persona|channel style|style guidelines|task format|"
    r"current data|user input|system prompt|the user wants|we need to|"
    r"i need to|let me think|let'?s think|final answer|constraints|"
    r"целевая аудитория|промпт|персона|стиль (?:для )?канала|"
    r"требования к формату|анализ запроса|нужно написать|нужно создать|"
    r"пост должен|формат поста|правила работы с данными|"
    r"источники данных|блок данных|сначала разберу|давайте разберём)"
)

_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")
_SEPARATOR_RE = re.compile(r"^[-—–*_=~]{3,}$")

# Эвристика по префиксам остаётся только как страховка для моделей, которые
# пишут рассуждения прямо в content. Порог — только явные служебные обороты.
_PREFIX_HINTS = (
    "Сначала разберу",
    "Давайте разберём",
    "Нужно сохранить",
    "Проверяю кодекс",
    "Останавливаюсь на",
    "Финальный вариант:",
    "Итоговый ответ:",
    "Here's a thinking process",
    "Here is a thinking process",
    "Thinking process:",
    "Thought process:",
    "Analyze User Input",
    "Let me think",
    "Let's think",
)


def extract_reasoning(data: dict) -> str | None:
    """Достаёт рассуждение из ответа только для диагностики.

    Это не ответ: подставлять reasoning вместо content нельзя — именно так
    в канал попал «Here's a thinking process: ...».
    """
    for key in _STRUCTURED_REASONING_KEYS:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value
    choices = data.get("choices") or []
    if choices and isinstance(choices[0], dict):
        message = choices[0].get("message") or {}
        for key in _STRUCTURED_REASONING_KEYS:
            value = message.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return None


def _is_fence_language_tag(line: str) -> bool:
    """Строка вида 'python', 'js' после ``` — это маркер языка, не текст."""
    return bool(re.fullmatch(r"[a-zA-Z0-9_+#.-]{1,20}", line.strip()))


def _drop_reasoning_fence(match: re.Match) -> str:
    """Убирает из ответа блоки кода, внутри которых лежит рассуждение.

    Код НЕ трогаем: техническому боту ответ с кодом — главный результат.
    Раньше здесь стоял слепой `re.sub(r'```...```', '', result)`, который
    вырезал любые примеры кода из ответа модели.
    """
    block = match.group(0)
    body = block[3:-3]
    if body.startswith("\n"):
        body = body[1:]

    lines = [line for line in body.split("\n") if line.strip()]
    if not lines:
        return block

    first = lines[0].strip()
    if _is_fence_language_tag(first) and len(lines) > 1:
        first = lines[1].strip()

    if any(first.lower().startswith(hint.lower()) for hint in _PREFIX_HINTS):
        return ""
    return block


def _looks_like_reasoning_paragraph(para: str) -> bool:
    lines = [line.strip() for line in para.splitlines() if line.strip()]
    if not lines:
        return False
    first = lines[0].lower()
    if any(first.startswith(hint.lower()) for hint in _PREFIX_HINTS):
        return True
    meta_hits = sum(1 for line in lines if _REASONING_META_RE.match(line))
    return meta_hits >= 2 or bool(_REASONING_META_RE.match(lines[0]))


def _has_reasoning_steps(text: str) -> bool:
    """Нумерованный план из нескольких шагов — признак рассуждений.

    Одного пункта мало: живой пост с мини-разбором тоже может начинаться
    с «1. ...». Раньше любая такая строка отклоняла готовый текст.
    """
    return len(_REASONING_STEP_RE.findall(text)) >= 2


def looks_like_reasoning(text: str) -> bool:
    """True, если текст — рассуждения или служебный разбор задания."""
    if not text or not text.strip():
        return False
    clean = _THINK_BLOCK_RE.sub("", text).strip()
    if not clean:
        return True
    if _REASONING_START_RE.search(clean) or _has_reasoning_steps(clean):
        return True
    return len(_REASONING_META_RE.findall(clean)) >= 2


def _extract_trailing_answer(text: str) -> str:
    """Достаёт готовый русский ответ в конце смешанного текста.

    Модели пишут «Here's a thinking process: ...» и следом, без служебного
    заголовка, сам пост. Рассуждения обычно идут на английском или содержат
    мета-слова промпта, а готовый пост — на русском. Собираем с конца
    подряд идущие абзацы, пока не встретим рассуждение/план.
    """
    blocks = [
        p.strip()
        for p in re.split(r'\n\s*\n', text)
        if p.strip() and not _SEPARATOR_RE.match(p.strip())
    ]
    tail: list[str] = []
    for para in reversed(blocks):
        if _looks_like_reasoning_paragraph(para) or _PLANNING_HINT_RE.search(para):
            break
        # Готовый пост этого бота — на русском. Английские абзацы без
        # кириллицы почти наверняка часть рассуждений.
        if not _CYRILLIC_RE.search(para):
            break
        tail.append(para)
    if not tail:
        return ""
    candidate = "\n\n".join(reversed(tail)).strip()
    if len(candidate) < 20 or looks_like_reasoning(candidate):
        return ""
    return candidate


def strip_reasoning(text: str) -> str:
    """Убирает рассуждения, попавшие в content.

    Возвращает пустую строку, если осмысленного ответа не осталось: это
    сигнал попробовать другую модель, а не показывать внутренний монолог.
    Если рассуждения идут перед готовым ответом, ответ извлекается.
    """
    if not text:
        return text

    result = _THINK_BLOCK_RE.sub("", text)

    # Если модель явно обозначила готовый ответ после рассуждений, берём
    # только его (последний маркер — самый близкий к финальному тексту).
    final_matches = list(_FINAL_ANSWER_RE.finditer(result))
    if final_matches:
        result = result[final_matches[-1].end():]

    trimmed = result.strip()
    if not trimmed:
        return ""

    has_reasoning = bool(
        _REASONING_START_RE.search(trimmed)
        or _has_reasoning_steps(trimmed)
        or len(_REASONING_META_RE.findall(trimmed)) >= 2
    )
    if has_reasoning:
        # Смешанный ответ: после рассуждений может идти готовый пост без
        # служебного заголовка. Берём только хвост-ответ, иначе отклоняем.
        trimmed = _extract_trailing_answer(trimmed)
        if not trimmed:
            return ""

    # Разбираем по абзацам: рассуждение почти всегда отдельным блоком,
    # а ответ — финальным. Резать по строкам опасно, это портило текст по середине.
    paragraphs = [p for p in re.split(r'\n\s*\n', trimmed) if p.strip()]
    if not paragraphs:
        return ""
    first_lines = [line.strip() for line in paragraphs[0].splitlines() if line.strip()]
    if first_lines and _REASONING_META_RE.match(first_lines[0]):
        return ""

    kept: list[str] = []
    for para in paragraphs:
        if _looks_like_reasoning_paragraph(para):
            continue
        kept.append(para)

    result = '\n\n'.join(kept).strip()
    result = re.sub(r'```[\s\S]*?```', _drop_reasoning_fence, result)
    result = re.sub(r'\n{3,}', '\n\n', result).strip()
    return result


response_cache = TTLCache(maxsize=100, ttl=300)


def _current_datetime_line() -> str:
    """Строка «сегодня» для промпта: модель не знает текущую дату без подсказки.

    На Render TZ=Europe/Moscow, но берём часовой пояс явно через zoneinfo,
    чтобы локальные тесты и прод говорили об одном и том же.
    """
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo("Europe/Moscow"))
        tz = "МСК"
    except Exception:
        now = datetime.now()
        tz = "время сервера"
    weekdays = ("понедельник", "вторник", "среда", "четверг",
                "пятница", "суббота", "воскресенье")
    return f"Сегодня {weekdays[now.weekday()]}, {now.strftime('%d.%m.%Y %H:%M')} ({tz})"

# Служебные ответы-заглушки. Раньше их ловили сниффингом префиксов прямо
# в main.py ("response.startswith('Технические')...") — любая переформулировка
# ломала проверку. Теперь это единый источник правды, который меняет только
# get_llm_response.
ERR_RATE_LIMITED = "Слишком много запросов! Дай мне минутку передохнуть..."
ERR_NO_MODELS = "Все модели временно недоступны. Попробуй позже!"
ERR_SERVICE_DOWN = "Сервис временно недоступен. Попробуй позже!"
ERR_EMPTY_ANSWER = "Модель вернула пустой ответ. Попробуй переформулировать!"
ERR_TECHNICAL = "Технические неполадки! Попробуй еще раз."
# Общий бюджет ответа исчерпан: лучше честно сказать, чем держать
# пользователя у «печатает…» больше минуты.
ERR_TIMEOUT = "Ответ занял слишком много времени. Попробуй ещё раз!"
# Очередь запросов переполнена: ждать полчаса бесполезно, лучше сказать
# прямо и предложить вернуться позже.
ERR_QUEUE_FULL = "Сейчас очередь запросов переполнена — слишком много одновременных вопросов. Попробуй через минуту."
# Запрос слишком долго ждал в очереди и был снят, чтобы не держать
# пользователя в неопределённости.
ERR_QUEUE_TIMEOUT = "Запрос слишком долго ждал в очереди. Попробуй ещё раз чуть позже."

SERVICE_ERRORS = (
    ERR_RATE_LIMITED,
    ERR_NO_MODELS,
    ERR_SERVICE_DOWN,
    ERR_EMPTY_ANSWER,
    ERR_TECHNICAL,
    ERR_TIMEOUT,
    ERR_QUEUE_FULL,
    ERR_QUEUE_TIMEOUT,
)


def is_service_error(text: str) -> bool:
    """True, если модель вернула заглушку вместо реального ответа."""
    return text in SERVICE_ERRORS


# Ошибки голосом персонажа. Служебные заглушки выше — для логов и для
# истории; пользователю их показывать нельзя: «Все модели временно
# недоступны. Попробуй позже!» звучит как автоответ провайдера и мгновенно
# выбивает бота из образа живого собеседника. Здесь те же ситуации
# пересказаны тем же голосом, каким персонаж говорит в остальное время.
PERSONA_ERRORS: dict[str, dict[str, str]] = {
    "allira": {
        ERR_RATE_LIMITED: "Стоп-стоп, я ещё не дописала прошлый ответ. Дай "
                          "мне полминуты — и спрашивай дальше. ⏳",
        ERR_NO_MODELS: "Все мои мозги offline. Перезагрузка — и я снова в деле. 💀",
        ERR_SERVICE_DOWN: "Канал связи сбоит. Бункер потерял сеть. Скоро вернусь. 📡",
        ERR_EMPTY_ANSWER: "Мозг выдал пустоту. Переформулируй — иногда я заикаюсь. 🕳️",
        ERR_TECHNICAL: "Сбой в матрице. SEGMENTATION FAULT. Попробуй ещё раз. 👾",
        ERR_TIMEOUT: "Я так долго думала, что чуть не уснула. Спроси ещё раз — "
                     "теперь отвечу быстрее. 🕯️",
        ERR_QUEUE_FULL: "Очередь перебита: слишком много вопросов разом. "
                        "Попробуй через минуту.",
        ERR_QUEUE_TIMEOUT: "Я слишком долго стояла в очереди и выпала из "
                           "реальности. Спроси ещё раз. ⏳",
    },
    "lane": {
        ERR_RATE_LIMITED: "...не так быстро... я ещё слышу эхо прошлого "
                          "вопроса... подожди немного... 🌙",
        ERR_NO_MODELS: "...у всех, кто мог ответить, одновременно закрылись глаза... ⧖",
        ERR_SERVICE_DOWN: "...связь оборвалась... я слышу только шум... 🫧",
        ERR_EMPTY_ANSWER: "...в ответ — только пустота... скажи иначе... 🌫️",
        ERR_TECHNICAL: "...что-то сломалось на линии... ещё раз... 🌙",
        ERR_TIMEOUT: "...я так долго искала слова, что почти уснула... "
                     "позови меня снова... 🌙",
        ERR_QUEUE_FULL: "...слишком много голосов одновременно... "
                        "подожди, и я отзовусь... 🌱",
        ERR_QUEUE_TIMEOUT: "...я ждала так долго, что почти растворилась... "
                           "позови меня снова... 🫧",
    },
}


def persona_service_error(text: str, speaker: str = "allira") -> str:
    """Перевести служебную ошибку на язык персонажа.

    Если для этой ошибки и этого персонажа нет своей формулировки —
    отдаём исходный текст: лучше честное «Попробуй позже», чем выдуманная
    фраза, которая ничего не значит.
    """
    if not is_service_error(text):
        return text
    variants = PERSONA_ERRORS.get(speaker) or {}
    return variants.get(text, text)

def _is_circuit_open(model: str) -> bool:
    """True, если модель заблокирована после серии ошибок.

    Раньше блокировка была навсегда: счётчик рос, а константа
    CIRCUIT_BREAKER_RESET не использовалась — после трёх сбоев модель
    не работала до рестарта процесса. Теперь по истечении паузы
    пробуем её снова: провайдер мог оправиться.
    """
    failures = _model_failures.get(model, 0)
    if failures < CIRCUIT_BREAKER_THRESHOLD:
        return False

    last_failure = _model_last_failure.get(model, 0.0)
    if time.time() - last_failure >= CIRCUIT_BREAKER_RESET:
        _model_failures.pop(model, None)
        _model_last_failure.pop(model, None)
        logger.info(f"Срок блокировки модели {model} истёк — пробуем снова")
        return False
    return True

def _record_failure(model: str):
    _model_failures[model] = _model_failures.get(model, 0) + 1
    _model_last_failure[model] = time.time()

def _record_success(model: str):
    _model_failures.pop(model, None)
    _model_last_failure.pop(model, None)

# Бюджет одного ответа. Раньше основная модель могла думать 30 секунд,
# затем каждая из четырёх фолбэков — ещё по 25: пользователь смотрел на
# «печатает…» больше двух минут и в итоге получал ошибку. Теперь общий
# дедлайн ограничивает всю цепочку, а не отдельный вызов.
LLM_TOTAL_BUDGET = 60.0
LLM_PRIMARY_TIMEOUT = 25.0
LLM_FALLBACK_TIMEOUT = 20.0


class LlmBudgetExceeded(Exception):
    """Общий бюджет ответа исчерпан, пока запрос ждал или генерировал."""


@with_retry(max_retries=2, base_delay=1.0, retry_timeouts=False)
async def _call_openrouter(payload: dict, headers: dict, timeout: float = 25.0,
                           on_queue=None, deadline: float | None = None):
    async def _do():
        # Таймаут считаем уже внутри очереди: ожидание в ней тоже тратит
        # бюджет пользователя. Иначе запрос мог 60 секунд стоять, а потом
        # ещё 30 секунд генерировать — и всё это без единого ответа.
        call_timeout = timeout
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0.5:
                raise LlmBudgetExceeded()
            call_timeout = min(timeout, remaining)
        client = await get_client()
        return await client.post(OPENROUTER_URL, json=payload,
                                 headers=headers, timeout=call_timeout)

    # Вся конкурентность живёт в очереди. Раньше ошибка задачи (включая
    # сетевой обрыв) уводила запрос в обход очереди через отдельный
    # семафор: получался лишний вызов модели и всплеск 429. Ошибку
    # пробрасываем наверх — with_retry повторит её по правилам очереди.
    #
    # Ожидание в очереди тоже ограничено остатком общего бюджета: без
    # этого повтор после обрыва мог простоять ещё 45 секунд и превысить
    # обещанный пользователю дедлайн.
    wait_budget = None
    if deadline is not None:
        wait_budget = deadline - time.monotonic()
        if wait_budget <= 0.5:
            raise LlmBudgetExceeded()
    return await llm_queue.submit(_do, on_wait=on_queue,
                                  max_wait=wait_budget)

async def get_llm_response(
    user_prompt: str,
    system_prompt: str,
    model: str,
    api_key: str,
    history: list[dict] | None = None,
    images: list[str] | None = None,
    on_queue=None,
    json_mode: bool = False,
    max_tokens: int = 1500,
    total_budget: float | None = None,
    primary_timeout: float | None = None,
    fallback_timeout: float | None = None,
) -> str:
    # Разделитель вынесен в переменную: обратный слэш внутри f-string запрещён
    # на Python 3.11, а на Render зафиксирован именно 3.11.11.
    # json_mode и max_tokens — часть ключа: ответ с другим лимитом нельзя
    # отдать из кэша. Таймауты на ключ не влияют: они не меняют текст ответа.
    cache_key = (
        f"{model}:{'json' if json_mode else 'text'}:{max_tokens}:"
        f"{uuid.uuid5(uuid.NAMESPACE_DNS, _cache_source(user_prompt, system_prompt))}"
    )

    # Кэш только для запросов без истории и без картинок: ключ строится по
    # тексту, а с изображениями одинаковый текст даёт разные ответы.
    cacheable = not history and not images
    if cacheable and cache_key in response_cache:
        logger.debug("Использован кэшированный ответ")
        return response_cache[cache_key]

    # Бюджет и таймауты можно переопределить под конкретную задачу:
    # чат не должен ждать дольше минуты, а автопост может позволить
    # reasoning-модели дописать ответ.
    total_budget = LLM_TOTAL_BUDGET if total_budget is None else total_budget
    primary_timeout = (
        LLM_PRIMARY_TIMEOUT if primary_timeout is None else primary_timeout
    )
    fallback_timeout = (
        LLM_FALLBACK_TIMEOUT if fallback_timeout is None else fallback_timeout
    )

    # Дедлайн на весь ответ, включая ожидание в очереди: пользователь не
    # должен смотреть на «печатает…» дольше минуты, даже если модели
    # отвечают ошибками одна за другой.
    deadline = time.monotonic() + total_budget

    def _remaining() -> float:
        return deadline - time.monotonic()

    def _no_result_error() -> str:
        return ERR_TIMEOUT if _remaining() <= 0.5 else ERR_NO_MODELS

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://t.me/AlliraCryptoBot",
        "X-Title": "AlliraCryptoBot"
    }

    # История диалога идёт перед новым сообщением. Порядок ролей важен для
    # всех провайдеров, поэтому system всегда первый, а не по времени.
    # Дата добавляется ПОСЛЕ вычисления cache_key: иначе ключ менялся бы
    # каждую минуту и кэш перестал бы работать вовсе.
    system_content = f"{system_prompt}\n\n{_current_datetime_line()}"
    messages = [{"role": "system", "content": system_content}]
    for turn in (history or []):
        role = turn.get("role")
        content = str(turn.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content[:2000]})

    # Мультимодальная часть: текст + картинки (OpenRouter принимает
    # data-URL в image_url). Без картинок content остаётся строкой —
    # формат, который ждут все текстовые модели.
    def _user_content(imgs: list[str] | None):
        if not imgs:
            return user_prompt[:4000]
        parts: list[dict] = [{"type": "text", "text": user_prompt[:4000]}]
        parts.extend(
            {"type": "image_url", "image_url": {"url": url}} for url in imgs
        )
        return parts

    messages.append({"role": "user", "content": _user_content(images)})

    payload = {
        "model": model,
        "messages": messages,
        # Только temperature: top_p перекрывается с ним, а frequency_penalty
        # 0.5 у части моделей калечит текст и давит разнообразие формулировок.
        "temperature": 0.8,
        "max_tokens": max_tokens
    }
    if json_mode:
        # Разбор структурированных данных (список операций из свободного
        # текста). Модель обязана ответить чистым JSON без пояснений.
        payload["response_format"] = {"type": "json_object"}
        payload["temperature"] = 0.1

    def _extract_content(data: dict) -> str | None:
        choices = data.get("choices")
        if not choices or not isinstance(choices, list) or len(choices) == 0:
            return None
        msg = choices[0].get("message", {})
        content = msg.get("content")
        if not content or not isinstance(content, str) or not content.strip():
            return None
        return content

    def _parse_ok(resp) -> str | None:
        data = resp.json()
        content = _extract_content(data)
        if not content:
            # reasoning — внутренний монолог модели, а не ответ. Раньше он
            # подставлялся вместо пустого content, и в чат/канал уходило
            # «Here's a thinking process: ...». Теперь это сбой модели:
            # сработает следующий фолбэк или честная ошибка.
            if extract_reasoning(data):
                logger.warning("Модель вернула только рассуждения без ответа")
            else:
                logger.warning(f"Нет content в ответе модели: {str(data)[:300]}")
            return None
        cleaned = strip_reasoning(content)
        if not cleaned or looks_like_reasoning(cleaned):
            logger.warning("Ответ модели состоит из рассуждений — отклонён")
            return None
        return cleaned

    async def _try_models(primary: str, imgs: list[str] | None = None) -> str | None:
        # Цепочка БЕЗ primary: сюда попадаем только после того, как основная
        # модель уже отказала на этом же payload (400/404/402 или пустой
        # content). Раньше она повторяла запрос к ней же — гарантированно
        # лишний вызов API на каждую такую ошибку.
        if imgs:
            # С картинками пробуем только vision-модели: текстовые отвечают
            # 400 и зря тратят лимит circuit breaker.
            chain = [m for m in VISION_FALLBACK_MODELS if m != primary]
        else:
            chain = [m for m in FALLBACK_MODELS if m != primary]

        messages[-1]["content"] = _user_content(imgs)

        for m in chain:
            if _remaining() <= 0.5:
                logger.warning(
                    "Бюджет ответа LLM исчерпан — фолбэки остановлены"
                )
                break
            if _is_circuit_open(m):
                logger.warning(f"Модель {m} заблокирована circuit breaker")
                continue

            payload["model"] = m
            try:
                resp = await _call_openrouter(
                    payload, headers, timeout=fallback_timeout,
                    on_queue=on_queue, deadline=deadline,
                )
                if resp.status_code == 200:
                    result = _parse_ok(resp)
                    if result:
                        _record_success(m)
                        logger.info(f"Модель {m} работает!")
                        return result
                    # 200 с пустым content — тоже сбой модели, иначе
                    # circuit breaker никогда не увидит такие отказы.
                    logger.warning(f"Модель {m} вернула пустой content")
                    _record_failure(m)
                elif resp.status_code == 429:
                    # Лимит может быть на конкретную модель/провайдера:
                    # следующая модель в цепочке способна ответить сразу.
                    logger.warning(f"Модель {m} вернула 429 — пробуем следующую")
                else:
                    logger.warning(f"Модель {m} вернула {resp.status_code}")
                    _record_failure(m)
            except (QueueFull, QueueTimeout, LlmBudgetExceeded):
                # Таймаут/переполнение очереди относится ко всему запросу,
                # а не к конкретной модели: перебирать остальные бессмысленно.
                raise
            except Exception as e:
                logger.warning(f"Модель {m} ошибка: {e}")
                _record_failure(m)

        return None

    async def _run(imgs: list[str] | None) -> tuple[str | None, str | None]:
        """Один проход по цепочке моделей. Возвращает (ответ, сервисная ошибка)."""
        messages[-1]["content"] = _user_content(imgs)

        # Circuit breaker должен экономить вызов, а не только считать
        # ошибки: раньше заблокированная основная модель всё равно
        # вызывалась первой на каждый запрос.
        if _is_circuit_open(model):
            logger.warning(
                f"Модель {model} заблокирована circuit breaker — сразу фолбэки"
            )
            fallback = await _try_models(model, imgs)
            return ((fallback, None) if fallback
                    else (None, _no_result_error()))

        try:
            resp = await _call_openrouter(
                payload, headers, timeout=primary_timeout,
                on_queue=on_queue, deadline=deadline,
            )
        except httpx.TransportError:
            # Модель могла зависнуть или соединение оборвалось: пока бюджет
            # цел, даём шанс фолбэкам вместо мгновенной ошибки. Повторы
            # внутри with_retry уже исчерпаны, дублировать запрос не нужно.
            logger.warning(
                "Основная модель не ответила — пробуем фолбэки"
            )
            _record_failure(model)
            fallback = await _try_models(model, imgs)
            return ((fallback, None) if fallback
                    else (None, _no_result_error()))

        if resp.status_code == 429:
            # Раньше 429 основной модели сразу отдавал ошибку пользователю,
            # даже если другие модели в цепочке были доступны. Теперь
            # пробуем фолбэки, а ERR_RATE_LIMITED оставляем на случай,
            # когда лимит упёрся во все модели.
            logger.warning("Превышен лимит API — пробуем фолбэки")
            result = await _try_models(model, imgs)
            if result:
                return result, None
            return None, ERR_RATE_LIMITED

        if resp.status_code != 200:
            logger.error(f"OpenRouter API error {resp.status_code}: {resp.text[:500]}")
            if resp.status_code in (400, 404, 402):
                # Отказ модели конкретна для этого payload — учитываем его
                # в circuit breaker и сразу идём по фолбэкам.
                _record_failure(model)
                result = await _try_models(model, imgs)
                return ((result, None) if result
                        else (None, _no_result_error()))
            return None, ERR_SERVICE_DOWN

        result = _parse_ok(resp)
        if result:
            _record_success(model)
            return result, None

        # 200, но пустой content: засчитываем сбой primary и уходим по
        # фолбэкам — повторный запрос к ней же с тем же payload обычно
        # даёт ту же пустоту.
        logger.warning("Некорректный ответ, пробуем fallback модели")
        _record_failure(model)
        result = await _try_models(model, imgs)
        if result:
            return result, None
        if _remaining() <= 0.5:
            return None, ERR_TIMEOUT
        return None, ERR_EMPTY_ANSWER

    try:
        result, err = await _run(images)
        if result:
            if cacheable:
                response_cache[cache_key] = result[:2000]
            return result

        # Деградация: ни одна vision-модель не съела картинку — отвечаем
        # текстом, только быстрее молчать, чем молчать совсем.
        if images and err not in (ERR_RATE_LIMITED, ERR_TECHNICAL, ERR_TIMEOUT):
            logger.info("Картинки не обработались, повторяем без изображений")
            result, err = await _run(None)
            if result:
                return result

        return err or ERR_NO_MODELS

    except QueueFull:
        # Очередь переполнена: ждать бесполезно, лучше честно сказать.
        logger.warning("Очередь LLM переполнена — запрос отклонён")
        return ERR_QUEUE_FULL

    except QueueTimeout:
        # Запрос ждал дольше MAX_WAIT_SECONDS: пользователь уже ушёл,
        # отвечать ему через полчаса бессмысленно.
        logger.warning("Ожидание в очереди LLM истекло — запрос снят")
        return ERR_QUEUE_TIMEOUT

    except LlmBudgetExceeded:
        logger.warning("Общий бюджет ответа LLM исчерпан — запрос снят")
        return ERR_TIMEOUT

    except httpx.TimeoutException:
        logger.warning("Модель не ответила за отведённое время")
        return ERR_TIMEOUT

    except Exception as e:
        logger.error(f"Ошибка LLM: {e}")
        return ERR_TECHNICAL

def decide_speaker(text: str) -> str:
    text_lower = text.lower()

    if re.search(r'\b(лейн|lane)\b', text_lower):
        return "lane"
    if re.search(r'\b(аллира|allira)\b', text_lower):
        return "allira"

    lane_keywords = [
        'технологи', 'техно', 'ai', 'ии', 'искусственный интеллект',
        'нейросет', 'алгоритм', 'инноваци', 'футур',
        'робот', 'автоматизаци', 'квантов', 'метавселен', 'web3',
        'сингулярност', 'цифровой', 'кибер', 'наука'
    ]

    allira_keywords = [
        'крипт', 'crypto', 'биткоин', 'bitcoin', 'эфир', 'eth',
        'блокчейн', 'blockchain', 'nft', 'децентрализаци', 'майнинг',
        'токен', 'coin', 'бирж', 'wallet', 'кошелек', 'инвестици',
        'трейд', 'торгов', 'рынок', 'курс', 'дип', 'памп', 'дам'
    ]

    lane_score = sum(1 for kw in lane_keywords if kw in text_lower)
    allira_score = sum(1 for kw in allira_keywords if kw in text_lower)

    if lane_score > allira_score:
        return "lane"
    elif allira_score > lane_score:
        return "allira"

    # Равный счёт — детерминированный дефолт. Раньше здесь был случайный
    # выбор: один и тот же текст скалывал то под Аллиру, то под Лэйн, а кэш
    # ответов (модель + промпт) из-за смены персонажа промахивался вхолостую.
    return "allira"

POST_MAX_TOKENS = 3000
# Автопостинг не держит пользователя в ожидании: reasoning-модель может
# потратить время на размышления и только потом написать пост. Бюджет
# чата (60 с, primary 25 с) обрезал такие ответы, и в канал уходил
# сухой факт-лист вместо текста.
POST_TOTAL_BUDGET = 210.0
POST_PRIMARY_TIMEOUT = 90.0
POST_FALLBACK_TIMEOUT = 60.0


async def generate_post_content(topic: str, speaker: str, model: str, api_key: str) -> str:
    # Один источник персонажа на чат и канал: раньше пост нёс собственную
    # копию описания Аллиры/Лэйн и расходился с диалогом.
    # Лимит выше, чем у чата: reasoning-модель сначала тратит токены на
    # размышления, и при 1500 у неё не оставалось места на сам пост —
    # автопостинг уходил в статичную заглушку.
    return await get_llm_response(
        topic, load_post_prompt(speaker), model, api_key,
        max_tokens=POST_MAX_TOKENS,
        total_budget=POST_TOTAL_BUDGET,
        primary_timeout=POST_PRIMARY_TIMEOUT,
        fallback_timeout=POST_FALLBACK_TIMEOUT,
    )
