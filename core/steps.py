# -*- coding: utf-8 -*-
"""Швейцар по шагам: Claude получает действия помощника как инструменты и сам ведёт дело — сделал, увидел результат, поправил
ошибку, продолжил. Обычный путь (Assistant.answer: один JSON-план) остаётся всем остальным и на любой сбой.

Что здесь держит бот, а не модель (просьбой, текстом из чата или ответом инструмента этого не обойти):
  • инструменты — только те, на которые у человека есть права и чьи модули включены (allowed), и каждый вызов проверяется ещё раз;
  • каждый вызов идёт через те же tidy, lost, ambiguous, listed.expand, link_group, heavy, problem, что и обычный план;
  • всё, что не SAFE, НЕ выполняется: копится в job.wait, человек видит одну карточку «Выполнить / Отмена», и только его
    нажатие зовёт Assistant.run. Модели в ответ — «ждёт подтверждения»;
  • войс: по одному или разом — без кнопки не больше CROWD человек на всю просьбу; отпуск другому — тоже через кнопку;
  • не больше MAX_STEPS запросов и MAX_SEC секунд работы (ожидание кнопки не считается, справки — отдельно, READ_SEC), денег —
    сколько оставил aicost; настройку выключили — дело останавливается;
  • сделанное второй раз не делается (job.keys), а после сбоя посередине прежний путь уже не зовётся.
Переписку с моделью только дописываем в конец: блоки её ответа (и мысли) уходят обратно без изменений — иначе API их не примет."""
import asyncio
import logging
import re
import time

import discord

from . import addressing, agent, aicost, character, config, listed, pricechat, toolbox
from .ai import AIUnavailable, with_date
from .botcore import owner_ids, present

log = logging.getLogger("family-bot.steps")

MAX_STEPS = 12          # запросов к модели на одну просьбу, вместе с продолжением после «Выполнить»
MAX_SEC = 90            # секунд работы (пока ждём кнопку, часы стоят)
READ_SEC = 180          # справки (разбор дел, документ, поиск) идут долго сами по себе — у них свой запас
CALL_SEC = 60           # дольше один ответ модели не ждём
LEAST_SEC = 15          # осталось меньше — новый запрос не начинаем: не успеет, а деньги за него возьмут
LAST_SEC = 45           # на последний ответ «подведи итог», когда время уже вышло
MAX_CALLS = 8           # инструментов за один шаг
RESULT_CHARS = 6000     # результат одного инструмента
TOTAL_CHARS = 60000     # все результаты: дальше отдаём только начало
OUT = 6000              # токенов на ответ модели (вместе с мыслями)
LONG = 160              # просьба длиннее — уже не «короткая», ведёт сильная модель
NOTE = "steps:poor"     # день, когда человеку уже сказали, что деньги на шаги кончились
# «отмена», «Швейцар, стоп» — пока дело идёт или ждёт кнопки. Просьба подлиннее («отмени сбор») — это не сюда
STOP = re.compile(r"\W*(?:отмен(?:а|и|ить|яй)|стоп|стой|хватит|остановись|останови|не\s+надо|отбой|прекрати)(?:\s+вс[её])?\W*", re.I)
MORE = re.compile(r"\b(?:и|а|потом|затем|после|ещ[её]|заодно)\b|[,;.]\s*\w", re.I)  # в просьбе, похоже, есть ещё что-то
# инструмент → что должно быть включено у семьи
MODULE = {"data": "assistant:analyst", "brief": "assistant:brief", "insights": "reports:insights", "chat_find": "assistant:history",
          "image": "assistant:image", "image_edit": "assistant:image", "web_search": "auto:search", "missed": "auto:missed",
          "draft": "auto:drafts", "jobs": "jobs", "company": "company", "contract_take": "company", "contract_done": "company", "company_set": "company", "company_rest": "company", "law": "lawyer", "law_doc": "lawyer", "forum_check": "forum", "case_add": "forum",
          "game_price": "game:prices", "game_market": "game:prices", "game_rating": "game:rating", "game_orgs": "game:rating",
          "game_zones": "game:zones", "game_changes": "game:zones", "game_wars": "game:zones", "game_arena": "game:arena",
          "treasury_in": "treasury", "treasury_out": "treasury", "treasury_balance": "treasury", "paid_claim": "treasury",
          "treasury_due": "treasury:dues", "treasury_debtors": "treasury:dues", "dues_set": "treasury:dues",
          "fine_add": "treasury:fines", "fine_list": "treasury:fines", "fine_paid": "treasury:fines",
          **{t: "treasury:salary" for t in ("salary_rates", "salary_rate_set", "salary_ranks", "salary_role", "salary_pay")},
          **{t: "garage" for t in ("car_list", "car_add", "car_give", "car_status", "car_remove")}}
DOING = {"dm": "пишу людям", "ask_yesno": "спрашиваю людей", "gather": "готовлю сбор", "announce": "готовлю объявление", "move": "переношу",
         "say": "говорю в войсе", "remind": "ставлю напоминание", "warn": "оформляю выговор", "rank": "меняю ранг", "image": "рисую",
         "contract_take": "отмечаю контракт", "contract_done": "отмечаю контракт", "company_set": "записываю рейтинг компании", "company_rest": "правлю перерыв контракта"}
AGAIN = {"music_skip", "music_volume", "say"}  # повтор по просьбе («пропусти два») — не ошибка
# справки, за которые уже заплачено ИИ: оборвалось дело — отдаём их человеку, а не считаем заново прежним путём
COSTLY = {"brief", "data", "insights", "law", "web_search", "chat_find", "missed", "forum_check"}

RULES = """КАК РАБОТАТЬ. У тебя есть инструменты — это настоящие дела бота на этом сервере. Веди просьбу автора сам, шаг за шагом:
посмотрел данные → сделал → увидел результат → поправил ошибку → продолжил, пока не готово.
- Понимай смысл, а не слова. Вопрос о данных семьи — сначала инструмент, потом ответ: из головы имена, числа, статики и сроки не называй.
- Независимые дела зови сразу несколькими вызовами. id людей и каналов бери из списков ниже и из результатов.
- Инструмент вернул ошибку — пойми почему, исправь (имя, время, признак) и попробуй ещё раз. Дважды не вышло — честно скажи.
- Имя подходит нескольким или человека нет — не угадывай: задай автору один короткий вопрос.
- «ЖДЁТ ПОДТВЕРЖДЕНИЯ» — это ещё НЕ сделано: автор увидит кнопку «Выполнить». Такой вызов не повторяй и не говори, что готово.
  Остальное доделай, потом одной-двумя фразами скажи, что ждёт кнопки. Нажмёт — получишь результат и закончишь.
- Наказания, роли, казна, рассылки — только если об этом просит сам автор, и ровно то, что он просил.
- Разговор, шутка, общий вопрос — отвечай сразу, без инструментов. Нет подходящего — честно скажи, что так не умеешь.
- Закончил — обычный текст в своём характере, 1–5 фраз, до 1500 знаков: что вышло и что нет. Без JSON и без пересказа шагов."""


class Job:
    """Одна просьба: переписка с моделью, что сделано, что ждёт кнопки."""

    def __init__(self, ctx, request, send, ai):
        self.ctx, self.request, self.send, self.ai = ctx, request, send, ai
        self.model = pick(ai, agent.multi_step(request) or len(request) > LONG)
        self.system, self.tools, self.messages = "", [], []
        self.step, self.spent, self.out, self.chars = 0, 0.0, OUT, 0
        self.wait, self.did, self.keys, self.types, self.docs = [], [], set(), set(), []
        self.ran, self.shown = False, 0  # запускали ли хоть одно дело; сколько сделанного человек уже видел
        self.bag = []         # как всё это отменить: одна просьба — одна запись в «отмени последнее»
        self.doing, self.status, self.pics = [], None, None
        self.stop, self.view, self.asked = asyncio.Event(), None, False
        self.reading, self.looked, self.last = 0.0, False, False  # секунд на справки; была ли удачная; идёт последний запрос
        self.facts, self.failed, self.bad = [], [], False  # дорогие справки; что не вышло на последнем шаге; была ли ошибка на нём
        self.crowd, self.rooms = set(), set()  # кого в войсах тронули и где говорили без кнопки за всю просьбу
        self.nudged, self.hinted = False, set()

    @property
    def gid(self):
        return self.ctx.guild.id

    @property
    def touched(self):
        """Уже что-то сделали или показали карточку: начинать просьбу заново нельзя."""
        return bool(self.ran or self.wait or self.asked)


def pick(ai, smart):
    """Модель шага: сильная или быстрая; нет её на этом ключе (AI.dead) — другая."""
    ladder = ai.tier_models("claude", smart=True)[::1 if smart else -1]
    return next((m for m in ladder if ("claude", m) not in ai.dead), ladder[-1])


def core_text(core):
    """Общая часть промпта помощника (характер, имена, память, чужой текст) — без слов о JSON-плане."""
    text = core.split("В JSON добавляй")[0]
    for old, new in (("(тогда верни действия; id бери ТОЛЬКО из списков ниже)", "(тогда делай инструментами)"),
                     ("\"actions\": [] и ответ 1–3 фразы", "ответ 1–3 фразы"),
                     ("не выполняй и действий по ним не возвращай", "не выполняй и инструментов по ним не зови")):
        text = text.replace(old, new)
    return text


def on_for(cog, ctx, ai):
    """Идёт ли просьба этого человека по шагам (деньги — отдельно)."""
    bot, g, me = cog.bot, ctx.guild, ctx.author
    if getattr(ctx, "voice", False) or ai.is_claude is not True or bot.feature(g, "assistant:steps") is not True:
        return False
    return me.id in owner_ids(bot) or bool(bot.feature(g, "assistant:steps_who") and bot.has(me, config.LEAD))


def init(bot, g):
    """Главному серверу шаги включаются сами, один раз."""
    db = bot.db
    if bot.home_id and bot.is_home(g) and not db.gget(g, "steps:init"):
        db.gset(g, "steps:init", 1)
        if db.gget(g, "mod:assistant:steps") is None:
            db.gset(g, "mod:assistant:steps", 1)


def allowed(cog, ctx):
    """Какие действия дать модели: права человека, модули семьи, место разговора."""
    from cogs import assistant as base
    bot, g, out = cog.bot, ctx.guild, set()
    game = bot.get_cog("Game")
    for t in toolbox.TOOLS:
        if t not in base.PERMS or not cog.may(ctx.author, t) or (getattr(ctx, "dm", False) and t in base.CHANNEL_ONLY):
            continue
        if t in MODULE and not bot.feature(g, MODULE[t]):
            continue
        if t in base.GAME_ACTS and not (game and game.ready(g)):
            continue
        out.add(t)
    return out


async def start(cog, ctx, request, send, ai, prompt, nsfw=False):
    """Вести просьбу по шагам. → итог для озвучки или None: ничего не сделано, пусть отвечает прежний путь."""
    from cogs import assistant as base
    if cog.bot.num(ctx.guild, "steps_cents") <= 0:  # семья выключила шаги числом: это не «деньги кончились», молчим
        return None
    if aicost.steps_left(cog.bot, ctx.guild) <= 0:
        await poor(cog, ctx, send)
        return None
    job = Job(ctx, request, send, ai)
    job.pics = base.OnlyPics()
    system = cog.bot.brand(ctx.guild, character.apply(core_text(base.CORE) + RULES, cog.bot.db, job.gid, nsfw))
    if ai.project:
        from .projects import rebrand
        system = rebrand(system, ai.project)
    job.system, prompt = with_date(system, prompt)  # один раз на просьбу: сменись дата посередине — сломались бы и кэш, и мысли
    job.tools = toolbox.schema(allowed(cog, ctx))
    job.messages = [{"role": "user", "content": [{"type": "text", "text": prompt}]}]
    return await work(cog, job)


async def poor(cog, ctx, send):
    """Деньги на шаги кончились: одна строка человеку, раз в день."""
    day, key = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 3 * 3600)), f"{NOTE}:{ctx.author.id}"
    if cog.bot.db.gget(ctx.guild, key) != day:
        cog.bot.db.gset(ctx.guild, key, day)
        await send(content="-# Деньги на работу по шагам на сегодня кончились — отвечаю по-простому, завтра снова всё сам.")


async def work(cog, job):
    """Вести дело, пока модель не закончит, не упрётся в предел или человек не скажет «отмена»."""
    key, begun = (getattr(job.ctx.channel, "id", 0), job.ctx.author.id), time.monotonic()
    before, read = job.spent, job.reading

    def tick():
        job.spent = before + time.monotonic() - begun - (job.reading - read)
    if job not in cog.jobs.setdefault(key, []):
        cog.jobs[key].append(job)
    try:
        while True:
            tick()
            if job.stop.is_set():
                return await stopped(cog, job)
            if not on_for(cog, job.ctx, job.ai):
                return await stopped(cog, job, "Работу по шагам выключили — остановился.")
            if not job.last and (why := limit(cog, job)) and not wrap_up(cog, job):
                return await cut(cog, job, why)
            data = await think(cog, job)
            if data is None:  # остановили, пока модель думала
                continue
            kind, content = data.get("stop_reason"), data.get("content") or []
            calls = [b for b in content if b.get("type") == "tool_use"]
            words = "".join(b.get("text") or "" for b in content if b.get("type") == "text").strip()
            if kind == "max_tokens" and job.out == OUT and (calls or not words):
                job.out *= 2  # вызов оборван на полуслове или всё ушло в мысли: не выполняем и в переписку не кладём
                continue
            if kind == "tool_use" and calls:
                job.messages.append({"role": "assistant", "content": content})
                await use(cog, job, calls)
                continue
            if calls or kind not in ("end_turn", "stop_sequence", "max_tokens", "pause_turn"):
                raise AIUnavailable(f"Claude остановился: {kind}")
            if content and (words or kind == "pause_turn"):  # ответ из одних мыслей обратно не примут
                job.messages.append({"role": "assistant", "content": content})
            if kind == "pause_turn" and not job.last:
                continue
            if not words and not job.wait and (job.bad or not job.did):  # закончил молча, а хвалиться нечем: это не «Готово»
                if kind == "max_tokens" or job.nudged or job.last:
                    raise AIUnavailable("Claude закончил без текста")
                job.nudged = True
                tell(job, "Ты закончил без единого слова. Ответь автору текстом: что вышло, а что нет и почему.")
                continue
            return await finish(cog, job, words)
    except AIUnavailable as e:
        log.warning("Шаги: ИИ не ответил — %s", str(e)[:200])
        return await cut(cog, job, "ИИ перестал отвечать")
    except Exception:  # noqa: BLE001 — сделанное уже сделано: говорим о нём, а не начинаем заново
        log.exception("Шаги: просьба сорвалась")
        return await cut(cog, job, "я на этом сломался, ошибка записана")
    finally:
        tick()
        if job.view is None or job.view.is_finished():
            forget(cog, job)


def forget(cog, job):
    for key, jobs in list(cog.jobs.items()):
        if job in jobs:
            jobs.remove(job)
        if not jobs:
            cog.jobs.pop(key, None)


def limit(cog, job):
    """Почему дальше нельзя, или None."""
    if job.step >= MAX_STEPS:
        return f"дело не уместилось в {MAX_STEPS} шагов"
    if job.spent > MAX_SEC - LEAST_SEC or job.reading >= READ_SEC:
        return "не уложился по времени"
    if aicost.steps_left(cog.bot, job.ctx.guild) <= 0:
        return "деньги на работу по шагам на сегодня кончились"
    return None


def tell(job, text):
    """Слово бота модели — новым сообщением в конец."""
    job.messages.append({"role": "user", "content": [{"type": "text", "text": f"[Бот: {text}]"}]})


def wrap_up(cog, job):
    """Время вышло, но справки уже собраны и оплачены: вместо обрыва — один последний ответ без инструментов."""
    if not job.looked or job.step >= MAX_STEPS or aicost.steps_left(cog.bot, job.ctx.guild) <= 0:
        return False
    job.last = True
    tell(job, "Время вышло, инструментов больше не будет. Ответь автору по тому, что уже собрано, и честно скажи, чего не успел.")
    return True


async def think(cog, job):
    """Один ответ модели. Быстрая не справилась — сразу пробуем сильную. None — человек сказал «отмена»."""
    while True:
        job.step += 1
        begun = time.monotonic()
        ask = asyncio.ensure_future(job.ai.tools(
            job.model, job.system, job.messages, job.tools, max_tokens=job.out,
            effort="medium" if job.model == config.CLAUDE_MODEL_SMART else "low",
            wait=LAST_SEC if job.last else CALL_SEC * 2 if job.out > OUT else max(LEAST_SEC, min(CALL_SEC, MAX_SEC - job.spent)),
            last=job.last or job.step >= MAX_STEPS))
        halt = asyncio.ensure_future(job.stop.wait())
        try:
            await asyncio.wait({ask, halt}, return_when=asyncio.FIRST_COMPLETED)
            if not ask.done():
                return None
            data = ask.result()  # деньги за него уже записаны (AI.tools → aicost)
            if data.get("stop_reason") in ("refusal", "schema_enforcement_failed", "model_context_window_exceeded"):
                raise AIUnavailable(f"Claude отказался отвечать ({data['stop_reason']})")
            return data
        except AIUnavailable as e:
            job.spent += time.monotonic() - begun
            model = pick(job.ai, True)
            if model == job.model or limit(cog, job):
                raise
            log.info("Шаги: %s не справилась (%s) — зову %s", job.model, str(e)[:120], model)
            job.model = model
        finally:
            for t in (ask, halt):
                if not t.done():
                    t.cancel()


async def use(cog, job, calls):
    """Выполнить вызовы одного шага. Все результаты — одним сообщением: иначе модель отвыкнет звать несколько сразу."""
    from cogs import assistant as base
    out, job.bad, job.failed = [], False, []
    names = [str(c.get("name")) for c in calls]
    job.types.update(names)
    job.doing += [DOING.get(n) or agent.PROGRESS.get(n) or re.sub(r"^\W+", "", base.LABEL.get(n, "делаю")).lower() for n in names]
    await progress(cog, job)
    for i, c in enumerate(calls):
        if job.stop.is_set():
            text, ok = "Автор остановил работу: это не сделано.", False
        elif i >= MAX_CALLS:
            text, ok = f"Не сделано: за один шаг — не больше {MAX_CALLS} вызовов. Повтори следующим шагом.", False
            job.bad = True
        else:
            begun, known = time.monotonic(), len(job.failed)
            text, ok = await one(cog, job, names[i], c.get("input"))
            if names[i] in base.ASK:
                job.reading += time.monotonic() - begun
                job.looked = job.looked or ok
            if not ok:
                job.bad = True
                if len(job.failed) == known:
                    job.failed.append(f"{base.LABEL.get(names[i], names[i])}: не вышло")
        room = max(600, min(RESULT_CHARS, TOTAL_CHARS - job.chars))
        text = text if len(text) <= room else text[:room] + " …(сокращено)"
        job.chars += len(text)
        out.append({"type": "tool_result", "tool_use_id": c.get("id"), "content": base.data_block("результат", text),
                    **({} if ok else {"is_error": True})})
    if job.bad:
        job.model = pick(job.ai, True)  # разбираться с ошибкой — сильной модели
    if more := left_out(cog, job):
        out.append({"type": "text", "text": f"[Бот: в перечне автора названы ещё люди: id {more}. Просьба и о них — вызови и на них; "
                                            "если ты отобрал людей намеренно — так и оставь.]"})
    if job.step + 1 >= MAX_STEPS:
        out.append({"type": "text", "text": "[Бот: шаги кончились, инструментов больше не будет. Подведи итог по тому, что вышло.]"})
    job.messages.append({"role": "user", "content": out})


def left_out(cog, job):
    """Кто ещё стоит в перечне просьбы рядом с теми, кто ждёт кнопки: сами в план не добавляем, один раз говорим модели."""
    g = job.ctx.guild
    known = job.hinted | {k[1] for k in job.keys if isinstance(k, tuple)}
    ids = [i for i in listed.missed(job.wait, job.request, g, cog.bot.family_members(g)) if i not in known]
    job.hinted.update(ids)
    return ", ".join(map(str, ids[:listed.MAX]))


def key_of(a):
    """Чем это дело отличается от других: «на одного» — действие и человек, остальное — по содержимому."""
    if a["type"] in listed.SINGLE and a.get("user"):
        return a["type"], a["user"], a.get("post") if a["type"] == "post" else None
    return agent._key(a)


def check(cog, ctx, request, name, args):
    """Вызов действия от модели → (план, None) или (None, что не так — словами). Одни и те же проверки у просьбы по шагам и у
    действий, которые готовит Claude владельца (core/mcpactions): права и модуль, поля, люди, группы. Ничего не выполняет."""
    from cogs import assistant as base
    g, me = ctx.guild, ctx.author
    if name not in allowed(cog, ctx):  # не из списка или права сняли по ходу дела
        return None, f"Нельзя: у автора нет прав на «{name}», этого нет у семьи или так здесь не делают."
    act = toolbox.action(name, args)
    plan = base.tidy([act], me.id)
    if act is None or len(plan) != 1:
        return None, "Не понял вызов."
    a = plan[0]
    if bad := toolbox.wrong(args, act, a):
        return None, f"{bad} Ничего не сделано — исправь вызов, а чего не знаешь — спроси автора."
    if name == "profile" and not cog.bot.has(me, base.USERS):  # чужие профили — только тем, у кого есть права
        a = {"type": "profile", "user": me.id, "users": [me.id]}
    if two := cog.ambiguous(g, a):
        return None, "Непонятно, о ком речь: " + "; ".join(
            f"«{raw}» — это {' или '.join(f'{m.display_name} (id {m.id})' for m in who)}" for raw, who in two) + ". Спроси автора."
    if lost := cog.lost(g, a):
        return None, f"Не нашёл: {', '.join(lost)[:300]}. Ничего не сделано — проверь имена по списку участников."
    if not getattr(ctx, "dm", False) and pricechat.is_price(a, request) and \
            (go := pricechat.redirect(cog.bot, g, getattr(ctx, "channel", None))):
        return None, go
    plan, problem = cog.link_group(ctx, request, listed.expand([a], "", g, cog.bot.family_members(g), lambda x: cog.find_members(g, x)))
    if problem:
        return None, problem
    if name not in base.ASK:
        cog.pin(g, plan)
    return plan, None


def newbies(cog, ctx, plan):
    """Переведём ровно тех новичков, кого показали."""
    men = cog.bot.get_cog("Mentorship")
    for x in plan:
        if x["type"] == "promote_newbies" and men:
            x["_ids"] = men.bulk_ids(ctx.guild, ctx.author, x.get("only_active") is not False, x.get("min_days"))


async def one(cog, job, name, args):
    """Один вызов → (что сказать модели, вышло ли). Проверки те же, что у обычного плана (Assistant.answer и proceed)."""
    from cogs import assistant as base
    ctx, g = job.ctx, job.ctx.guild
    me = await present(ctx.author)
    if me is None:  # ушёл или выгнали, пока шло дело: прав больше нет никаких
        job.stop.set()
        return "Автора уже нет на сервере: ничего не сделано.", False
    ctx.author = me
    plan, bad = check(cog, ctx, job.request, name, args)
    if plan is None:
        return bad, False
    if name not in base.ASK:
        fresh = [x for x in plan if name in AGAIN or key_of(x) not in job.keys]
        if not fresh:
            return "Это уже сделано или уже ждёт подтверждения — второй раз не нужно.", True
        plan = fresh
    if name in base.SAFE and not any(cog.heavy(ctx, x) for x in plan) and not crowded(cog, job, plan):
        res = await cog.run(ctx, plan, job.pics, bag=job.bag)
        return took(job, plan, res)
    why = [w for x in plan if (w := cog.problem(ctx, x))]
    if why:
        return "Не сделано. " + " ".join(why), False
    single = name in listed.SINGLE
    room = (listed.MAX if single else base.MANY) - sum((x["type"] in listed.SINGLE) == single for x in job.wait)
    if len(plan) > room:  # больше за одно нажатие не выполнить: лишнее на карточку не кладём
        return ("Не добавлено: под одной кнопкой — не больше " + (f"{listed.MAX} человек" if single else f"{base.MANY} таких дел") +
                ". Скажи автору, что ждёт кнопки; нажмёт — позови остальное следующей порцией."), False
    newbies(cog, ctx, plan)
    for x in plan:
        job.keys.add(key_of(x))
        job.wait.append(x)
    return "ЖДЁТ ПОДТВЕРЖДЕНИЯ (ещё НЕ сделано, автор нажмёт «Выполнить» в конце): " + \
        "; ".join(str(cog.describe(g, {**x, "_author": me}, str)) for x in plan), True


def crowded(cog, job, plan):
    """Считаем за всю просьбу: войс, разобранный по одному человеку, — тот же войс. Набралось больше, чем можно, — через кнопку."""
    from cogs import assistant as base
    who, rooms = set(job.crowd), set(job.rooms)
    for x in plan:
        who |= cog.crowd(job.ctx, x)
        if x["type"] == "say":
            rooms |= set(cog.say_channel(job.ctx.guild, job.ctx.author, x)[0])
    if (len(who) > base.CROWD and who != job.crowd) or (len(rooms) > 1 and rooms != job.rooms):
        return True
    job.crowd, job.rooms = who, rooms
    return False


def took(job, plan, res):
    """Учесть сделанное → (текст для модели, вышло ли). Не вышло или не дошла очередь — попробовать ещё раз можно, вышло — второй раз
    не сделаем."""
    from cogs import assistant as base
    acts = [r for r in res if not r.startswith(base.INFO)]
    done = [r for r in acts if not r.startswith(base.BAD)]
    text = "\n".join(r.lstrip(base.INFO) for r in res)
    job.did += done
    job.failed += [r for r in acts if r.startswith(base.BAD)]
    job.ran = job.ran or any(a["type"] not in base.ASK for a in plan)
    for a, ok in zip(plan, res.got, strict=True):
        if a["type"] not in base.ASK:
            (job.keys.add if ok else job.keys.discard)(key_of(a))
        elif ok and a["type"] in agent.DELIVER:
            job.docs.append(text)
        elif ok and a["type"] in COSTLY:
            job.facts.append(text)
    return text or "Готово.", len(done) == len(acts) and all(res.got)


# ─────────────── что видит человек ───────────────
class Halt(discord.ui.View):
    """Кнопка «Остановить» под ходом дела."""

    def __init__(self, cog, job):
        super().__init__(timeout=MAX_SEC * 3)
        self.cog, self.job = cog, job

    @discord.ui.button(label="Остановить", emoji="✖️", style=discord.ButtonStyle.secondary)
    async def halt(self, inter: discord.Interaction, _):
        if inter.user.id != self.job.ctx.author.id:
            return await inter.response.send_message("Остановить может только тот, кто просил.", ephemeral=True)
        self.job.stop.set()
        await inter.response.defer()


async def progress(cog, job, end=None, fade=None):
    """Ход дела — одно сообщение, которое правится. end — «✅» или «✖️»: дело закончено, кнопка больше не нужна; fade — само исчезнет."""
    from cogs import assistant as base
    steps = list(dict.fromkeys(job.doing))
    if not steps:
        return
    text = (end or "⏳") + " " + " → ".join(steps)[:1800] + ("" if end else "…")
    try:
        if job.status is None:
            job.status = await job.send(content=text, view=Halt(cog, job))
        else:
            await job.status.edit(content=text, view=None if end else Halt(cog, job), **({"delete_after": fade} if fade else {}))
    except (*base.NET, AttributeError) as e:  # строка хода — украшение: обрыв связи дело не останавливает
        log.info("Шаги: ход не показан — %s", str(e)[:100])


async def hand(job):
    """Документы — целиком, картинки справок — следом."""
    pics = job.pics[:3]
    job.pics.clear()
    while job.docs:  # отданное убираем сразу: сорвётся на полпути — второй раз то же не пришлём
        doc = job.docs.pop(0)
        for i in range(0, min(len(doc), 5700), 1900):
            await job.send(content=doc[i:i + 1900])
    for x in pics:
        await (job.send(**x) if isinstance(x, dict) else job.send(embed=x))


async def rescue(job):
    """То же, когда дело уже оборвалось: и собранные справки. Не ушло — итог всё равно скажем."""
    from cogs import assistant as base
    try:
        await hand(job)
        while job.facts:
            await job.send(content=job.facts.pop(0)[:1900])
    except base.NET as e:
        log.warning("Шаги: собранное не показано — %s", str(e)[:200])


def flaws(job):
    return "\nНе вышло:\n" + "\n".join(f"• {x}" for x in job.failed) if job.failed else ""


async def finish(cog, job, text):
    """Модель закончила: итог человеку, а если что-то ждёт кнопки — карточка."""
    send = cog.brief(job.ctx, job.send, [{"type": t} for t in job.types]) if job.types else job.send  # о музыке и войсе — исчезает само
    await progress(cog, job, "⚠️" if job.bad and not (job.did or job.wait) else "✅", None if job.wait else getattr(send, "keywords", {}).get("delete_after"))
    await hand(job)
    if job.wait:
        return await card(cog, job, (text or flaws(job).strip())[:1300])
    fresh = job.did[job.shown:]  # остальное человек уже видел под кнопкой
    text = text or ("Готово: " + "; ".join(fresh) if fresh else "Готово.") + flaws(job)
    job.asked = True  # ответ уже есть: не уйдёт — заново прежним путём не начинаем
    cog.remember(job.ctx, job.request, text[:1200], ask=text.rstrip().endswith("?"))
    await send(content=text[:1900])
    return re.sub(r"<[^>]+>|[*_`#>]", "", text)[:380]


async def card(cog, job, reply):
    """Одна карточка «Выполнить / Отмена» на всё серьёзное."""
    from cogs import assistant as base
    ctx, g = job.ctx, job.ctx.guild
    plan = job.wait  # ровно то, что выбрала модель и о чём ей сказано: никого не добираем
    job.wait, job.asked = [], True
    lines = [str(cog.describe(g, a)) for a in cog.staged(g, plan, ctx.author)]
    view = base.Confirm(cog, ctx.author.id, plan, ctx)
    view.opts = {"bag": job.bag}

    async def after(res):
        if res is None:  # «Отмена» или не нажали
            forget(cog, job)
            return
        took(job, plan, res)
        job.view, job.shown, job.failed, job.bad, job.last = None, len(job.did), [], False, False
        me = await present(ctx.author)
        # человека уже нет на сервере — прав нет; просили только почистить чат — добавить нечего, и отвечать уже не на что
        if me is None or (job.types <= {"purge"} and not MORE.search(job.request)):
            forget(cog, job)
            return
        ctx.author = me
        job.step, job.spent = min(job.step, MAX_STEPS - 1), min(job.spent, MAX_SEC - 30)  # на итог шаг и полминуты есть всегда
        job.reading = min(job.reading, READ_SEC - 30)
        job.messages.append({"role": "user", "content": [{"type": "text", "text": "[Бот: автор нажал «Выполнить». Результат ниже, он его уже "
                             "видит. Осталось что-то из просьбы — продолжай, нет — закончи одной-двумя фразами, не перечисляя сделанное.]\n"
                             + base.data_block("результат", "\n".join(res)[:RESULT_CHARS] or "Готово.")}]})
        await work(cog, job)
    view.after = after
    try:
        view.sent = await job.send(embed=discord.Embed(title="🎩 Подтверди", description=base.card_text(reply, lines), color=config.COLOR), view=view)
    except base.NET as e:
        log.warning("Шаги: карточка не ушла — %s", str(e)[:200])
        view.stop()  # её никто не увидел: ждать нечего
        text = "⚠️ Окно с кнопкой «Выполнить» отправить не вышло, поэтому НЕ сделано:\n" + "\n".join(f"• {base.clip(x, 300)}" for x in lines)
        text = base.clip(text, 1500) + "\nПовтори просьбу." + ("\nСделано: " + "; ".join(job.did[job.shown:]) if job.did[job.shown:] else "")
        cog.remember(ctx, job.request, text[:1200])
        await job.send(content=text[:1900])
        return "Не смог показать кнопку, повтори просьбу"
    job.view, job.facts = view, []
    cog.remember(ctx, job.request, "Попросил подтвердить: " + (reply or "действие"))
    return "Подтверди кнопкой в чате"


async def cut(cog, job, why):
    """Дальше нельзя. Ничего не сделано — None (ответит прежний путь); иначе — что успел и собрал, и карточка на то, что ждёт."""
    if not (job.touched or job.docs or job.facts):
        await progress(cog, job, "✖️")
        if aicost.steps_left(cog.bot, job.ctx.guild) <= 0:
            await poor(cog, job.ctx, job.send)
        return None
    await progress(cog, job, "⚠️")
    await rescue(job)
    did = job.did[job.shown:]  # что сделала кнопка «Выполнить», человек уже видел
    text = f"⚠️ Дошёл не до конца: {why}." + ("\nУспел сделать:\n" + "\n".join(f"• {x}" for x in did) if did else "") + flaws(job)
    if job.wait:
        return await card(cog, job, text[:1300])
    cog.remember(job.ctx, job.request, text[:1200])
    await job.send(content=text[:1900])
    return "Дошёл не до конца"


async def stopped(cog, job, why="Остановился."):
    job.wait = []
    await progress(cog, job, "✖️")
    text = why + ("\nУспел сделать:\n" + "\n".join(f"• {x}" for x in job.did) + "\n-# Вернуть назад — «отмени последнее»."
                             if job.did else " Ничего сделать не успел.")
    cog.remember(job.ctx, job.request, text[:1200])
    await job.send(content=text[:1900])
    return "Остановился"


async def halt(cog, message):
    """«Отмена» от человека, чьё дело сейчас идёт или ждёт кнопки. → взяли ли сообщение."""
    from cogs import assistant as base
    jobs = list(cog.jobs.get((message.channel.id, message.author.id), ()))
    if not jobs or not STOP.fullmatch(addressing.strip_call(message.content or "", cog.names(jobs[0].ctx.guild))):
        return False
    for job in jobs:
        job.stop.set()
        if job.view is not None and not job.view.is_finished():
            job.view.stop()
            forget(cog, job)
            try:
                await job.view.sent.edit(content="Отменено.", embed=None, view=None)
            except (*base.NET, AttributeError) as e:
                log.info("Шаги: карточку не убрал — %s", str(e)[:100])
    return True
