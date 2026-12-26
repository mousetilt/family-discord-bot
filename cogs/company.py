# -*- coding: utf-8 -*-
"""Компания семьи: канал «🏢・компания» с живой панелью контрактов.

Три состояния: свободен (зелёная кнопка: спросим, взяли или уже сдали) → в работе (синяя: нажал — сдали, +8) → перерыв (серая: «я тоже
участвовал», новой сдачи не бывает; в игре уже открылся — «взяли» принимаем и раньше срока). Рейтинг, перерыв и «кто сдаёт» бот считает сам (core/company). Панель — картинка (core/panelart.company), под ней
только «можно брать» и «снова через…»; картинки выключены — всё текстом. Модуль `company` по умолчанию выключен, у главного
сервера включается сам один раз (`company:init`). Кнопки постоянные: `cmp:<действие>[:<контракт>[:<номер>]]`; номер — что человек видел,
когда нажимал (сдача или взятие): с тех пор всё поменялось — переспросим, а не засчитаем."""
import asyncio
import functools
import logging
import time

import discord
from discord.ext import commands, tasks

from core import appemoji, config, gameapi, layout, livepanel, panelart
from core import company as co
from core.botcore import guarded
from core.names import short_names
from core.panelart import plural
from core.parse import parse_left, parse_span
from core.treasuryart import money

log = logging.getLogger("family-bot.company")

NAME = "🏢・компания"
FIXERS = [*config.LEAD, "senior"]  # кто правит рейтинг, список контрактов и ошибочные сдачи
START_XP = 48                      # рейтинг главного сервера на день, когда панель появилась
PANEL_VERSION = 1
SOON = 2                           # через сколько секунд после нажатия правим панель (нажатия подряд — одна правка)
RETRY = 1800                       # не вышло поставить канал или панель — следующая попытка через полчаса
TOGETHER = "Взяли контракт — нажми его кнопку, сдали — нажми ещё раз. Участвовали вместе — после сдачи нажимает каждый."
EARLIER = "Время примерное: в игре контракт открылся раньше — нажми его кнопку, потом «Взяли»."
AGO = (10, 30, 60)                 # «сдали раньше» одним нажатием, минут назад
HOW = "Напиши, например: «3 часа 20 минут», «3:20», «40 минут», «в 21:30» или «сейчас»."
FAR = "Перерыв длиннее 8 часов не поставить: в игре он не бывает дольше. Уже кончился — напиши «сейчас»."
OFF = "🏢 Компания сейчас выключена. Включить может руководство: `/настройки` → «Компания»."


def times(n):
    return f"{n} {plural(n, 'контракт', 'контракта', 'контрактов')}"


def lower(name):
    return name[:1].lower() + name[1:]


def limit(key):
    """«до 1 096 ₽», у рыбы — «до 1 500 ₽ за кг»."""
    return f"до {money(co.ceiling(key))} ₽" + (" за кг" if co.CONTRACTS[key].unit == "кг" else "")


def prices(items):
    """Строки «До какой цены покупать» → [(контракт, потолок, товар сейчас или None, его цена или None, выгодно ли)]."""
    out = []
    for c in items:
        if c["ceiling"]:
            name, price, rest = c["offer"] or (None, None, None)
            known = rest is not None  # у рыбы цена за штуку, а сдаём килограммы — сравнивать нечего
            out.append((c["name"], c["short"], limit(c["key"]), f"{lower(name)} сейчас по {money(price)} ₽" if known else None,
                        f"сейчас {money(price)} ₽" if known else None, not known or rest >= 0))
    return out


def picture_data(st, names):
    """Состояние компании → данные для panelart.company."""
    return {"cls": st["cls"], "xp": st["xp"], "need": st["need"], "next": st["next"], "left": st["left"], "today": st["today"],
            "week": st["week"], "share": 100 - co.SHARE,
            # перерыв не длиннее суток: одного времени хватает, дату не пишем
            "contracts": [(c["name"], c["short"], *(co.clock(at, at) if at else None for at in (c["ready"], c["work"]))) for c in st["contracts"]],
            "top": [(names[uid], n) for uid, n in st["top"] if uid in names][:5], "prices": prices(st["contracts"])}


def board_embed(bot, guild, st, pic):
    """pic — над текстом картинка: рейтинг, цены и люди уже на ней."""
    rows = [f"⏳ {c['icon']} **{c['name']}** — снова примерно <t:{c['ready']}:R>" if c["ready"] else
            f"🔵 {c['icon']} **{c['name']}** — в работе до <t:{c['work']}:t>" + (f", взял <@{c['taker']}>" if c["taker"] else "") if c["work"] else
            f"🟢 {c['icon']} **{c['name']}** — можно брать" for c in st["contracts"]]
    source = "\n" + gameapi.source(bot.db, guild.id) if any(c["offer"] and c["ceiling"] for c in st["contracts"]) else ""
    if pic:
        return bot.embed(None, "\n".join(rows) + f"\n\n{TOGETHER}\n{EARLIER}{source}", config.GOLD, guild)
    e = bot.embed("🏢 Контракты компании",
                  f"Класс **{st['cls']}**: **{money(st['xp'])}**" + (f" из {money(st['need'])}" if st["need"] else "") + " XP"
                  + (f", до класса {st['next']} — {times(st['left'])}" if st["next"] else "")
                  + f"\nСегодня сдали: **{st['today']}**. Участникам достаётся {100 - co.SHARE} % награды.\n\n" + "\n".join(rows)
                  + f"\n\n{TOGETHER}\n{EARLIER}{source}", config.GOLD, guild)
    e.add_field(name="Кто сдаёт, за неделю", inline=False,
                value=livepanel.clip([f"<@{uid}> — {n}" for uid, n in st["top"][:5]]) or "Пока никто, будь первым")
    cost = [f"**{name}** — {top}" + (f", {now}" if now else "") for name, _, top, now, *_ in prices(st["contracts"])]
    if cost:
        e.add_field(name="До какой цены покупать", value=livepanel.clip(cost), inline=False)
    return e


def crowd(uids, room=8):
    return ", ".join(f"<@{u}>" for u in uids[:room]) + (f" и ещё {len(uids) - room}" if len(uids) > room else "")


def history_embed(bot, guild):
    db, now = bot.db, int(time.time())
    e = bot.embed("📊 Кто что сдал", livepanel.clip(
        [f"{co.CONTRACTS[r['contract']].icon} **{co.CONTRACTS[r['contract']].name}** · <t:{r['ts']}:R> · {crowd(who)}"
         for r, who in co.recent(db, guild.id, 10) if r["contract"] in co.CONTRACTS], 3500)
        or "Пока ни одного контракта: взяли — нажми его кнопку на панели, сдали — ещё раз.", config.GOLD, guild)
    week = dict(co.top(db, guild.id, now - 7 * 86400, 1000))
    people = sorted(co.top(db, guild.id, 0, 1000), key=lambda p: (-week.get(p[0], 0), -p[1]))
    if people:
        e.add_field(name="Кто сколько", inline=False,
                    value=livepanel.clip([f"<@{uid}> — за неделю {week.get(uid, 0)}, всего {n}" for uid, n in people]))
    return e


def info_embed(bot, guild):
    """Все контракты по классам: что сделать, сколько дадут, до какой цены покупать."""
    db, have, lines, seen, priced = bot.db, set(co.opened(bot.db, guild.id)), [], None, False
    for k, c in co.CONTRACTS.items():
        if c.cls != seen:
            seen = c.cls
            lines.append(f"### Класс {c.cls}")
        text = f"{c.icon} **{c.name}** — {c.goal}. Участникам **{money(co.pay(k))} ₽**."
        if co.ceiling(k):
            text += f" Покупать {limit(k)}" + ("" if c.unit == "кг" else " за штуку")
            best = co.offers(db, guild.id, k)[:1]
            for name, price, rest in best:
                priced = True
                text += f"; дешевле всего {lower(name)}: {money(price)} ₽" + (
                    " за штуку, смотри на вес" if rest is None else
                    f", останется {money(rest)} ₽" if rest >= 0 else f" — это минус {money(-rest)} ₽")
            text += "."
        lines.append(text + (" ✅ Открыт." if k in have else f" 🔒 Лицензия {money(c.licence)} ₽." if c.licence else " 🔒 Лицензия бесплатно."))
    tail = f"\n-# Участникам — {100 - co.SHARE} % награды, делится по вкладу. За контракт компания получает {co.XP} XP, перерыв — {co.REST // 3600} часов."
    if priced:
        tail += "\n" + gameapi.source(db, guild.id)
    return bot.embed("💡 Награды и цены", livepanel.clip(lines, 3900) + tail, config.GOLD, guild)


class CompanyButton(discord.ui.DynamicItem[discord.ui.Button],
                    template=r"cmp:(?P<act>done|sold|take|swap|mate|past|untake|againm|again|undo|early|ago10|ago30|ago60|who|info|fix)(?::(?P<key>[a-z]+))?(?::(?P<num>\d+))?"):
    """На панели: done — свободен или перерыв, sold — сдали (num — взятие). В ответе нажавшему: take — взяли, past — уже сдали (num —
    последняя сдача, которую он видел), untake — «не брали» (num — взятие), undo — «ошибся», early и ago<минуты> — «сдали раньше» (num — его
    сдача). take есть и в оповещении (companycall). В перерыв: mate — «участвовал в прошлой сдаче» (num), swap — «в игре уже открылся, взяли»,
    а из прошлой сдачи (num), куда это же нажатие его записало, убрать.
    again, againm — «Сдали ещё раз» в окнах прежней версии: объясняем, почему так больше нельзя."""

    def __init__(self, act, key=None, num=None, label="…", style=discord.ButtonStyle.secondary, emoji=None, row=None):
        cid = ":".join(["cmp", act, *([key] if key else []), *([str(num)] if num else [])])
        super().__init__(discord.ui.Button(label=label, style=style, emoji=emoji, custom_id=cid, row=row))
        self.act, self.key, self.num = act, key, int(num or 0)

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["act"], match["key"], match["num"])

    async def callback(self, inter: discord.Interaction):
        cog = inter.client.get_cog("Company")  # type: ignore[attr-defined]
        if not cog:
            return await inter.response.send_message("⏳ Бот как раз обновляется, нажми ещё раз через минуту.", ephemeral=True)
        await cog.pressed(inter, self.act, self.key, self.num)


def board_view(guild, items):
    v = discord.ui.View(timeout=None)
    for i, c in enumerate(items):  # значок — прямо в подписи: в поле emoji Discord проверяет строго
        if c["work"]:
            v.add_item(CompanyButton("sold", c["key"], c["work_id"], label=f"✅ Сдали: {c['short']}", row=i // 5, style=discord.ButtonStyle.primary))
        else:
            v.add_item(CompanyButton("done", c["key"], label=f"{c['icon']} {c['short']}", row=i // 5,
                                     style=discord.ButtonStyle.secondary if c["ready"] else discord.ButtonStyle.success))
    row = (len(items) + 4) // 5
    for act, emoji, label in (("who", "📊", "Кто что сдал"), ("info", "💡", "Награды и цены"), ("fix", "⚙️", "Поправить")):
        v.add_item(CompanyButton(act, label=label, emoji=appemoji.get(emoji, guild), style=discord.ButtonStyle.primary, row=row))
    return v


# ---------- «⚙️ Поправить» ----------
class RatingModal(discord.ui.Modal, title="Рейтинг из игры"):
    value: discord.ui.TextInput = discord.ui.TextInput(label="Сколько XP у компании сейчас", placeholder="например, 56", max_length=12)

    def __init__(self, cog, current):
        super().__init__(timeout=900)
        self.cog = cog
        self.value.default = str(current)

    async def on_submit(self, inter: discord.Interaction):
        await self.cog.fix_xp(inter, self.value.value)


class RestModal(discord.ui.Modal):
    value: discord.ui.TextInput = discord.ui.TextInput(label="Через сколько можно брать?", max_length=40,
                                                       placeholder="3 часа 20 минут, 40 минут, в 21:30 или сейчас")

    def __init__(self, cog, key):
        super().__init__(title=f"Перерыв: {co.CONTRACTS[key].name}", timeout=900)
        self.cog, self.key = cog, key

    async def on_submit(self, inter: discord.Interaction):
        await self.cog.fix_rest(inter, self.key, self.value.value)


class EarlyModal(discord.ui.Modal, title="Сдали раньше"):
    value: discord.ui.TextInput = discord.ui.TextInput(label="Сколько минут назад?", placeholder="например, 40 или 1 час 20 минут", max_length=30)

    def __init__(self, cog, num):
        super().__init__(timeout=900)
        self.cog, self.num = cog, num

    async def on_submit(self, inter: discord.Interaction):
        await self.cog.early(inter, self.num, self.value.value)


class FixView(discord.ui.View):
    def __init__(self, cog, guild):
        super().__init__(timeout=900)
        db, have = cog.bot.db, set(co.opened(cog.bot.db, guild.id))
        self.cog = cog
        xp = discord.ui.Button(label="Рейтинг из игры", emoji="✏️", style=discord.ButtonStyle.primary)
        xp.callback = self.ask_xp  # type: ignore[method-assign]
        self.add_item(xp)
        self.pick = discord.ui.Select(
            placeholder="Какие контракты открыты", min_values=1, max_values=len(co.CONTRACTS), row=1,
            options=[discord.SelectOption(label=f"{c.icon} {c.name}", value=k, description=f"Класс {c.cls}", default=k in have)
                     for k, c in co.CONTRACTS.items()])
        self.pick.callback = self.set_open  # type: ignore[method-assign]
        self.add_item(self.pick)
        self.wrong = None
        if rows := [(r, who) for r, who in co.recent(db, guild.id, 25) if r["contract"] in co.CONTRACTS]:
            people = {m.id: m for m in (guild.get_member(u) for r, who in rows for u in (r["by_id"], *who) if u) if m}
            names = short_names(people.values(), cog.bot.family(guild)["name"])
            self.wrong = discord.ui.Select(placeholder="Убрать ошибочную сдачу", row=2, options=[discord.SelectOption(
                label=f"{co.CONTRACTS[r['contract']].name}, {co.clock(r['ts'])}", value=str(r["id"]),
                description=self.about(r, who, rows[i + 1:], names)) for i, (r, who) in enumerate(rows)])
            self.wrong.callback = self.drop  # type: ignore[method-assign]
            self.add_item(self.wrong)
        now = int(time.time())
        ends = {k: co.ready_at(db, guild.id, k, now) for k in co.opened(db, guild.id)}
        self.rest = discord.ui.Select(placeholder="⏳ Перерыв (КД): через сколько можно брать", row=3, options=[discord.SelectOption(
            label=f"{co.CONTRACTS[k].icon} {co.CONTRACTS[k].name}", value=k,
            description=f"осталось {co.span(at - now)}, до {co.clock(at, at)}" if at else "можно брать") for k, at in ends.items()])
        self.rest.callback = self.ask_rest  # type: ignore[method-assign]
        self.add_item(self.rest)
        self.busy = None
        if busy := [(k, w) for k in co.opened(db, guild.id) if (w := co.work(db, guild.id, k, now))]:
            self.busy = discord.ui.Select(placeholder="Снять с работы: взяли по ошибке", row=4, options=[discord.SelectOption(
                label=f"{co.CONTRACTS[k].icon} {co.CONTRACTS[k].name}", value=f"{k}:{w['id']}", description=(f"взят в {co.clock(w['ts'])}" + (
                    f", отметил {m.display_name}" if (m := guild.get_member(w["by_id"] or 0)) else ""))[:100]) for k, w in busy])
            self.busy.callback = self.free  # type: ignore[method-assign]
            self.add_item(self.busy)

    @staticmethod
    def about(r, who, older, names):
        """Кто отметил сдачу и не слишком ли быстро она после прошлой: так видно лишние нажатия."""
        old = next((o["ts"] for o, _ in older if o["contract"] == r["contract"]), 0)
        dup = f"⚠️ через {co.span(r['ts'] - old)} после прошлой, " if r["ts"] - old < co.REST else ""
        mates = [names.get(u, "ушёл с сервера") for u in who if u != r["by_id"]]
        return (dup + f"отметил {names.get(r['by_id'], 'ушёл с сервера')}" + (f", с ним {', '.join(mates)}" if mates else ""))[:100]

    async def ask_xp(self, inter):
        if why := self.cog.refuse(inter, FIXERS):
            return await inter.response.send_message(why, ephemeral=True)
        await inter.response.send_modal(RatingModal(self.cog, co.xp(self.cog.bot.db, inter.guild.id)))

    async def ask_rest(self, inter):
        if why := self.cog.refuse(inter, FIXERS):
            return await inter.response.send_message(why, ephemeral=True)
        await inter.response.send_modal(RestModal(self.cog, self.rest.values[0]))

    async def set_open(self, inter):
        await self.cog.fix_open(inter, self.pick.values)

    async def drop(self, inter):
        await self.cog.fix_drop(inter, int(self.wrong.values[0]))

    async def free(self, inter):
        key, _, num = self.busy.values[0].partition(":")
        await self.cog.fix_work(inter, key, int(num))


class Company(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        co.ensure(bot.db)
        self.locks, self.dirty = {}, set()
        self.placing = {}  # сервер → замок: канал и панель ставим по одному
        self.later = {}    # сервер → когда снова пробовать поставить канал и панель (time.monotonic)
        self.seen = {}     # сервер → (час, контракты в перерыве): сменилось — панель пора перерисовать
        self.told = set()  # кому уже сказали, что канал создать не вышло
        self.twice = {}    # сервер → когда ещё раз проверить, что правка панели дошла
        self.first_run()   # до on_ready: каналы сборка досоздаёт уже по включённому модулю
        livepanel.register("company", self.refresh)
        self.loop.start()

    def cog_unload(self):
        self.loop.cancel()

    def first_run(self):
        """Заказ владельца: у главного сервера панель включена сразу. Один раз — выключат, больше не навязываем."""
        gid, db = self.bot.home_id, self.bot.db
        if not gid or db.gget(gid, "company:init"):
            return
        db.gset(gid, "company:init", 1)
        if db.gget(gid, "mod:company") is None:
            db.gset(gid, "mod:company", 1)
        if db.gget(gid, "company:xp") is None:
            co.set_xp(db, gid, START_XP)

    def on(self, guild):
        return guild is not None and self.bot.is_family(guild) and self.bot.feature(guild, "company:board")

    # ---------- канал и панель ----------
    async def appear(self, guild):
        """Модуль включили — канал и панель появляются сразу, а не через полчаса."""
        self.later.pop(guild.id, None)
        await self.place(guild)

    async def place(self, guild):
        """Канала или панели нет — поставить. Удалили канал руками — не навязываем."""
        if not self.on(guild) or time.monotonic() < self.later.get(guild.id, float("-inf")):
            return
        setup = self.bot.get_cog("ServerSetup")
        if setup and guild.id in setup.building:
            return  # сервер как раз собирают — сборка поставит сама
        async with self.placing.setdefault(guild.id, asyncio.Lock()):
            self.later[guild.id] = time.monotonic() + RETRY
            if not self.bot.ch(guild, "company"):
                await self.make_channel(guild)
        await self.post_panels(guild, False)

    async def make_channel(self, guild):
        """Обычным путём (раздел «В игре»). Не вышло: у семьи свои категории — ставим рядом с её каналами; у бота не все права —
        просим только те, что у него есть (за лишнее Discord отклоняет весь канал)."""
        from cogs.server_setup import build_overwrites, ensure_new_channels, family_roles, find_category
        db = self.bot.db
        if db.gget(guild, "auto:company") or layout.chan_off(db, guild, "company") or not db.gget(guild, "role:leader"):
            return  # уже создавали, а его удалили руками — или сервер ещё не собирали
        await ensure_new_channels(self.bot, guild)
        if self.bot.ch(guild, "company"):
            return
        near = next((c for c in (self.bot.ch(guild, k) for k in ("jobs", "game", "garage", "gather", "chat")) if c), None)
        home = next(c for c in config.STRUCTURE if any(key == "company" for _, key, *_ in c["channels"]))
        mine, ow = guild.me.guild_permissions, {}
        if not mine.administrator:
            mine.update(manage_roles=False)  # право на права канала Discord даёт раздавать только администратору
        mine = mine.value
        for target, over in build_overwrites(guild, family_roles(self.bot, guild), config.FAMILY_RANKS, config.LEAD).items():
            allow, deny = over.pair()
            ow[target] = discord.PermissionOverwrite.from_pair(discord.Permissions(allow.value & mine), discord.Permissions(deny.value & mine))
        try:
            c = await guild.create_text_channel(NAME, category=find_category(self.bot, guild, home) or getattr(near, "category", None), overwrites=ow,
                                                topic="Контракты компании: взяли контракт — нажми его кнопку под картинкой, сдали — ещё раз", reason="Компания семьи")
        except livepanel.NET as e:
            log.warning("Компания «%s»: канал не создан — %s", guild.name, str(e)[:150])
            if guild.id not in self.told:  # один раз: дальше пробуем молча
                self.told.add(guild.id)
                why = "нет права «Управлять каналами»" if isinstance(e, discord.Forbidden) else "на сервере предел каналов" \
                    if getattr(e, "code", 0) == 30013 else "Discord отказал"
                await self.bot.log(guild, f"🏢 Канал «{NAME}» создать не вышло: {why}. Поправьте, и я поставлю его сам.")
            return
        db.gset(guild, "ch:company", c.id)
        db.gset(guild, "auto:company", 1)

    async def post_panels(self, guild, repost):
        if not self.on(guild) or not self.bot.ch(guild, "company"):
            return
        async with self.placing.setdefault(guild.id, asyncio.Lock()):
            await self.bot.panel_once(guild, "company", "company", repost, functools.partial(self.panel, guild), version=PANEL_VERSION)
        livepanel.touch(self.bot, guild, "company", delay=SOON)  # панель стояла и раньше — догонит; новую второй раз не правим

    async def panel(self, guild, edit=False):
        st = co.state(self.bot.db, guild.id)
        people = [m for m in (guild.get_member(uid) for uid, _ in st["top"]) if m]
        data = picture_data(st, short_names(people, self.bot.family(guild)["name"]))
        return await livepanel.build(self.bot, guild, "company", "company", panelart.company, data,
                                     lambda pic: board_embed(self.bot, guild, st, pic), board_view(guild, st["contracts"]), edit)

    async def refresh(self, guild):
        """Правим панель по одному разу; нажали, пока правим, — ещё один проход. Оповещение в общем чате — о том же, правим и его."""
        if call := self.bot.get_cog("CompanyCall"):
            self.bot.spawn(call.redraw(guild), name="company-call")
        if not self.on(guild):
            return
        self.dirty.add(guild.id)
        lock = self.locks.setdefault(guild.id, asyncio.Lock())
        if lock.locked():
            return
        async with lock:
            while guild.id in self.dirty:
                self.dirty.discard(guild.id)
                if not await livepanel.update(self.bot, guild, "company", "company", functools.partial(self.panel, guild)):
                    self.bot.db.gdel(guild, "panel:company")  # панель удалили руками — поставим заново
                    await self.post_panels(guild, False)

    def changed(self, guild, now=None):
        """Пора ли перерисовать: у контракта кончился (или начался) перерыв, вышли сутки работы; раз в час — «сегодня», цены и состав."""
        now = int(now or time.time())
        db, have = self.bot.db, co.opened(self.bot.db, guild.id)
        mark = (now // 3600, tuple(k for k in have if co.ready_at(db, guild.id, k, now)), tuple(k for k in have if co.work(db, guild.id, k, now)))
        old, self.seen[guild.id] = self.seen.get(guild.id), mark
        return old != mark

    @tasks.loop(minutes=1)
    @guarded
    async def loop(self):
        self.first_run()  # главный сервер мог стать известен уже после запуска
        for g in list(self.bot.home_guilds):
            try:
                if not self.on(g):
                    continue
                if not self.bot.ch(g, "company") or not self.bot.db.gget(g, "panel:company"):
                    await self.place(g)
                elif self.changed(g):
                    self.twice[g.id] = time.monotonic() + 150
                    livepanel.touch(self.bot, g, "company", delay=SOON)
                elif g.id in self.twice and time.monotonic() >= self.twice[g.id]:
                    del self.twice[g.id]  # правка могла не дойти (сбой Discord): дошла — вторая ничего не отправит
                    livepanel.touch(self.bot, g, "company", delay=SOON)
            except Exception:  # noqa: BLE001 — одна семья не должна мешать остальным
                log.exception("Компания «%s»: сбой обновления", g.name)

    @loop.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()
        await asyncio.sleep(60)  # пусть сборка сервера досоздаст канал

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload):
        """Панель удалили — ставим заново сразу: без неё отметить контракт можно только словами."""
        g = self.bot.get_guild(payload.guild_id or 0)
        if g and self.on(g) and str(self.bot.db.gget(g, "panel:company") or "") == str(payload.message_id):
            livepanel.forget(g, "company")
            livepanel.touch(self.bot, g, "company", delay=SOON)

    # ---------- кнопки ----------
    def refuse(self, inter, keys=None):
        """Почему нажатие сейчас не сработает (проверяем каждый раз: окно могло провисеть) — или None."""
        if not self.on(inter.guild):
            return OFF
        if keys:
            return None if self.bot.has(inter.user, keys) else "⛔ Поправлять может руководство и старший состав."
        return None if self.bot.in_family(inter.user) else "🏢 Контракты компании отмечает только семья. Вступишь — сможешь и ты."

    async def pressed(self, inter, act, key, num):
        if why := self.refuse(inter, FIXERS if act == "fix" else None):
            return await inter.response.send_message(why, ephemeral=True)
        g = inter.guild
        if act in ("again", "againm"):
            await inter.response.send_message("🏢 " + co.ONCE, ephemeral=True)
        elif act in ("done", "sold", "take", "swap", "mate", "past"):
            await self.mark(inter, act, key, num)
        elif act == "untake":
            await self.untake(inter, key, num)
        elif act == "undo":
            await self.undo(inter, num)
        elif act == "early":
            if why := self.not_early(g, num, inter.user.id):
                return await inter.response.send_message(why, ephemeral=True)
            await inter.response.send_modal(EarlyModal(self, num))
        elif act.startswith("ago"):
            await self.early(inter, num, act[3:])
        elif act == "fix":
            await inter.response.send_message(self.fix_text(g), view=FixView(self, g), ephemeral=True)
        else:
            await inter.response.send_message(embed=(history_embed if act == "who" else info_embed)(self.bot, g), ephemeral=True)

    async def mark(self, inter, act, key, num):
        """Кнопка контракта. Засчитываем сдачу, только когда человек прямо сказал «сдали» и видел то, что есть сейчас; в перерыв он
        лишь добавляется в участники, а в последний час перерыва спрашиваем: мог открыться и следующий контракт. Состояние читаем и меняем без await: нажали разом — одно взятие и одна сдача."""
        g, db, uid, now = inter.guild, self.bot.db, inter.user.id, int(time.time())
        if key not in co.opened(db, g.id):
            livepanel.touch(self.bot, g, "company", delay=SOON)
            return await self.answer(inter, "Этот контракт сейчас не открыт, панель уже обновляется.")
        end, did = co.rest(db, g.id, key)
        w, last = co.work(db, g.id, key, now), co.last(db, g.id, key)
        fresh = num == (last["id"] if last else 0)  # окно «Что отметить?» открыли уже после последней сдачи
        if end > now:  # did == 0 — сдачу перед этим перерывом никто не отметил: серая кнопка её не создаёт, спросим
            sure = act == "sold" or act == "past" and (fresh or bool(did)) or act == "mate" and fresh and bool(did) \
                or act == "done" and bool(did) and end - now > co.TRUST
        else:
            sure = bool(w and w["id"] == num) if act == "sold" else act == "past" and fresh
        if act in ("take", "swap"):
            if end > now and not fresh:  # кнопка старая: с тех пор контракт уже сдали, и это уже другой перерыв
                livepanel.touch(self.bot, g, "company", delay=SOON)
                return await self.answer(inter, f"Кнопка устарела: «{co.CONTRACTS[key].name}» с тех пор уже сдали. Снова можно брать {co.about(end)}.")
            res = co.take(db, g.id, key, uid, now, sure=True)
            if act == "swap" and fresh and len(co.mates(db, num)) > 1:
                co.undo(db, g.id, num, uid)
            livepanel.touch(self.bot, g, "company", delay=SOON)
            v = discord.ui.View(timeout=None)
            if res["by"] == uid:
                v.add_item(CompanyButton("untake", key, res["id"], label="Ошибся, не брали", emoji="↩️"))
            return await self.answer(inter, co.take_text(res, key, who=f"<@{res['by']}>" if res["by"] else None), v)
        if not sure:
            return await self.ask(inter, key, end if end > now else 0, did, w, last)
        res = co.done(db, g.id, key, uid, now)
        livepanel.touch(self.bot, g, "company", delay=SOON)
        v = discord.ui.View(timeout=None)
        text = co.done_text(res, key)
        if res["what"] == "new":
            text += "\nСдали раньше, чем нажал кнопку? Отметь, когда: от этого зависит перерыв."
            for ago in AGO:
                v.add_item(CompanyButton(f"ago{ago}", num=res["id"], label="Час назад" if ago == 60 else f"{ago} мин назад"))
            v.add_item(CompanyButton("early", num=res["id"], label="Другое…", emoji="⏱️"))
        else:
            if res["ready"]:
                v.add_item(CompanyButton("swap" if res["what"] == "mate" else "take", key, res["id"], label=co.OPENED, emoji="▶️"))
            if co.owner(db, res["id"]) == uid:
                v.add_item(CompanyButton("early", num=res["id"], label="Сдали раньше", emoji="⏱️"))
        v.add_item(CompanyButton("undo", num=res["id"], label="Ошибся", emoji="↩️"))
        await self.answer(inter, text, v)

    async def ask(self, inter, key, ready, did, w, last):
        """Что с контрактом — спрашиваем только нажавшего. Сам вопрос ничего не меняет."""
        c, saw, v = co.CONTRACTS[key], last["id"] if last else 0, discord.ui.View(timeout=None)
        livepanel.touch(self.bot, inter.guild, "company", delay=SOON)  # спросили из-за устаревшей кнопки — панель догонит
        if ready and did:
            text = f"⏳ «{c.name}»: по нашему счёту снова можно брать {co.about(ready)}, <t:{ready}:R>. Что отметить?"
            v.add_item(CompanyButton("take", key, saw, label=co.OPENED, emoji="▶️", style=discord.ButtonStyle.primary))
            v.add_item(CompanyButton("mate", key, saw, label="Участвовал в прошлой сдаче", emoji="🤝"))
        elif ready:
            text = f"⏳ «{c.name}» на перерыве, снова можно брать {co.about(ready)}: время поставило руководство, а сдачу никто не отметил. Сдавали вы?"
            v.add_item(CompanyButton("take", key, saw, label=co.OPENED, emoji="▶️"))
            v.add_item(CompanyButton("past", key, saw, label=f"Да, сдали, +{co.XP} XP", emoji="✅", style=discord.ButtonStyle.success))
        elif w:
            text = f"🔵 «{c.name}» в работе до <t:{w['ts'] + co.WORK}:t>" + (f", взял <@{w['by_id']}>" if w["by_id"] else "") + ". Уже сдали?"
            v.add_item(CompanyButton("sold", key, w["id"], label=f"Сдали, +{co.XP} XP", emoji="✅", style=discord.ButtonStyle.success))
            if w["by_id"] == inter.user.id:
                v.add_item(CompanyButton("untake", key, w["id"], label="Ошибся, не брали", emoji="↩️"))
        else:
            text = f"{c.icon} **{c.name}** — {c.goal}. Что отметить?"
            v.add_item(CompanyButton("take", key, saw, label="Взяли, выполняем", emoji="▶️", style=discord.ButtonStyle.primary))
            v.add_item(CompanyButton("past", key, saw, label=f"Уже сдали, +{co.XP} XP", emoji="✅", style=discord.ButtonStyle.success))
        await self.answer(inter, text, v)

    async def answer(self, inter, text, view=None):
        """Нажали на панели — ответ только нажавшему; нажали в самом ответе — меняем его, чтобы старые кнопки не висели."""
        if inter.message is not None and inter.message.flags.ephemeral:
            await inter.response.edit_message(content=text, view=view)
        else:
            await inter.response.send_message(text, ephemeral=True, **({"view": view} if view is not None else {}))

    async def untake(self, inter, key, num):
        """Взявший отметил по ошибке: снимаем с работы только его взятие."""
        if key not in co.CONTRACTS or not co.untake(self.bot.db, inter.guild.id, key, num, inter.user.id):
            return await self.answer(inter, "Этой отметки уже нет: контракт сдали или сняли с работы.")
        livepanel.touch(self.bot, inter.guild, "company", delay=SOON)
        await self.answer(inter, f"↩️ «{co.CONTRACTS[key].name}» больше не в работе, {self.again(inter.guild, key)}. XP не менялся.")

    def again(self, g, key):
        """Что с контрактом после того, как его сняли с работы: взяли раньше срока — вернулся прежний перерыв."""
        ready = co.ready_at(self.bot.db, g.id, key)
        return f"вернулся прежний перерыв: снова можно брать {co.about(ready)}" if ready else "снова можно брать"

    async def undo(self, inter, num):
        g, db = inter.guild, self.bot.db
        was = co.xp(db, g.id)
        key = co.undo(db, g.id, num, inter.user.id)
        if not key:
            return await inter.response.edit_message(content="Этой отметки уже нет.", view=None)
        livepanel.touch(self.bot, g, "company", delay=SOON)
        xp, ready, w, v = co.xp(db, g.id), co.ready_at(db, g.id, key), co.work(db, g.id, key), None
        if co.mates(db, num):
            rest = "Сам контракт засчитан: его отметили и другие."
        elif w:
            if w["by_id"] == inter.user.id:
                v = discord.ui.View(timeout=None)
                v.add_item(CompanyButton("untake", key, w["id"], label="И не брали", emoji="↩️"))
            rest = "Контракт снова в работе." + (f" XP: {money(was)} → {money(xp)}." if xp != was else "")
        else:
            left = "Прошлая сдача осталась" if co.last(db, g.id, key) else "Перерыв поставило руководство"
            rest = (f"{left}, снова можно брать {co.about(ready)}." if ready else "Контракт снова можно брать.") \
                + (f" XP: {money(was)} → {money(xp)}." if xp != was else " XP не изменился: его вписало руководство.")
        await inter.response.edit_message(content=f"↩️ Убрал твою отметку: «{co.CONTRACTS[key].name}». {rest}", view=v)

    def not_early(self, g, num, uid):
        """Почему этому человеку не сдвинуть время сдачи — или None."""
        db = self.bot.db
        r = db.one("SELECT contract FROM company_done WHERE id=? AND guild_id=?", num, g.id)
        if not r or uid not in co.mates(db, num):
            return "Этой отметки уже нет."
        if uid != co.owner(db, num):
            return "Время сдачи меняет тот, кто отметил её первым: перерыв общий на всю семью. Не согласны — скажите старшему составу."
        if co.last(db, g.id, r["contract"])["id"] != num:
            return "После этого контракт сдали ещё раз — время прошлой сдачи уже ни на что не влияет."
        return None

    async def early(self, inter, num, raw):
        """«Сдали раньше»: человек говорит, сколько минут назад, — двигаем свою сдачу от времени отметки. Второй раз то же окно ничего не добавит."""
        g, db, now = inter.guild, self.bot.db, int(time.time())
        text, sec = "".join(str(raw).split()), parse_span(str(raw).lower().replace("назад", ""))
        ago = int(text) if text.isascii() and text.isdigit() else None if sec is None else round(sec / 60)
        why = self.refuse(inter) or self.not_early(g, num, inter.user.id)
        if not why and (ago is None or not 1 <= ago <= co.EARLIER):
            why = f"❌ Нужно число минут от 1 до {co.EARLIER}: например, «40» или «1 час 20 минут». Ничего не поменял."
        if why:
            return await inter.response.send_message(why, ephemeral=True)
        row = db.one("SELECT * FROM company_done WHERE id=? AND guild_id=?", num, g.id)
        key, was = row["contract"], co.xp(db, g.id)
        move = round(ago - (now - row["ts"]) / 60)
        if move < 1:
            return await inter.response.send_message(f"Сдача и так записана в <t:{row['ts']}:t>, это не позже. Ничего не поменял.", ephemeral=True)
        if why := co.shift(db, g.id, num, inter.user.id, move):
            return await inter.response.send_message(
                "❌ Так рано не выходит: в это время была прошлая сдача этого контракта. Ничего не поменял, выбери время поменьше." if why == "before" else
                "Сдвинуть эту сдачу уже нельзя. Перерыв неверный — его поправят совет и старший состав.", ephemeral=True)
        livepanel.touch(self.bot, g, "company", delay=SOON)
        ready, xp = co.ready_at(db, g.id, key, now), co.xp(db, g.id)
        text = f"⏱ «{co.CONTRACTS[key].name}»: записал, что сдали в <t:{row['ts'] - move * 60}:t>. " \
            + (f"Снова можно брать {co.about(ready)}." if ready else "Перерыв уже прошёл, контракт можно брать.")
        if co.own_rest(db, g.id, key):
            text += " Конец перерыва ставило руководство, его не трогаю."
        if xp != was:
            text += f" XP: {money(was)} → {money(xp)}: эта сдача уже была в числе, которое руководство вписало из игры."
        log.info("Компания «%s»: сдача %s — на %s мин раньше (%s)", g.name, num, move, inter.user)
        v = discord.ui.View(timeout=None)  # время выбрано: быстрые кнопки больше не нужны
        v.add_item(CompanyButton("undo", num=num, label="Ошибся", emoji="↩️"))
        await inter.response.edit_message(content=text, view=v)

    # ---------- поправить ----------
    def fix_text(self, g, note=""):
        db = self.bot.db
        value = co.xp(db, g.id)
        cls, _, need = co.rank(value)
        text = (f"{note}\n\n" if note else "") + f"**⚙️ Поправить**\nСейчас по нашему счёту: класс **{cls}**, **{money(value)}**" \
            + (f" из {money(need)}" if need else "") + " XP. В игре другое число — впиши его кнопкой «Рейтинг из игры». " \
            "Лишняя сдача — убери её в списке «Убрать ошибочную сдачу», XP пересчитается. " \
            "Забыли нажать кнопку вовремя — выбери контракт в списке «Перерыв» и впиши, через сколько его можно брать."
        if can := co.licences(db, g.id):
            text += "\nПо классу уже можно купить лицензии: " + ", ".join(
                f"{co.CONTRACTS[k].name} ({money(cost)} ₽)" if cost else f"{co.CONTRACTS[k].name} (бесплатно)" for k, cost in can) \
                + ". Купили — отметь контракт в списке открытых."
        return text

    async def fixed(self, inter, note, journal=None):
        """Показать, что поправили, обновить панель и записать в журнал."""
        g = inter.guild
        if journal:
            livepanel.touch(self.bot, g, "company", delay=SOON)
        await inter.response.edit_message(content=self.fix_text(g, note), view=FixView(self, g))
        if journal:
            log.info("Компания «%s»: %s (%s)", g.name, journal, inter.user)
            await self.bot.log(g, f"🏢 Компания: {journal} — {inter.user.mention}")

    async def fix_xp(self, inter, raw):
        if why := self.refuse(inter, FIXERS):
            return await inter.response.send_message(why, ephemeral=True)
        text = "".join(str(raw).split())
        if not (text.isascii() and text.isdigit()) or int(text) > 1_000_000:
            return await self.fixed(inter, "❌ Нужно целое число от 0 до 1 000 000 — столько XP показывает игра.")
        db, gid = self.bot.db, inter.guild.id
        old = co.xp(db, gid)
        co.set_xp(db, gid, int(text))
        await self.fixed(inter, f"✅ Записал: {money(text)} XP. Дальше считаю от этого числа.", f"рейтинг {money(old)} → {money(text)} XP")

    async def fix_open(self, inter, keys):
        if why := self.refuse(inter, FIXERS):
            return await inter.response.send_message(why, ephemeral=True)
        co.set_opened(self.bot.db, inter.guild.id, keys)
        names = ", ".join(co.CONTRACTS[k].name for k in co.opened(self.bot.db, inter.guild.id))
        await self.fixed(inter, f"✅ Открытые контракты: {names}.", f"открытые контракты: {names}")

    async def fix_rest(self, inter, key, raw):
        if why := self.refuse(inter, FIXERS):
            return await inter.response.send_message(why, ephemeral=True)
        db, gid, now = self.bot.db, inter.guild.id, int(time.time())
        if key not in co.opened(db, gid):
            return await self.fixed(inter, "Этот контракт сейчас не открыт.")
        sec = parse_left(raw)
        if sec is None:
            return await self.fixed(inter, f"❌ Не понял, через сколько. {HOW} Ничего не поменял.")
        if sec > co.REST_MAX:
            return await self.fixed(inter, f"❌ {FAR} Ничего не поменял.")
        old = co.ready_at(db, gid, key, now)
        co.set_rest(db, gid, key, now + sec, now)
        await self.fixed(inter, co.rest_text(key, now + sec, now), co.rest_note(key, old, co.ready_at(db, gid, key, now)))

    async def fix_work(self, inter, key, num):
        if why := self.refuse(inter, FIXERS):
            return await inter.response.send_message(why, ephemeral=True)
        db, gid = self.bot.db, inter.guild.id
        row = co.work(db, gid, key)
        if not row or not co.untake(db, gid, key, num):
            return await self.fixed(inter, "Этот контракт уже не в работе.")
        name = co.CONTRACTS[key].name
        await self.fixed(inter, f"↩️ «{name}» снят с работы, {self.again(inter.guild, key)}.",
                         f"«{name}» снят с работы" + (f" (взял <@{row['by_id']}>)" if row["by_id"] else ""))

    async def fix_drop(self, inter, num):
        if why := self.refuse(inter, FIXERS):
            return await inter.response.send_message(why, ephemeral=True)
        db, gid = self.bot.db, inter.guild.id
        row, who = db.one("SELECT * FROM company_done WHERE id=? AND guild_id=?", num, gid), co.mates(db, num)
        if not row or not co.drop(db, gid, num):
            return await self.fixed(inter, "Этой сдачи уже нет.")
        what = f"«{co.CONTRACTS[row['contract']].name}» от {co.clock(row['ts'])}"
        await self.fixed(inter, f"🗑 Убрал сдачу {what}.", f"убрана сдача {what}" + (f" (отмечали: {crowd(who)})" if who else ""))


async def setup(bot):
    bot.add_dynamic_items(CompanyButton)
    await bot.add_cog(Company(bot))
