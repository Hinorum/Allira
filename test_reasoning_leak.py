"""Регрессии утечки reasoning модели в чат и канал.

Инцидент 25.12.2026: автопостинг опубликовал в канал сырой «Here's a
thinking process: 1. Analyze User Input: ... Role/Persona ... Channel Style
Guidelines ...» вместо готового поста. Причины:

  1. при пустом content подставлялось поле reasoning/reasoning_content;
  2. strip_reasoning не знал английских заголовков рассуждений и возвращал
     исходный текст, если фильтр вырезал всё;
  3. автопостинг не проверял, что модель вернула именно пост.

Проверяем, что рассуждения отклоняются, а пользователь/канал получают
фолбэк или честную ошибку, но не внутренний монолог модели.
"""

import asyncio
import os
import sys
import tempfile

TEST_DB = tempfile.mktemp(suffix=".db")
os.environ["DB_PATH"] = TEST_DB
sys.path.insert(0, ".")

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError, OSError):
        pass

FAILURES: list[str] = []

LEAKED = """Here's a thinking process:

1. Analyze User Input:
- Role/Persona: "Layne"
- Channel Style Guidelines: philosophical, 3-6 sentences
- Current Data: Friday, 25.12.2026 09:08 MSK
- Task Format: Mini-analysis
- Theme: Crypto & NFT connection

Live market data: BTC $90k, TON NFT floor moved slightly..."""


def check(cond: bool, name: str, detail: str = "") -> None:
    mark = "✅" if cond else "❌"
    print(f"  {mark} {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


class FakeResponse:
    def __init__(self, content=None, reasoning=None, status_code: int = 200):
        self.status_code = status_code
        self.text = ""
        message = {"content": content}
        if reasoning is not None:
            message["reasoning"] = reasoning
        self._data = {"choices": [{"message": message}]}

    def json(self) -> dict:
        return self._data


def test_strip_reasoning() -> None:
    print("1. Фильтр рассуждений")
    from utils.ai_responses import looks_like_reasoning, strip_reasoning

    check(strip_reasoning(LEAKED) == "", "английский reasoning отклонён целиком")
    check(looks_like_reasoning(LEAKED), "reasoning распознан валидатором")

    with_tags = (
        "<think>\nСначала разберу запрос и посчитаю цифры.\n</think>\n\n"
        "Биткоин стоит на месте, а рынок NFT TON тихо оживает."
    )
    check(
        strip_reasoning(with_tags)
        == "Биткоин стоит на месте, а рынок NFT TON тихо оживает.",
        "блок <think>...</think> вырезан, ответ сохранён",
        strip_reasoning(with_tags),
    )

    unclosed_tag = "<think>Я всё ещё думаю и не дописал ответ"
    check(strip_reasoning(unclosed_tag) == "",
          "незакрытый <think> не пропускает рассуждение",
          strip_reasoning(unclosed_tag))

    with_final = (
        "Here's a thinking process:\n\n1. Analyze User Input: задача про TON\n"
        "- Role/Persona: Allira\n\nFinal Answer:\n"
        "TON снова дышит: аренда NFT разошлась бодрее обычного."
    )
    check(
        strip_reasoning(with_final)
        == "TON снова дышит: аренда NFT разошлась бодрее обычного.",
        "текст после явного Final Answer извлечён",
        strip_reasoning(with_final),
    )

    with_post_marker = (
        "Here's a thinking process:\n\n1. Analyze User Input: тема NFT\n"
        "- Role/Persona: Lane\n\nПОСТ:\n"
        "Тихий вечер в TON: аренда снова шепчет цифрами."
    )
    check(
        strip_reasoning(with_post_marker)
        == "Тихий вечер в TON: аренда снова шепчет цифрами.",
        "текст после маркера ПОСТ: извлечён",
        strip_reasoning(with_post_marker),
    )

    mixed_answer = (
        "Here's a thinking process:\n\n"
        "1. Analyze User Input:\n"
        "- Role/Persona: \"Allira\"\n"
        "- Channel Style Guidelines: sarcastic, 3-6 sentences\n"
        "- Current Data: Friday, 25.12.2026 09:08 MSK\n"
        "- Task Format: Mini-analysis\n"
        "- Theme: Crypto & NFT connection\n\n"
        "Биткоин топчется у $90k, а аренда NFT в TON разошлась бойче обычного.\n\n"
        "DYOR, как обычно."
    )
    check(
        strip_reasoning(mixed_answer)
        == ("Биткоин топчется у $90k, а аренда NFT в TON разошлась бойче обычного.\n\n"
            "DYOR, как обычно."),
        "готовый русский пост после английских рассуждений извлечён",
        strip_reasoning(mixed_answer),
    )

    mixed_ru = (
        "Сначала разберу запрос и посмотрю цифры.\n\n"
        "Нужно сохранить стиль Аллиры и взять данные из факт-листа.\n\n"
        "Биткоин стоит на месте, а NFT TON оживает.\n\n"
        "DYOR, как обычно."
    )
    check(
        strip_reasoning(mixed_ru)
        == "Биткоин стоит на месте, а NFT TON оживает.\n\nDYOR, как обычно.",
        "готовый пост после русских рассуждений извлечён",
        strip_reasoning(mixed_ru),
    )

    normal = (
        "Биткоин топчется на месте, но TON не сдаётся.\n\n"
        "Аренда NFT снова в деле — DYOR, как обычно."
    )
    check(strip_reasoning(normal) == normal, "обычный пост не тронут")

    with_code = "Вот пример:\n```python\nprint(1)\n```\nГотово."
    check(strip_reasoning(with_code) == with_code, "блок кода в ответе сохранён")


async def test_llm_response_never_returns_reasoning() -> None:
    print("2. get_llm_response не отдаёт reasoning")
    import utils.ai_responses as ai

    original_call = ai._call_openrouter
    original_fallback = ai.FALLBACK_MODELS
    ai.response_cache.clear()
    ai._model_failures.clear()
    ai._model_last_failure.clear()
    primary = "test/reasoning-primary"
    ai.FALLBACK_MODELS = ["test/fallback-good"]

    calls: list[str] = []
    payloads: list[dict] = []

    async def fake_call(payload, headers, timeout=25.0, on_queue=None,
                        deadline=None):
        calls.append(payload["model"])
        payloads.append(payload)
        if payload["model"] == primary:
            return FakeResponse(content=None, reasoning=LEAKED)
        return FakeResponse(content="Готовый пост про TON.")

    ai._call_openrouter = fake_call
    try:
        answer = await ai.get_llm_response(
            "уникальный запрос про пост", "системный промпт", primary, "test-key",
            max_tokens=2000,
        )
    finally:
        ai._call_openrouter = original_call
        ai.FALLBACK_MODELS = original_fallback
        ai.response_cache.clear()
        ai._model_failures.clear()
        ai._model_last_failure.clear()

    check(answer == "Готовый пост про TON.",
          "пустой content с reasoning не подставляется, сработал фолбэк", answer)
    check(calls == [primary, "test/fallback-good"],
          "фолбэк вызван после reasoning-ответа", str(calls))
    check(bool(payloads) and payloads[0].get("max_tokens") == 2000,
          "лимит max_tokens доходит до OpenRouter",
          str(payloads[0].get("max_tokens") if payloads else None))

    # Если все модели вернули только рассуждения — честная ошибка, не текст.
    ai.response_cache.clear()
    ai._model_failures.clear()
    ai._model_last_failure.clear()
    ai.FALLBACK_MODELS = ["test/fallback-bad"]
    calls.clear()

    async def fake_bad(payload, headers, timeout=25.0, on_queue=None,
                       deadline=None):
        calls.append(payload["model"])
        if payload["model"] == primary:
            return FakeResponse(content=None, reasoning=LEAKED)
        return FakeResponse(content=LEAKED)

    ai._call_openrouter = fake_bad
    try:
        bad_answer = await ai.get_llm_response(
            "ещё один уникальный запрос", "системный промпт", primary, "test-key"
        )
    finally:
        ai._call_openrouter = original_call
        ai.FALLBACK_MODELS = original_fallback
        ai.response_cache.clear()
        ai._model_failures.clear()
        ai._model_last_failure.clear()

    check(bad_answer == ai.ERR_EMPTY_ANSWER,
          "если все модели выдали reasoning — сервисная ошибка", bad_answer)
    check("thinking process" not in bad_answer.lower(),
          "рассуждение не попало в итоговый ответ")
    check(len(calls) >= 2, "фолбэк всё равно попробован", str(calls))


async def test_autopost_rejects_reasoning() -> None:
    print("3. Автопостинг не публикует reasoning")
    from tasks import autoposting

    sent: list[str] = []

    class FakeBot:
        async def send_message(self, chat_id, text, parse_mode=None, **kwargs):
            sent.append(text)

        async def send_photo(self, chat_id, photo, caption=None,
                             parse_mode=None, **kwargs):
            sent.append(caption)

    class FakeContext:
        bot_data = {
            "NEWS_CHANNEL_ID": -100123,
            "DEFAULT_MODEL": "test/model",
            "OPENROUTER_API_KEY": "test-key",
        }
        bot = FakeBot()

    facts = (
        "Данные собраны 27.12.2026 09:00 UTC\n\n"
        "Топ криптовалют по капитализации:\n"
        "Bitcoin (BTC): $90,000.00 — 24ч +0.50%"
    )

    async def fake_collect(context, post_type):
        return facts, ["CoinGecko"]

    async def fake_generate(topic, speaker, model, api_key):
        return LEAKED

    async def fake_image(text, model, api_key):
        return None

    async def noop_stat(*args, **kwargs):
        return None

    originals = (
        autoposting.collect_facts,
        autoposting.generate_post_content,
        autoposting.generate_image,
        autoposting.set_stat,
        autoposting.increment_stat,
    )
    autoposting.collect_facts = fake_collect
    autoposting.generate_post_content = fake_generate
    autoposting.generate_image = fake_image
    autoposting.set_stat = noop_stat
    autoposting.increment_stat = noop_stat
    try:
        await autoposting.do_autoposting(FakeContext())
    finally:
        (
            autoposting.collect_facts,
            autoposting.generate_post_content,
            autoposting.generate_image,
            autoposting.set_stat,
            autoposting.increment_stat,
        ) = originals

    check(len(sent) == 1, "в канал отправлен ровно один пост", str(len(sent)))
    body = sent[0] if sent else ""
    check("thinking process" not in body.lower(),
          "reasoning не попал в публикацию", body[:120])
    check("Analyze User Input" not in body,
          "план рассуждения не попал в публикацию", body[:120])
    check("Bitcoin" in body and "$90,000.00" in body,
          "вместо reasoning ушёл пост из собранного факт-листа", body[:160])
    check("Данные собраны" not in body,
          "служебная строка факт-листа не попала в пост", body[:160])
    check(any(tag in body for tag in ("#CryptoNews", "#NFT")),
          "у поста-фолбэка остались тематические теги", body[:160])


def test_fallback_post_digest() -> None:
    print("4. Фолбэк-пост из факт-листа")
    from tasks import autoposting

    with_facts = autoposting.build_fallback_post(
        "crypto",
        "Данные собраны 27.12.2026 09:00 UTC\n\n"
        "Bitcoin (BTC): $90,000.00 — 24ч +0.50%\n\n"
        "Общая капитализация рынка: $3.10T",
    )
    check("Bitcoin" in with_facts and "$90,000.00" in with_facts,
          "факт-лист использован в фолбэке", with_facts[:120])
    check("Данные собраны" not in with_facts,
          "служебный заголовок убран", with_facts[:120])
    check(len(autoposting.build_fallback_post("mixed", "а" * 3000)) < 900,
          "длинный факт-лист подрезан под caption")

    without_facts = autoposting.build_fallback_post("nft", "")
    check(bool(without_facts), "без данных остаётся тематическая заглушка",
          without_facts)


async def test_post_generation_budget() -> None:
    print("5. Автопост просит запас токенов под reasoning")
    import utils.ai_responses as ai

    captured: dict = {}

    async def fake_get(*args, **kwargs):
        captured.update(kwargs)
        return "Готовый пост."

    original = ai.get_llm_response
    ai.get_llm_response = fake_get
    try:
        await ai.generate_post_content("тема", "allira", "model", "key")
    finally:
        ai.get_llm_response = original

    check(
        captured.get("max_tokens") == ai.POST_MAX_TOKENS,
        "generate_post_content передаёт увеличенный max_tokens",
        str(captured.get("max_tokens")),
    )
    check(ai.POST_MAX_TOKENS > 1500,
          "лимит автопоста выше стандартного", str(ai.POST_MAX_TOKENS))


def test_post_prompts_require_ready_text() -> None:
    print("6. Промпт канала требует готовый текст без рассуждений")
    from prompts.loader import load_post_prompt

    for speaker in ("allira", "lane"):
        prompt = load_post_prompt(speaker)
        check("Не показывай рассуждения" in prompt,
              f"промпт {speaker} запрещает рассуждения")
        check("ПОСТ:" in prompt,
              f"промпт {speaker} требует маркер готового поста")


async def main() -> int:
    print("=" * 60)
    print("Тесты защиты от утечки reasoning в чат и канал")
    print("=" * 60)

    test_strip_reasoning()
    await test_llm_response_never_returns_reasoning()
    await test_autopost_rejects_reasoning()
    test_fallback_post_digest()
    await test_post_generation_budget()
    test_post_prompts_require_ready_text()

    print()
    if FAILURES:
        print(f"❌ Провалено проверок: {len(FAILURES)}")
        for name in FAILURES:
            print(f"  - {name}")
        return 1
    print("✅ Все проверки пройдены")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
