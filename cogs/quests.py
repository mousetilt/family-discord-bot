# -*- coding: utf-8 -*-
"""База данных семьи (core/quest): канал «🗄・база-данных» с панелью, «Данные члена семьи» по шагам, поиск, зачёт заданий.
В канале — ТОЛЬКО панель: данные людей туда не выкладываем, их видит тот, кто вводит или ищет (ephemeral).
Картинки — core/panelart (quest · person · who) через core/livepanel; выключены или не нарисовались — тот же ответ текстом.
Без данных новичка не повысить (quest.rank_block). Карточки видит вся семья, вопросы с пометкой «только руководству» — нет: что можно
видеть, решает один `seen()`. STAFF могут заполнить за другого: ему — ЛС, в кадровый журнал — кто за кого, без самих данных.
Окна, кнопки и списки — по постоянному custom_id с ID сервера: работают после перезапуска бота и из ЛС."""
import asyncio
import datetime as dt
import logging
import re
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.applications import modal_values
from core import config, livepanel, panelart, quest
from core.botcore import guarded
from core.parse import MSK

log = logging.getLogger("family-bot.quests")
VERSION = 4
OLD_NAME, NAME = "📝・анкета-новичка", "🗄・база-данных"  # как назывался канал до 2026.12.14
STAFF = quest.STAFF  # засчитывают задания, видят скрытые ответы и заполняют за других
TELL_MAX, TELL_GAP = 3, 3 * 86400         # напоминаний человеку и пауза между ними
NOTE_GAP, AGAIN = 1800, 86400             # «за тебя заполнили» — раз в полчаса · «Выполнил» без ответа кадров — напомнить через сутки
FORM = "questf:"                          # questf:<gid>:<шаг>[:<за кого>]


def btn(label, cid, style=discord.ButtonStyle.secondary, emoji=None, row=None):
    return discord.ui.Button(label=label[:80], custom_id=cid, style=style, emoji=emoji, row=row)


def call(m):
    """Имя для списков на картинке — без номера: «Никита Ульянов [137700]» → «Никита Ульянов»."""
    return re.sub(r"^\W*\d+\W+|[\s\[(|#№]*\d+\W*$", "", m.display_name) or m.display_name


class QuestButton(discord.ui.DynamicItem[discord.ui.Button],
                  template=r"quest:(?P<a>fill|other|mine|who|find|do):(?P<g>\d+)(?::(?P<x>\w+))?(?::(?P<u>\d+))?"):
    """quest:<что>:<сервер>[:<шаг или задание>[:<за кого>]]"""
    LOOK = {"fill": ("Заполнить свои данные", "📝", discord.ButtonStyle.success), "mine": ("Мои данные", "👤", None),
            "other": ("Заполнить за другого", "✍️", None), "find": ("Найти человека", "🔎", discord.ButtonStyle.primary),
            "who": ("Кто заполнил", "👥", None), "do": ("Выполнил", "✅", discord.ButtonStyle.primary)}

    def __init__(self, a, gid, x="", label=None, uid=None, row=None):
        text, emoji, style = self.LOOK[a]
        tail = f":{x or 0}:{uid}" if uid else f":{x}" if x else ""
        super().__init__(btn(label or text, f"quest:{a}:{gid}{tail}", style or discord.ButtonStyle.secondary, emoji, row))
        self.a, self.gid, self.x, self.uid = a, int(gid), x or "", int(uid) if uid else None

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["a"], match["g"], match["x"], uid=match["u"])

    async def callback(self, inter: discord.Interaction):
        cog = inter.client.get_cog("Quests")
        if cog:
            await cog.press(inter, self.a, self.gid, self.x, self.uid)


class QuestPick(discord.ui.DynamicItem[discord.ui.UserSelect], template=r"questp:(?P<a>find|other):(?P<g>\d+)"):
    """Список людей: чьи данные показать (find) или за кого заполнить (other)."""

    def __init__(self, a, gid):
        super().__init__(discord.ui.UserSelect(placeholder="Начни вводить ник…", custom_id=f"questp:{a}:{gid}"))
        self.a, self.gid = a, int(gid)

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["a"], match["g"])

    async def callback(self, inter: discord.Interaction):
        cog = inter.client.get_cog("Quests")
        if cog and self.item.values:
            await cog.picked(inter, self.a, self.gid, self.item.values[0].id)


class QuestJudge(discord.ui.DynamicItem[discord.ui.Button], template=r"questj:(?P<a>ok|no):(?P<u>\d+):(?P<t>\w+)"):
    def __init__(self, a, uid, task):
        super().__init__(btn(*(("Засчитать", f"questj:ok:{uid}:{task}", discord.ButtonStyle.success, "✅") if a == "ok" else
                               ("Не засчитать", f"questj:no:{uid}:{task}", discord.ButtonStyle.danger, "❌"))))
        self.a, self.uid, self.task = a, int(uid), task

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["a"], match["u"], match["t"])

    async def callback(self, inter: discord.Interaction):
        cog = inter.client.get_cog("Quests")
        if cog:
            await cog.judge(inter, self.a == "ok", self.uid, self.task)


class StepModal(discord.ui.Modal):
    """Окно вопросов; m — за кого заполняют (None — за себя). За другого пишут, что знают: обязательных полей нет."""

    def __init__(self, gid, step, total, items, have, m=None):
        head = f"{call(m)[:25]} · шаг {step + 1} из {total}" if m else f"Данные члена семьи · шаг {step + 1} из {total}"
        super().__init__(title=head[:45], timeout=6 * 3600, custom_id=f"{FORM}{gid}:{step}" + (f":{m.id}" if m else ""))
        for t in items:
            old = have.get(t["id"])
            self.add_item(discord.ui.TextInput(
                label=t["q"][:45], placeholder=(t["hint"] or (t["q"] if len(t["q"]) > 45 else ""))[:100] or None,
                required=t["need"] and m is None, default=(old["value"][:quest.limit(t)] or None) if old else None, custom_id=f"t:{t['id']}",
                style=discord.TextStyle.paragraph if t["kind"] == "long" else discord.TextStyle.short, max_length=quest.limit(t)))

    async def on_submit(self, inter):
        pass  # ответ даёт Quests.on_interaction — окно переживает перезапуск бота


class Quests(commands.Cog):
    data = app_commands.Group(name="данные", description="База данных: игровые данные членов семьи", guild_only=True)

    def __init__(self, bot):
        self.bot = bot
        quest.ensure(bot.db)
        self.locks, self.notes = {}, {}
        livepanel.register("quest", self.refresh)
        self.loop.start()

    def cog_unload(self):
        self.loop.cancel()

    def on(self, g):
        return g is not None and self.bot.is_family(g) and self.bot.feature(g, "hr:quest")

    def newbies(self, g):
        r = self.bot.role(g, "newbie")
        return [m for m in r.members if not m.bot] if r else []

    def people(self, g):
        """Кому заполнять: вся семья или только новички (сайт → «Набор»)."""
        return [m for m in self.bot.family_members(g) if not m.bot] if quest.for_all(self.bot.db, g.id) else self.newbies(g)

    def split(self, g):
        """Кому заполнять → ([заполнили], [(кто, сколько осталось)], [в отпуске]). В отпуске — только не заполнившие: их не ждём и не зовём."""
        db, away = self.bot.db, quest.away(self.bot, g)
        items, yes, no, vac = quest.tasks(db, g.id), [], [], []
        for m in sorted(self.people(g), key=lambda m: m.display_name.lower()):
            left = len(quest.missing(db, g.id, m.id, items))
            if not left:
                yes.append(m)
            elif m.id in away:
                vac.append(m)
            else:
                no.append((m, left))
        return yes, no, vac

    def view(self, g, *acts):
        v = discord.ui.View(timeout=None)
        for a in acts:
            v.add_item(QuestButton(a, g.id))
        return v

    # ---------- панель ----------
    def panel_view(self, g):
        v = discord.ui.View(timeout=None)
        for row, acts in enumerate((("fill", "other"), ("find", "mine", "who"))):
            for a in acts:
                v.add_item(QuestButton(a, g.id, row=row))
        return v

    def board(self, g, parts):
        """Данные картинки на панели: счёт, имена и время изменений. Самих ответов здесь нет — канал видит вся семья."""
        yes, no, vac = parts
        people = {m.id: m for m in self.bot.family_members(g)}
        fresh = [(call(people[uid]), dt.datetime.fromtimestamp(ts, MSK).strftime("%d.%m %H:%M"))
                 for uid, ts in quest.fresh(self.bot.db, g.id) if uid in people]
        return {"done": len(yes), "total": len(yes) + len(no), "vacation": len(vac), "left": [call(m) for m, _ in no], "fresh": fresh[:3]}

    def mark(self, g, parts, data):
        """По чему видно, что панель изменилась: данные картинки, весь текст (вопросы, вступление) и тумблер картинок."""
        return {**data, "text": self.panel(g, parts).to_dict(), "boards": self.pics(g), "style": livepanel.style(self.bot, g, "quest")}

    def pics(self, g):
        """Рисовать ли на панели: картинки включены и боту можно прикладывать файлы в этом канале."""
        c = self.bot.ch(g, "quest")
        return livepanel.on(self.bot, g) and (c is None or bool(c.permissions_for(g.me).attach_files))

    async def face(self, g, parts, data, edit=False):
        """Панель целиком: картинка и короткий текст под ней; без картинки — подробный текст."""
        jpg = await livepanel.picture(self.bot, g, panelart.quest, data, "quest") if self.pics(g) else None
        return livepanel.attach({"embed": self.panel(g, parts, jpg is not None)}, jpg, "database.jpg", edit)

    async def post_panels(self, guild, repost):
        if not self.on(guild) or not self.bot.ch(guild, "quest"):
            return

        async def make():
            parts = self.split(guild)
            data = self.board(guild, parts)
            livepanel.same(guild, "quest", self.mark(guild, parts, data))  # только что выложенную сразу не правим
            return {**await self.face(guild, parts, data), "view": self.panel_view(guild)}
        await self.bot.panel_once(guild, "quest", "quest", repost, make, version=VERSION)

    def panel(self, g, parts=None, drawn=False):
        """Текст панели. drawn — над ним картинка: только что делать и какие кнопки, без цифр и списков."""
        items = quest.tasks(self.bot.db, g.id)
        e = self.bot.embed("🗄 База данных семьи", quest.intro(self.bot.db, g.id), config.GOLD, g)
        for need, title in ((True, "Обязательно"), (False, "По желанию")):
            rows = [("" if drawn else "🎯 " if t["kind"] == "task" else "✏️ ") + t["q"] + ("" if t["open"] else " 🔒") for t in items if t["need"] is need]
            if rows:
                e.add_field(name=title, value=(", " if drawn else "\n").join(rows)[:1000], inline=False)
        lock = " Пункты с 🔒 видит только руководство." if any(not t["open"] for t in items) else ""
        e.add_field(name="Как это работает", inline=False, value=(
            "📝 **Заполнить свои данные** — вопросы по шагам, ответы сохраняются после каждого. Пиши данные своего персонажа из игры.\n"
            f"🔎 **Найти человека** — данные любого из семьи, увидишь их только ты.{lock}\n"
            "✍️ **Заполнить за другого** — для кадров, наставников, старшего состава и руководства."))
        if drawn:
            return e
        yes, no, vac = parts or self.split(g)
        ok, n = len(yes), len(yes) + len(no)
        if n:
            e.add_field(name=f"Заполнили: {ok} из {n}", value="`" + "▰" * round(12 * ok / n) + "▱" * (12 - round(12 * ok / n)) + "`"
                        + (f" · в отпуске: {len(vac)}" if vac else ""), inline=False)
        if no:
            names = ", ".join(m.mention for m, _ in no)
            if len(names) > 1000:
                names = names[:980].rsplit(",", 1)[0] + "…"
            e.add_field(name=f"⏳ Ещё не заполнили ({len(no)})", value=names, inline=False)
        return e

    async def refresh(self, g):
        """Обновить счётчики, имена и картинку на панели. Те же данные второй раз не рисуем и не шлём."""
        async with self.locks.setdefault(g.id, asyncio.Lock()):
            c, mid = self.bot.ch(g, "quest"), self.bot.db.gget(g, "panel:quest")
            if not c or not mid or not self.on(g):
                return
            parts = self.split(g)
            data = self.board(g, parts)
            if livepanel.same(g, "quest", self.mark(g, parts, data)):
                return
            try:
                await c.get_partial_message(int(mid)).edit(**await self.face(g, parts, data, edit=True))
            except discord.NotFound:
                self.bot.db.gdel(g, "panel:quest")
                await self.post_panels(g, False)
            except discord.HTTPException as e:
                livepanel.forget(g, "quest")  # правка не дошла — в следующий раз попробуем снова
                log.warning("База данных: панель не обновил — %s", str(e)[:120])

    async def changed(self, g):
        """Данные изменились: с картинками частые правки склеиваются в одну, без них панель правится сразу."""
        if livepanel.on(self.bot, g):
            livepanel.touch(self.bot, g, "quest")
        else:
            await self.refresh(g)

    # ---------- кнопки ----------
    async def press(self, inter, a, gid, x, uid=None):
        g = self.bot.get_guild(gid)
        m = g.get_member(inter.user.id) if g else None
        if not self.on(g) or m is None:
            return await inter.response.send_message("База данных сейчас выключена.", ephemeral=True)
        if not self.bot.in_family(m):
            return await inter.response.send_message("База данных — только для семьи. Сначала подай заявку.", ephemeral=True)
        if a == "fill":
            return await self.window(inter, g, m, int(x) if x.isdigit() else 0, uid)
        if a == "do":
            return await self.claim(inter, g, m, x)
        if a == "other" and (uid or not self.bot.has(m, STAFF)):
            return await self.fill_for(inter, g, m, uid)
        if a in ("find", "other"):
            return await inter.response.send_message("🔎 Чьи данные показать?" if a == "find" else "✍️ За кого заполнить? Человеку придёт сообщение, "
                                                     "что данные внёс ты.", view=self.pick_view(a, g), ephemeral=True)
        await inter.response.defer(ephemeral=True, thinking=True)  # дальше — аватарки и рисование, за 3 секунды можно не успеть
        kw = await self.who(g, m) if a == "who" else await self.mine(g, m)
        await inter.followup.send(ephemeral=True, **kw)

    def pick_view(self, a, g, me=None, m=None):
        """Список людей; под найденным человеком у STAFF ещё и «Заполнить за него»."""
        v = discord.ui.View(timeout=None)
        v.add_item(QuestPick(a, g.id))
        if m is not None and m.id != me.id and self.bot.has(me, STAFF):
            v.add_item(QuestButton("other", g.id, "0", "Заполнить за него", m.id))
        return v

    async def picked(self, inter, a, gid, uid):
        """Человека выбрали в списке."""
        g = self.bot.get_guild(gid)
        me, m = (g.get_member(inter.user.id), g.get_member(uid)) if g else (None, None)
        if not self.on(g) or me is None or not self.bot.in_family(me):
            return await inter.response.send_message("База данных сейчас недоступна.", ephemeral=True)
        if a == "other":
            return await self.fill_for(inter, g, me, uid)
        if m is None or not self.bot.in_family(m):
            return await inter.response.send_message("Этого человека нет в семье.", ephemeral=True)
        await inter.response.defer()
        await inter.edit_original_response(content=None, view=self.pick_view("find", g, me, m), **await self.card(g, m, me, edit=True))

    async def who(self, g, me):
        """«Кто заполнил»: картинка с двумя списками; что на неё не влезло — упоминаниями под ней."""
        yes, no, vac = self.split(g)
        jpg = await livepanel.picture(self.bot, g, panelart.who, {"yes": [call(m) for m in yes], "no": [(call(m), n) for m, n in no],
                                                                 "vacation": [call(m) for m in vac]}, "who")

        def rows(people, sep="\n"):
            t = sep.join(people)
            return (t if len(t) <= 1000 else t[:980].rsplit(sep, 1)[0] + sep + "…") or "—"
        e = self.bot.embed("👥 Кто заполнил данные", f"Кто не заполнил, тому бот напоминает сам: до {TELL_MAX} раз, раз в {TELL_GAP // 86400} дня. Кто в "
                                                    "отпуске, того не трогает.", config.COLOR, g)
        if jpg is None:
            e.add_field(name=f"✅ Готово ({len(yes)})", value=rows([m.mention for m in yes]), inline=False)
        if jpg is None or len(no) + len(vac) > panelart.WHO_MAX:
            e.add_field(name=f"⏳ Ещё не закончили ({len(no)})", value=rows([f"{m.mention} — осталось: {n}" for m, n in no]), inline=False)
            if vac:
                e.add_field(name=f"🌙 В отпуске ({len(vac)})", value=rows([m.mention for m in vac], ", "), inline=False)
        kw = livepanel.attach({"embed": e}, jpg, "who.jpg")
        if self.bot.has(me, STAFF) and no + vac:
            kw["view"] = self.view(g, "other")
        return kw

    # ---------- данные человека ----------
    def seen(self, g, m, me):
        """Что про m можно видеть me: ([(задание, ответ или None)], сколько ответов скрыто). И картинка, и текст берут данные только
        отсюда — пункты «🔒 видит руководство» дальше не уходят. Скрытое видят кадры, наставники, старшие и сам человек."""
        full = me.id == m.id or quest.sees_all(self.bot, me)
        items = quest.tasks(self.bot.db, g.id)
        have = quest.answers(self.bot.db, g.id, m.id, items)
        return [(t, have.get(t["id"])) for t in items if t["open"] or full], sum(t["id"] in have for t in items if not (t["open"] or full))

    @staticmethod
    def said(t, r):
        """Ответ словами; None — пусто."""
        if r is None:
            return None
        return ("засчитано" if r["ok"] else "ждёт зачёта") if t["kind"] == "task" else r["value"]

    async def card(self, g, m, me, note="", draw=True, edit=False):
        """Ответ с данными m для me: картинка и под ней то, что с неё не скопировать; рисовать нечем — всё текстом."""
        jpg = None
        if draw and livepanel.on(self.bot, g):
            jpg = await livepanel.picture(self.bot, g, panelart.person, {
                "name": m.display_name, "rank": self.bot.rank_name(m), "avatar": (await livepanel.avatars([m])).get(m.id),
                "fields": [(t["q"], self.said(t, r), t["kind"], "" if t["need"] else "по желанию" if me.id == m.id else "не указано", not t["open"])
                           for t, r in self.seen(g, m, me)[0]]}, "person")
        return livepanel.attach({"embed": self.person(g, m, me, note, jpg is not None)}, jpg, "person.jpg", edit)

    def person(self, g, m, me, note="", drawn=False):
        """Текст с данными человека. drawn — над ним картинка: остаются номера (с картинки их не скопировать) и то, что на неё не влезло."""
        (rows, hidden), st = self.seen(g, m, me), quest.state(self.bot.db, g.id, m.id)
        own, left = me.id == m.id, len(quest.missing(self.bot.db, g.id, m.id))
        text = [note, "" if own else f"{m.mention} · {self.bot.rank_name(m)}", f"Осталось обязательного: **{left}**." if left else
                "🎉 **Всё обязательное заполнено.** Спасибо!" if own and not st["waived_by"] else ""]
        if by := {r["by_id"] for t, r in rows if r and r["by_id"] and t["kind"] != "task"}:
            text.append(f"✍️ {'За тебя' if own else 'За него'} заполняли: " + ", ".join(f"<@{u}>" for u in sorted(by)))
        e = self.bot.embed("🗄 Твои данные" if own else f"🗄 {m.display_name}", "\n".join(x for x in text if x)[:1200],
                           config.GOLD if left else config.GREEN, g)
        show = [(t, r) for i, (t, r) in enumerate(rows) if not drawn or r and t["kind"] != "task" and (
            t["kind"] == "number" or i >= panelart.PERSON_MAX or not panelart.whole(r["value"]))]
        room = max(60, min(900, 3000 // max(1, len(show))))  # у карточки общий предел 6000 знаков, а вопросов бывает двадцать
        for t, r in show:
            value = self.said(t, r) or ("не заполнено" if t["need"] else "по желанию" if own else "не указано")
            value = f"`{value}`" if r and t["kind"] == "number" else discord.utils.escape_mentions(value)
            e.add_field(name=t["q"][:80] + ("" if t["open"] else " 🔒"), value=value if len(value) <= room else value[:room - 1] + "…",
                        inline=t["kind"] == "number")
        if hidden:
            e.add_field(name="🔒", value=f"Ещё пунктов, которые видит только руководство: {hidden}", inline=False)
        if st["waived_by"]:
            e.add_field(name="Зачтено без заполнения", value=f"<@{st['waived_by']}>", inline=False)
        if not drawn:
            e.set_thumbnail(url=m.display_avatar.url)
        return e

    async def mine(self, g, m):
        """«Мои данные»."""
        full = not quest.missing(self.bot.db, g.id, m.id)
        return {**await self.card(g, m, m), "view": self.next_view(g, m, len(quest.steps(quest.tasks(self.bot.db, g.id))) if full else 0)}

    def next_view(self, g, m, step, by=None):
        """Дальше: следующий шаг вопросов; у самого человека — ещё кнопки «Выполнил» у несделанных дел. by — кто заполняет за него."""
        db, uid = self.bot.db, m.id if by else None
        items, v = quest.tasks(db, g.id), discord.ui.View(timeout=None)
        n = len(quest.steps(items))
        if step < n:
            v.add_item(QuestButton("fill", g.id, str(step), f"{'Заполнить' if step == 0 else 'Дальше'} · шаг {step + 1} из {n}", uid))
        elif n:
            v.add_item(QuestButton("fill", g.id, "0", "Изменить ответы", uid))
        if by:
            v.add_item(QuestButton("other", g.id, label="Заполнить ещё за кого-то"))
            return v
        have = quest.answers(db, g.id, m.id, items)
        for t in [t for t in items if t["kind"] == "task" and self.may_claim(have.get(t["id"]))][:20]:
            v.add_item(QuestButton("do", g.id, t["id"], f"{'Напомнить' if t['id'] in have else 'Выполнил'}: {t['q']}"))
        return v

    # ---------- заполнение ----------
    def target(self, g, by, uid):
        """За кого заполняем → (человек, почему нельзя). Проверяем на каждой кнопке и каждом окне: права могли снять, а человек — уйти."""
        if uid == by.id:
            return by, None
        if not self.bot.has(by, STAFF):
            return None, "⛔ Заполнять за другого могут кадры, наставники, старший состав и руководство."
        m = g.get_member(uid) if uid else None
        if m is None or m.bot or not self.bot.in_family(m):
            return None, "Этого человека нет в семье."
        return m, None

    async def fill_for(self, inter, g, by, uid):
        """Заполнить за другого: сразу окно, а если всё уже заполнено — сначала предупредить, что ответы изменятся."""
        m, why = self.target(g, by, uid)
        if why:
            return await inter.response.send_message(why, ephemeral=True)
        items = [t for t in quest.tasks(self.bot.db, g.id) if t["kind"] != "task"]
        have = quest.answers(self.bot.db, g.id, m.id, items)
        if m.id == by.id or not have or any(t["need"] and t["id"] not in have for t in items):
            return await self.window(inter, g, by, 0, m.id)
        own = any(not r["by_id"] for r in have.values())
        v = discord.ui.View(timeout=None)
        v.add_item(QuestButton("fill", g.id, "0", "Всё равно изменить", m.id))
        await inter.response.send_message(f"⚠️ {m.mention} уже всё заполнил{' сам' if own else 'и за него'}. Если изменишь, его ответы заменятся твоими, "
                                          "и ему придёт сообщение об этом.", view=v, ephemeral=True)

    async def window(self, inter, g, by, step, uid=None):
        """Окно с вопросами шага — свои данные или за другого (uid)."""
        m, why = self.target(g, by, uid or by.id)
        if why:
            return await inter.response.send_message(why, ephemeral=True)
        steps = quest.steps(quest.tasks(self.bot.db, g.id))
        if step >= len(steps):
            if not steps:
                return await inter.response.send_message("Вопросов в базе данных сейчас нет.", ephemeral=True)
            step = 0  # вопросов стало меньше, пока сообщение висело
        await inter.response.send_modal(StepModal(g.id, step, len(steps), steps[step], quest.answers(self.bot.db, g.id, m.id),
                                                  m if m.id != by.id else None))

    @commands.Cog.listener()
    async def on_interaction(self, inter):
        if inter.type != discord.InteractionType.modal_submit:
            return
        cid = str((inter.data or {}).get("custom_id") or "")
        parts = cid[len(FORM):].split(":") if cid.startswith(FORM) else []
        if len(parts) not in (2, 3) or not all(p.isdigit() for p in parts):
            return
        try:
            await self.save(inter, *(int(p) for p in parts[:2]), modal_values(inter.data), int(parts[2]) if len(parts) == 3 else None)
        except Exception:
            log.exception("База данных: шаг не сохранился")
            try:
                await (inter.followup.send if inter.response.is_done() else inter.response.send_message)(
                    "⚠️ Не получилось сохранить — нажми ещё раз.", ephemeral=True)
            except discord.HTTPException as e:
                log.info("База данных: ответ на окно не дошёл — %s", e)

    async def save(self, inter, gid, step, vals, uid=None):
        """Ответы окна → в базу. Пишем только то, что изменилось: у нетронутых ответов автор и время остаются прежними."""
        g, db = self.bot.get_guild(gid), self.bot.db
        by = g.get_member(inter.user.id) if g else None
        if not self.on(g) or by is None or not self.bot.in_family(by):
            return await inter.response.send_message("База данных сейчас недоступна.", ephemeral=True)
        m, why = self.target(g, by, uid or by.id)
        if why:
            return await inter.response.send_message(why, ephemeral=True)
        other, items = by if m.id != by.id else None, quest.tasks(db, gid)
        errs, over, new, was, have = [], [], 0, bool(quest.missing(db, gid, m.id, items)), quest.answers(db, gid, m.id, items)
        for t in items:
            if t["kind"] == "task" or f"t:{t['id']}" not in vals:
                continue
            value, err = quest.check(t, vals[f"t:{t['id']}"])
            old = have.get(t["id"])
            if err:
                if other is None:  # за другого пишут, что знают: пустое не ошибка и чужой ответ не стирает
                    errs.append(err)
            elif value != (old["value"][:quest.limit(t)].strip() if old else None):
                quest.put(db, gid, m.id, t["id"], value, by=other.id if other else None, kind=t["kind"])
                new += 1
                if other and old and str(old["value"] or "").strip():
                    over.append(t["q"])  # чужой ответ заменили — об этом скажем сразу, без паузы
        if other is None:  # сам проверил и поправил: следующая правка за него — снова новость
            self.notes = {k: ts for k, ts in self.notes.items() if k[:2] != (g.id, m.id)}
        self.bot.spawn(self.after(g, m, was, other if new else None, over))
        try:
            await inter.response.defer(ephemeral=True, thinking=True)
        except discord.HTTPException as e:  # ответы уже в базе, не дошло только наше «сохранено»
            return log.info("База данных: опоздал с ответом на окно — %s", e)
        more = not errs and step + 1 < len(quest.steps(items))  # впереди ещё вопросы — отвечаем быстро, картинку рисуем в конце
        note = "⚠️ " + "\n⚠️ ".join(errs) if errs else "✅ Сохранено." if new else "Ничего не изменилось."
        await inter.followup.send(view=self.next_view(g, m, step if errs else step + 1, other), ephemeral=True,
                                  **await self.card(g, m, by, note, draw=not more))

    # ---------- после сохранения ----------
    async def clear_cards(self, g):
        """В канале — только панель: карточки людей, которые бот выкладывал раньше (до 2026.12.14.2), удаляем."""
        c, db = self.bot.ch(g, "quest"), self.bot.db
        for r in db.all("SELECT user_id, message_id FROM quest_state WHERE guild_id=? AND message_id IS NOT NULL", g.id) if c else []:
            try:
                await c.get_partial_message(r["message_id"]).delete()
            except discord.NotFound:
                pass
            except discord.HTTPException as e:
                log.warning("База данных: старую карточку не удалил — %s", str(e)[:120])
                continue
            db.q("UPDATE quest_state SET message_id=NULL WHERE guild_id=? AND user_id=?", g.id, r["user_id"])

    async def after(self, g, m, was_missing, by=None, over=()):
        """Обновить счётчик на панели, а если всё готово — сказать кадрам и вернуть решение о повышении. Сами данные в канал
        не выкладываем: их видит только тот, кто вводит или ищет человека. by — кто заполнил за него: сказать обоим."""
        db = self.bot.db
        quest.state(db, g.id, m.id)
        await self.changed(g)
        if by:
            await self.told_other(g, m, by, over)
        if quest.missing(db, g.id, m.id):
            db.q("UPDATE quest_state SET done=0 WHERE guild_id=? AND user_id=?", g.id, m.id)
            return
        first = db.q("UPDATE quest_state SET done=? WHERE guild_id=? AND user_id=? AND COALESCE(done, 0)=0", int(time.time()), g.id,
                     m.id).rowcount
        role = self.bot.role(g, "newbie")
        if first and was_missing and role and role in m.roles:
            await self.bot.log(g, f"🗄 Данные {m.mention} заполнены — повышению они больше не мешают.", "hrlog", config.GREEN)
            # срок уже вышел и ждал только анкету — пусть решение (или автоперевод) сработает снова
            db.q("UPDATE mentorships SET asked=0 WHERE guild_id=? AND newbie_id=? AND status='active' AND asked=1", g.id, m.id)

    async def told_other(self, g, m, by, over=()):
        """Данные внёс другой: человеку — ЛС с кнопкой проверить, кадрам — кто за кого (без данных). Шагов несколько — говорим один раз."""
        key, now = (g.id, m.id, by.id), time.time()
        if now - self.notes.get(key, 0) < NOTE_GAP and not over:
            return
        self.notes = {k: ts for k, ts in self.notes.items() if now - ts < NOTE_GAP} | {key: now}
        await self.bot.log(g, f"✍️ {by.mention} заполнил данные за {m.mention}" + (f". Заменил ответы: {', '.join(over)[:300]}" if over else ""), "hrlog", config.GOLD)
        await self.tell(m, "✍️ Твои данные заполнили за тебя", f"{by.mention} внёс твои игровые данные в базу семьи. Проверь, всё ли верно: "
                                                               "кнопка ниже. Там же можно поправить.", g, "mine")

    # ---------- задания-дела ----------
    @staticmethod
    def may_claim(r):
        """Можно ли нажать «Выполнил»: ещё не отмечал, или кадры не ответили дольше суток (карточка могла потеряться)."""
        return r is None or not r["ok"] and time.time() - (r["ts"] or 0) > AGAIN

    async def claim(self, inter, g, m, tid):
        db = self.bot.db
        t = next((t for t in quest.tasks(db, g.id) if t["id"] == tid and t["kind"] == "task"), None)
        if t is None:
            return await inter.response.send_message("Такого задания уже нет.", ephemeral=True)
        old = quest.answers(db, g.id, m.id).get(tid)
        if not self.may_claim(old):
            return await inter.response.send_message("Это задание уже засчитали." if old["ok"] else "Это задание ты уже отметил — ждём зачёта.",
                                                     ephemeral=True)
        c = self.bot.ch(g, "hrlog") or self.bot.ch(g, "review")
        if c is None:
            return await inter.response.send_message("У семьи нет кадрового канала — скажи наставнику лично.", ephemeral=True)
        quest.put(db, g.id, m.id, tid, quest.DONE, ok=0, kind="task")  # до отправки: второе нажатие вторую карточку не пришлёт
        await inter.response.defer(ephemeral=True, thinking=True)
        v = discord.ui.View(timeout=None)
        for a in ("ok", "no"):
            v.add_item(QuestJudge(a, m.id, tid))
        ms = db.one("SELECT mentor_id FROM mentorships WHERE guild_id=? AND newbie_id=? AND status='active'", g.id, m.id)
        r = self.bot.role(g, "recruiter")
        ping = f"<@{ms['mentor_id']}>" if ms and ms["mentor_id"] else r.mention if r else None
        try:
            await c.send(content=ping, embed=self.bot.embed("🎯 Задание выполнено, нужен зачёт", f"**Кто:** {m.mention}\n**Задание:** {t['q']}",
                                                            config.GOLD, g), view=v,
                         allowed_mentions=discord.AllowedMentions(users=True, roles=True))
        except discord.HTTPException as e:  # кадры не узнали — отметки нет, кнопка остаётся
            quest.put(db, g.id, m.id, tid, None)
            log.warning("База данных: задание кадрам не ушло — %s", str(e)[:120])
            return await inter.followup.send("⚠️ Не получилось сообщить кадрам, отметку не поставил. Нажми ещё раз позже или скажи наставнику.",
                                             ephemeral=True)
        await inter.followup.send("📨 Отметил. Наставник или кадры проверят и засчитают.", ephemeral=True)
        self.bot.spawn(self.after(g, m, True))

    async def judge(self, inter, ok, uid, tid):
        g, db = inter.guild, self.bot.db
        by = g.get_member(inter.user.id) if g else None
        if by is None or not self.bot.has(by, STAFF) or by.id == uid:
            return await inter.response.send_message("⛔ Засчитывают наставники, кадры и руководство (себе — нельзя).", ephemeral=True)
        t = next((t for t in quest.tasks(db, g.id) if t["id"] == tid), None)
        row = quest.answers(db, g.id, uid).get(tid)
        if t is None or row is None or row["ok"]:
            return await inter.response.edit_message(view=None)
        m = g.get_member(uid)
        quest.put(db, g.id, uid, tid, quest.DONE if ok else None, 1, by.id, "task")
        e = inter.message.embeds[0] if inter.message.embeds else self.bot.embed("Задание", t["q"], config.COLOR, g)
        e.add_field(name="Решение", value=f"{'✅ Засчитано' if ok else '❌ Не засчитано'} — {by.mention}", inline=False)
        await inter.response.edit_message(embed=e, view=None)
        if m:
            await self.tell(m, "✅ Задание засчитано" if ok else "❌ Задание пока не засчитали",
                            f"**{t['q']}**" + ("" if ok else "\nУточни у наставника, что не так, и отметь ещё раз."), g, "mine")
            self.bot.spawn(self.after(g, m, True))

    # ---------- оповещения ----------
    async def tell(self, m, title, text, g, *acts):
        try:
            await m.send(embed=self.bot.embed(title, text, config.GOLD, g), view=self.view(g, *acts))
            return True
        except (discord.HTTPException, AttributeError):
            return False

    async def invite(self, g, m, first=True):
        """ЛС: что заполнить (с кнопкой — можно прямо из лички). Кто в отпуске, того не трогаем: вернётся — напомним."""
        left = quest.missing(self.bot.db, g.id, m.id)
        if not left or m.id in quest.away(self.bot, g):
            return
        st = quest.state(self.bot.db, g.id, m.id)
        c = self.bot.ch(g, "quest")
        self.bot.db.q("UPDATE quest_state SET told=?, told_ts=? WHERE guild_id=? AND user_id=?", (st["told"] or 0) + 1, int(time.time()),
                      g.id, m.id)
        await self.tell(m, "🗄 Заполни данные члена семьи" if first else "🗄 Напоминаю про данные",
                        (quest.intro(self.bot.db, g.id) if first else "Их должен заполнить каждый в семье, это пара минут.") + "\n\n**Осталось:**\n"
                        + "\n".join(f"• {t['q']}" for t in left[:15]) + f"\n\nЖми кнопку или зайди в {c.mention if c else 'канал «База данных»'}.",
                        g, "fill")

    async def launch(self, g):
        """База данных включена: один раз рассказать кадрам и каждому, кто ещё не заполнил."""
        db = self.bot.db
        flag = "quest:told_all" if quest.for_all(db, g.id) else "quest:told"
        if db.gget(g, flag):
            return
        db.gset(g, flag, int(time.time()))
        items = quest.tasks(db, g.id)
        need = "\n".join(f"• {t['q']}" for t in items if t["need"])
        c, hr = self.bot.ch(g, "quest"), self.bot.ch(g, "hrlog") or self.bot.ch(g, "review")
        _, no, vac = self.split(g)
        todo = [m for m, _ in no]
        if hr:
            pings = [r.mention for r in (self.bot.role(g, k) for k in ("recruiter", "hr_head")) if r]
            try:
                await hr.send(content=" ".join(pings) or None, embed=self.bot.embed(
                    "🗄 База данных семьи",
                    f"{'Каждый в семье' if quest.for_all(db, g.id) else 'Каждый новичок'} должен заполнить данные члена семьи"
                    f"{f' в {c.mention}' if c else ''}:\n{need}\n\nНовичка без них бот не повысит ни кнопкой, ни командой, ни с сайта. "
                    f"После собеседования говорите об этом каждому. Не заполнили пока: {len(todo)}, пишу им в личку."
                    f"{f' В отпуске: {len(vac)}, их не трогаю.' if vac else ''}\n\n"
                    "Заполнить за другого: кнопка в канале или `/данные заполнить`. Зачесть без заполнения может руководство: `/данные зачесть`. "
                    "Вопросы меняются на сайте, вкладка «Набор».", config.GOLD, g),
                    allowed_mentions=discord.AllowedMentions(roles=True))
            except discord.HTTPException as e:
                log.warning("Анкета: кадрам не сообщил — %s", str(e)[:120])
        for m in todo:
            if time.time() - (quest.state(db, g.id, m.id)["told_ts"] or 0) < 86400:
                continue  # новичкам писали только что
            await self.invite(g, m)
            await asyncio.sleep(3)  # вся семья — не частим, чтобы Discord не принял за спам

    async def make_channel(self, g):
        """Канал анкеты: обычным путём (категория «Обучение»), а у семьи со своими категориями — рядом с каналами новичков.
        Удалили руками — не навязываем: анкета работает кнопкой в ЛС."""
        from cogs.server_setup import ensure_new_channels
        from core import layout
        db = self.bot.db
        await ensure_new_channels(self.bot, g)  # анкету включили уже после старта бота
        if self.bot.ch(g, "quest") or layout.chan_off(db, g, "quest") or db.gget(g, "auto:quest"):
            return
        near = next((c for c in (self.bot.ch(g, k) for k in ("newbie_q", "mentoring", "guides", "chat")) if c), None)
        ids = self.bot.role_ids(g, config.FAMILY_RANKS)
        ow = {g.default_role: discord.PermissionOverwrite(view_channel=False),
              g.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True, manage_messages=True,
                                                 **({"attach_files": True} if g.me.guild_permissions.attach_files else {}))}
        for r in g.roles:
            if r.id in ids:
                ow[r] = discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=False)
        try:
            c = await g.create_text_channel(NAME, category=getattr(near, "category", None), overwrites=ow,
                                            topic="Данные членов семьи: заполни свои игровые данные и найди чужие",
                                            reason="База данных семьи")
            db.gset(g, "ch:quest", c.id)
            db.gset(g, "auto:quest", 1)
        except discord.HTTPException as e:
            log.warning("Анкета: канал не создан — %s", str(e)[:150])

    @tasks.loop(minutes=20)
    @guarded
    async def loop(self):
        db = self.bot.db
        for g in list(self.bot.home_guilds):
            try:
                if self.bot.is_home(g) and self.bot.home_id and not db.gget(g, "quest:init"):
                    db.gset(g, "quest:init", 1)  # заказ владельца: у главного сервера анкета включена сразу
                    if db.gget(g, "mod:hr:quest") is None:
                        db.gset(g, "mod:hr:quest", 1)
                await self.sweep(g)
                if not self.on(g) or not db.gget(g, "role:leader"):
                    continue
                if not self.bot.ch(g, "quest"):
                    await self.make_channel(g)
                await self.rename(g)
                await self.clear_cards(g)
                if self.bot.ch(g, "quest"):
                    await self.post_panels(g, False)  # нет или старой версии — поставит, свежая — не тронет
                    await self.refresh(g)             # состав меняется — счётчик и «не заполнили» догоняют
                await self.launch(g)
                for m, _left in self.split(g)[1]:  # напоминания: редко, не больше TELL_MAX раз и не тем, кто в отпуске
                    st = quest.state(db, g.id, m.id)
                    if (st["told"] or 0) < TELL_MAX and time.time() - (st["told_ts"] or 0) > TELL_GAP:
                        await self.invite(g, m, first=not st["told"])
                        await asyncio.sleep(3)
            except Exception:
                log.exception("База данных: %s", g.name)

    async def sweep(self, g):
        """Кто ушёл из семьи без нашего ведома (бот не работал, роли сняли руками) — его данные стираем через quest.GONE_DAYS."""
        family = {m.id for m in self.bot.family_members(g)}
        if g.chunked is not True or not family:
            return  # список людей ещё не весь или роли семьи не привязаны — по нему никого не стираем
        for uid in quest.strangers(self.bot.db, g.id, family):
            log.info("База данных «%s»: %s давно не в семье — данные стёр", g.name, uid)
            await self.drop(g, uid)

    async def rename(self, g):
        """Канал, созданный под старым именем, — в «База данных» (своё название семьи не трогаем)."""
        c = self.bot.ch(g, "quest")
        if c is None or c.name != OLD_NAME:
            return
        try:
            await c.edit(name=NAME, topic="Данные членов семьи: заполни свои игровые данные и найди чужие", reason="База данных семьи")
        except discord.HTTPException as e:
            log.warning("База данных: канал не переименовал — %s", str(e)[:120])

    @loop.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()
        await asyncio.sleep(60)  # пусть сборка досоздаст канал

    @commands.Cog.listener()
    async def on_family_event(self, guild, kind, data):
        m = data.get("member")
        if not m:
            return
        if kind == "accepted" and self.on(guild):
            await self.invite(guild, m)
        elif kind == "expelled":
            await self.drop(guild, m.id)

    @commands.Cog.listener()
    async def on_member_update(self, before, after):
        """Приняли, сняли роль семьи, ушёл в отпуск или вернулся — картинка на панели догоняет сама."""
        g = after.guild
        changed = {r.id for r in before.roles} ^ {r.id for r in after.roles}
        if changed and self.on(g) and changed & self.bot.role_ids(g, [*config.FAMILY_RANKS, "vacation"]):
            livepanel.touch(self.bot, g, "quest")

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        if self.bot.is_family(member.guild):
            await self.drop(member.guild, member.id)

    async def drop(self, g, uid):
        """Ушёл из семьи — его данные и карточку стираем."""
        mid = quest.forget(self.bot.db, g.id, uid)
        livepanel.touch(self.bot, g, "quest")
        c = self.bot.ch(g, "quest")
        if mid and c:
            try:
                await c.get_partial_message(mid).delete()
            except discord.HTTPException:
                pass

    # ---------- команды ----------
    @data.command(name="посмотреть", description="Данные члена семьи: счёт, телефон, другие персонажи")
    @app_commands.rename(member="кто")
    async def look(self, inter: discord.Interaction, member: discord.Member):
        g, me = inter.guild, inter.user
        if not self.bot.in_family(me):
            return await inter.response.send_message("⛔ База данных — только для семьи.", ephemeral=True)
        if not self.bot.in_family(member):
            return await inter.response.send_message("Этого человека нет в семье.", ephemeral=True)
        await inter.response.defer(ephemeral=True)
        await inter.followup.send(view=self.pick_view("find", g, me, member), ephemeral=True, **await self.card(g, member, me))

    @data.command(name="заполнить", description="Заполнить данные за другого: кадры, наставники, старший состав, руководство")
    @app_commands.rename(member="кто")
    @app_commands.describe(member="За кого — только из семьи. Ему придёт сообщение, что данные внёс ты")
    async def fill_cmd(self, inter: discord.Interaction, member: discord.Member):
        if not self.on(inter.guild) or not self.bot.in_family(inter.user):
            return await inter.response.send_message("База данных выключена или ты не в семье.", ephemeral=True)
        await self.fill_for(inter, inter.guild, inter.user, member.id)

    @data.command(name="зачесть", description="Не требовать данные с человека: повышать можно и без них (руководство)")
    @app_commands.rename(member="кто")
    async def waive(self, inter: discord.Interaction, member: discord.Member):
        g = inter.guild
        if not self.bot.has(inter.user, config.LEAD) or member.id == inter.user.id:
            return await inter.response.send_message("⛔ Зачесть может только руководство, и не себе.", ephemeral=True)
        was = bool(quest.missing(self.bot.db, g.id, member.id))
        quest.state(self.bot.db, g.id, member.id)
        self.bot.db.q("UPDATE quest_state SET waived_by=? WHERE guild_id=? AND user_id=?", inter.user.id, g.id, member.id)
        await inter.response.send_message(f"✅ {member.mention} можно повышать без данных.", ephemeral=True)
        await self.bot.log(g, f"📝 {member.mention}: данные члена семьи зачтены без заполнения — {inter.user.mention}", "hrlog")
        if self.on(g):
            self.bot.spawn(self.after(g, member, was))


async def setup(bot):
    bot.add_dynamic_items(QuestButton, QuestPick, QuestJudge)
    await bot.add_cog(Quests(bot))
