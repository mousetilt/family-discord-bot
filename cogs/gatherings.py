# -*- coding: utf-8 -*-
"""Сборы семьи: карточка с кнопками «Иду / Возможно / Не смогу» и лимитом мест.
• events:discord — у сбора со временем ещё и событие сервера Discord (видно в шапке сервера, Discord сам напоминает
  отметившимся «Интересно»). «Интересно» в событии = «Иду» на карточке (d["via_event"] — кого так добавили).
• events:results — через 10 минут после начала: итоги (кто пришёл) ответом на карточку + кнопка «Премия пришедшим»
  (выплата из казны, только TREASURY).
• events:dm — за час до начала: ЛС отметившимся «Иду»/«Возможно» с кнопками «Приду» / «Не смогу» (меняют карточку).
• Отмена (cancel): кнопка «Отменить сбор» (автор, руководство) или удаление карточки. checked="cancelled", ts=None (был в
  was) — поэтому напоминания, сводки и явка такой сбор не видят; записавшимся — одно ЛС «отменён».
• Перенос (move): кнопка «Перенести» (автор, руководство) — новое время на карточке, в событии Discord и в голосовом напоминании, записавшимся — ЛС с
  кнопками «Приду / Не смогу»: их «Иду» было про старое время.
• upcoming() — ближайшие сборы строками (речь «какие сборы на неделе», утренняя сводка)."""
import asyncio
import datetime as dt
import json
import logging
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core import config, livepanel
from core.botcore import ONLY_USERS, guarded, mail_out, now, now_iso, safe_dm, staff_only
from core.family import keep
from core.parse import parse_when as _parse_when

log = logging.getLogger("family-bot.gather")
REMIND_BEFORE = 15 * 60   # за сколько до начала пинговать тех, кто отметился «Иду»
DM_BEFORE = 60 * 60       # за сколько до начала — ЛС с кнопками «Приду / Не смогу»
EVENT_LEN = 2 * 3600      # событие Discord «снаружи» обязано иметь конец — считаем, что сбор идёт 2 часа
CANCEL_TELL = 24 * 3600   # отменён сбор без точного времени: старше суток — уже прошёл, людям не пишем
NOW_TELL = 2 * 3600       # сбор «сейчас»: через 2 часа он уже прошёл
CHECK_AFTER = 10 * 60     # через сколько после начала отмечать, кто реально пришёл в войс


def parse_when(text, base=None):
    """Время сбора по часовому поясу семьи → datetime (UTC) или None. Общий разборщик (core/parse.py):
    до 30 дней вперёд, начавшийся 5 минут назад сбор — ещё «сейчас»."""
    return _parse_when(text, base, max_days=30, grace_min=5)


def card_channel(bot, g, d):
    """Канал, где висит карточка сбора: канал сборов в настройках могли сменить (старые записи канал не помнят)."""
    return g.get_channel_or_thread(d["ch"]) if d.get("ch") else bot.ch(g, "gather")


def when_note(when):
    """Время не разобрали — организатор должен знать: сбор есть, а напоминаний и явки не будет."""
    return "" if "сейчас" in str(when).lower() or parse_when(when) else (
        f"\n⚠️ Не понял время «{str(when)[:60]}» — напоминаний, события и отметки явки не будет. Удали карточку и создай "
        "сбор заново, например: «завтра 20:00», «31 декабря в 21:00», «через неделю в 20:00».")


RSVP = {"yes": ("Иду", "✅", discord.ButtonStyle.success),
        "maybe": ("Возможно", "🤔", discord.ButtonStyle.secondary),
        "no": ("Не смогу", "❌", discord.ButtonStyle.danger)}


def event_embed(bot, d, guild):
    off = d.get("checked") == "cancelled"
    ts = d.get("ts") or d.get("was")
    exact = f" — <t:{ts}:F> (<t:{ts}:R>)" if ts else ""
    what, when, where = (keep(bot.db, guild.id, d.get(k)) for k in ("what", "when", "where"))  # «против Ульяновых» у другой семьи — как написано
    e = bot.embed(f"❌ СБОР ОТМЕНЁН: {what}" if off else f"📣 СБОР: {what}",
                  f"🕐 **Когда:** {when}{exact}" + (f" · было <t:{d['moved']}:f>" if d.get("moved") and not off else "") + f"\n📍 **Где:** {where or 'уточнится'}\n"
                  f"👤 **Организатор:** <@{d['author']}>", config.COLOR, guild)
    lim = d.get("limit") or 0
    for k, (label, emoji, _) in RSVP.items():
        users = d[k]
        title = f"{emoji} {label} ({len(users)}{'/' + str(lim) if k == 'yes' and lim else ''})"
        e.add_field(name=title, value="\n".join(f"<@{u}>" for u in users)[:1024] or "—", inline=True)
    if d.get("checked") is True and d.get("yes"):
        came = set(d.get("came") or [])
        e.add_field(name=f"📋 Пришли: {len(came)} из {len(d['yes'])}",
                    value=" ".join(f"{'✅' if u in came else '❌'}<@{u}>" for u in d["yes"])[:1024], inline=False)
    return e


def live_rows(db, after, gid=None):
    """Сборы, которые начинаются позже after (unix). Смотрим на время сбора, а не на день создания: его могли перенести далеко вперёд."""
    return db.all("SELECT message_id, guild_id, data FROM events WHERE CASE WHEN json_valid(data) THEN json_extract(data, '$.ts') END > ? "
                  "AND (? IS NULL OR guild_id=?)", after, gid, gid)


class RsvpButton(discord.ui.DynamicItem[discord.ui.Button], template=r"rsvp:(?P<k>yes|maybe|no)"):
    def __init__(self, k):
        label, emoji, style = RSVP[k]
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style, custom_id=f"rsvp:{k}"))
        self.k = k

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["k"])

    async def callback(self, inter: discord.Interaction):
        db = inter.client.db
        row = db.one("SELECT data FROM events WHERE message_id=?", inter.message.id)
        if not row:
            return await inter.response.send_message("Сбор не найден.", ephemeral=True)
        d = json.loads(row["data"])
        if d.get("checked") == "cancelled":
            return await inter.response.send_message("Этот сбор отменён.", ephemeral=True)
        if is_over(d):
            return await inter.response.send_message("Сбор уже прошёл — отметки больше не меняются.", ephemeral=True)
        err = mark(d, inter.user.id, self.k)
        if err:
            return await inter.response.send_message(err, ephemeral=True)
        db.q("UPDATE events SET data=? WHERE message_id=?", json.dumps(d), inter.message.id)
        await inter.response.edit_message(embed=event_embed(inter.client, d, inter.guild))


def is_over(d):
    """Явка отмечена или пора её отмечать: менять «Иду» поздно — иначе прогул стирается задним числом."""
    return bool(d.get("checked") or (d.get("ts") and now().timestamp() > d["ts"] + CHECK_AFTER))


def mark(d, uid, k):
    """Перенести человека в список k (yes/maybe/no) с учётом лимита мест. → None или текст отказа."""
    if k == "yes" and d.get("limit") and uid not in d["yes"] and len(d["yes"]) >= d["limit"]:
        return "😔 Мест больше нет. Отметься «Возможно»."
    for key in RSVP:
        if uid in d[key]:
            d[key].remove(uid)
    d[k].append(uid)
    return None


class DmRsvp(discord.ui.DynamicItem[discord.ui.Button], template=r"gdm:(?P<mid>\d+):(?P<k>yes|no)"):
    """Кнопки в ЛС за час до сбора: работают без сервера (сбор ищем по номеру сообщения карточки)."""

    def __init__(self, mid, k):
        label, emoji, style = ("Приду", "✅", discord.ButtonStyle.success) if k == "yes" else \
            ("Не смогу", "❌", discord.ButtonStyle.danger)
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style, custom_id=f"gdm:{mid}:{k}"))
        self.mid, self.k = int(mid), k

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["mid"], match["k"])

    async def callback(self, inter: discord.Interaction):
        bot = inter.client
        row = bot.db.one("SELECT guild_id, data FROM events WHERE message_id=?", self.mid)
        if not row:
            return await inter.response.send_message("Сбор уже не найден.", ephemeral=True)
        d = json.loads(row["data"])
        if d.get("checked") == "cancelled":
            return await inter.response.edit_message(content="Этот сбор отменён.", view=None)
        if is_over(d):
            return await inter.response.edit_message(content="Сбор уже прошёл.", view=None)
        err = mark(d, inter.user.id, self.k)
        if err:
            return await inter.response.send_message(err, ephemeral=True)
        bot.db.q("UPDATE events SET data=? WHERE message_id=?", json.dumps(d), self.mid)
        await inter.response.edit_message(
            content=(f"✅ Записал: идёшь на **{d['what']}** <t:{d['ts']}:R>." if self.k == "yes"
                     else f"❌ Понял, на **{d['what']}** не придёшь. Передумаешь — кнопка на карточке сбора."),
            view=None)
        g = bot.get_guild(row["guild_id"])
        ch = card_channel(bot, g, d) if g else None
        if ch:
            try:
                await ch.get_partial_message(self.mid).edit(embed=event_embed(bot, d, g))
            except discord.HTTPException:
                pass


class CancelGather(discord.ui.DynamicItem[discord.ui.Button], template=r"gcancel"):
    """На карточке: отменить сбор (организатор и руководство)."""

    def __init__(self):
        super().__init__(discord.ui.Button(label="Отменить сбор", emoji="🗑", style=discord.ButtonStyle.secondary,
                                           custom_id="gcancel"))

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls()

    async def callback(self, inter: discord.Interaction):
        bot: Any = inter.client
        mid = inter.message.id if inter.message else 0
        row = bot.db.one("SELECT data FROM events WHERE message_id=?", mid)
        d = json.loads(row["data"]) if row else {}
        if inter.user.id != d.get("author") and not bot.has(inter.user, config.LEAD):
            return await inter.response.send_message("⛔ Отменить сбор может организатор или руководство.", ephemeral=True)
        if not row or d.get("checked"):
            return await inter.response.send_message("Этот сбор уже прошёл или отменён.", ephemeral=True)
        await inter.response.send_message(f"Отменить сбор «{d['what']}»? Записавшимся придёт сообщение.", ephemeral=True,
                                          view=CancelConfirm(mid))


class CancelConfirm(discord.ui.View):
    def __init__(self, mid):
        super().__init__(timeout=180)
        self.mid = mid

    @discord.ui.button(label="Да, отменить", emoji="🗑", style=discord.ButtonStyle.danger)
    async def yes(self, inter: discord.Interaction, _):
        self.stop()
        bot: Any = inter.client
        await inter.response.edit_message(content="Отменяю…", view=None)
        done = await bot.get_cog("Gatherings").cancel(inter.guild, self.mid, inter.user)
        await inter.edit_original_response(content="🗑 Сбор отменён." if done else "Этот сбор уже прошёл или отменён.")


class MoveGather(discord.ui.DynamicItem[discord.ui.Button], template=r"gmove"):
    """На карточке: перенести сбор на другое время (организатор и руководство)."""

    def __init__(self):
        super().__init__(discord.ui.Button(label="Перенести", emoji="🕒", style=discord.ButtonStyle.secondary, custom_id="gmove"))

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls()

    async def callback(self, inter: discord.Interaction):
        bot: Any = inter.client
        mid = inter.message.id if inter.message else 0
        row = bot.db.one("SELECT data FROM events WHERE message_id=?", mid)
        d = json.loads(row["data"]) if row else {}
        if inter.user.id != d.get("author") and not bot.has(inter.user, config.LEAD):
            return await inter.response.send_message("⛔ Перенести сбор может организатор или руководство.", ephemeral=True)
        if not row or d.get("checked"):
            return await inter.response.send_message("Этот сбор уже прошёл или отменён.", ephemeral=True)
        await inter.response.send_modal(MoveModal(mid, d))


class MoveModal(discord.ui.Modal, title="Перенести сбор"):
    when: discord.ui.TextInput = discord.ui.TextInput(label="Новое время, по Москве", placeholder="завтра 21:00", max_length=100)

    def __init__(self, mid, d):
        super().__init__(timeout=600)
        self.mid = mid
        self.when.default = str(d.get("when") or "")[:100]

    async def on_submit(self, inter: discord.Interaction):
        bot: Any = inter.client
        when = self.when.value.strip()
        start = parse_when(when)
        if not start or start < now():
            why = "Это время уже прошло" if start else f"Не понял время «{when[:60]}»"
            return await inter.response.send_message(f"❌ {why}. Напиши, например: «завтра 20:00», «суббота 21:00», «через 2 часа».", ephemeral=True)
        await inter.response.defer(ephemeral=True)
        said = await bot.get_cog("Gatherings").move(inter.guild, self.mid, when, start, inter.user)
        await inter.followup.send(said, ephemeral=True)


class BonusButton(discord.ui.DynamicItem[discord.ui.Button], template=r"gbonus:(?P<mid>\d+)"):
    """Под итогами сбора: премия всем пришедшим из казны."""
    def __init__(self, mid):
        super().__init__(discord.ui.Button(label="Премия пришедшим", emoji="💸", style=discord.ButtonStyle.success,
                                           custom_id=f"gbonus:{mid}"))
        self.mid = int(mid)

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["mid"])

    async def callback(self, inter: discord.Interaction):
        tr = inter.client.get_cog("Treasury")
        if not tr or not tr.allowed(inter.user):
            return await inter.response.send_message("⛔ Премию выдаёт казна (Глава, зам, совет, казначей).",
                                                     ephemeral=True)
        await inter.response.send_modal(BonusModal(self.mid))


class BonusModal(discord.ui.Modal, title="Премия за сбор"):
    amount = discord.ui.TextInput(label="Каждому, сколько (например 20к)", max_length=20)

    def __init__(self, mid):
        super().__init__()
        self.mid = mid

    async def on_submit(self, inter: discord.Interaction):
        from core.parse import parse_amount
        bot: Any = inter.client
        g: Any = inter.guild
        row = bot.db.one("SELECT data FROM events WHERE message_id=? AND guild_id=?", self.mid, g.id)
        n = parse_amount(self.amount.value)
        if not row or not n:
            return await inter.response.send_message("❌ Не понял сумму или сбор не найден.", ephemeral=True)
        d = json.loads(row["data"])
        tr = bot.get_cog("Treasury")
        if d.get("bonus_paid"):
            wait = tr.bonus_waiting(g.id, self.mid)
            if wait != "expired":
                return await inter.response.send_message(
                    f"⏳ Премия за этот сбор ждёт подтверждения другого человека из казны (№{wait})." if wait else
                    "✅ Премию за этот сбор уже выдали.", ephemeral=True)
        # отметка — ДО выплаты и без await между проверкой и записью: второе нажатие увидит «уже выдали»
        tr.bonus_mark(g.id, self.mid, inter.user.id)
        pairs = [(g.get_member(u), n) for u in d.get("came") or [] if g.get_member(u)]
        last = bot.db.one("SELECT MAX(id) m FROM treasury_tx WHERE guild_id=?", g.id)["m"] or 0
        try:
            await inter.response.defer(ephemeral=True)
            text = await tr.payout(g, inter.user, pairs, f"премия за сбор: {d['what']}"[:120], event=self.mid)
        except Exception:
            # никому не заплатили и подтверждения не ждём — отметку снимаем, премию можно выдать заново
            paid = bot.db.one("SELECT COUNT(*) n FROM treasury_tx WHERE guild_id=? AND id>? AND kind='out' AND actor_id=?",
                              g.id, last, inter.user.id)["n"]
            if not paid and not isinstance(tr.bonus_waiting(g.id, self.mid), int):
                tr.bonus_mark(g.id, self.mid, None)
            raise
        if text.startswith("❌"):  # отказ до выплаты — премию можно выдать заново
            tr.bonus_mark(g.id, self.mid, None)
        await inter.followup.send(text[:1900], ephemeral=True)


class Gatherings(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.tick.start()

    def cog_unload(self):
        self.tick.cancel()

    def attendance(self, member):
        """(пришёл, отмечался «Иду») по сборам его семьи, где бот проверял явку."""
        uid = member.id
        came = total = 0
        for row in self.bot.db.all("SELECT data FROM events WHERE guild_id=?", member.guild.id):
            try:
                d = json.loads(row["data"])
            except ValueError:
                continue
            if d.get("checked") is True and uid in d.get("yes", []):
                total += 1
                came += uid in (d.get("came") or [])
        return came, total

    async def cancel(self, g, mid, by=None, deleted=False):
        """Отменить сбор: больше ни напоминаний, ни явки; событие Discord убрать, записавшимся — одно ЛС.
        → False, если отменять нечего (не сбор, уже прошёл или отменён)."""
        db, t = self.bot.db, now().timestamp()
        row = db.one("SELECT data, created_at FROM events WHERE message_id=? AND guild_id=?", mid, g.id)
        d = json.loads(row["data"]) if row else {}
        if not row or d.get("checked"):
            return False
        ts = d.get("ts")
        # времени нет: «сейчас» — это ближайшие 2 часа; непонятое время — пишем, только если отменили кнопкой, а не чистят канал
        wait = NOW_TELL if "сейчас" in str(d.get("when")).lower() else 0 if deleted else CANCEL_TELL
        fresh = ts + CHECK_AFTER > t if ts else row["created_at"] > (now() - dt.timedelta(seconds=wait)).isoformat()
        d["checked"], d["was"], d["ts"] = "cancelled", ts, None
        db.q("UPDATE events SET data=? WHERE message_id=?", json.dumps(d), mid)  # до первого await — второй раз не отменят
        livepanel.touch(self.bot, g, "hub_member", "hub_lead")
        if d.get("reminder"):
            db.q("UPDATE reminders SET status='cancelled' WHERE id=? AND guild_id=? AND status='wait'", d["reminder"], g.id)
        if d.get("event_id"):
            try:
                ev = g.get_scheduled_event(d["event_id"]) or await g.fetch_scheduled_event(d["event_id"])
                await ev.delete()
            except livepanel.NET as e:
                log.info("Отмена сбора %s: событие сервера не удалено — %s", mid, e)
        ch = card_channel(self.bot, g, d)
        if ch and not deleted:
            try:
                await ch.get_partial_message(mid).edit(embed=event_embed(self.bot, d, g), view=None)
            except livepanel.NET as e:
                log.info("Отмена сбора %s: карточка не обновлена — %s", mid, e)
        if fresh:
            skip = by.id if by else d.get("author")
            people = [m for u in dict.fromkeys((d.get("yes") or []) + (d.get("maybe") or []))
                      if u != skip and (m := g.get_member(u)) and not m.bot]
            when = f"<t:{ts}:f>" if ts else str(d.get("when") or "")
            text = self.bot.brand(g, f"🗑 Сбор семьи {config.FAMILY} **{keep(db, g.id, d['what'])}** ({keep(db, g.id, when)}) отменён.")
            if people:
                self.bot.spawn(mail_out(people, lambda m: m.send(text)), name="gather-cancel")
        await self.bot.log(g, f"🗑 Сбор «{d['what']}» отменён ({by.mention if by else 'карточка удалена'})")
        return True

    async def move(self, g, mid, when, start, by):
        """Перенести сбор: новое время везде, где оно стоит, записавшимся — переспросить. → ответ нажавшему."""
        db, ts = self.bot.db, int(start.timestamp())
        row = db.one("SELECT data FROM events WHERE message_id=? AND guild_id=?", mid, g.id)
        d = json.loads(row["data"]) if row else {}
        if not row or d.get("checked"):
            return "Этот сбор уже прошёл или отменён."
        was = d.get("ts")
        if was == ts:
            if not d.get("stale"):
                return "Сбор и так на это время."
            bad = await self.show_time(g, mid, d, start)  # прошлый раз Discord не ответил — доводим до конца, людей второй раз не спрашиваем
            return "✅ Время то же, а карточку и событие обновил." if not bad else self.half(ts, bad)
        # до первого await: напоминания (tick) сразу считают от нового времени и придут заново
        d.update(when=str(when)[:100], ts=ts, made=int(now().timestamp()), reminded=False, dm_reminded=False, moved=was)
        db.q("UPDATE events SET data=? WHERE message_id=?", json.dumps(d), mid)
        livepanel.touch(self.bot, g, "hub_member", "hub_lead")
        self.move_voice(g.id, mid, d, was)
        bad = await self.show_time(g, mid, d, start)
        people = [m for u in dict.fromkeys((d.get("yes") or []) + (d.get("maybe") or [])) if u != by.id and (m := g.get_member(u)) and not m.bot]
        if people:
            text = self.bot.brand(g, f"🕒 Сбор семьи {config.FAMILY} **{keep(db, g.id, d['what'])}** перенесли"
                                     + (f" с <t:{was}:f>" if was else "") + f" на <t:{ts}:f>. Будешь?")

            def ask(m):
                v = discord.ui.View(timeout=None)
                v.add_item(DmRsvp(mid, "yes"))
                v.add_item(DmRsvp(mid, "no"))
                return m.send(text, view=v)
            self.bot.spawn(mail_out(people, ask), name="gather-move")
        await self.bot.log(g, f"🕒 Сбор «{d['what']}» перенесён на <t:{ts}:f> ({by.mention})")
        return (self.half(ts, bad) if bad else f"✅ Перенёс на <t:{ts}:f>.") + (f" Записавшихся ({len(people)}) спрошу в личке, придут ли." if people else "")

    @staticmethod
    def half(ts, bad):
        return (f"⚠️ Перенёс на <t:{ts}:f>, но Discord не дал обновить: {' и '.join(bad)} — там осталось старое. "
                "Нажми «Перенести» ещё раз с тем же временем, и я попробую снова.")

    def move_voice(self, gid, mid, d, was):
        """Голосовой призыв — за столько же до нового начала (d["lead"]). Так уже не успеть, время появилось впервые или призыв
        прозвучал к прежнему времени — на само начало."""
        db, ts = self.bot.db, d["ts"]
        r = db.one("SELECT run_at, status FROM reminders WHERE id=? AND guild_id=?", d.get("reminder") or 0, gid)
        if not r or r["status"] not in ("wait", "done"):
            return
        lead = d["lead"] if "lead" in d else max(0, was - r["run_at"]) if was else 0
        run = ts - lead
        if r["status"] == "done" or run <= now().timestamp():
            run = ts
        db.q("UPDATE reminders SET run_at=?, status='wait' WHERE id=? AND guild_id=?", run, d["reminder"], gid)
        self.patch(mid, lead=lead)

    def voice_ok(self, r):
        """Перед голосовым призывом (Automation): сбор не отменён и не уехал на другое время. → False — сейчас не звать."""
        t = now().timestamp()
        for row in self.bot.db.all("SELECT data FROM events WHERE guild_id=?", r["guild_id"]):
            try:
                d = json.loads(row["data"])
            except ValueError:
                continue
            if d.get("reminder") != r["id"]:
                continue
            if d.get("checked") == "cancelled":
                return False
            ts = d.get("ts")
            if not ts or "moved" not in d:
                return True
            due = ts - d.get("lead", 0)
            if due > t + 60:  # перенесли, а призыв остался на старом времени
                self.bot.db.q("UPDATE reminders SET run_at=?, status='wait' WHERE id=? AND guild_id=?", due, r["id"], r["guild_id"])
                return False
            return t <= ts + CHECK_AFTER
        return True

    async def show_time(self, g, mid, d, start):
        """Новое время — в событии Discord и на карточке. → что обновить не вышло (пусто — всё на месте)."""
        bad, lost = [], not d.get("event_id")
        if not lost:
            try:
                ev = g.get_scheduled_event(d["event_id"]) or await g.fetch_scheduled_event(d["event_id"])
                await ev.edit(start_time=start, end_time=start + dt.timedelta(seconds=EVENT_LEN))
            except discord.NotFound:  # удалили руками — заведём новое
                lost = True
                self.patch(mid, event_id=None)
            except (*livepanel.NET, TypeError) as e:
                bad.append("событие сервера")
                log.info("Перенос сбора %s: событие сервера не изменено — %s", mid, e)
        if lost and start > now() + dt.timedelta(minutes=2) and self.may_event(g):
            await self.add_event(g, mid, start)
            if not self.data(mid).get("event_id"):
                bad.append("событие сервера")
        ch = card_channel(self.bot, g, d)
        if ch:
            try:
                await ch.get_partial_message(mid).edit(embed=event_embed(self.bot, self.data(mid), g))
            except livepanel.NET as e:
                bad.append("карточку")
                log.info("Перенос сбора %s: карточка не обновлена — %s", mid, e)
        self.patch(mid, stale=bool(bad))
        return bad

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload):
        g = self.bot.get_guild(payload.guild_id or 0)
        if g:
            await self.cancel(g, payload.message_id, deleted=True)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload):
        g = self.bot.get_guild(payload.guild_id or 0)
        for mid in payload.message_ids if g else ():
            await self.cancel(g, mid, deleted=True)

    async def gone(self, g, msg, d, t):
        """Перед напоминанием проверяем, на месте ли карточка. → True, если в канале её нет."""
        due = (not d.get("dm_reminded") and t >= d["ts"] - DM_BEFORE) or (not d.get("reminded") and t >= d["ts"] - REMIND_BEFORE)
        if not msg or not (due or t >= d["ts"] + CHECK_AFTER):
            return False
        try:
            await msg.fetch()
        except discord.NotFound:
            return True
        except discord.HTTPException as e:
            log.info("Сбор: карточка не прочиталась — %s", e)
        return False

    @tasks.loop(minutes=1)
    @guarded
    async def tick(self):
        """Напоминание за 15 минут тем, кто идёт, и отметка явки через 10 минут после начала."""
        db, t = self.bot.db, now().timestamp()
        for row in live_rows(db, t - 31 * 86400):
            try:
                d = json.loads(row["data"])
            except ValueError:
                continue
            ts = d.get("ts")
            if not ts or d.get("checked"):
                continue
            changed = False
            for g in filter(None, [self.bot.get_guild(row["guild_id"])]):
                ch = card_channel(self.bot, g, d)
                msg = ch.get_partial_message(row["message_id"]) if ch else None
                if await self.gone(g, msg, d, t):
                    if d.get("ch"):  # карточки нет в её канале — удалили, пока бот не работал
                        await self.cancel(g, row["message_id"], deleted=True)
                        break
                    msg = None  # старая запись без канала: карточка, возможно, в прежнем канале сборов — сбор в силе
                d = self.data(row["message_id"])  # пока проверяли карточку, сбор могли перенести, отменить или отметиться в нём
                if d.get("ts") != ts or d.get("checked"):
                    break
                if not d.get("dm_reminded") and t >= ts - DM_BEFORE:
                    d["dm_reminded"], changed = True, True
                    if t < ts - REMIND_BEFORE and ts - d.get("made", 0) > DM_BEFORE + 120 and \
                            self.bot.feature(g, "events:dm"):
                        self.bot.spawn(self.dm_remind(g, row["message_id"], d, msg), name="gather-dm")  # людей может быть много
                if not d.get("reminded") and t >= ts - REMIND_BEFORE:
                    d["reminded"], changed = True, True
                    if t < ts and d["yes"] and msg and ts - d.get("made", 0) > REMIND_BEFORE + 120:
                        try:
                            await msg.reply(f"⏰ Сбор **{d['what']}** начнётся <t:{ts}:R>. Ждём: " +
                                            " ".join(f"<@{u}>" for u in d["yes"][:40]),
                                            allowed_mentions=ONLY_USERS)
                        except discord.HTTPException:
                            pass
                if t >= ts + CHECK_AFTER:
                    d["checked"], changed = True, True
                    if t < ts + 3 * 3600:  # бот был выключен дольше — явку уже не восстановить, не выдумываем
                        afk = self.bot.ch(g, "afk")
                        d["came"] = [u for u in d["yes"] if (m := g.get_member(u)) and m.voice and m.voice.channel
                                     and not (afk and m.voice.channel.id == afk.id)]
                        if msg:
                            try:
                                await msg.edit(embed=event_embed(self.bot, d, g), view=None)  # отмечаться больше не на что
                            except discord.HTTPException:
                                pass
                            if self.bot.feature(g, "events:results"):
                                await self.results(g, msg, row["message_id"], d)
                    else:
                        d["checked"] = "skipped"
            if changed:
                # кнопки могли поменять списки, пока мы работали — обновляем только свои поля
                fresh = json.loads(db.one("SELECT data FROM events WHERE message_id=?", row["message_id"])["data"])
                if fresh.get("checked") == "cancelled" or fresh.get("ts") != ts:
                    continue  # отменили или перенесли, пока напоминали
                for k in ("reminded", "dm_reminded", "checked", "came"):
                    if k in d:
                        fresh[k] = d[k]
                db.q("UPDATE events SET data=? WHERE message_id=?", json.dumps(fresh), row["message_id"])

    async def dm_remind(self, g, mid, d, msg):
        """За час: ЛС тем, кто отметился «Иду» или «Возможно», — с кнопками «Приду» / «Не смогу»."""
        v = discord.ui.View(timeout=None)
        v.add_item(DmRsvp(mid, "yes"))
        v.add_item(DmRsvp(mid, "no"))
        link = f"\n{msg.jump_url}" if msg else ""
        for uid in dict.fromkeys((d.get("yes") or []) + (d.get("maybe") or [])):
            m = g.get_member(uid)
            if not m or m.bot:
                continue
            cur = self.data(mid)
            if cur.get("ts") != d["ts"] or cur.get("checked"):
                return  # перенесли или отменили, пока писали: об этом людям придёт отдельно
            what, where = (keep(self.bot.db, g.id, d.get(k)) for k in ("what", "where"))
            await safe_dm(m, f"⏰ Через час сбор семьи {config.FAMILY}: **{what}** — <t:{d['ts']}:t>"
                             f"{(', ' + where) if where else ''}. Будешь?{link}", view=v)
            await asyncio.sleep(0.5)

    def upcoming(self, guild, days=7):
        """Ближайшие сборы строками (для речи и сводки)."""
        t0, out = now().timestamp(), []
        for row in self.bot.db.all("SELECT message_id, data FROM events WHERE guild_id=?", guild.id):
            try:
                d = json.loads(row["data"])
            except ValueError:
                continue
            ts = d.get("ts")
            if isinstance(ts, int) and t0 - CHECK_AFTER <= ts <= t0 + days * 86400:
                lim = f"/{d['limit']}" if d.get("limit") else ""
                out.append((ts, f"📣 <t:{ts}:f> — **{d['what']}**{(' · ' + d['where']) if d.get('where') else ''}"
                                f" · идут {len(d.get('yes') or [])}{lim}, возможно {len(d.get('maybe') or [])}"))
        return [s for _, s in sorted(out)]

    @tick.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()

    async def results(self, g, msg, mid, d):
        came, yes = d.get("came") or [], d.get("yes") or []
        if not yes:
            return
        lost = [u for u in yes if u not in came]
        text = (f"📋 **Итоги сбора «{d['what']}»**: пришли {len(came)} из {len(yes)} отметившихся."
                + ("\n🙌 Спасибо: " + " ".join(f"<@{u}>" for u in came[:40]) if came else "")
                + ("\n🙈 Обещали и не пришли: " + " ".join(f"<@{u}>" for u in lost[:40]) if lost else ""))
        v = discord.ui.View(timeout=None)
        if came and self.bot.feature(g, "treasury"):
            v.add_item(BonusButton(mid))
        try:
            await msg.reply(text[:1900], view=v, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            pass

    # ---------- событие сервера Discord ----------
    def may_event(self, guild):
        return self.bot.feature(guild, "events:discord") and guild.me.guild_permissions.manage_events

    async def make_event(self, guild, d, start, where):
        if not self.may_event(guild):
            return None
        try:
            ev = await guild.create_scheduled_event(
                name=f"📣 {d['what']}"[:100], start_time=start, end_time=start + dt.timedelta(seconds=EVENT_LEN),
                entity_type=discord.EntityType.external, location=(where or "Сбор семьи")[:100],
                privacy_level=discord.PrivacyLevel.guild_only,
                description="Сбор семьи. Отметься «Интересно» — бот запишет тебя в «Иду».")
            return ev.id
        except (*livepanel.NET, TypeError) as e:
            log.info("Событие сервера для сбора не создано: %s", e)
            return None

    async def add_event(self, guild, mid, start):
        """Событие сервера к уже стоящей карточке."""
        d = self.data(mid)
        eid = await self.make_event(guild, d, start, d.get("where")) if d else None
        if not eid:
            return
        if self.data(mid).get("checked") != "cancelled":
            return self.patch(mid, event_id=eid)
        try:  # сбор успели отменить, пока создавали событие
            await (guild.get_scheduled_event(eid) or await guild.fetch_scheduled_event(eid)).delete()
        except livepanel.NET as e:
            log.info("Событие отменённого сбора не удалено: %s", e)

    def data(self, mid):
        row = self.bot.db.one("SELECT data FROM events WHERE message_id=?", mid)
        return json.loads(row["data"]) if row else {}

    def patch(self, mid, **fields):
        """Дописать поля сбора поверх свежих: пока мы ждали Discord, люди могли отметиться."""
        self.bot.db.q("UPDATE events SET data=? WHERE message_id=?", json.dumps({**self.data(mid), **fields}), mid)

    def event_row(self, guild_id, event_id):
        for row in self.bot.db.all("SELECT message_id, data FROM events WHERE guild_id=?", guild_id):
            try:
                d = json.loads(row["data"])
            except ValueError:
                continue
            if d.get("event_id") == event_id:
                return row["message_id"], d
        return None, None

    async def sync_interest(self, event, user, add):
        g = event.guild
        if g is None or not self.bot.is_family(g):
            return
        mid, d = self.event_row(g.id, event.id)
        if not mid:
            return
        uid = user.id
        via = d.setdefault("via_event", [])
        if add:
            if any(uid in d[k] for k in RSVP):
                return  # уже отметился кнопкой — не трогаем
            if d.get("limit") and len(d["yes"]) >= d["limit"]:
                d["maybe"].append(uid)
            else:
                d["yes"].append(uid)
            via.append(uid)
        else:
            if uid not in via:
                return
            via.remove(uid)
            for k in RSVP:
                if uid in d[k]:
                    d[k].remove(uid)
        self.bot.db.q("UPDATE events SET data=? WHERE message_id=?", json.dumps(d), mid)
        ch = card_channel(self.bot, g, d)
        if ch:
            try:
                await ch.get_partial_message(mid).edit(embed=event_embed(self.bot, d, g))
            except discord.HTTPException:
                pass

    @commands.Cog.listener()
    async def on_scheduled_event_user_add(self, event, user):
        await self.sync_interest(event, user, True)

    @commands.Cog.listener()
    async def on_scheduled_event_user_remove(self, event, user):
        await self.sync_interest(event, user, False)

    @app_commands.default_permissions(create_events=True)
    @app_commands.command(name="сбор", description="Объявить сбор семьи")
    @app_commands.rename(what="что", when="когда", where="где", limit="мест", remind="напомнить_через")
    @app_commands.describe(what="Что делаем", when="По Москве: «сегодня 20:00», «31 декабря в 21:00», «суббота 21:00», «через 40 минут»", where="Место сбора",
                           limit="Сколько людей нужно (0 — без лимита)",
                           remind="Через сколько минут бот голосом позовёт всех на сбор (0 — только сразу)")
    @staff_only(config.ORGANIZERS)
    async def gather(self, inter: discord.Interaction, what: app_commands.Range[str, 1, 200], when: app_commands.Range[str, 1, 100],
                     where: app_commands.Range[str, 1, 200] = None,
                     limit: app_commands.Range[int, 0, 100] = 0, remind: app_commands.Range[int, 0, 240] = 0):
        await inter.response.defer(ephemeral=True)
        msg = await self.create(inter.guild, inter.user, what, when, where, limit, remind, inter.channel)
        await inter.followup.send(f"✅ Сбор создан: {msg.jump_url}" + when_note(when) +
                                  (f"\n🔊 Через {remind} мин бот позовёт всех голосом." if remind else ""),
                                  ephemeral=True)

    async def create(self, guild, author, what, when, where=None, limit=0, remind=0, fallback=None):
        """Создать сбор (команда /сбор и помощник «Швейцар»)."""
        c = self.bot.ch(guild, "gather") or fallback
        what, when, where = str(what)[:200], str(when)[:100], str(where)[:200] if where else None  # заголовок карточки — не длиннее 256
        d = {"what": what, "when": when, "where": where, "limit": limit, "author": author.id,
             "yes": [author.id], "maybe": [], "no": [], "ch": c.id}
        start = parse_when(when)
        if start:
            d["ts"], d["made"] = int(start.timestamp()), int(now().timestamp())
        v = discord.ui.View(timeout=None)
        for k in RSVP:
            v.add_item(RsvpButton(k))
        v.add_item(MoveGather())
        v.add_item(CancelGather())
        ping = self.bot.role(guild, "n_gather")
        msg = await c.send(content=ping.mention if ping else None, embed=event_embed(self.bot, d, guild), view=v,
                           allowed_mentions=discord.AllowedMentions(roles=True))
        self.bot.db.q("INSERT INTO events(message_id, guild_id, data, created_at) VALUES(?,?,?,?)", msg.id, guild.id,
                      json.dumps(d), now_iso())
        livepanel.touch(self.bot, guild, "hub_member", "hub_lead")  # ближайший сбор на панелях
        # событие сервера — когда карточка уже стоит: не вышла карточка — не останется и «пустого» события
        if start and start > now() + dt.timedelta(minutes=2):  # «в прошлом» его создать нельзя
            await self.add_event(guild, msg.id, start)
        music = self.bot.get_cog("Music")
        if music:
            place = f" Место: {where}." if where else ""
            self.bot.spawn(music.announce(guild, [c.id for c in music.voice_targets(guild)],
                                               text=f"Внимание, семья! Объявлен сбор: {what}. Время: {when}.{place} "
                                                    "Отметьтесь в канале сборов."))
            auto = self.bot.get_cog("Automation")
            if remind and auto:  # в базу — переживёт перезапуск бота
                auto.remind_later(guild, "gather", now().timestamp() + remind * 60,
                                  text=f"Сбор семьи начинается! {what}.{place} Все, кто отметился, — на выход!")
                last = self.bot.db.one("SELECT MAX(id) m FROM reminders WHERE guild_id=? AND kind='gather'", guild.id)
                self.patch(msg.id, reminder=last["m"])  # отменят сбор — не позовёт и голос
            elif remind:
                async def later():
                    await asyncio.sleep(remind * 60)
                    r = self.data(msg.id)
                    if r.get("checked") == "cancelled" or r.get("ts") != d.get("ts"):
                        return  # отменили или перенесли
                    targets = [c.id for c in music.voice_targets(guild)]
                    await music.announce(guild, targets, siren=False,
                                         text=f"Сбор семьи начинается! {what}.{place} Все, кто отметился, — на выход!")
                self.bot.spawn(later())
        return msg


async def setup(bot):
    bot.add_dynamic_items(RsvpButton, BonusButton, DmRsvp, CancelGather, MoveGather)
    await bot.add_cog(Gatherings(bot))
