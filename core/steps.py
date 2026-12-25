# -*- coding: utf-8 -*-
"""Швейцар по шагам: Claude получает действия помощника как инструменты и сам ведёт дело — сделал, увидел результат, поправил
ошибку, продолжил. Обычный путь (Assistant.answer: один JSON-план) остаётся всем остальным и на любой сбой.

Что здесь держит бот, а не модель (просьбой, текстом из чата или ответом инструмента этого не обойти):
  • инструменты — только те, на которые у человека есть права и чьи модули включены (allowed), и каждый вызов проверяется ещё раз;
  • каждый вызов идёт через те же tidy, lost, ambiguous, listed.expand, link_group, heavy, problem, что и обычный план;
  • всё, что не SAFE, НЕ выполняется: копится в job.wait, человек видит одну карточку «Выполнить / Отмена», и только его
    нажатие зовёт Assistant.run. Модели в ответ — «ждёт подтверждения»;
  • не больше MAX_STEPS запросов и MAX_SEC секунд работы (ожидание кнопки не считается), денег — сколько оставил aicost;
  • сделанное второй раз не делается (job.keys), а после сбоя посередине прежний путь уже не зовётся.
Переписку с моделью только дописываем в конец: блоки её ответа (и мысли) уходят обратно без изменений — иначе API их не примет."""
import asyncio
import logging
import re
import time

import discord

from . import addressing, agent, aicost, character, config, listed, pricechat, toolbox
from .ai import AIUnavailable, with_date
from .botcore import owner_ids

log = logging.getLogger("family-bot.steps")

MAX_STEPS = 12          # запросов к модели на одну просьбу, вместе с продолжением после «Выполнить»
MAX_SEC = 90            # секунд работы (пока ждём кнопку, часы стоят)
CALL_SEC = 60           # дольше один ответ модели не ждём
MAX_CALLS = 8           # инструментов за один шаг
RESULT_CHARS = 6000     # результат одного инструмента
TOTAL_CHARS = 60000     # все результаты: дальше отдаём только начало
OUT = 6000              # токенов на ответ модели (вместе с мыслями)
LONG = 160              # просьба длиннее — уже не «короткая», ведёт сильная модель
NOTE = "steps:poor"     # день, когда человеку уже сказали, что деньги на шаги кончились
# «отмена», «Швейцар, стоп» — пока дело идёт или ждёт кнопки. Просьба подлиннее («отмени сбор») — это не сюда
STOP = re.compile(r"\W*(?:отмен(?:а|и|ить|яй)|стоп|стой|хватит|остановись|останови|не\s+надо|отбой|прекрати)(?:\s+вс[её])?\W*", re.I)
# инструмент → что должно быть включено у семьи
MODULE = {"data": "assistant:analyst", "brief": "assistant:brief", "insights": "reports:insights", "chat_find": "assistant:history",
          "image": "assistant:image", "image_edit": "assistant:image", "web_search": "auto:search", "missed": "auto:missed",
          "draft": "auto:drafts", "jobs": "jobs", "law": "lawyer", "law_doc": "lawyer", "forum_check": "forum", "case_add": "forum",
          "game_price": "game:prices", "game_market": "game:prices", "game_rating": "game:rating", "game_orgs": "game:rating",
          "game_zones": "game:zones", "game_changes": "game:zones", "game_wars": "game:zones", "game_arena": "game:arena",
          "treasury_in": "treasury", "treasury_out": "treasury", "treasury_balance": "treasury", "paid_claim": "treasury",
          "treasury_due": "treasury:dues", "treasury_debtors": "treasury:dues", "dues_set": "treasury:dues",
          "fine_add": "treasury:fines", "fine_list": "treasury:fines", "fine_paid": "treasury:fines",
          **{t: "treasury:salary" for t in ("salary_rates", "salary_rate_set", "salary_ranks", "salary_role", "salary_pay")},
          **{t: "garage" for t in ("car_list", "car_add", "car_give", "car_status", "car_remove")}}
DOING = {"dm": "пишу людям", "ask_yesno": "спрашиваю людей", "gather": "готовлю сбор", "announce": "готовлю объявление", "move": "переношу",
         "say": "говорю в войсе", "remind": "ставлю напоминание", "warn": "оформляю выговор", "rank": "меняю ранг", "image": "рисую"}
AGAIN = {"music_skip", "music_volume", "say"}  # повтор по просьбе («пропусти два») — не ошибка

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
    before = job.spent
    if job not in cog.jobs.setdefault(key, []):
        cog.jobs[key].append(job)
    try:
        while True:
            job.spent = before + time.monotonic() - begun
            if job.stop.is_set():
                return await stopped(cog, job)
            if why := limit(cog, job):
                return await cut(cog, job, why)
            data = await think(cog, job)
            if data is None:  # остановили, пока модель думала
                continue
            kind, content = data.get("stop_reason"), data.get("content") or []
            calls = [b for b in content if b.get("type") == "tool_use"]
            if kind == "max_tokens" and calls and job.out == OUT:
                job.out *= 2  # вызов оборван на полуслове: его не выполняем и в переписку не кладём
                continue
            if kind == "tool_use" and calls:
                job.messages.append({"role": "assistant", "content": content})
                await use(cog, job, calls)
                continue
            if calls or kind not in ("end_turn", "stop_sequence", "max_tokens", "pause_turn"):
                raise AIUnavailable(f"Claude остановился: {kind}")
            if content:
                job.messages.append({"role": "assistant", "content": content})
            if kind != "pause_turn":
                return await finish(cog, job, "".join(b.get("text") or "" for b in content if b.get("type") == "text").strip())
    except AIUnavailable as e:
        log.warning("Шаги: ИИ не ответил — %s", str(e)[:200])
        return await cut(cog, job, "ИИ перестал отвечать")
    except Exception:  # noqa: BLE001 — сделанное уже сделано: говорим о нём, а не начинаем заново
        log.exception("Шаги: просьба сорвалась")
        return await cut(cog, job, "я на этом сломался, ошибка записана")
    finally:
        job.spent = before + time.monotonic() - begun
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
    if job.spent >= MAX_SEC:
        return "не уложился в полторы минуты"
    if aicost.steps_left(cog.bot, job.ctx.guild) <= 0:
        return "деньги на работу по шагам на сегодня кончились"
    return None


async def think(cog, job):
    """Один ответ модели. Быстрая не справилась — сразу пробуем сильную. None — человек сказал «отмена»."""
    while True:
        job.step += 1
        begun = time.monotonic()
        ask = asyncio.ensure_future(job.ai.tools(
            job.model, job.system, job.messages, job.tools, max_tokens=job.out,
            effort="medium" if job.model == config.CLAUDE_MODEL_SMART else "low",
            wait=max(5, min(CALL_SEC, MAX_SEC - job.spent)), last=job.step >= MAX_STEPS))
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
    out, bad = [], False
    names = [str(c.get("name")) for c in calls]
    job.types.update(names)
    job.doing += [DOING.get(n) or agent.PROGRESS.get(n) or re.sub(r"^\W+", "", base.LABEL.get(n, "делаю")).lower() for n in names]
    await progress(cog, job)
    for i, c in enumerate(calls):
        if job.stop.is_set():
            text, ok = "Автор остановил работу: это не сделано.", False
        elif i >= MAX_CALLS:
            text, ok = f"Не сделано: за один шаг — не больше {MAX_CALLS} вызовов. Повтори следующим шагом.", False
        else:
            text, ok = await one(cog, job, names[i], c.get("input"))
            bad = bad or not ok
        room = max(600, min(RESULT_CHARS, TOTAL_CHARS - job.chars))
        text = text if len(text) <= room else text[:room] + " …(сокращено)"
        job.chars += len(text)
        out.append({"type": "tool_result", "tool_use_id": c.get("id"), "content": base.data_block("результат", text),
                    **({} if ok else {"is_error": True})})
    if bad:
        job.model = pick(job.ai, True)  # разбираться с ошибкой — сильной модели
    if job.step + 1 >= MAX_STEPS:
        out.append({"type": "text", "text": "[Бот: шаги кончились, инструментов больше не будет. Подведи итог по тому, что вышло.]"})
    job.messages.append({"role": "user", "content": out})


def key_of(a):
    """Чем это дело отличается от других: «на одного» — действие и человек, остальное — по содержимому."""
    if a["type"] in listed.SINGLE and a.get("user"):
        return a["type"], a["user"], a.get("post") if a["type"] == "post" else None
    return agent._key(a)


async def one(cog, job, name, args):
    """Один вызов → (что сказать модели, вышло ли). Проверки те же, что у обычного плана (Assistant.answer и proceed)."""
    from cogs import assistant as base
    ctx, me, g = job.ctx, job.ctx.author, job.ctx.guild
    if name not in allowed(cog, ctx):  # не из списка или права сняли по ходу дела
        return f"Нельзя: у автора нет прав на «{name}», этого нет у семьи или так здесь не делают.", False
    act = toolbox.action(name, args)
    plan = base.tidy([act], me.id)
    if act is None or len(plan) != 1:
        return "Не понял вызов.", False
    a = plan[0]
    if bad := toolbox.wrong(args, act, a):
        return f"{bad} Ничего не сделано — исправь вызов, а чего не знаешь — спроси автора.", False
    if name == "profile" and not cog.bot.has(me, base.USERS):  # чужие профили — только тем, у кого есть права
        a = {"type": "profile", "user": me.id, "users": [me.id]}
    if two := cog.ambiguous(g, a):
        return "Непонятно, о ком речь: " + "; ".join(
            f"«{raw}» — это {' или '.join(f'{m.display_name} (id {m.id})' for m in who)}" for raw, who in two) + ". Спроси автора.", False
    if lost := cog.lost(g, a):
        return f"Не нашёл: {', '.join(lost)[:300]}. Ничего не сделано — проверь имена по списку участников.", False
    if not getattr(ctx, "dm", False) and pricechat.is_price(a, job.request) and \
            (go := pricechat.redirect(cog.bot, g, getattr(ctx, "channel", None))):
        return go, False
    plan, problem = cog.link_group(ctx, job.request, listed.expand([a], "", g, cog.bot.family_members(g), lambda x: cog.find_members(g, x)))
    if problem:
        return problem, False
    if name not in base.ASK:
        fresh = [x for x in plan if name in AGAIN or key_of(x) not in job.keys]
        if not fresh:
            return "Это уже сделано или уже ждёт подтверждения — второй раз не нужно.", True
        plan = fresh
    if name in base.SAFE and not any(cog.heavy(ctx, x) for x in plan):
        res = await cog.run(ctx, plan, job.pics, bag=job.bag)
        return took(job, plan, res)
    why = [w for x in plan if (w := cog.problem(ctx, x))]
    if why:
        return "Не сделано. " + " ".join(why), False
    for x in plan:
        men = cog.bot.get_cog("Mentorship") if name == "promote_newbies" else None
        if men:  # переведём ровно тех, кого показали
            x["_ids"] = men.bulk_ids(g, me, x.get("only_active") is not False, x.get("min_days"))
        job.keys.add(key_of(x))
        job.wait.append(x)
    return "ЖДЁТ ПОДТВЕРЖДЕНИЯ (ещё НЕ сделано, автор нажмёт «Выполнить» в конце): " + \
        "; ".join(str(cog.describe(g, {**x, "_author": me})) for x in plan), True


def took(job, plan, res):
    """Учесть сделанное → (текст для модели, вышло ли). Не вышло — попробовать ещё раз можно, вышло — второй раз не сделаем."""
    from cogs import assistant as base
    acts = [r for r in res if not r.startswith(base.INFO)]
    done = [r for r in acts if not r.startswith(base.BAD)]
    job.did += done
    job.ran = job.ran or any(a["type"] not in base.ASK for a in plan)
    for i, a in enumerate(plan):
        if a["type"] not in base.ASK:
            fell = res[i].startswith(base.BAD) if len(res) == len(plan) else not done
            (job.keys.discard if fell else job.keys.add)(key_of(a))
        elif a["type"] in agent.DELIVER and i < len(res):
            job.docs.append(res[i].lstrip(base.INFO))
    return "\n".join(r.lstrip(base.INFO) for r in res) or "Готово.", len(done) == len(acts)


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
    steps = list(dict.fromkeys(job.doing))
    if not steps:
        return
    text = (end or "⏳") + " " + " → ".join(steps)[:1800] + ("" if end else "…")
    try:
        if job.status is None:
            job.status = await job.send(content=text, view=Halt(cog, job))
        else:
            await job.status.edit(content=text, view=None if end else Halt(cog, job), **({"delete_after": fade} if fade else {}))
    except (discord.HTTPException, AttributeError) as e:
        log.info("Шаги: ход не показан — %s", str(e)[:100])


async def hand(job):
    """Документы — целиком, картинки справок — следом."""
    for doc in job.docs:
        for i in range(0, min(len(doc), 5700), 1900):
            await job.send(content=doc[i:i + 1900])
    for card in job.pics[:3]:
        await (job.send(**card) if isinstance(card, dict) else job.send(embed=card))
    job.docs = []
    job.pics.clear()


async def finish(cog, job, text):
    """Модель закончила: итог человеку, а если что-то ждёт кнопки — карточка."""
    send = cog.brief(job.ctx, job.send, [{"type": t} for t in job.types]) if job.types else job.send  # о музыке и войсе — исчезает само
    await progress(cog, job, "✅", None if job.wait else getattr(send, "keywords", {}).get("delete_after"))
    await hand(job)
    if job.wait:
        return await card(cog, job, text[:1300])
    text = text or ("Готово: " + "; ".join(job.did) if job.did else "Готово.")
    cog.remember(job.ctx, job.request, text[:1200], ask=text.rstrip().endswith("?"))
    await send(content=text[:1900])
    return re.sub(r"<[^>]+>|[*_`#>]", "", text)[:380]


async def card(cog, job, reply):
    """Одна карточка «Выполнить / Отмена» на всё серьёзное."""
    from cogs import assistant as base
    ctx, g = job.ctx, job.ctx.guild
    plan = listed.expand(job.wait, job.request, g, cog.bot.family_members(g), lambda a: cog.find_members(g, a))  # пропущенные из перечня
    mine = {key_of(a) for a in job.wait}
    plan = [a for a in plan if key_of(a) in mine or key_of(a) not in job.keys]  # добрали из перечня того, кому уже сделали прошлой карточкой
    job.keys |= {key_of(a) for a in plan}
    job.wait, job.asked = [], True
    lines = [str(cog.describe(g, {**a, "_author": ctx.author})) for a in plan]
    cog.remember(ctx, job.request, "Попросил подтвердить: " + (reply or "действие"))
    view = job.view = base.Confirm(cog, ctx.author.id, plan, ctx)
    view.opts = {"bag": job.bag}

    async def after(res):
        if res is None:  # «Отмена» или не нажали
            forget(cog, job)
            return
        took(job, plan, res)
        job.view, job.shown = None, len(job.did)
        job.step, job.spent = min(job.step, MAX_STEPS - 1), min(job.spent, MAX_SEC - 30)  # на итог шаг и полминуты есть всегда
        job.messages.append({"role": "user", "content": [{"type": "text", "text": "[Бот: автор нажал «Выполнить». Результат ниже, он его уже "
                             "видит. Осталось что-то из просьбы — продолжай, нет — закончи одной-двумя фразами, не перечисляя сделанное.]\n"
                             + base.data_block("результат", "\n".join(res)[:RESULT_CHARS] or "Готово.")}]})
        await work(cog, job)
    view.after = after
    view.sent = await job.send(embed=discord.Embed(title="🎩 Подтверди", description=base.card_text(reply, lines), color=config.COLOR), view=view)
    return "Подтверди кнопкой в чате"


async def cut(cog, job, why):
    """Дальше нельзя. Ничего не сделано — None (ответит прежний путь); иначе — что успел, и карточка на то, что ждёт."""
    if not job.touched:
        await progress(cog, job, "✖️")
        if aicost.steps_left(cog.bot, job.ctx.guild) <= 0:
            await poor(cog, job.ctx, job.send)
        return None
    await progress(cog, job, "⚠️")
    await hand(job)
    did = job.did[job.shown:]  # что сделала кнопка «Выполнить», человек уже видел
    text = f"⚠️ Дошёл не до конца: {why}." + ("\nУспел сделать:\n" + "\n".join(f"• {x}" for x in did) if did else "")
    if job.wait:
        return await card(cog, job, text[:1300])
    cog.remember(job.ctx, job.request, text[:1200])
    await job.send(content=text[:1900])
    return "Дошёл не до конца"


async def stopped(cog, job):
    job.wait = []
    await progress(cog, job, "✖️")
    text = "Остановился." + ("\nУспел сделать:\n" + "\n".join(f"• {x}" for x in job.did) + "\n-# Вернуть назад — «отмени последнее»."
                             if job.did else " Ничего сделать не успел.")
    cog.remember(job.ctx, job.request, text[:1200])
    await job.send(content=text[:1900])
    return "Остановился"


async def halt(cog, message):
    """«Отмена» от человека, чьё дело сейчас идёт или ждёт кнопки. → взяли ли сообщение."""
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
            except (discord.HTTPException, AttributeError) as e:
                log.info("Шаги: карточку не убрал — %s", str(e)[:100])
    return True
