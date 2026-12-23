# -*- coding: utf-8 -*-
"""Обращения к руководству: кнопка в 📬・руководству → приватная ветка «автор + руководство».
Анонимно: текст уходит в совет без имени, руководство отвечает через бота — автор получает ответ в ЛС."""
import logging
import time
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from core import addressing, config
from core.botcore import now, now_iso, parse_dt, safe_dm

KINDS = {
    "complaint": ("⚠️", "Жалоба", discord.ButtonStyle.danger, "На кого и за что? Что произошло, когда, есть ли доказательства"),
    "question": ("❓", "Вопрос", discord.ButtonStyle.primary, "Что хочешь узнать у руководства?"),
    "request": ("🙏", "Просьба", discord.ButtonStyle.secondary, "О чём просишь: отпуск, перевод, помощь, повышение…"),
    "idea": ("💡", "Предложение", discord.ButtonStyle.success, "Что предлагаешь изменить или добавить в семье?"),
    "anon": ("🕶", "Анонимно", discord.ButtonStyle.secondary, "Руководство не увидит, кто ты. Ответ придёт в ЛС от бота"),
}
COOLDOWN = 600
log = logging.getLogger("family-bot.appeals")
ANSWER_SEC = 24 * 3600  # столько после ответа руководства ЛС автора не считаем ответом «от имени» кому-то другому
ANSWERS_MAX = 3         # сколько раз можно ответить анонимно на один ответ руководства
# ответы руководства анониму: на какое ЛС он отвечает. Автора здесь не храним — он в appeals (стирается из копий базы)
SCHEMA = """CREATE TABLE IF NOT EXISTS appeal_replies(
    msg_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL, appeal_id INTEGER NOT NULL, ts INTEGER,
    told INTEGER DEFAULT 0, answers INTEGER DEFAULT 0);"""


def recent_reply(db, user_id):
    """Последний ответ руководства на анонимное обращение этого человека за сутки или None."""
    db.c.executescript(SCHEMA)
    return db.one("SELECT r.* FROM appeal_replies r JOIN appeals a ON a.id=r.appeal_id WHERE a.user_id=? AND a.anon=1 "
                  "AND r.ts>? ORDER BY r.ts DESC LIMIT 1", user_id, int(time.time()) - ANSWER_SEC)


def about_title(aid):
    """Заголовок служебных ЛС анониму — тот же, что у ответа: переписка скрыта на пульте (core/webdm.ANON)."""
    return f"✉️ Ответ руководства на твоё обращение №{aid}"


def lead_mentions(bot, guild):
    return " ".join(r.mention for r in (bot.role(guild, k) for k in ("leader", "deputy", "council")) if r)


class AppealModal(discord.ui.Modal):
    def __init__(self, kind):
        emoji, name, _, hint = KINDS[kind]
        super().__init__(title=f"{emoji} {name} — руководству семьи"[:45])
        self.kind = kind
        self.topic = discord.ui.TextInput(label="Тема", max_length=80, placeholder="Коротко, в двух-трёх словах")
        self.text = discord.ui.TextInput(label="Подробно", style=discord.TextStyle.paragraph, max_length=1800,
                                         placeholder=hint[:100])
        self.add_item(self.topic)
        self.add_item(self.text)

    async def on_submit(self, inter: discord.Interaction):
        await inter.client.get_cog("Appeals").create(inter, self.kind, str(self.topic), str(self.text))


class AppealButton(discord.ui.DynamicItem[discord.ui.Button], template=r"appeal:new:(?P<kind>[a-z]+)"):
    def __init__(self, kind):
        emoji, name, style, _ = KINDS[kind]
        super().__init__(discord.ui.Button(label=name, emoji=emoji, style=style, custom_id=f"appeal:new:{kind}"))
        self.kind = kind

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["kind"]) if match["kind"] in KINDS else None

    async def callback(self, inter: discord.Interaction):
        last = inter.client.db.one("SELECT created_at FROM appeals WHERE guild_id=? AND user_id=? ORDER BY id DESC",
                                   inter.guild.id, inter.user.id)
        if last and (now() - parse_dt(last["created_at"])).total_seconds() < COOLDOWN:
            return await inter.response.send_message("⏳ Новое обращение можно отправить через 10 минут после "
                                                     "предыдущего. Дополнить старое — напиши в его ветку.",
                                                     ephemeral=True)
        await inter.response.send_modal(AppealModal(self.kind))


class AppealAction(discord.ui.DynamicItem[discord.ui.Button], template=r"appeal:(?P<a>close|reply|reopen):(?P<id>\d+)"):
    LABELS = {"close": ("Закрыть", "✅", discord.ButtonStyle.success),
              "reply": ("Ответить автору", "✉️", discord.ButtonStyle.primary),
              "reopen": ("Открыть снова", "↩️", discord.ButtonStyle.secondary)}

    def __init__(self, a, aid):
        label, emoji, style = self.LABELS[a]
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style, custom_id=f"appeal:{a}:{aid}"))
        self.a, self.aid = a, aid

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["a"], int(match["id"]))

    async def callback(self, inter: discord.Interaction):
        bot = inter.client
        if not bot.has(inter.user, config.LEAD):
            return await inter.response.send_message("⛔ Только для руководства.", ephemeral=True)
        row = bot.db.one("SELECT * FROM appeals WHERE id=?", self.aid)
        if not row:
            return await inter.response.send_message("Обращение не найдено.", ephemeral=True)
        cog = bot.get_cog("Appeals")
        if self.a == "reply":
            return await inter.response.send_modal(ReplyModal(self.aid))
        if self.a == "close":
            await cog.close(inter, row)
        else:
            bot.db.q("UPDATE appeals SET status='open', closed_by=NULL, closed_at=NULL WHERE id=?", self.aid)
            await inter.response.edit_message(view=cog.controls(row, closed=False))
            if row["thread_id"]:
                th = inter.guild.get_thread(row["thread_id"])
                if th:
                    try:
                        await th.edit(archived=False, locked=False)
                    except discord.HTTPException:
                        pass


class AnonAnswer(discord.ui.DynamicItem[discord.ui.Button], template=r"appealans:(?P<id>\d+)"):
    """Под ответом руководства в ЛС: ответить, не называя себя."""

    def __init__(self, aid):
        super().__init__(discord.ui.Button(label="Ответить анонимно", emoji="🕶", style=discord.ButtonStyle.primary,
                                           custom_id=f"appealans:{aid}"))
        self.aid = aid

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(int(match["id"]))

    async def callback(self, inter: discord.Interaction):
        bot: Any = inter.client
        row = bot.db.one("SELECT * FROM appeals WHERE id=? AND user_id=? AND anon=1", self.aid, inter.user.id)
        if not row:
            return await inter.response.send_message("Обращение не найдено.", ephemeral=True)
        await inter.response.send_modal(AnonAnswerModal(self.aid))


class AnonAnswerModal(discord.ui.Modal, title="🕶 Ответ руководству без имени"):
    text: discord.ui.TextInput = discord.ui.TextInput(label="Что передать (имя не указывается)", style=discord.TextStyle.paragraph,
                                                      max_length=1800)

    def __init__(self, aid):
        super().__init__()
        self.aid = aid

    async def on_submit(self, inter: discord.Interaction):
        await inter.response.defer(ephemeral=True)
        bot: Any = inter.client
        said = await bot.get_cog("Appeals").pass_on(self.aid, inter.user.id, str(self.text))
        await inter.followup.send(said, ephemeral=True)


class ReplyModal(discord.ui.Modal, title="✉️ Ответ на анонимное обращение"):
    text = discord.ui.TextInput(label="Ответ (придёт автору в ЛС от бота)", style=discord.TextStyle.paragraph,
                                max_length=1800)

    def __init__(self, aid):
        super().__init__()
        self.aid = aid

    async def on_submit(self, inter: discord.Interaction):
        bot: Any = inter.client
        row = bot.db.one("SELECT * FROM appeals WHERE id=?", self.aid)
        if not row:
            return await inter.response.send_message("Обращение не найдено.", ephemeral=True)
        user = bot.get_user(row["user_id"])
        if not user:
            try:
                user = await bot.fetch_user(row["user_id"])
            except (discord.HTTPException, TypeError):
                user = None
        e = bot.embed(f"✉️ Ответ руководства на твоё обращение №{self.aid}",
                      f"**Тема:** {row['topic']}\n\n{self.text}", config.COLOR, inter.guild)
        e.set_footer(text=f"Семья {bot.family(inter.guild)['name']} · ответ от руководства (кто именно — не указывается)")
        e.add_field(name="Хочешь ответить?", value="Нажми «🕶 Ответить анонимно» — передам руководству без имени.")
        v = discord.ui.View(timeout=None)
        v.add_item(AnonAnswer(self.aid))
        ok = False
        try:
            if user:
                sent = await user.send(embed=e, view=v)
                ok = True
                bot.db.q("INSERT OR REPLACE INTO appeal_replies(msg_id, guild_id, appeal_id, ts) VALUES(?,?,?,?)",
                         sent.id, row["guild_id"], self.aid, int(time.time()))
        except discord.HTTPException as err:
            log.info("Ответ на анонимное обращение №%s не доставлен: %s", self.aid, err)
        await inter.response.send_message(
            embed=bot.embed(None, f"✉️ **Ответ отправлен** ({inter.user.mention}):\n>>> {self.text}", config.GREEN)
            if ok else bot.embed(None, "⚠️ Не удалось доставить: у автора закрыты ЛС.", 0xFB8C00))


class Appeals(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        bot.db.c.executescript(SCHEMA)

    async def pass_on(self, aid, user_id, text):
        """Анонимный ответ автора — в совет, без имени. → что сказать автору."""
        bot, db = self.bot, self.bot.db
        row = db.one("SELECT * FROM appeals WHERE id=? AND user_id=? AND anon=1", aid, user_id)
        last = row and db.one("SELECT * FROM appeal_replies WHERE appeal_id=? ORDER BY ts DESC LIMIT 1", aid)
        g = bot.get_guild(row["guild_id"]) if row else None
        desk = bot.ch(g, "council_chat") if g else None
        if not last or not desk:
            return "❌ Не могу передать: обращение или канал совета не найдены."
        if last["answers"] >= ANSWERS_MAX:
            return "Я уже передал несколько твоих ответов. Подожди, пока руководство ответит, или напиши новое обращение."
        try:
            await desk.send(embed=bot.embed(f"🕶 Автор анонимного обращения №{aid} ответил",
                                            f"**Тема:** {row['topic']}\n\n>>> {text[:1800]}", 0x546E7A, g),
                            view=self.controls(row, row["status"] == "closed"))
        except discord.HTTPException as err:
            log.warning("Анонимный ответ по обращению №%s не ушёл в совет: %s", aid, err)
            return "❌ Не вышло передать — попробуй чуть позже."
        db.q("UPDATE appeal_replies SET answers=answers+1, told=1 WHERE msg_id=?", last["msg_id"])
        return f"🕶 Передал руководству по обращению №{aid}. Имя не указано."

    async def dm_answer(self, message, text):
        """ЛС автора анонимного обращения. Reply на ответ руководства — передаём без имени; просто текст — один раз
        объясняем, как ответить анонимно. → True, если сообщение на этом разобрано."""
        db, uid = self.bot.db, message.author.id
        ref = getattr(getattr(message, "reference", None), "message_id", None)
        if ref:
            r = db.one("SELECT r.* FROM appeal_replies r JOIN appeals a ON a.id=r.appeal_id WHERE r.msg_id=? AND "
                       "a.user_id=? AND a.anon=1", ref, uid)
            if not r:
                return False
            said = await self.pass_on(r["appeal_id"], uid, text)
        else:
            r = recent_reply(db, uid)
            if not r or r["told"] or addressing.called(text):
                return False
            db.q("UPDATE appeal_replies SET told=1 WHERE msg_id=?", r["msg_id"])
            said = ("Это сообщение я **никому не передал**. Если это ответ на анонимное обращение — нажми «🕶 Ответить "
                    "анонимно»: руководство получит текст без имени. Отвечаешь на другое письмо — ответь прямо на него "
                    "(Reply). А если ты мне — просто напиши ещё раз.")
        v = discord.ui.View(timeout=None)
        v.add_item(AnonAnswer(r["appeal_id"]))
        await message.channel.send(embed=self.bot.embed(about_title(r["appeal_id"]), said, 0x546E7A), view=v)
        return True

    def controls(self, row, closed):
        v = discord.ui.View(timeout=None)
        if row["anon"] and not closed:
            v.add_item(AppealAction("reply", row["id"]))
        v.add_item(AppealAction("reopen" if closed else "close", row["id"]))
        return v

    def card(self, guild, row, author=None):
        emoji, name, *_ = KINDS[row["kind"]]
        who = "🕶 **Аноним** — имя скрыто даже от руководства" if row["anon"] else f"**От:** {author.mention}"
        e = self.bot.embed(f"{emoji} {name} №{row['id']} · {row['topic']}",
                           f"{who}\n\n>>> {row['text']}", 0x546E7A if row["anon"] else config.COLOR, guild)
        e.timestamp = parse_dt(row["created_at"])
        return e

    async def create(self, inter, kind, topic, text):
        bot, g, user = self.bot, inter.guild, inter.user
        anon = kind == "anon"
        await inter.response.defer(ephemeral=True, thinking=True)
        cur = bot.db.q("INSERT INTO appeals(guild_id, user_id, kind, anon, topic, text, created_at) VALUES(?,?,?,?,?,?,?)",
                       g.id, user.id, kind, int(anon), topic[:80], text[:1800], now_iso())
        row = bot.db.one("SELECT * FROM appeals WHERE id=?", cur.lastrowid)
        if anon:
            desk = bot.ch(g, "council_chat")
            if not desk:
                return await inter.followup.send("❌ Канал совета не найден — пусть руководство запустит /настройка.",
                                                 ephemeral=True)
            msg = await desk.send(content=lead_mentions(bot, g), embed=self.card(g, row),
                                  view=self.controls(row, False), allowed_mentions=discord.AllowedMentions(roles=True))
            bot.db.q("UPDATE appeals SET message_id=? WHERE id=?", msg.id, row["id"])
            return await inter.followup.send(f"🕶 Обращение №{row['id']} отправлено анонимно. Руководство не видит, кто "
                                             "ты. Если ответят — ответ придёт в ЛС от бота.", ephemeral=True)
        base = bot.ch(g, "appeals") or inter.channel
        try:
            th = await base.create_thread(name=f"{KINDS[kind][0]} №{row['id']} · {topic}"[:100],
                                          type=discord.ChannelType.private_thread, invitable=False,
                                          auto_archive_duration=10080)
            await th.add_user(user)
        except discord.HTTPException:
            return await inter.followup.send("❌ Не получилось создать ветку. Попроси руководство проверить права бота.",
                                             ephemeral=True)
        msg = await th.send(content=f"{user.mention} {lead_mentions(bot, g)}", embed=self.card(g, row, user),
                            view=self.controls(row, False),
                            allowed_mentions=discord.AllowedMentions(roles=True, users=True))
        await th.send("Эту ветку видишь только ты и руководство. Можно дописать подробности и приложить скриншоты.")
        bot.db.q("UPDATE appeals SET thread_id=?, message_id=? WHERE id=?", th.id, msg.id, row["id"])
        await bot.log(g, f"📬 Обращение №{row['id']} ({KINDS[kind][1].lower()}) от {user.mention}: {th.mention}")
        await inter.followup.send(f"✅ Обращение №{row['id']} создано: {th.mention}", ephemeral=True)

    async def close(self, inter, row):
        bot = self.bot
        bot.db.q("UPDATE appeals SET status='closed', closed_by=?, closed_at=? WHERE id=?",
                 inter.user.id, now_iso(), row["id"])
        await inter.response.edit_message(view=self.controls(row, closed=True))
        note = f"✅ Обращение закрыл(а) {inter.user.mention}."
        if row["anon"]:
            await inter.followup.send(note)
            return
        th = inter.guild.get_thread(row["thread_id"]) if row["thread_id"] else None
        if th:
            try:
                await th.send(note + " Если вопрос не решён — создай новое обращение.")
                await th.edit(archived=True, locked=True)
            except discord.HTTPException:
                pass
        author = inter.guild.get_member(row["user_id"])
        if author:
            await safe_dm(author, f"✅ Твоё обращение №{row['id']} «{row['topic']}» рассмотрено и закрыто руководством "
                                  f"семьи {config.FAMILY}.")

    async def post_panels(self, guild, repost):
        bot = self.bot

        async def panel():
            v = discord.ui.View(timeout=None)
            for k in KINDS:
                v.add_item(AppealButton(k))
            e = bot.embed("📬 Написать руководству",
                          "Есть жалоба, вопрос, просьба или идея — нажми кнопку и опиши.\n\n"
                          "⚠️ **Жалоба** — на участника, ситуацию, нарушение\n"
                          "❓ **Вопрос** — что угодно к Главе и совету\n"
                          "🙏 **Просьба** — отпуск, перевод, помощь, повышение\n"
                          "💡 **Предложение** — как сделать семью лучше\n"
                          "🕶 **Анонимно** — руководство не узнает, кто написал. Ответ придёт в ЛС от бота\n\n"
                          "Бот создаст **приватную ветку**: её видишь только ты и руководство. "
                          "Ничего не потеряется в личках — каждое обращение под номером.",
                          config.COLOR, guild)
            return {"embed": e, "view": v}

        await bot.panel_once(guild, "appeals", "appeals", repost, panel, version=1)

    @app_commands.command(name="обращения", description="Открытые обращения к руководству")
    @app_commands.default_permissions(moderate_members=True)
    async def list_cmd(self, inter: discord.Interaction):
        if not self.bot.has(inter.user, config.LEAD):
            return await inter.response.send_message("⛔ Только для руководства.", ephemeral=True)
        rows = self.bot.db.all("SELECT * FROM appeals WHERE guild_id=? AND status='open' ORDER BY id DESC LIMIT 25",
                               inter.guild.id)
        lines = []
        for r in rows:
            emoji, name, *_ = KINDS[r["kind"]]
            where = f"<#{r['thread_id']}>" if r["thread_id"] else "в совете (анонимно)"
            lines.append(f"{emoji} **№{r['id']}** {r['topic']} — {where} · <t:{int(parse_dt(r['created_at']).timestamp())}:R>")
        total = self.bot.db.one("SELECT COUNT(*) n FROM appeals WHERE guild_id=?", inter.guild.id)["n"]
        await inter.response.send_message(embed=self.bot.embed(
            f"📬 Открытые обращения: {len(rows)}", "\n".join(lines) or "Всё разобрано 👌",
            config.COLOR, inter.guild).set_footer(text=f"Всего обращений за всё время: {total}"), ephemeral=True)


async def setup(bot):
    bot.add_dynamic_items(AppealButton, AppealAction, AnonAnswer)
    await bot.add_cog(Appeals(bot))
