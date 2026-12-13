# -*- coding: utf-8 -*-
"""База данных семьи (core/quest): канал «🗄・база-данных» с кнопкой, «Данные члена семьи» по шагам, карточки, поиск, зачёт заданий.
Без неё новичка не повысить (quest.rank_block). Карточки видит вся семья, вопросы с пометкой «только руководству» — нет.
Окна и кнопки — по постоянному custom_id с ID сервера: работают после перезапуска бота и из ЛС."""
import asyncio
import logging
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.applications import modal_values
from core import config, quest
from core.botcore import guarded

log = logging.getLogger("family-bot.quests")
VERSION = 2
OLD_NAME, NAME = "📝・анкета-новичка", "🗄・база-данных"  # как назывался канал до 2026.12.14
STAFF = config.HR + ["mentor", "senior"]  # засчитывают задания и видят скрытые ответы
TELL_MAX, TELL_GAP = 3, 3 * 86400         # напоминаний новичку и пауза между ними
FORM = "questf:"                          # questf:<gid>:<шаг>


def btn(label, cid, style=discord.ButtonStyle.secondary, emoji=None):
    return discord.ui.Button(label=label[:80], custom_id=cid, style=style, emoji=emoji)


class QuestButton(discord.ui.DynamicItem[discord.ui.Button], template=r"quest:(?P<a>fill|mine|who|find|do):(?P<g>\d+)(?::(?P<x>\w+))?"):
    LOOK = {"fill": ("Заполнить свои данные", "📝", discord.ButtonStyle.success), "mine": ("Мои данные", "👤", None),
            "find": ("Найти человека", "🔎", discord.ButtonStyle.primary), "who": ("Кто заполнил", "👥", None), "do": ("Выполнил", "✅", discord.ButtonStyle.primary)}

    def __init__(self, a, gid, x="", label=None):
        text, emoji, style = self.LOOK[a]
        super().__init__(btn(label or text, f"quest:{a}:{gid}" + (f":{x}" if x else ""),
                             style or discord.ButtonStyle.secondary, emoji))
        self.a, self.gid, self.x = a, int(gid), x or ""

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["a"], match["g"], match["x"])

    async def callback(self, inter: discord.Interaction):
        cog = inter.client.get_cog("Quests")
        if cog:
            await cog.press(inter, self.a, self.gid, self.x)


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
    def __init__(self, gid, step, total, items, have):
        super().__init__(title=f"Данные члена семьи · шаг {step + 1} из {total}"[:45], timeout=6 * 3600, custom_id=f"{FORM}{gid}:{step}")
        for t in items:
            old = have.get(t["id"])
            long = t["kind"] == "long"
            self.add_item(discord.ui.TextInput(
                label=t["q"][:45], placeholder=(t["hint"] or (t["q"] if len(t["q"]) > 45 else ""))[:100] or None,
                required=t["need"], default=(old["value"] or None) if old else None, custom_id=f"t:{t['id']}",
                style=discord.TextStyle.paragraph if long else discord.TextStyle.short, max_length=900 if long else 300))

    async def on_submit(self, inter):
        pass  # ответ даёт Quests.on_interaction — окно переживает перезапуск бота


class FindView(discord.ui.View):
    """«Найти человека»: выбор из списка Discord → его данные (только нажавшему)."""

    def __init__(self, cog):
        super().__init__(timeout=600)
        self.cog = cog
        self.pick = discord.ui.UserSelect(placeholder="Начни вводить ник…")
        self.pick.callback = self.chosen
        self.add_item(self.pick)

    async def chosen(self, inter: discord.Interaction):
        g = inter.guild
        m = g.get_member(self.pick.values[0].id) if g else None
        me = g.get_member(inter.user.id) if g else None
        if m is None or me is None or not self.cog.bot.in_family(me):
            return await inter.response.edit_message(content="Этого человека нет на сервере.", embed=None)
        await inter.response.edit_message(content=None, embed=self.cog.person(g, m, me), view=self)


class Quests(commands.Cog):
    data = app_commands.Group(name="данные", description="База данных: игровые данные членов семьи", guild_only=True)

    def __init__(self, bot):
        self.bot = bot
        quest.ensure(bot.db)
        self.locks = {}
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

    def view(self, g, *acts):
        v = discord.ui.View(timeout=None)
        for a in acts:
            v.add_item(QuestButton(a, g.id))
        return v

    # ---------- панель ----------
    async def post_panels(self, guild, repost):
        if not self.on(guild) or not self.bot.ch(guild, "quest"):
            return

        async def make():
            return {"embed": self.panel(guild), "view": self.view(guild, "fill", "mine", "find", "who")}
        await self.bot.panel_once(guild, "quest", "quest", repost, make, version=VERSION)

    def panel(self, g):
        items, all_ = quest.tasks(self.bot.db, g.id), self.people(g)
        no = [m for m in all_ if quest.missing(self.bot.db, g.id, m.id, items)]
        e = self.bot.embed("🗄 Данные члена семьи", quest.intro(self.bot.db, g.id), config.GOLD, g)
        for need, title in ((True, "Обязательно"), (False, "По желанию")):
            rows = [f"{'🎯' if t['kind'] == 'task' else '✏️'} {t['q']}" + ("" if t["open"] else " · 🔒 видит руководство")
                    for t in items if t["need"] is need]
            if rows:
                e.add_field(name=title, value="\n".join(rows)[:1024], inline=False)
        e.add_field(name="Как заполнить", value="Нажми «📝 Заполнить свои данные»: вопросы идут по шагам, ответы сохраняются после каждого. "
                                                "Пиши **только игровые данные**: настоящие карты, телефоны и пароли бот не примет.",
                    inline=False)
        e.add_field(name="Как посмотреть", value="«🔎 Найти человека» покажет данные любого из семьи. Видно всё, кроме пунктов с 🔒.",
                    inline=False)
        if all_:
            ok, n = len(all_) - len(no), len(all_)
            e.add_field(name=f"Заполнили: {ok} из {n}", value="`" + "▰" * round(12 * ok / n) + "▱" * (12 - round(12 * ok / n)) + "`",
                        inline=False)
        if no:
            names = ", ".join(m.mention for m in no)
            if len(names) > 1000:
                names = names[:980].rsplit(",", 1)[0] + "…"
            e.add_field(name=f"⏳ Ещё не заполнили ({len(no)})", value=names, inline=False)
        return e

    async def refresh(self, g, down=False):
        """Обновить панель; down — переставить вниз, под новые карточки (кнопка всегда под рукой)."""
        async with self.locks.setdefault(g.id, asyncio.Lock()):
            try:
                if down:
                    return await self.post_panels(g, True)
                c, mid = self.bot.ch(g, "quest"), self.bot.db.gget(g, "panel:quest")
                if c and mid:
                    await c.get_partial_message(int(mid)).edit(embed=self.panel(g))
            except discord.NotFound:
                self.bot.db.gdel(g, "panel:quest")
                await self.post_panels(g, False)
            except discord.HTTPException as e:
                log.warning("Анкета: панель не обновил — %s", str(e)[:120])

    # ---------- кнопки ----------
    async def press(self, inter, a, gid, x):
        g = self.bot.get_guild(gid)
        m = g.get_member(inter.user.id) if g else None
        if not self.on(g) or m is None:
            return await inter.response.send_message("База данных сейчас выключена.", ephemeral=True)
        if not self.bot.in_family(m):
            return await inter.response.send_message("База данных — только для семьи. Сначала подай заявку.", ephemeral=True)
        if a == "who":
            return await self.who(inter, g)
        if a == "find":
            return await inter.response.send_message("🔎 Чьи данные показать?", view=FindView(self), ephemeral=True)
        if a == "mine":
            return await inter.response.send_message(embed=self.progress(g, m), view=self.next_view(g, m, 0), ephemeral=True)
        if a == "do":
            return await self.claim(inter, g, m, x)
        step = int(x) if x.isdigit() else 0
        steps = quest.steps(quest.tasks(self.bot.db, g.id))
        if step >= len(steps):
            return await inter.response.send_message(embed=self.progress(g, m), view=self.next_view(g, m, step), ephemeral=True)
        await inter.response.send_modal(StepModal(g.id, step, len(steps), steps[step], quest.answers(self.bot.db, g.id, m.id)))

    async def who(self, inter, g):
        items, yes, no = quest.tasks(self.bot.db, g.id), [], []
        for m in self.people(g):
            left = quest.missing(self.bot.db, g.id, m.id, items)
            (no if left else yes).append(m.mention + (f" — осталось: {len(left)}" if left else ""))
        def short(rows):
            t = "\n".join(rows)
            return (t if len(t) <= 1000 else t[:980].rsplit("\n", 1)[0] + "\n…") or "—"
        e = self.bot.embed("👥 Кто заполнил данные", None, config.COLOR, g)
        e.add_field(name=f"✅ Готово ({len(yes)})", value=short(yes), inline=False)
        e.add_field(name=f"⏳ Ещё не закончили ({len(no)})", value=short(no), inline=False)
        await inter.response.send_message(embed=e, ephemeral=True)

    def line(self, t, r):
        if r is None:
            return f"{'❗' if t['need'] else '▫️'} **{t['q']}** — {'не заполнено' if t['need'] else 'по желанию'}"
        if t["kind"] == "task":
            return f"{'✅' if r['ok'] else '⏳'} **{t['q']}** — {'засчитано' if r['ok'] else 'ждёт зачёта'}"
        return f"✅ **{t['q']}:** {discord.utils.escape_mentions(r['value'])[:300]}"

    def progress(self, g, m):
        items = quest.tasks(self.bot.db, g.id)
        have, left = quest.answers(self.bot.db, g.id, m.id), quest.missing(self.bot.db, g.id, m.id, items)
        total = sum(t["need"] for t in items)
        bar = "▰" * (total - len(left)) + "▱" * len(left)
        text = f"`{bar or '▰'}`\n\n" + "\n".join(self.line(t, have.get(t["id"])) for t in items)
        text += "\n\n" + (f"Осталось обязательного: **{len(left)}**." if left else
                          "🎉 **Всё обязательное заполнено.** Спасибо!")
        return self.bot.embed("🗄 Твои данные", text[:4000], config.GOLD if left else config.GREEN, g)

    def person(self, g, m, viewer):
        """Данные человека для того, кто смотрит: скрытые пункты — только кадрам, руководству и ему самому."""
        full = viewer.id == m.id or bool(self.bot.has(viewer, STAFF))
        items, have = quest.tasks(self.bot.db, g.id), quest.answers(self.bot.db, g.id, m.id)
        e = self.bot.embed(f"🗄 {m.display_name}", f"{m.mention} · {self.bot.rank_name(m)}" if self.bot.in_family(m) else
                           f"{m.mention} — не в семье", config.GOLD, g)
        hidden = 0
        for t in items:
            r = have.get(t["id"])
            if not t["open"] and not full:
                hidden += r is not None
                continue
            val = "не заполнено" if r is None else ("засчитано" if r["ok"] else "ждёт зачёта") if t["kind"] == "task" else \
                f"`{r['value']}`" if t["kind"] == "number" else discord.utils.escape_mentions(r["value"])
            e.add_field(name=t["q"][:250] + ("" if t["open"] else " 🔒"), value=val[:900], inline=t["kind"] == "number")
        if hidden:
            e.add_field(name="🔒", value=f"Ещё пунктов, которые видит только руководство: {hidden}", inline=False)
        e.set_thumbnail(url=m.display_avatar.url)
        return e

    def next_view(self, g, m, step):
        """Дальше: следующий шаг вопросов и кнопки «Выполнил» у несделанных дел."""
        items, have = quest.tasks(self.bot.db, g.id), quest.answers(self.bot.db, g.id, m.id)
        n, v = len(quest.steps(items)), discord.ui.View(timeout=None)
        if step < n:
            v.add_item(QuestButton("fill", g.id, str(step), f"{'Заполнить' if step == 0 else 'Дальше'} · шаг {step + 1} из {n}"))
        elif n:
            v.add_item(QuestButton("fill", g.id, "0", "Изменить ответы"))
        for t in [t for t in items if t["kind"] == "task" and t["id"] not in have][:20]:
            v.add_item(QuestButton("do", g.id, t["id"], f"Выполнил: {t['q']}"))
        return v

    @commands.Cog.listener()
    async def on_interaction(self, inter):
        if inter.type != discord.InteractionType.modal_submit:
            return
        cid = str((inter.data or {}).get("custom_id") or "")
        parts = cid[len(FORM):].split(":") if cid.startswith(FORM) else []
        if len(parts) != 2 or not all(p.isdigit() for p in parts):
            return
        try:
            await self.save(inter, int(parts[0]), int(parts[1]), modal_values(inter.data))
        except Exception:
            log.exception("База данных: шаг не сохранился")
            if not inter.response.is_done():
                await inter.response.send_message("⚠️ Не получилось сохранить — нажми ещё раз.", ephemeral=True)

    async def save(self, inter, gid, step, vals):
        g, db = self.bot.get_guild(gid), self.bot.db
        m = g.get_member(inter.user.id) if g else None
        if not self.on(g) or m is None or not self.bot.in_family(m):
            return await inter.response.send_message("База данных сейчас недоступна.", ephemeral=True)
        errs, was = [], bool(quest.missing(db, gid, m.id))
        for t in quest.tasks(db, gid):
            if t["kind"] == "task" or f"t:{t['id']}" not in vals:
                continue
            value, err = quest.check(t, vals[f"t:{t['id']}"])
            if err:
                errs.append(err)
            else:
                quest.put(db, gid, m.id, t["id"], value)
        e = self.progress(g, m)
        if errs:
            e.description = ("⚠️ " + "\n⚠️ ".join(errs) + "\n\n" + e.description)[:4000]
        await inter.response.send_message(embed=e, view=self.next_view(g, m, step if errs else step + 1), ephemeral=True)
        self.bot.spawn(self.after(g, m, was))

    # ---------- карточка человека ----------
    def card(self, g, m):
        items, have = quest.tasks(self.bot.db, g.id), quest.answers(self.bot.db, g.id, m.id)
        left = quest.missing(self.bot.db, g.id, m.id, items)
        e = self.bot.embed(f"{'⏳' if left else '✅'} {m.display_name}", f"{m.mention} · {self.bot.rank_name(m)}"
                           + (f"\nОсталось обязательного: {len(left)}" if left else ""), config.GOLD if left else config.GREEN, g)
        for t in items:
            r = have.get(t["id"])
            if r is None or not t["open"]:
                continue
            val = ("засчитано" if r["ok"] else "ждёт зачёта") if t["kind"] == "task" else \
                f"`{r['value']}`" if t["kind"] == "number" else discord.utils.escape_mentions(r["value"])
            e.add_field(name=t["q"][:256], value=val[:700], inline=t["kind"] == "number")
        e.set_thumbnail(url=m.display_avatar.url)
        return e

    async def after(self, g, m, was_missing):
        """После сохранения: карточка в канале, панель, а если всё готово — сказать кадрам и вернуть решение о повышении."""
        db, c = self.bot.db, self.bot.ch(g, "quest")
        st, new = quest.state(db, g.id, m.id), False
        if c and quest.answers(db, g.id, m.id):
            try:
                if st["message_id"]:
                    await c.get_partial_message(st["message_id"]).edit(embed=self.card(g, m))
                else:
                    raise LookupError
            except (LookupError, discord.NotFound):
                try:
                    msg = await c.send(embed=self.card(g, m))
                    db.q("UPDATE quest_state SET message_id=? WHERE guild_id=? AND user_id=?", msg.id, g.id, m.id)
                    new = True
                except discord.HTTPException as e:
                    log.warning("Анкета: карточку не отправил — %s", str(e)[:120])
            except discord.HTTPException:
                pass
        await self.refresh(g, down=new)
        if quest.missing(db, g.id, m.id):
            db.q("UPDATE quest_state SET done=0 WHERE guild_id=? AND user_id=?", g.id, m.id)
            return
        first = db.q("UPDATE quest_state SET done=? WHERE guild_id=? AND user_id=? AND COALESCE(done, 0)=0", int(time.time()), g.id,
                     m.id).rowcount
        role = self.bot.role(g, "newbie")
        if first and was_missing and role and role in m.roles:
            await self.bot.log(g, f"🗄 {m.mention} заполнил данные члена семьи — повышению они больше не мешают.", "hrlog",
                               config.GREEN)
            # срок уже вышел и ждал только анкету — пусть решение (или автоперевод) сработает снова
            db.q("UPDATE mentorships SET asked=0 WHERE guild_id=? AND newbie_id=? AND status='active' AND asked=1", g.id, m.id)

    # ---------- задания-дела ----------
    async def claim(self, inter, g, m, tid):
        t = next((t for t in quest.tasks(self.bot.db, g.id) if t["id"] == tid and t["kind"] == "task"), None)
        if t is None:
            return await inter.response.send_message("Такого задания уже нет.", ephemeral=True)
        if tid in quest.answers(self.bot.db, g.id, m.id):
            return await inter.response.send_message("Это задание ты уже отметил — ждём зачёта.", ephemeral=True)
        c = self.bot.ch(g, "hrlog") or self.bot.ch(g, "review")
        if c is None:
            return await inter.response.send_message("У семьи нет кадрового канала — скажи наставнику лично.", ephemeral=True)
        quest.put(self.bot.db, g.id, m.id, tid, "выполнил", ok=0)
        v = discord.ui.View(timeout=None)
        for a in ("ok", "no"):
            v.add_item(QuestJudge(a, m.id, tid))
        ms = self.bot.db.one("SELECT mentor_id FROM mentorships WHERE guild_id=? AND newbie_id=? AND status='active'", g.id, m.id)
        r = self.bot.role(g, "recruiter")
        ping = f"<@{ms['mentor_id']}>" if ms and ms["mentor_id"] else r.mention if r else None
        await inter.response.send_message("📨 Отметил. Наставник или кадры проверят и засчитают.", ephemeral=True)
        await c.send(content=ping, embed=self.bot.embed("🎯 Новичок выполнил задание", f"**Кто:** {m.mention}\n**Задание:** {t['q']}",
                                                        config.GOLD, g), view=v,
                     allowed_mentions=discord.AllowedMentions(users=True, roles=True))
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
        quest.put(db, g.id, uid, tid, "выполнил" if ok else None, 1, by.id)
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
        """ЛС новичку: что заполнить (с кнопкой — можно прямо из лички)."""
        left = quest.missing(self.bot.db, g.id, m.id)
        if not left:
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
        todo = [m for m in self.people(g) if quest.missing(db, g.id, m.id, items)]
        if hr:
            pings = [r.mention for r in (self.bot.role(g, k) for k in ("recruiter", "hr_head")) if r]
            try:
                await hr.send(content=" ".join(pings) or None, embed=self.bot.embed(
                    "🗄 База данных семьи",
                    f"{'Каждый в семье' if quest.for_all(db, g.id) else 'Каждый новичок'} должен заполнить данные члена семьи"
                    f"{f' в {c.mention}' if c else ''}:\n{need}\n\nНовичка без них бот не повысит ни кнопкой, ни командой, ни с сайта. "
                    f"После собеседования говорите об этом каждому. Не заполнили пока: {len(todo)}, пишу им в личку.\n\n"
                    "Зачесть без заполнения может руководство: `/данные зачесть`. "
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
              g.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True, manage_messages=True)}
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
                if not self.on(g) or not db.gget(g, "role:leader"):
                    continue
                if not self.bot.ch(g, "quest"):
                    await self.make_channel(g)
                await self.rename(g)
                if self.bot.ch(g, "quest"):
                    await self.post_panels(g, False)  # нет или старой версии — поставит, свежая — не тронет
                    await self.refresh(g)             # состав меняется — счётчик и «не заполнили» догоняют
                await self.launch(g)
                for m in self.people(g):  # напоминания: редко и не больше TELL_MAX раз
                    st = quest.state(db, g.id, m.id)
                    if quest.missing(db, g.id, m.id) and (st["told"] or 0) < TELL_MAX and time.time() - (st["told_ts"] or 0) > TELL_GAP:
                        await self.invite(g, m, first=not st["told"])
                        await asyncio.sleep(3)
            except Exception:
                log.exception("База данных: %s", g.name)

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
    async def on_member_remove(self, member):
        if self.bot.is_family(member.guild):
            await self.drop(member.guild, member.id)

    async def drop(self, g, uid):
        """Ушёл из семьи — его данные и карточку стираем."""
        mid = quest.forget(self.bot.db, g.id, uid)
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
        if not self.bot.in_family(inter.user):
            return await inter.response.send_message("⛔ База данных — только для семьи.", ephemeral=True)
        e = self.person(inter.guild, member, inter.user)
        st = quest.state(self.bot.db, inter.guild.id, member.id)
        if st["waived_by"]:
            e.add_field(name="Зачтено без заполнения", value=f"<@{st['waived_by']}>")
        await inter.response.send_message(embed=e, ephemeral=True)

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
    bot.add_dynamic_items(QuestButton, QuestJudge)
    await bot.add_cog(Quests(bot))
