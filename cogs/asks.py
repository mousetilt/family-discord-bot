# -*- coding: utf-8 -*-
"""Вопрос «да/нет» в ЛС: «Швейцар, спроси всех, кто идёт в армию, готовы ли 1 декабря в 20:00».

Каждому — ЛС с вопросом и кнопками «✅ Да» / «❌ Нет». «Нет» → окно «Почему?». Каждый ответ сразу уходит автору в
ЛС; у автора — сводка с кнопкой «📊 Итоги» (готовы · не могут и почему · молчат). Передумал — жмёт другую кнопку.
Кому: названные люди · выбравшие вариант в последнем распределении («армия») · отметившиеся в «кто где работает»
(«МВД») · вся семья. Кнопки постоянные (переживают перезапуск), всё — по guild_id."""
import json
import logging
import re
import time

import discord
from discord import app_commands
from discord.ext import commands

from core import config
from core.botcore import MAIL_NOW, mail_out, not_reached, safe_dm, staff_only
from core.family import keep

log = logging.getLogger("family-bot.asks")

SCHEMA = """
CREATE TABLE IF NOT EXISTS dm_asks(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, author_id INTEGER NOT NULL, question TEXT,
    target TEXT, created INTEGER);
CREATE TABLE IF NOT EXISTS dm_ask_answers(
    ask_id INTEGER NOT NULL, guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, answer TEXT, reason TEXT,
    ts INTEGER, PRIMARY KEY(ask_id, user_id));
"""
FAMILY_WORDS = {"все", "всем", "всех", "семья", "семье", "вся семья", "всей семье", "family"}


def bare(s):
    return re.sub(r"[^\w\s]", "", str(s or "")).strip().lower().replace("ё", "е")


def group_members(bot, guild, group):
    """Кто такие «армия», «МВД», «вся семья» → ([members], подпись) или ([], почему не нашёл)."""
    g = bare(group)
    if not g:
        return [], "не понял, кому"
    fam = {m.id: m for m in bot.family_members(guild)}
    if g in FAMILY_WORDS:
        return list(fam.values()), "вся семья"
    # 1) последнее распределение, где есть такой вариант
    for post in bot.db.all("SELECT * FROM choice_posts WHERE guild_id=? ORDER BY id DESC LIMIT 10", guild.id):
        opts = json.loads(post["options"] or "[]")
        idx = next((i for i, o in enumerate(opts) if bare(o) == g or g in bare(o) or (bare(o) and bare(o) in g)), None)
        if idx is None:
            continue
        ids = [r["user_id"] for r in bot.db.all("SELECT user_id FROM choice_votes WHERE post_id=? AND option=?",
                                                post["id"], idx)]
        people = [fam[i] for i in ids if i in fam]
        if people:
            return people, f"выбрали «{opts[idx]}» в распределении «{post['title']}»"
    # 2) «кто где работает»
    try:
        from cogs.jobs import find_job, jobs_of
        jobs = [r["job"] for r in bot.db.all("SELECT DISTINCT job FROM member_jobs WHERE guild_id=?", guild.id)]
        j = find_job(list(dict.fromkeys(jobs_of(bot, guild) + jobs)), group)
        if j:
            ids = [r["user_id"] for r in bot.db.all("SELECT user_id FROM member_jobs WHERE guild_id=? AND job=?",
                                                    guild.id, j)]
            people = [fam[i] for i in ids if i in fam]
            if people:
                return people, f"работают: {j}"
    except Exception:  # noqa: BLE001
        log.exception("Вопрос в ЛС: сбой поиска по местам работы")
    return [], f"не нашёл, кто такие «{group}» — ни в распределении, ни в «кто где работает»"


def answer_view(ask_id, chosen=None):
    v = discord.ui.View(timeout=None)
    v.add_item(AnswerButton(ask_id, "y", chosen == "yes"))
    v.add_item(AnswerButton(ask_id, "n", chosen == "no"))
    return v


def results_view(ask_id):
    v = discord.ui.View(timeout=None)
    v.add_item(ResultsButton(ask_id))
    return v


class AnswerButton(discord.ui.DynamicItem[discord.ui.Button], template=r"ask:(?P<id>\d+):(?P<a>[yn])"):
    def __init__(self, ask_id, a, chosen=False):
        yes = a == "y"
        super().__init__(discord.ui.Button(
            label=("Да" if yes else "Нет") + (" · твой ответ" if chosen else ""), emoji="✅" if yes else "❌",
            style=discord.ButtonStyle.success if yes else discord.ButtonStyle.danger, custom_id=f"ask:{ask_id}:{a}"))
        self.ask_id, self.a = int(ask_id), a

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["id"], match["a"])

    async def callback(self, inter: discord.Interaction):
        cog = inter.client.get_cog("Asks")
        if not cog:
            return
        if self.a == "y":
            await cog.answer(inter, self.ask_id, "yes")
        else:
            if not cog.row(self.ask_id, inter.user.id):
                return await inter.response.send_message("Этот вопрос не тебе.", ephemeral=True)
            await inter.response.send_modal(ReasonModal(cog, self.ask_id))


class ResultsButton(discord.ui.DynamicItem[discord.ui.Button], template=r"askr:(?P<id>\d+)"):
    def __init__(self, ask_id):
        super().__init__(discord.ui.Button(label="Итоги", emoji="📊", style=discord.ButtonStyle.primary,
                                           custom_id=f"askr:{ask_id}"))
        self.ask_id = int(ask_id)

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["id"])

    async def callback(self, inter: discord.Interaction):
        cog = inter.client.get_cog("Asks")
        if cog:
            await cog.show_results(inter, self.ask_id)


class ReasonModal(discord.ui.Modal, title="Почему не получится?"):
    reason = discord.ui.TextInput(label="Почему? (руководство увидит ответ)", style=discord.TextStyle.paragraph,
                                  max_length=500, placeholder="работаю в это время, уезжаю, другое…")

    def __init__(self, cog, ask_id):
        super().__init__(timeout=1800)
        self.cog, self.ask_id = cog, ask_id

    async def on_submit(self, inter: discord.Interaction):
        await self.cog.answer(inter, self.ask_id, "no", self.reason.value)


class Asks(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        bot.db.c.executescript(SCHEMA)

    def row(self, ask_id, uid):
        return self.bot.db.one("SELECT * FROM dm_ask_answers WHERE ask_id=? AND user_id=?", ask_id, uid)

    def summary(self, ask_id):
        rows = self.bot.db.all("SELECT answer FROM dm_ask_answers WHERE ask_id=?", ask_id)
        yes = sum(r["answer"] == "yes" for r in rows)
        no = sum(r["answer"] == "no" for r in rows)
        return yes, no, len(rows) - yes - no

    # ---------- рассылка ----------
    async def send(self, guild, author, question, people, target=""):
        """Разослать вопрос. Немногим — сразу, большой группе — в фоне с паузами. → текст отчёта автору."""
        question = " ".join(str(question or "").split())[:1500]
        people = [m for m in dict.fromkeys(people) if m and not m.bot]
        if not question:
            return "❌ Не понял, что спросить."
        if not people:
            return "❌ Некому отправить."
        db = self.bot.db
        db.q("INSERT INTO dm_asks(guild_id, author_id, question, target, created) VALUES(?,?,?,?,?)",
             guild.id, author.id, question, target[:200], int(time.time()))
        ask_id = db.one("SELECT MAX(id) m FROM dm_asks WHERE guild_id=?", guild.id)["m"]
        for m in people:  # записываем всех сразу: в итогах видно и тех, до кого письмо ещё идёт
            db.q("INSERT OR IGNORE INTO dm_ask_answers(ask_id, guild_id, user_id, ts) VALUES(?,?,?,?)",
                 ask_id, guild.id, m.id, int(time.time()))
        if len(people) <= MAIL_NOW:
            return await self.deliver(guild, author, question, people, target, ask_id)
        self.bot.spawn(self.deliver(guild, author, question, people, target, ask_id), name="ask-group")
        return (f"❓ Отправляю вопрос в ЛС {len(people)} чел. ({target or 'выбранные'}) — примерно "
                f"{max(1, round(len(people) / 60))} мин. Ответы и итог рассылки пришлю тебе в ЛС.")

    async def deliver(self, guild, author, question, people, target, ask_id):
        """Сама рассылка и сводка автору: сколько дошло и до кого нет."""
        db = self.bot.db
        words, target = keep(db, guild.id, question), keep(db, guild.id, target)

        async def one(m):
            e = self.bot.embed(f"❓ Вопрос от руководства семьи {self.bot.family(guild)['name']}", words,
                               config.COLOR, guild)
            e.set_author(name=author.display_name, icon_url=author.display_avatar.url)
            e.set_footer(text="Ответь кнопкой ниже · передумаешь — нажми другую")
            await m.send(embed=e, view=answer_view(ask_id))
        closed = await mail_out(people, one)
        for m in closed:
            db.q("UPDATE dm_ask_answers SET answer='closed' WHERE ask_id=? AND user_id=?", ask_id, m.id)
        ok = len(people) - len(closed)
        e = self.bot.embed("❓ Вопрос разослан", f"**{words[:500]}**\n\nКому: {target or 'выбранным'} · "
                                                 f"доставлено **{ok}** из {len(people)}.\n"
                                                 "Каждый ответ пришлю сюда в ЛС. Все сразу — кнопка «📊 Итоги».",
                           config.COLOR, guild)
        if closed:
            e.add_field(name=f"🔒 Закрыта личка ({len(closed)})", value=", ".join(m.mention for m in closed)[:1000],
                        inline=False)
        await safe_dm(author, embed=e, view=results_view(ask_id))
        return (f"❓ Спросил {ok} из {len(people)} ({target or 'выбранные'}). Ответы буду присылать тебе в ЛС, "
                "итоги — кнопкой «📊 Итоги» там же." + (f" {not_reached(closed)}" if closed else ""))

    # ---------- ответы ----------
    async def answer(self, inter, ask_id, ans, reason=None):
        db = self.bot.db
        ask = db.one("SELECT * FROM dm_asks WHERE id=?", ask_id)
        r = self.row(ask_id, inter.user.id)
        if not ask or not r:
            return await inter.response.send_message("Этот вопрос не тебе.", ephemeral=True)
        reason = " ".join(str(reason or "").split())[:500] or None
        if (r["answer"], r["reason"]) == (ans, reason):  # та же кнопка ещё раз — автору второе письмо ни к чему
            return await inter.response.send_message("Уже записал — руководство твой ответ видит.", ephemeral=inter.guild is not None)
        changed = r["answer"] in ("yes", "no") and r["answer"] != ans
        db.q("UPDATE dm_ask_answers SET answer=?, reason=?, ts=? WHERE ask_id=? AND user_id=?",
             ans, reason, int(time.time()), ask_id, inter.user.id)
        text = "✅ Записал: **готов**. Передал руководству." if ans == "yes" else \
            "❌ Записал: **не получится** — и причину. Передал руководству."
        try:
            if inter.message is not None:
                await inter.response.edit_message(view=answer_view(ask_id, ans))
                await inter.followup.send(text)
            else:
                await inter.response.send_message(text)
        except discord.HTTPException:
            pass
        guild = self.bot.get_guild(ask["guild_id"])
        author = guild.get_member(ask["author_id"]) if guild else None
        if not author:
            return
        who = guild.get_member(inter.user.id)
        name = who.display_name if who else str(inter.user)
        yes, no, wait = self.summary(ask_id)
        mark = "✅ готов" if ans == "yes" else "❌ не может"
        desc = f"**{name}** {inter.user.mention} — {mark}" + (" *(передумал)*" if changed else "")
        if ans == "no":
            desc += f"\n**Почему:** {keep(db, guild.id, reason) or '—'}"
        desc += f"\n\n❓ {keep(db, guild.id, ask['question'][:300])}\n\nГотовы **{yes}** · не могут **{no}** · ещё молчат **{wait}**"
        e = self.bot.embed("💬 Ответ на твой вопрос", desc, config.GREEN if ans == "yes" else config.RED, guild)
        await safe_dm(author, embed=e, view=results_view(ask_id))

    def results_embed(self, guild, ask):
        rows = self.bot.db.all("SELECT * FROM dm_ask_answers WHERE ask_id=? ORDER BY ts", ask["id"])

        def who(uid):
            m = guild.get_member(uid)
            return m.mention if m else f"id{uid}"
        yes = [who(r["user_id"]) for r in rows if r["answer"] == "yes"]
        no = [f"{who(r['user_id'])} — {r['reason'] or '—'}" for r in rows if r["answer"] == "no"]
        wait = [who(r["user_id"]) for r in rows if r["answer"] not in ("yes", "no", "closed")]
        closed = [who(r["user_id"]) for r in rows if r["answer"] == "closed"]
        e = self.bot.embed("📊 Итоги вопроса", keep(self.bot.db, guild.id, f"❓ **{ask['question'][:600]}**\nКому: {ask['target'] or '—'}"),
                           config.GOLD, guild)

        def field(name, items, sep):
            if items:
                val = sep.join(items)
                e.add_field(name=f"{name} ({len(items)})",
                            value=val if len(val) <= 1024 else val[:1000].rsplit(sep, 1)[0] + sep + "…",
                            inline=False)
        field("✅ Готовы", yes, ", ")
        field("❌ Не могут", [f"• {x}" for x in no], "\n")
        field("⏳ Ещё не ответили", wait, ", ")
        field("🔒 Закрыта личка", closed, ", ")
        return e

    async def show_results(self, inter, ask_id):
        ask = self.bot.db.one("SELECT * FROM dm_asks WHERE id=?", ask_id)
        guild = self.bot.get_guild(ask["guild_id"]) if ask else None
        if not guild:
            return await inter.response.send_message("Вопрос не найден.", ephemeral=True)
        me = guild.get_member(inter.user.id)
        if inter.user.id != ask["author_id"] and not (me and self.bot.has(me, config.LEAD)):
            return await inter.response.send_message("⛔ Итоги видит тот, кто спрашивал, и руководство.",
                                                     ephemeral=True)
        await inter.response.send_message(embed=self.results_embed(guild, ask),
                                          ephemeral=inter.guild is not None)

    # ---------- команда ----------
    async def group_auto(self, inter: discord.Interaction, current: str):
        opts = ["вся семья"]
        for post in self.bot.db.all("SELECT options FROM choice_posts WHERE guild_id=? ORDER BY id DESC LIMIT 3",
                                    inter.guild.id):
            opts += json.loads(post["options"] or "[]")
        try:
            from cogs.jobs import jobs_of
            opts += jobs_of(self.bot, inter.guild)
        except Exception:  # noqa: BLE001
            pass
        cur = bare(current)
        return [app_commands.Choice(name=o[:100], value=o[:100]) for o in dict.fromkeys(opts) if cur in bare(o)][:25]

    @app_commands.default_permissions(manage_messages=True)
    @app_commands.command(name="спросить", description="Вопрос «да/нет» в ЛС с кнопками — ответы и причины придут тебе")
    @app_commands.rename(question="вопрос", group="кому", member="участник")
    @app_commands.describe(group="Армия, Вести, МВД (по распределению или «кто где работает») или «вся семья»",
                           member="Или одному человеку")
    @app_commands.autocomplete(group=group_auto)
    @staff_only(config.LEAD)
    async def ask_cmd(self, inter: discord.Interaction, question: str, group: str | None = None,
                      member: discord.Member | None = None):
        if member:
            people, label = [member], member.display_name
        elif group:
            people, label = group_members(self.bot, inter.guild, group)
            if not people:
                return await inter.response.send_message(f"❌ {label}.", ephemeral=True)
        else:
            return await inter.response.send_message("Укажи, кому: `кому` (армия, МВД, вся семья) или `участник`.",
                                                      ephemeral=True)
        await inter.response.defer(ephemeral=True, thinking=True)
        await inter.followup.send(await self.send(inter.guild, inter.user, question, people, label), ephemeral=True)


async def setup(bot):
    bot.add_dynamic_items(AnswerButton, ResultsButton)
    await bot.add_cog(Asks(bot))
