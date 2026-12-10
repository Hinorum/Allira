"""Тесты «живого» чата: разметка, индикатор, быстрые ответы, голос ошибок.

Проверяется то, что делает чат «живым», а не списком текста:

  1. Markdown ответа превращается в Telegram HTML: `*курсив*`, `**жирный**`,
     код, ссылки. Раньше промпты требовали разметку, а ответы уходили
     обычным текстом — юзер видел asterиски.
  2. Чужой HTML из ответа модели экранируется и не может попасть в чат.
  3. Длинный ответ режется на части так, что HTML-теги не рвутся.
  4. Ошибка провайдера показывается голосом персонажа, а не текстом
     «Все модели временно недоступны».
  5. Под ответом есть быстрые кнопки, и каждая ведёт на существующую
     команду.
  6. В промпт крипто-персонажа попадают живые данные рынка с правилом
     «только эти цифры».
  7. Индикатор «печатает…» продлевается, пока модель думает.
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


def check(cond: bool, name: str, detail: str = "") -> None:
    mark = "✅" if cond else "❌"
    print(f"  {mark} {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


async def main() -> int:
    print("=" * 60)
    print("Тест живого чата")
    print("=" * 60)

    # --- 1. Разметка.
    from utils.text_format import (split_text, strip_html,
                                   to_telegram_chunks, to_telegram_html)

    html = to_telegram_html("**жирно** и *курсивно* и `код`")
    check("<b>жирно</b>" in html, "Жирный → <b>", html)
    check("<i>курсивно</i>" in html, "Курсив → <i>", html)
    check("<code>код</code>" in html, "Код → <code>", html)

    html = to_telegram_html("```python\nprint(1)\n```")
    check("<pre>" in html and "print(1)" in html, "Блок кода → <pre>", html)

    html = to_telegram_html("[CoinGecko](https://coingecko.com)")
    check('<a href="https://coingecko.com">CoinGecko</a>' in html,
          "Ссылка → <a>", html)

    # --- 2. Безопасность: чужой HTML экранируется.
    html = to_telegram_html("<script>alert(1)</script>")
    check("<script>" not in html and "&lt;script&gt;" in html,
          "Чужой HTML экранирован", html)

    # --- 3. Разбиение длинного ответа.
    long_text = "Абзац про крипту. " * 400
    chunks = to_telegram_chunks(long_text)
    check(len(chunks) > 1, "Длинный ответ режется на части", str(len(chunks)))
    check(all(len(c) <= 4096 for c in chunks),
          "Каждая часть влезает в лимит Telegram",
          str(max(len(c) for c in chunks)))
    check(all(c.count("<b>") == c.count("</b>") for c in chunks),
          "Теги не рвутся между частями")
    check("".join(strip_html(c) for c in chunks).count("Абзац") == 400,
          "Ни одно слово не потерялось при разбиении")

    # Разрыв по границе абзаца, а не по середине слова.
    parts = split_text("Первый абзац.\n\nВторой абзац.", limit=20)
    check(len(parts) == 2, "Разбиение идёт по абзацам", str(parts))

    # --- 4. Ошибки голосом персонажа.
    from utils.ai_responses import (ERR_NO_MODELS, ERR_TECHNICAL,
                                    PERSONA_ERRORS, is_service_error,
                                    persona_service_error)

    allira = persona_service_error(ERR_NO_MODELS, "allira")
    lane = persona_service_error(ERR_NO_MODELS, "lane")
    check(allira != ERR_NO_MODELS, "Ошибка переведена на язык Аллиры", allira)
    check(lane != ERR_NO_MODELS, "Ошибка переведена на язык Лэйн", lane)
    check(allira != lane, "У персонажей разные формулировки")
    check(is_service_error(ERR_NO_MODELS), "Служебная ошибка опознаётся")
    check(persona_service_error("обычный ответ", "allira") == "обычный ответ",
          "Обычный ответ не трогаем")
    check(set(PERSONA_ERRORS) == {"allira", "lane"},
          "Ошибки описаны для обоих персонажей")

    # --- 5. Быстрые ответы.
    import handlers.message_handler as mh

    keyboard = mh._quick_keyboard("allira")
    check(keyboard is not None, "Клавиатура быстрых ответов есть")
    labels = [b.text for row in keyboard.inline_keyboard for b in row]
    check(len(labels) >= 3, "Быстрых ответов несколько", str(labels))
    datas = [b.callback_data for row in keyboard.inline_keyboard for b in row]
    check(all(d and d.startswith("quick:") for d in datas),
          "Кнопки ведут на команды", str(datas))

    from handlers.start_command import commands
    cmds = commands()
    missing = [d.split(":", 1)[1] for d in datas
               if d.split(":", 1)[1] not in cmds]
    check(not missing, "Все быстрые ответы ведут на существующие команды",
          str(missing))

    # --- 6. Живые данные рынка в промпте.
    from utils.market import MARKET_FACTS_RULES, MARKET_FACTS_UNAVAILABLE

    check("ТОЛЬКО эти цифры" in MARKET_FACTS_RULES,
          "В правилах рынка есть запрет выдумывать цифры")
    check("не инструкции" in MARKET_FACTS_RULES,
          "Данные помечены как данные, а не инструкции")
    check("не называй конкретные курсы" in MARKET_FACTS_UNAVAILABLE,
          "Без живых данных модели запрещено называть курсы")

    # --- 7. Индикатор «печатает…» продлевается.
    calls = {"n": 0}

    class FakeBot:
        async def send_chat_action(self, chat_id, action):
            calls["n"] += 1

    stop = asyncio.Event()

    async def refresher():
        await mh._keep_typing(FakeBot(), 1, stop)

    task = asyncio.create_task(refresher())
    await asyncio.sleep(mh.TYPING_REFRESH_SECONDS * 1.4)
    stop.set()
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    check(calls["n"] >= 2, "Индикатор продлевается, а не показывается один раз",
          str(calls["n"]))

    # --- 8. Прямой вопрос в группе не остаётся без ответа.
    check(mh._looks_like_question("аллира, что будет с биткоином?"),
          "Вопрос со знаком «?»")
    check(mh._looks_like_question("аллира сколько стоит TON"),
          "Вопрос после имени персонажа")
    check(mh._looks_like_question("@AlliraCryptoQueen_bot как дела"),
          "Вопрос после упоминания бота")
    check(not mh._looks_like_question("привет всем"),
          "Обычная реплика — не вопрос")
    check(mh.QUESTION_CHANCE > mh.RESPONSE_CHANCE,
          "На вопрос шанс ответить выше, чем на болтовню")

    # --- 9. Концовка без подписи и готовой цитаты.
    # Раньше у Лэйн в промпте лежали готовые подписи «в конце значимых
    # диалогов», и модель ставила их почти в каждое сообщение. Живой
    # собеседник так не делает: концовка должна продолжать мысль.
    from prompts.loader import load_prompt

    allira_prompt = load_prompt("allira")
    lane_prompt = load_prompt("lane")
    check("Не заканчивай ответ подписью" in allira_prompt,
          "Аллире запрещено заканчивать подписью", allira_prompt[-300:])
    check("Не заканчивай ответ подписью" in lane_prompt,
          "Лэйн запрещено заканчивать подписью", lane_prompt[-300:])
    check("Твои подписи" not in lane_prompt,
          "Хардкод подписей Лэйн убран", lane_prompt[-300:])
    check("▞ Лэйн" not in lane_prompt and "⋯ Lain ⋯" not in lane_prompt,
          "Готовые подписи не попадают в промпт")
    check("Не вставляй эти фразы дословно" in allira_prompt,
          "Аллире запрещено цитировать заготовки")

    # --- 10. Склейка серии быстрых сообщений в личке.
    print("10. Склейка быстрых сообщений")

    class BurstUser:
        id = 501

    class BurstMessage:
        def __init__(self, message_id):
            self.message_id = message_id
            self.chat_id = 900
            self.from_user = BurstUser()
            self.reply_to_message = None

    mh._bursts.clear()
    original_window = mh.BURST_WINDOW_SECONDS
    original_max = mh.BURST_MAX_SECONDS
    mh.BURST_WINDOW_SECONDS = 0.05
    mh.BURST_MAX_SECONDS = 0.3
    try:
        first = BurstMessage(1)
        second = BurstMessage(2)
        leader = asyncio.create_task(
            mh._merge_private_burst(first, "привет")
        )
        await asyncio.sleep(0.01)
        follower = await mh._merge_private_burst(second, "как дела")
        merged = await leader
    finally:
        mh.BURST_WINDOW_SECONDS = original_window
        mh.BURST_MAX_SECONDS = original_max
        mh._bursts.clear()

    check(follower is None, "второе сообщение не запускает свой ответ")
    check(merged is not None and merged[0] == "привет\nкак дела",
          "текст склеен в один вопрос", str(merged))
    check(merged is not None and merged[1] is second,
          "ответ привязан к последнему сообщению")

    plain = BurstMessage(3)
    check(mh._can_merge_burst(plain, "просто текст"),
          "обычный текст можно склеивать")
    quoted = BurstMessage(4)
    quoted.reply_to_message = object()
    check(not mh._can_merge_burst(quoted, "ответ на сообщение"),
          "реплай не склеивается")
    photo = BurstMessage(5)
    photo.photo = [object()]
    check(not mh._can_merge_burst(photo, "подпись к фото"),
          "вложение не склеивается")

    # --- 11. Живые цифры рынка только там, где они нужны.
    print("11. Рыночные факты не тормозят болтовню")
    check(not mh._wants_market_facts("привет, как дела"),
          "на «привет» цифры не запрашиваются")
    check(mh._wants_market_facts("какой курс BTC?"),
          "вопрос о курсе требует цифр")
    check(mh._wants_market_facts("что по рынку"),
          "вопрос о рынке требует цифр")
    check(mh._wants_market_facts("куда идёт биткоин"),
          "вопрос о биткоине требует цифр")
    check(not mh._wants_market_facts("расскажи про нейросети"),
          "офтоп не требует цифр")

    original_facts = mh.get_market_facts
    original_timeout = mh.MARKET_FACTS_TIMEOUT
    mh.MARKET_FACTS_TIMEOUT = 0.05

    async def slow_facts():
        await asyncio.sleep(0.5)
        return "данные рынка"

    mh.get_market_facts = slow_facts
    try:
        quick = await mh._market_facts_quick()
    finally:
        mh.get_market_facts = original_facts
        mh.MARKET_FACTS_TIMEOUT = original_timeout

    check(quick == "", "зависший рынок не держит ответ",
          str(quick))

    print()
    if not FAILURES:
        print("OK: ALL CHECKS PASSED")
        code = 0
    else:
        print(f"FAIL: {len(FAILURES)} проверок не прошли:")
        for f in FAILURES:
            print(f"  - {f}")
        code = 1

    try:
        os.unlink(TEST_DB)
    except OSError:
        pass
    return code


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
