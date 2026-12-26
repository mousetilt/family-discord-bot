# -*- coding: utf-8 -*-
"""Наставничество и испытательный срок: каждому новичку — наставник, личная ветка, чек-лист и решение через N дней.
• Срок — /наставник срок или /настройки → «Числа» (set:probation_days). Срок заводится и без наставника
  (mentor_id=0, без ветки) — тогда напоминания и решение идут в кадровый журнал.
• /настройки → Кадры: «auto» — по окончании срока бот сам переводит в Члены семьи, если экзамен сдан (или выключен)
  и за срок не было выговоров; иначе спрашивает. «remind» — напоминания на середине срока и за сутки до конца."""
import asyncio
import datetime as dt
import json
import logging
import random
import time
from typing import NamedTuple

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core import config, livepanel, quest
from core.botcore import (ONLY_USERS, RoleError, fmt_hours, guarded, now, now_iso, parse_dt, role_why, safe_dm,
                          staff_only)
from core.people import INACTIVE_DAYS, is_inactive, role_ids, wears  # noqa: F401 — одна мерка «неактива» (отчёт, people, перевод)

log = logging.getLogger("family-bot.mentor")
DECISIONS = {
    "promote": ("Перевести в Члены семьи", "✅", discord.ButtonStyle.success),
    "extend": ("Продлить на 3 дня", "⏳", discord.ButtonStyle.secondary),
    "fail": ("Не прошёл — исключить", "❌", discord.ButtonStyle.danger),
}
REOPEN_DAYS = 30    # вернули роль новичка: срок, закрытый из-за снятой роли не раньше этого, открываем снова, иначе — новый
SETTLE_SEC = 60     # роль новичка сняли руками: столько ждём, не выдадут ли следом другую
BULK_MAX = 50       # за один массовый перевод — не больше (лимиты Discord на роли)
ASK_AGAIN = 3 * 86400  # решение по новичку так и не приняли — напоминаем раз в столько секунд
ASK_MAX = 2            # …и не больше стольких раз: дальше он виден на панели руководства
AUTO_RETRY = 6 * 3600  # автоперевод не вышел (роль бота ниже нужной) — пробуем снова не раньше


class Pool(NamedTuple):
    """Новички для массового перевода: готовы и пропущенные — по причинам."""
    ready: list
    idle: list      # давно не появлялись
    no_exam: list   # без экзамена или данных члена семьи
    fresh: list     # не отбыли срок
    higher: list    # не по чину тому, кто переводит
    warned: list    # получили выговор за срок


def clamp_days(v):
    """Срок из речи ИИ («7 дней или более») → 0..365 или None (не назвали — берём настройку семьи)."""
    try:
        return None if v is None or v is False or v == "" else max(0, min(365, int(v)))  # 0 — это срок «сейчас», а не «не назвали»
    except (TypeError, ValueError):
        return None


class MentorCheck(discord.ui.DynamicItem[discord.ui.Button], template=r"mchk:(?P<mid>\d+):(?P<i>\d+)"):
    def __init__(self, mid, i, done=False):
        super().__init__(discord.ui.Button(label=str(i + 1), emoji="✅" if done else "⬜",
                                           style=discord.ButtonStyle.success if done else discord.ButtonStyle.secondary,
                                           custom_id=f"mchk:{mid}:{i}"))
        self.mid, self.i = mid, i

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(int(match["mid"]), int(match["i"]))

    async def callback(self, inter):
        await inter.client.get_cog("Mentorship").toggle(inter, self.mid, self.i)


class MentorStat(discord.ui.DynamicItem[discord.ui.Button], template=r"mstat:(?P<mid>\d+)"):
    def __init__(self, mid):
        super().__init__(discord.ui.Button(label="Обновить", emoji="🔄", style=discord.ButtonStyle.secondary,
                                           custom_id=f"mstat:{mid}"))
        self.mid = mid

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(int(match["mid"]))

    async def callback(self, inter):
        cog = inter.client.get_cog("Mentorship")
        row = inter.client.db.one("SELECT * FROM mentorships WHERE id=?", self.mid)
        if not row:
            return await inter.response.send_message("Не найдено.", ephemeral=True)
        await inter.response.edit_message(embed=cog.card(inter.guild, row), view=cog.view(row))


class MentorDecision(discord.ui.DynamicItem[discord.ui.Button], template=r"mdec:(?P<mid>\d+):(?P<a>promote|extend|fail)"):
    def __init__(self, mid, action):
        label, emoji, style = DECISIONS[action]
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style, custom_id=f"mdec:{mid}:{action}"))
        self.mid, self.action = mid, action

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(int(match["mid"]), match["a"])

    async def callback(self, inter):
        await inter.client.get_cog("Mentorship").decide(inter, self.mid, self.action)


class MentorAsk(discord.ui.DynamicItem[discord.ui.Button], template=r"mask:(?P<mid>\d+)"):
    """Кнопка с именем под общим списком «ждут решения»: открывает нажавшему решение по одному новичку."""

    def __init__(self, mid, name="Решить"):
        super().__init__(discord.ui.Button(label=name[:80], emoji="⚖️", style=discord.ButtonStyle.secondary, custom_id=f"mask:{mid}"))
        self.mid = mid

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(int(match["mid"]))

    async def callback(self, inter):
        cog = inter.client.get_cog("Mentorship")
        row = inter.client.db.one("SELECT * FROM mentorships WHERE id=? AND guild_id=?", self.mid, inter.guild.id)
        if not row or row["status"] != "active" or not row["asked"]:
            return await inter.response.send_message("Решение уже принято.", ephemeral=True)
        if not cog.can_manage(inter.user, row):
            return await inter.response.send_message("Решение принимает наставник или руководство.", ephemeral=True)
        await inter.response.send_message(f"Что решаем по <@{row['newbie_id']}>?", view=decisions(self.mid), ephemeral=True)


def decisions(mid):
    v = discord.ui.View(timeout=None)
    for a in DECISIONS:
        v.add_item(MentorDecision(mid, a))
    return v


class MentorSuggest(discord.ui.DynamicItem[discord.ui.Button], template=r"msug:(?P<mid>\d+):(?P<i>\d+)"):
    """Предложение ИИ-наставника «отметить пункт чек-листа» — решает наставник/руководство (не ИИ)."""

    def __init__(self, mid, i):
        super().__init__(discord.ui.Button(label=f"Отметить пункт {i + 1}", emoji="✅",
                                           style=discord.ButtonStyle.secondary, custom_id=f"msug:{mid}:{i}"))
        self.mid, self.i = mid, i

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(int(match["mid"]), int(match["i"]))

    async def callback(self, inter):
        await inter.client.get_cog("Mentorship").confirm_item(inter, self.mid, self.i)


MENTOR_SYSTEM = """Ты — наставник новичка в RP-семье «{family}» (игра «Россия Онлайн»). Новичок задал вопрос в своей
ветке, наставник пока молчит. Ответь по-человечески и по делу, опираясь ТОЛЬКО на базу знаний ниже и на РЕАЛЬНЫЙ статус
новичка; подскажи один следующий шаг по чек-листу. Если из сообщения видно, что новичок УЖЕ выполнил пункт чек-листа,
перечисли номера в "done" — это лишь предложение, отметит наставник. Важное для наставника (жалоба, конфликт, хочет
уйти, нарушение) — коротко в "flag", иначе "". Не обещай повышений и решений за руководство.
Верни JSON: {{"answer":"ответ новичку до 900 знаков","next_step":"следующий шаг одной фразой","done":[номера пунктов],
"flag":""}}"""


class Mentorship(commands.Cog):
    group = app_commands.Group(name="наставник", description="Наставничество для новичков", default_permissions=discord.Permissions(move_members=True))

    def __init__(self, bot):
        self.bot = bot
        self._assigning = set()  # (guild, newbie): событие «ранг новичок» и «принят» приходят почти одновременно
        self.last_why = {}  # (guild, newbie) → почему не вышло назначить наставника (для ответа человеку)
        self.auto_failed = {}  # id срока → когда автоперевод не вышел из-за прав
        bot.db.q("UPDATE mentorships SET status='active' WHERE status='deciding'")  # перезапуск посреди решения
        self.due_loop.start()
        self.ask_loop.start()

    def cog_unload(self):
        self.due_loop.cancel()
        self.ask_loop.cancel()

    # ---------- данные ----------
    def days(self, guild):
        return self.bot.num(guild, "probation_days")  # /настройки → «Числа» (или /наставник срок)

    def exam_ok(self, guild, user_id):
        if not self.bot.feature(guild, "hr:exam"):
            return True
        apps = self.bot.get_cog("Applications")
        return apps.exam_passed(guild, user_id) if apps else True

    def quest_ok(self, guild, user_id):
        """Анкета новичка заполнена (или выключена / зачтена) — core/quest."""
        return quest.ready(self.bot, guild, user_id)

    def stats(self, row):
        db = self.bot.db
        gid = row["guild_id"]
        a = db.one("SELECT voice_seconds FROM activity WHERE guild_id=? AND user_id=?", gid, row["newbie_id"])
        voice = max(0, (a["voice_seconds"] if a else 0) - (row["voice_start"] or 0))
        gatherings = 0
        for ev in db.all("SELECT data FROM events WHERE guild_id=? AND created_at>=?", gid, row["started_at"]):
            try:
                d = json.loads(ev["data"])
                # реальная явка (бот проверил войс), а не «нажал Иду»; явку ещё не проверяли — считаем отметку
                came = d.get("came") if d.get("checked") is True else [] if d.get("checked") == "cancelled" else d.get("yes", [])
                if row["newbie_id"] in (came or []):
                    gatherings += 1
            except (ValueError, TypeError, AttributeError):
                pass
        return voice, gatherings, self.warns_since(gid, row["newbie_id"], row["started_at"])

    def warns_since(self, gid, uid, since):
        """Выговоры за срок — и уже сгоревшие (иначе выговор в начале срока «сгорал» к его концу), но не снятые руководством."""
        return self.bot.db.one("SELECT COUNT(*) n FROM warns WHERE guild_id=? AND user_id=? AND created_at>=? "
                               "AND COALESCE(closed, '')<>'removed'", gid, uid, since)["n"]

    def card(self, guild, row):
        checklist = json.loads(row["checklist"] or "[]")
        items = self.bot.checklist(guild)  # свой чек-лист семьи — /настройки → «Тексты»
        total = len(items)
        done = sum(1 for x in checklist[:total] if x)  # чек-лист могли укоротить — лишние отметки не считаем
        bar = "▰" * done + "▱" * (total - done)
        voice, gatherings, warns = self.stats(row)
        status = {"active": "🟢 Идёт испытательный срок", "done": "🎓 Пройден", "failed": "❌ Не пройден",
                  "left": "🚪 Ушёл с сервера"}.get(row["status"], row["status"])
        lines = "\n".join(f"{'✅' if i < len(checklist) and checklist[i] else '⬜'} **{i + 1}.** {t}"
                          for i, t in enumerate(items))
        mentor = f"<@{row['mentor_id']}>" if row["mentor_id"] else "не назначен"
        exam = "" if not self.bot.feature(guild, "hr:exam") else \
            ("\n**Экзамен:** ✅ сдан" if self.exam_ok(guild, row["newbie_id"]) else
             "\n**Экзамен:** ❌ не сдан — `/экзамен сдать`")
        e = self.bot.embed(
            "🎓 Испытательный срок",
            f"**Новичок:** <@{row['newbie_id']}>\n**Наставник:** {mentor}\n**Статус:** {status}{exam}\n"
            f"**Начало:** {discord.utils.format_dt(parse_dt(row['started_at']), 'D')} · "
            f"**Решение:** {discord.utils.format_dt(parse_dt(row['due_at']), 'R')}\n\n"
            f"**Чек-лист** `{bar}` {done}/{total}\n{lines}\n\n"
            f"📊 **За срок:** 🎙 {fmt_hours(voice)} · 📣 сборов: {gatherings} · ⚖️ выговоров: {warns}",
            config.GOLD, guild)
        e.set_footer(text="Отмечать пункты может наставник или руководство · " + self.bot.brand(guild, config.FOOTER))
        return e

    def view(self, row):
        v = discord.ui.View(timeout=None)
        if row["status"] != "active":
            return v
        checklist = json.loads(row["checklist"] or "[]")
        guild = self.bot.get_guild(row["guild_id"])
        items = self.bot.checklist(guild) if guild else list(config.MENTOR_CHECKLIST)
        for i in range(len(items)):
            v.add_item(MentorCheck(row["id"], i, i < len(checklist) and bool(checklist[i])))
        v.add_item(MentorStat(row["id"]))
        if checklist and all(checklist[:len(items)]) and len(checklist) >= len(items) \
                and guild and self.exam_ok(guild, row["newbie_id"]):
            v.add_item(MentorDecision(row["id"], "promote"))
        return v

    async def find(self, guild, uid):
        """Новичок на сервере? → (участник или None, точно ли знаем). Сразу после переподключения список людей пуст,
        поэтому «ушёл» решаем только по ответу Discord."""
        m = guild.get_member(uid)
        if m is not None or guild.unavailable:
            return m, m is not None
        try:
            return await guild.fetch_member(uid), True
        except discord.NotFound:
            return None, True
        except livepanel.NET as e:
            log.info("Новичок %s: Discord не ответил — %s", uid, str(e)[:120])
            return None, False

    async def get_thread(self, guild, tid, strict=False):
        """Ветка (архивную открываем) или None. strict — «Discord не ответил» не путаем с «ветку удалили»: ошибку отдаём дальше."""
        th = guild.get_thread(tid) if tid else None
        if th is None and tid:
            try:
                th = await self.bot.fetch_channel(tid)
            except discord.NotFound:
                return None
            except discord.HTTPException:
                if strict:
                    raise
                return None
        if th is not None and getattr(th, "archived", False):
            try:
                await th.edit(archived=False)
            except discord.HTTPException:
                pass
        return th

    def is_newbie(self, guild, m):
        """Идёт ли у человека испытательный срок по ролям. Старший состав и руководство — уже нет, даже если роль новичка
        забыли снять. Роли «Новичок» у семьи нет — новичками считаются обычные члены семьи."""
        if wears(m, set().union(*(role_ids(self.bot, guild, k) for k in ["senior", *config.LEAD]))):
            return False
        return wears(m, role_ids(self.bot, guild, "newbie") or role_ids(self.bot, guild, "member"))

    def can_manage(self, user, row):
        if user.id == row["newbie_id"]:
            return False  # свой срок сам себе не закрывают
        return user.id == row["mentor_id"] or self.bot.has(user, config.MENTORS)

    # ---------- назначение ----------
    def mentor_ids(self, guild):
        """Роли наставников: основная + доп. с сайта (rolex:mentor); не привязаны — роли с «наставник» в названии."""
        ids = self.bot.role_ids(guild, ["mentor"])
        if not ids:
            ids = {r.id for r in getattr(guild, "roles", []) if "наставник" in str(r.name).lower()}
        return ids

    def pick_mentor(self, guild, exclude_id):
        ids = self.mentor_ids(guild)
        vac = self.bot.role(guild, "vacation")
        if not ids:
            return None
        cands = [m for m in guild.members if not m.bot and m.id != exclude_id and not (vac and vac in m.roles)
                 and any(r.id in ids for r in m.roles)]
        if not cands:
            return None
        load = {m.id: self.bot.db.one("SELECT COUNT(*) n FROM mentorships WHERE guild_id=? AND mentor_id=? AND "
                                      "status='active'", guild.id, m.id)["n"] for m in cands}
        low = min(load.values())
        return random.choice([m for m in cands if load[m.id] == low])

    def mentor_of(self, guild, newbie):
        """id нынешнего наставника или None."""
        r = self.bot.db.one("SELECT mentor_id FROM mentorships WHERE guild_id=? AND newbie_id=? AND status='active'", guild.id, newbie.id)
        return r["mentor_id"] or None if r else None

    def why_not(self, guild, newbie):
        why = getattr(self, "last_why", {}).get((guild.id, newbie.id))
        if (guild.id, newbie.id) in getattr(self, "_assigning", set()):
            why = "назначение уже идёт — подожди пару секунд"
        return (why or "нет свободного наставника (роль 🎓 Наставник)") + "."

    async def assign(self, guild, newbie, mentor=None, by=None, keep=None):
        """Завести испытательный срок (и наставника, если есть). keep — строка старого срока без наставника:
        даты сохраняются. Без наставника срок всё равно идёт — решение придёт в кадровый журнал."""
        lock = (guild.id, newbie.id)
        if lock in self._assigning:
            return None
        self._assigning.add(lock)
        try:
            return await self._assign(guild, newbie, mentor, by, keep)
        finally:
            self._assigning.discard(lock)

    async def _assign(self, guild, newbie, mentor, by, keep):
        bot, db = self.bot, self.bot.db
        if not keep:
            row = db.one("SELECT * FROM mentorships WHERE guild_id=? AND newbie_id=? AND status='active'",
                         guild.id, newbie.id)
            if row:
                return row  # срок уже идёт
        mentor = mentor or self.pick_mentor(guild, newbie.id)
        thread, why = None, None
        if mentor is None:
            why = ("нет свободного наставника: роль 🎓 Наставник ни у кого не стоит или все наставники в отпуске "
                   "(привяжи свою роль на сайте → «Роли» → доступ «Наставник»)")
        # ветка — в канале наставничества; нет его — в общем чате (приватная ветка). Канал должны видеть оба: кадровый
        # журнал, например, новичку закрыт — и ветка в нём тоже
        for key in ("mentoring", "chat") if mentor else ():
            ch = bot.ch(guild, key)
            if not isinstance(ch, discord.TextChannel):
                continue
            thread, bad = await self.make_thread(guild, ch, newbie, mentor)
            if thread:
                break
            why = why or bad
        if mentor is not None and thread is None and why is None:
            why = "нет канала наставничества (создай его на сайте → «Каналы» или кнопкой «Собрать сервер»)"
        self.__dict__.setdefault("last_why", {})[(guild.id, newbie.id)] = None if thread else why
        days = self.days(guild)
        if keep:
            db.q("UPDATE mentorships SET mentor_id=?, thread_id=? WHERE id=?", mentor.id if thread else 0,
                 thread.id if thread else None, keep["id"])
            rid = keep["id"]
        else:
            a = db.one("SELECT voice_seconds FROM activity WHERE guild_id=? AND user_id=?", guild.id, newbie.id)
            start = now()
            rid = db.q("INSERT INTO mentorships(guild_id, newbie_id, mentor_id, thread_id, checklist, started_at, "
                       "due_at, voice_start) VALUES(?,?,?,?,?,?,?,?)", guild.id, newbie.id,
                       mentor.id if thread else 0, thread.id if thread else None,
                       json.dumps([False] * len(self.bot.checklist(guild))), start.isoformat(),
                       (start + dt.timedelta(days=days)).isoformat(), a["voice_seconds"] if a else 0).lastrowid
        row = db.one("SELECT * FROM mentorships WHERE id=?", rid)
        if not thread:
            await bot.log(guild, f"⚠️ {newbie.mention}: испытательный срок начат ({days} дн.), но наставника не "
                                 f"назначил — {why or 'причина неизвестна'}. Назначьте: `/наставник назначить`",
                          "hrlog", 0xFB8C00)
            return row
        msg = await thread.send(content=f"{newbie.mention} {mentor.mention}", embed=self.card(guild, row),
                                view=self.view(row))
        db.q("UPDATE mentorships SET message_id=? WHERE id=?", msg.id, row["id"])
        exam = ""
        if not self.exam_ok(guild, newbie.id):
            exam = "\n📕 Экзамен по правилам ты ещё не сдавал — сдай за срок: `/экзамен сдать`."
        await thread.send(f"👋 {newbie.mention}, это твоя личная ветка с наставником {mentor.mention}. "
                          f"Здесь можно задавать любые вопросы — о семье, правилах, игре.\n"
                          f"Испытательный срок — до {discord.utils.format_dt(parse_dt(row['due_at']), 'D')}. "
                          f"Наставник отмечает пункты чек-листа, а в конце решается, переводить ли тебя "
                          f"в 👥 Члены семьи. Удачи!{exam}")
        await safe_dm(mentor, f"🎓 Тебе назначен новичок **{newbie.display_name}**. Ветка: {thread.jump_url}")
        await bot.log(guild, f"🎓 {mentor.mention} — наставник для {newbie.mention}{' (назначил ' + by.mention + ')' if by else ''}",
                      "hrlog", 0x26A69A)
        bot.emit(guild, "mentor_assigned", member=newbie, mentor=mentor)
        return row

    async def make_thread(self, guild, ch, newbie, mentor):
        """Приватная ветка для двоих → (ветка или None, почему не вышло)."""
        if not ch.permissions_for(guild.me).create_private_threads:
            return None, f"у бота нет права «Создавать приватные ветки» в #{ch.name}"
        rank = self.bot.role(guild, "newbie")  # роль выдали секунду назад — в памяти у новичка её может ещё не быть
        if not (ch.permissions_for(newbie).view_channel or (rank and ch.permissions_for(rank).view_channel)):
            return None, f"новичок не видит #{ch.name}"
        if not ch.permissions_for(mentor).view_channel:
            return None, f"наставник не видит #{ch.name}"
        try:
            thread = await ch.create_thread(name=f"🎓 {newbie.display_name}"[:100], type=discord.ChannelType.private_thread,
                                            invitable=False, auto_archive_duration=10080)
        except livepanel.NET as e:
            return None, f"Discord не дал создать ветку в #{ch.name}: {str(e)[:80]}"
        try:
            for u in (newbie, mentor):
                await thread.add_user(u)
        except livepanel.NET as e:
            try:
                await thread.delete()
            except livepanel.NET as e2:
                log.info("Лишняя ветка наставника не удалена: %s", e2)
            return None, f"Discord не пустил {u.display_name} в ветку в #{ch.name}: {str(e)[:80]}"
        return thread, None

    @commands.Cog.listener()
    async def on_family_event(self, guild, kind, data):
        # приняли по заявке или вручную выдали ранг «Новичок» — стартует испытательный срок
        if (kind == "accepted" or (kind == "rank" and data.get("rank") == "newbie")) and data.get("member"):
            try:
                await self.assign(guild, data["member"])
            except Exception:
                log.exception("Не удалось назначить наставника")
        # исключили или вручную повысили — испытательный срок закрываем, чтобы бот потом не спрашивал решение
        m = data.get("member")
        if not m or not (kind == "expelled" or (kind == "rank" and data.get("rank") in ("member", "senior"))):
            return
        status = "failed" if kind == "expelled" else "done"
        await self.close_terms(guild, m.id, status, "🎓 Испытательный срок завершён: новичок переведён в члены семьи."
                               if status == "done" else "🚪 Новичок исключён из семьи. Ветка закрыта.")

    async def close_terms(self, guild, uid, status, text):
        """Закрыть идущий срок человека и его ветку. Роли не трогаем. → сколько закрыли без ветки (там об этом не узнают)."""
        silent = 0
        for row in self.bot.db.all("SELECT * FROM mentorships WHERE guild_id=? AND newbie_id=? AND status='active'",
                                   guild.id, uid):
            if not self.bot.db.q("UPDATE mentorships SET status=?, closed_at=? WHERE id=? AND status='active'",
                                 status, now_iso(), row["id"]).rowcount:
                continue  # пока закрывали соседний, этот уже закрыли
            row = self.bot.db.one("SELECT * FROM mentorships WHERE id=?", row["id"])
            th = await self.get_thread(guild, row["thread_id"])
            silent += not th
            if th:
                try:
                    if row["message_id"]:
                        await th.get_partial_message(row["message_id"]).edit(embed=self.card(guild, row), view=None)
                    await th.send(text)
                    await th.edit(archived=True, locked=True)
                except discord.HTTPException:
                    pass
        return silent

    async def not_newbie(self, guild, m):
        """Роль сменили мимо бота (в Discord или на сайте) — срок закрываем по тому, что стало. → что сказать человеку."""
        up = wears(m, set().union(*(role_ids(self.bot, guild, k) for k in ["member", "senior", *config.LEAD])))
        text = ("🎓 Испытательный срок закрыт: роль уже сменили вручную." if up else
                "🚪 Испытательный срок закрыт: роль новичка сняли вручную.")
        if not up:  # отметка — до закрытия: пока закрываем ветку, роль могут вернуть
            self.bot.db.q("UPDATE mentorships SET role_off=1 WHERE guild_id=? AND newbie_id=? AND status='active'", guild.id, m.id)
        if await self.close_terms(guild, m.id, "done" if up else "left", text):
            await self.bot.log(guild, f"<@{m.id}>: {text}", "hrlog", 0xFB8C00)
        return text

    async def reopen(self, guild, uid):
        """Роль новичка вернули руками: срок, закрытый из-за снятой роли, идёт дальше с прежними датами, а вернувшемуся после
        ухода с сервера — новый, с сегодняшнего дня. Ждём, как и в settle: роли меняют по одной, а бот, выдавший роль сам, уже
        завёл новый срок."""
        await asyncio.sleep(SETTLE_SEC)
        m, db = guild.get_member(uid), self.bot.db
        if not m or not self.is_newbie(guild, m) or (guild.id, uid) in self._assigning:
            return
        row = db.one("SELECT * FROM mentorships WHERE guild_id=? AND newbie_id=? ORDER BY id DESC LIMIT 1", guild.id, uid)
        if not row or row["status"] != "left":
            return
        if not row["role_off"] or not row["closed_at"] or now() - parse_dt(row["closed_at"]) > dt.timedelta(days=REOPEN_DAYS):
            if fresh := await self.assign(guild, m):
                await self.bot.log(guild, f"<@{uid}>: 🎓 Роль новичка выдали снова — начат новый испытательный срок, до "
                                          f"{discord.utils.format_dt(parse_dt(fresh['due_at']), 'D')}.", "hrlog", 0x26A69A)
            return
        db.q("UPDATE mentorships SET status='active', role_off=0, closed_at=NULL, asked=0, asked_ts=0, asks=0 WHERE id=?", row["id"])
        text = "🎓 Роль новичка вернули — испытательный срок идёт дальше, даты прежние."
        th = await self.get_thread(guild, row["thread_id"])
        if th:
            try:
                await th.edit(archived=False, locked=False)
                if row["message_id"]:
                    fresh = db.one("SELECT * FROM mentorships WHERE id=?", row["id"])
                    await th.get_partial_message(row["message_id"]).edit(embed=self.card(guild, fresh), view=self.view(fresh))
                await th.send(text)
            except discord.HTTPException as e:
                log.info("Ветку срока №%s не открыл снова: %s", row["id"], e)
        await self.bot.log(guild, f"<@{uid}>: {text}", "hrlog", 0x26A69A)
        if row["mentor_id"] and not guild.get_member(row["mentor_id"]):  # наставник за это время ушёл
            await self.reassign_from(guild, row["mentor_id"], "ушёл с сервера")

    async def settle(self, guild, uid):
        """Роль новичка пропала. В Discord роли меняют по одной, поэтому ждём, чем всё кончится."""
        await asyncio.sleep(SETTLE_SEC)
        m = guild.get_member(uid)
        if m and not self.is_newbie(guild, m):
            await self.not_newbie(guild, m)

    # ---------- наставник ушёл, снял роль или в отпуске — переназначить ----------
    async def reassign_from(self, guild, mentor_id, why):
        bot, db = self.bot, self.bot.db
        for row in db.all("SELECT * FROM mentorships WHERE guild_id=? AND mentor_id=? AND status='active'",
                          guild.id, mentor_id):
            newbie = guild.get_member(row["newbie_id"])
            if not newbie:
                continue
            new = self.pick_mentor(guild, newbie.id)
            if new is not None and new.id == mentor_id:
                new = None
            th = await self.get_thread(guild, row["thread_id"])
            if new is None:
                db.q("UPDATE mentorships SET mentor_id=0 WHERE id=?", row["id"])
                await bot.log(guild, f"⚠️ {newbie.mention} остался без наставника ({why}), свободных нет — "
                                     "`/наставник назначить`", "hrlog", 0xFB8C00)
                if th:
                    try:
                        await th.send(f"⚠️ Наставник выбыл ({why}). Нового назначат вручную — вопросы пока пиши сюда.")
                    except discord.HTTPException:
                        pass
                continue
            db.q("UPDATE mentorships SET mentor_id=? WHERE id=?", new.id, row["id"])
            row = db.one("SELECT * FROM mentorships WHERE id=?", row["id"])
            if th:
                try:
                    await th.add_user(new)
                    await th.send(f"🔁 Наставник сменился ({why}): теперь с тобой {new.mention}. {newbie.mention}, "
                                  "вопросы — сюда же.")
                    if row["message_id"]:
                        await th.get_partial_message(row["message_id"]).edit(embed=self.card(guild, row),
                                                                             view=self.view(row))
                except discord.HTTPException:
                    pass
            await safe_dm(new, f"🎓 Тебе передан новичок **{newbie.display_name}** ({why}).")
            await bot.log(guild, f"🔁 Наставник {newbie.mention}: <@{mentor_id}> → {new.mention} ({why})", "hrlog",
                          0x26A69A)

    # ---------- ИИ-наставник: наставник не ответил за 10 минут — отвечает бот по базе знаний ----------
    AI_WAIT = 600
    QUESTION = ("?", "как ", "что ", "где ", "когда ", "можно", "нужно", "зачем", "почему", "кто ", "сколько")

    @commands.Cog.listener()
    async def on_message(self, message):
        ch = message.channel
        if message.author.bot or not isinstance(ch, discord.Thread) or not message.guild \
                or not self.bot.is_family(message.guild) or not self.bot.feature(message.guild, "hr:ai_mentor"):
            return
        db = self.bot.db
        row = db.one("SELECT * FROM mentorships WHERE guild_id=? AND thread_id=? AND status='active'", message.guild.id, ch.id)
        if not row:
            return
        if row["newbie_id"] != message.author.id:  # ответил человек — боту отвечать уже не нужно
            if row["ask_at"]:
                db.q("UPDATE mentorships SET ask_at=0 WHERE id=?", row["id"])
            return
        text = (message.content or "").strip()
        if len(text) < 8 or not any(q in text.lower() for q in self.QUESTION):
            return
        # один ответ на все вопросы подряд: каждый новый сдвигает срок, отвечаем с первого. В базе — чтобы пережить перезапуск
        db.q("UPDATE mentorships SET ask_msg=CASE WHEN ask_at>0 THEN ask_msg ELSE ? END, ask_at=? WHERE id=?", message.id,
             int(time.time()) + self.AI_WAIT, row["id"])

    @tasks.loop(minutes=1)
    @guarded
    async def ask_loop(self):
        """Вопросы новичков, на которые за 10 минут никто не ответил."""
        for row in self.bot.db.all("SELECT * FROM mentorships WHERE status='active' AND ask_at>0 AND ask_at<=?", int(time.time())):
            self.bot.db.q("UPDATE mentorships SET ask_at=0 WHERE id=?", row["id"])
            guild = self.bot.get_guild(row["guild_id"])
            # бот лежал сутки — разговор уже ушёл
            if guild and self.bot.feature(guild, "hr:ai_mentor") and time.time() - row["ask_at"] < 86400:
                try:
                    await self.answer_waiting(guild, row)
                except Exception:
                    log.exception("ИИ-наставник, срок №%s", row["id"])

    async def answer_waiting(self, guild, row):
        """Собрать вопросы новичка, оставшиеся без ответа, и ответить на все разом."""
        ch = await self.get_thread(guild, row["thread_id"])
        if ch is None or not row["ask_msg"]:
            return
        asked = []
        try:
            async for m in ch.history(after=discord.Object(row["ask_msg"] - 1), limit=50, oldest_first=True):
                if m.author.id == row["newbie_id"]:
                    asked.append(m)
                elif not m.author.bot:
                    return  # наставник (или руководство) уже ответил
        except livepanel.NET:
            return
        text = "\n".join(t for m in asked if (t := (m.content or "").strip()))
        if text:
            await self.ai_answer(asked[-1], row, text)

    async def ai_answer(self, message, row, question):
        ai = self.bot.ai_for(message.guild)
        if ai.on and getattr(ai, "is_claude", False):  # Claude — адаптивный наставник по статусу новичка
            return await self.adaptive_answer(message, row, ai, question)
        law = self.bot.get_cog("Lawyer")
        if not law or not ai.on:
            return
        try:
            text, _, used_ai = await law.answer(message.guild.id, question[:800])
        except Exception as e:  # noqa: BLE001 — лимит ИИ и т.п.: молчим, наставник ответит сам
            log.info("ИИ-наставник: %s", str(e)[:120])
            return
        if not used_ai or not text:
            return
        who = f"<@{row['mentor_id']}>" if row["mentor_id"] else "наставник"
        try:
            await message.reply(f"🤖 Пока {who} занят, отвечу по правилам:\n\n{text[:1700]}\n\n-# Это ответ бота по базе "
                                "знаний. Если что-то не так — наставник поправит.",
                                allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            pass

    def status_text(self, guild, row):
        """Реальный статус новичка для ИИ-наставника: чек-лист (что сделано), срок, войс/сборы/выговоры, экзамен."""
        items = self.bot.checklist(guild)
        marks = json.loads(row["checklist"] or "[]")
        voice, gatherings, warns = self.stats(row)
        left = (parse_dt(row["due_at"]) - now()).days if row["due_at"] else "?"
        exam = "" if not self.bot.feature(guild, "hr:exam") else \
            ("экзамен сдан" if self.exam_ok(guild, row["newbie_id"]) else "экзамен НЕ сдан (/экзамен сдать)")
        lines = [f"{i + 1}. [{'x' if i < len(marks) and marks[i] else ' '}] {t}" for i, t in enumerate(items)]
        return (f"СТАТУС НОВИЧКА: до решения ~{left} дн.; войс за срок {fmt_hours(voice)}; сборов {gatherings}; "
                f"выговоров {warns}; {exam}\nЧЕК-ЛИСТ ([x] — уже отмечено наставником):\n" + "\n".join(lines))

    async def adaptive_answer(self, message, row, ai, question=None):
        """ИИ-наставник на Claude: ответ + следующий шаг; отметки чек-листа — только кнопкой наставнику, важное —
        в ветку с упоминанием наставника. Ничего не пишет в базу сам."""
        g, question = message.guild, question or message.content
        try:
            kb_text, _, _ = await self.bot.kb.context_smart(g.id, question[:500], ai)
        except Exception:  # noqa: BLE001 — без базы ответит по статусу
            kb_text = ""
        system = (MENTOR_SYSTEM.format(family=self.bot.family(g).get("name")) + "\n\n" + self.status_text(g, row) +
                  "\n\nБАЗА ЗНАНИЙ:\n" + (kb_text or "пусто")[:12000])
        try:
            d = await ai.ask_json(system, f"Вопрос новичка: {question[:1500]}", max_tokens=700, smart=True)
        except Exception as e:  # noqa: BLE001 — лимит ИИ: молчим, наставник ответит сам
            log.info("ИИ-наставник: %s", str(e)[:120])
            return
        if not isinstance(d, dict) or not str(d.get("answer") or "").strip():
            return
        items = self.bot.checklist(g)
        marks = json.loads(row["checklist"] or "[]")
        done = []
        for n in d.get("done") or []:
            try:
                i = int(n) - 1
            except (TypeError, ValueError):
                continue
            if 0 <= i < len(items) and not (i < len(marks) and marks[i]) and i not in done:
                done.append(i)
        who = f"<@{row['mentor_id']}>" if row["mentor_id"] else "наставник"
        text = f"🤖 Пока {who} занят:\n\n{str(d['answer']).strip()[:900]}"
        if str(d.get("next_step") or "").strip():
            text += f"\n\n👣 **Следующий шаг:** {str(d['next_step']).strip()[:200]}"
        flag = str(d.get("flag") or "").strip()[:300]
        if done:
            text += "\n\n-# Похоже, сделано: " + ", ".join(f"п. {i + 1}" for i in done[:5]) + \
                    " — наставник, подтверди кнопкой."
        view = discord.ui.View(timeout=None)
        for i in done[:5]:
            view.add_item(MentorSuggest(row["id"], i))
        try:
            await message.reply(text[:1950] + "\n-# Ответ бота по базе и твоему статусу. Наставник поправит, если что.",
                                view=view if done else None, allowed_mentions=discord.AllowedMentions.none())
            if flag and row["mentor_id"]:  # важное — наставнику (с упоминанием), решение за ним
                await message.channel.send(f"⚠️ <@{row['mentor_id']}>, обрати внимание: {flag}",
                                           allowed_mentions=ONLY_USERS)
        except discord.HTTPException:
            pass

    async def confirm_item(self, inter, mid, i):
        """Кнопка из ответа ИИ-наставника: отметить пункт (только наставник/руководство), карточка обновится."""
        row = self.bot.db.one("SELECT * FROM mentorships WHERE id=?", mid)
        if not row or row["status"] != "active":
            return await inter.response.send_message("Испытательный срок уже завершён.", ephemeral=True)
        if not self.can_manage(inter.user, row):
            return await inter.response.send_message("Подтверждает наставник или руководство.", ephemeral=True)
        total = len(self.bot.checklist(inter.guild))
        if i >= total:
            return await inter.response.send_message("Чек-лист семьи поменяли — отметь в карточке.", ephemeral=True)
        marks = json.loads(row["checklist"] or "[]")
        marks += [False] * (total - len(marks))
        marks[i] = True
        self.bot.db.q("UPDATE mentorships SET checklist=? WHERE id=?", json.dumps(marks), mid)
        await inter.response.send_message(f"✅ Пункт {i + 1} отмечен ({inter.user.display_name}).")
        row = self.bot.db.one("SELECT * FROM mentorships WHERE id=?", mid)
        try:  # живая карточка срока — в ветке новичка
            th = await self.get_thread(inter.guild, row["thread_id"]) if row["thread_id"] else None
            msg = await th.fetch_message(row["message_id"]) if th and row["message_id"] else None
            if msg:
                await msg.edit(embed=self.card(inter.guild, row), view=self.view(row))
        except (discord.HTTPException, AttributeError):
            pass

    @commands.Cog.listener()
    async def on_member_update(self, before, after):
        g = after.guild
        if not self.bot.is_family(g):
            return
        if before.roles != after.roles and self.is_newbie(g, before) and not self.is_newbie(g, after) and self.bot.db.one(
                "SELECT 1 FROM mentorships WHERE guild_id=? AND newbie_id=? AND status='active'", g.id, after.id):
            self.bot.spawn(self.settle(g, after.id), name="mentor-settle")
        rookie = role_ids(self.bot, g, "newbie") or role_ids(self.bot, g, "member")
        if not wears(before, rookie) and wears(after, rookie) and self.bot.db.one(
                "SELECT 1 FROM mentorships WHERE guild_id=? AND newbie_id=? AND status='left'", g.id, after.id):
            self.bot.spawn(self.reopen(g, after.id), name="mentor-reopen")
        mentor, vac = self.bot.role(g, "mentor"), self.bot.role(g, "vacation")
        lost = mentor and mentor in before.roles and mentor not in after.roles
        away = vac and vac not in before.roles and vac in after.roles
        if lost or away:
            try:
                await self.reassign_from(g, after.id, "ушёл в отпуск" if away else "снята роль наставника")
            except Exception:
                log.exception("Переназначение наставника")

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        try:
            await self.reassign_from(member.guild, member.id, "ушёл с сервера")
        except Exception:
            log.exception("Переназначение наставника")
        # ушёл — и срок, закрытый раньше из-за снятой роли, уже не продолжится: дни вне сервера сроком не считаются
        self.bot.db.q("UPDATE mentorships SET role_off=0 WHERE guild_id=? AND newbie_id=? AND role_off=1", member.guild.id, member.id)
        for row in self.bot.db.all("SELECT * FROM mentorships WHERE guild_id=? AND newbie_id=? AND status='active'",
                                   member.guild.id, member.id):
            self.bot.db.q("UPDATE mentorships SET status='left', closed_at=? WHERE id=?", now_iso(), row["id"])
            th = await self.get_thread(member.guild, row["thread_id"])
            if th:
                try:
                    await th.send("🚪 Новичок покинул сервер. Ветка закрыта.")
                    await th.edit(archived=True, locked=True)
                except discord.HTTPException:
                    pass

    # ---------- кнопки ----------
    async def toggle(self, inter, mid, i):
        row = self.bot.db.one("SELECT * FROM mentorships WHERE id=?", mid)
        if not row or row["status"] != "active":
            return await inter.response.send_message("Испытательный срок уже завершён.", ephemeral=True)
        if not self.can_manage(inter.user, row):
            return await inter.response.send_message("Отмечать пункты может только наставник или руководство.",
                                                     ephemeral=True)
        checklist = json.loads(row["checklist"] or "[]")
        total = len(self.bot.checklist(inter.guild))
        if i >= total:
            return await inter.response.send_message("Чек-лист семьи поменяли — нажми «🔄 Обновить».", ephemeral=True)
        checklist += [False] * (total - len(checklist))
        checklist[i] = not checklist[i]
        self.bot.db.q("UPDATE mentorships SET checklist=? WHERE id=?", json.dumps(checklist), mid)
        row = self.bot.db.one("SELECT * FROM mentorships WHERE id=?", mid)
        await inter.response.edit_message(embed=self.card(inter.guild, row), view=self.view(row))

    async def decide(self, inter, mid, action):
        bot, db = self.bot, self.bot.db
        row = db.one("SELECT * FROM mentorships WHERE id=?", mid)
        if not row or row["status"] != "active":
            return await inter.response.send_message("Решение уже принято.", ephemeral=True)
        if not self.can_manage(inter.user, row):
            return await inter.response.send_message("Решение принимает наставник или руководство.", ephemeral=True)
        g = inter.guild
        newbie = g.get_member(row["newbie_id"])
        if action == "promote" and not self.exam_ok(g, row["newbie_id"]):
            return await inter.response.send_message("📕 Новичок ещё не сдал экзамен — сначала `/экзамен сдать`. "
                                                     "Или продлите срок.", ephemeral=True)
        if action == "promote" and newbie and (why := quest.rank_block(bot, newbie, "member")):
            return await inter.response.send_message(why, ephemeral=True)
        if action == "extend":
            # от «сейчас», если срок уже прошёл (бот был выключен); напоминания по продлению — заново
            due = max(parse_dt(row["due_at"]), now()) + dt.timedelta(days=3)
            # «половина срока позади» уже была: reminded=1 — остаётся только «за сутки до конца»
            if not db.q("UPDATE mentorships SET due_at=?, asked=0, asked_ts=0, asks=0, reminded=1 WHERE id=? AND asked=1",
                        due.isoformat(), mid).rowcount:
                return await inter.response.send_message("Срок уже продлили.", ephemeral=True)
            livepanel.touch(bot, g, "hub_lead")
            await inter.response.edit_message(view=None)
            await self.redraw(g, row["card_ch"], row["card_msg"])
            return await inter.followup.send(f"⏳ Испытательный срок продлён до {discord.utils.format_dt(due, 'D')} "
                                             f"({inter.user.mention}).")
        # до первого ожидания: двое нажали разное одновременно — выполнится только первое
        if not db.q("UPDATE mentorships SET status='deciding' WHERE id=? AND status='active'", mid).rowcount:
            return await inter.response.send_message("Решение уже принято.", ephemeral=True)
        text = ""
        try:
            await inter.response.defer()
            newbie, sure = await self.find(g, row["newbie_id"])
            if newbie is None and not sure:
                return await inter.followup.send("Discord сейчас не отвечает — нажми ещё раз через минуту.", ephemeral=True)
            if newbie is None:
                db.q("UPDATE mentorships SET status='left', closed_at=? WHERE id=?", now_iso(), mid)
                return await inter.followup.send("Новичок уже не на сервере.")
            if not self.is_newbie(g, newbie):  # иначе «Перевести» понизило бы Старший состав или вернуло снятого с семьи
                db.q("UPDATE mentorships SET status='active' WHERE id=? AND status='deciding'", mid)
                return await inter.followup.send(f"{newbie.mention}: {await self.not_newbie(g, newbie)}", ephemeral=True)
            if action == "promote":
                text = await self.promote(g, row, newbie, inter.user, decided=True)
            else:
                await bot.expel(newbie, inter.user, "Не прошёл испытательный срок")
                db.q("UPDATE mentorships SET status='failed', closed_at=? WHERE id=?", now_iso(), mid)
                text = f"❌ {newbie.mention} не прошёл испытательный срок. Решение: {inter.user.mention}"
        except (RoleError, *livepanel.NET) as e:  # кнопки остаются — можно нажать ещё раз
            return await inter.followup.send(f"❌ <@{row['newbie_id']}>: не вышло — {role_why(e)}", ephemeral=True)
        finally:
            db.q("UPDATE mentorships SET status='active' WHERE id=? AND status='deciding'", mid)
        try:
            await inter.edit_original_response(view=None)
        except discord.HTTPException:
            pass
        await inter.followup.send(text)
        await self.redraw(g, row["card_ch"], row["card_msg"])
        row = db.one("SELECT * FROM mentorships WHERE id=?", mid)
        th = await self.get_thread(inter.guild, row["thread_id"])
        if th and row["message_id"]:
            try:
                m = await th.fetch_message(row["message_id"])
                await m.edit(embed=self.card(inter.guild, row), view=None)
                await th.edit(archived=True, locked=True)
            except discord.HTTPException:
                pass

    # ---------- срок вышел ----------
    @tasks.loop(minutes=30)
    @guarded
    async def due_loop(self):
        db, waiting = self.bot.db, {}  # waiting: сервер → по кому спросить ещё раз — одним сообщением
        for row in db.all("SELECT * FROM mentorships WHERE status='active'"):
            guild = self.bot.get_guild(row["guild_id"])
            if not guild or guild.unavailable or not self.bot.is_family(guild):
                continue
            try:
                if row["asked"]:
                    await self.still_waiting(guild, row, waiting.setdefault(guild, []))
                elif parse_dt(row["due_at"]) <= now():
                    await self.term_over(guild, row)
                elif self.bot.feature(guild, "hr:remind"):
                    await self.remind(guild, row)
            except Exception:
                log.exception("Испытательный срок №%s", row["id"])
        for guild, items in waiting.items():
            try:
                await self.ask_again(guild, items)
            except Exception:
                log.exception("Повторный вопрос по испытательным срокам")

    async def where(self, guild, row):
        """Куда писать по сроку: ветка наставника, иначе кадровый журнал."""
        return await self.get_thread(guild, row["thread_id"]) or self.bot.ch(guild, "hrlog")

    async def remind(self, guild, row):
        """Напоминание наставнику: на середине срока и за сутки до конца (mentorships.reminded: 1, 2)."""
        start, due = parse_dt(row["started_at"]), parse_dt(row["due_at"])
        left = due - now()
        stage = 2 if left <= dt.timedelta(days=1) else 1 if now() >= start + (due - start) / 2 else 0
        if stage <= (row["reminded"] or 0):
            return
        c = await self.where(guild, row)
        if not c:
            return
        checklist = json.loads(row["checklist"] or "[]")
        total = len(self.bot.checklist(guild))
        done = sum(1 for x in checklist[:total] if x)
        voice, gatherings, warns = self.stats(row)
        todo = []
        if done < total:
            todo.append(f"отметить чек-лист ({done}/{total})")
        if not self.exam_ok(guild, row["newbie_id"]):
            todo.append("новичку — сдать экзамен (`/экзамен сдать`)")
        if not self.quest_ok(guild, row["newbie_id"]):
            todo.append("новичку — заполнить данные члена семьи (канал «База данных»)")
        head = "⏳ Завтра конец испытательного срока" if stage == 2 else "🕐 Половина испытательного срока позади"
        who = f"<@{row['mentor_id']}>" if row["mentor_id"] else (getattr(self.bot.role(guild, "hr_head"), "mention", ""))
        try:
            await c.send(content=who or None,
                         embed=self.bot.embed(head, f"Новичок: <@{row['newbie_id']}> · решение "
                                                    f"{discord.utils.format_dt(due, 'R')}\n"
                                                    f"📊 🎙 {fmt_hours(voice)} · 📣 сборов: {gatherings} · "
                                                    f"⚖️ выговоров: {warns}\n"
                                              + (("Осталось: " + "; ".join(todo)) if todo else "Всё готово ✅"),
                                              config.GOLD, guild),
                         allowed_mentions=discord.AllowedMentions(users=True, roles=True))
        except discord.HTTPException:
            return
        self.bot.db.q("UPDATE mentorships SET reminded=? WHERE id=?", stage, row["id"])

    async def still_waiting(self, guild, row, items=None):
        """Решение спросили, а его нет: мешавшее автопереводу могло уйти (сдал экзамен, вернулся) — проверяем снова;
        иначе раз в несколько дней спрашиваем ещё раз (ASK_MAX раз). items — куда сложить тех, о ком спросить одним сообщением."""
        newbie = guild.get_member(row["newbie_id"])
        if newbie and not self.is_newbie(guild, newbie):  # роль сменили мимо бота — спрашивать не о чем, сколько бы раз ни спрашивали
            return await self.not_newbie(guild, newbie)
        if not row["asked_ts"]:  # спросили ещё до этой версии — отсчёт с сегодняшнего дня, но не всем разом
            return self.bot.db.q("UPDATE mentorships SET asked_ts=? WHERE id=?", int(time.time()) - row["id"] % 3 * 86400, row["id"])
        again = time.time() - row["asked_ts"] >= ASK_AGAIN and (newbie is None or (row["asks"] or 0) < ASK_MAX)
        if again or (newbie and self.bot.feature(guild, "hr:auto") and not self.blockers(guild, row, newbie)
                     and time.time() - self.auto_failed.get(row["id"], float("-inf")) > AUTO_RETRY):
            await self.term_over(guild, row, items)

    async def ask_again(self, guild, items):
        """Решения так и нет — напомнить: один новичок — своей карточкой, несколько — одним сообщением со списком и одним пингом."""
        items = [x for x in items if (x[0]["asks"] or 0) < ASK_MAX]
        if len(items) < 2:
            for row, newbie, why in items:
                await self.ask(guild, row, newbie, why, repeat=True)
            return
        hr = self.bot.role(guild, "hr_head")
        c = self.bot.ch(guild, "hrlog") or await self.where(guild, items[0][0])
        if not c:
            return
        v = discord.ui.View(timeout=None)
        for row, newbie, _ in items[:25]:
            v.add_item(MentorAsk(row["id"], newbie.display_name))
        text = "Срок вышел, а решения нет. Кнопка с именем — перевести, продлить или исключить."
        for n, (_, newbie, why) in enumerate(items):
            line = f"\n• <@{newbie.id}>" + (" — " + " ".join(why) if why else "")
            if len(text) + len(line) > 3800:
                text += f"\n…и ещё {len(items) - n} — на панели руководства."
                break
            text += line
        who = hr.mention if hr else " ".join(dict.fromkeys(f"<@{r['mentor_id']}>" for r, _, _ in items if r["mentor_id"]))[:1900]
        try:
            m = await c.send(content=who or None, embed=self.bot.embed(f"⏰ Ждут решения: {len(items)}", text, config.GOLD, guild), view=v,
                             allowed_mentions=discord.AllowedMentions(users=True, roles=True))
        except livepanel.NET as e:
            return log.info("Повторный вопрос по срокам не ушёл — %s", e)
        await self.asked(guild, [r for r, _, _ in items], c, m, repeat=True)

    async def asked(self, guild, rows, c, m, repeat):
        """Вопрос ушёл сообщением m: запомнить и снять кнопки у прошлых карточек тех же людей."""
        for r in rows:
            self.bot.db.q("UPDATE mentorships SET asked=1, asked_ts=?, asks=COALESCE(asks, 0)+?, card_ch=?, card_msg=? WHERE id=?",
                          int(time.time()), int(repeat), c.id, m.id, r["id"])
        livepanel.touch(self.bot, guild, "hub_lead")  # решение ждёт руководство — оно видно на панели
        for ch, mid in {(r["card_ch"], r["card_msg"]) for r in rows if r["card_msg"]}:
            await self.redraw(guild, ch, mid)
        old = {r["id"]: r for r in rows if repeat and not r["card_msg"]}  # спрашивали до этой версии — ищем карточку сами
        for ch in {x.id: x for x in [await self.where(guild, r) for r in old.values()] if x}.values():
            try:
                async for x in ch.history(limit=200):
                    mine = {getattr(b, "custom_id", None) for row in x.components for b in getattr(row, "children", ())}
                    if x.id != m.id and any(f"mdec:{i}:extend" in mine or f"mdec:{i}:promote" in mine for i in old):
                        await x.edit(view=None)
            except livepanel.NET as e:
                log.info("Старые карточки сроков не нашёл — %s", e)

    async def redraw(self, guild, ch, mid):
        """Карточка с вопросом: оставить кнопки только тех, по кому решения ещё ждут именно на ней."""
        c = guild.get_channel_or_thread(ch) if ch and mid else None
        if c is None:
            return
        v = discord.ui.View(timeout=None)
        for r in self.bot.db.all("SELECT id, newbie_id FROM mentorships WHERE guild_id=? AND card_msg=? AND status='active' AND asked=1 "
                                 "ORDER BY id LIMIT 25", guild.id, mid):
            v.add_item(MentorAsk(r["id"], getattr(guild.get_member(r["newbie_id"]), "display_name", "Решить")))
        try:
            await c.get_partial_message(mid).edit(view=v if v.children else None)
        except livepanel.NET as e:
            log.info("Карточку срока не поправил — %s", e)

    def blockers(self, guild, row, newbie):
        """Что мешает перевести новичка → [причины словами]."""
        bot, why = self.bot, []
        _, _, warns = self.stats(row)
        exam = self.exam_ok(guild, newbie.id)
        idle_days = bot.num(guild, "auto_idle_days")
        idle = bool(idle_days) and is_inactive(bot, guild, newbie, idle_days)
        if not exam:
            why.append("📕 экзамен не сдан")
        if not self.quest_ok(guild, newbie.id):
            why.append("🗄 данные члена семьи не заполнены — до этого не повысить")
        if warns:
            why.append(f"⚖️ выговоров за срок: {warns}")
        if idle:
            why.append(f"💤 не появлялся {idle_days}+ дн.")
        return why

    async def term_over(self, guild, row, items=None):
        """Срок вышел: перевести самим или спросить. items — не спрашивать сразу, а сложить сюда (спросим одним сообщением)."""
        bot, db = self.bot, self.bot.db
        newbie, sure = await self.find(guild, row["newbie_id"])
        if newbie is None:
            if sure:
                db.q("UPDATE mentorships SET status='left', closed_at=? WHERE id=? AND status='active'", now_iso(), row["id"])
            return
        if not self.is_newbie(guild, newbie):
            await self.not_newbie(guild, newbie)
            return
        why = self.blockers(guild, row, newbie)
        if bot.feature(guild, "hr:auto") and not why:
            # авто-перевод: срок вышел, экзамен сдан (или не нужен), выговоров за срок нет
            db.q("UPDATE mentorships SET asked=1 WHERE id=?", row["id"])
            try:
                return await self.promote(guild, row, newbie, guild.me, auto=True)
            except (RoleError, *livepanel.NET) as e:
                log.warning("Автоперевод новичка (срок №%s): %s", row["id"], e)
                self.auto_failed[row["id"]] = time.time()
                why.append(f"🔧 {role_why(e)}")
        if bot.feature(guild, "hr:auto") and why:
            why.insert(0, "Автоперевод не сработал:")
        if items is not None:
            return items.append((row, newbie, why))
        await self.ask(guild, row, newbie, why)

    async def ask(self, guild, row, newbie, why, repeat=False):
        """Карточка «пора решить» по одному новичку — в ветку наставника или кадровый журнал."""
        bot = self.bot
        c = await self.where(guild, row)
        if not c:
            return
        hr = bot.role(guild, "hr_head")
        mention = (f"<@{row['mentor_id']}> " if row["mentor_id"] else "") + (hr.mention if hr else "")
        try:
            m = await c.send(content=mention or None,
                             embed=bot.embed("⏰ Испытательный срок закончился",
                                             f"Пора решить судьбу <@{newbie.id}>. Решение принимает наставник или "
                                             "руководство." + ("\n" + " ".join(why) if why else ""), config.GOLD, guild),
                             view=decisions(row["id"]), allowed_mentions=discord.AllowedMentions(users=True, roles=True))
        except livepanel.NET:
            return
        await self.asked(guild, [row], c, m, repeat)

    async def promote(self, guild, row, newbie, by, auto=False, decided=False):
        """Перевод в Члены семьи по итогам срока (кнопкой или автоматически). decided — решение уже занято кнопкой."""
        bot, db = self.bot, self.bot.db
        if not db.q("UPDATE mentorships SET status='done', closed_at=? WHERE id=? AND status=?", now_iso(), row["id"],
                    "deciding" if decided else "active").rowcount:
            raise RoleError("решение по нему уже приняли")
        try:
            await bot.set_rank(newbie, "member", by, reason="Испытательный срок пройден" + (" (автоматически)" if auto else ""))
        except (RoleError, *livepanel.NET):  # не перевели — срок остаётся открытым
            db.q("UPDATE mentorships SET status='active', closed_at=NULL WHERE id=?", row["id"])
            raise
        await safe_dm(newbie, f"🎓 Поздравляем! Испытательный срок пройден — теперь ты 👥 Член семьи {config.FAMILY}!")
        bot.emit(guild, "mentor_done", member=newbie, mentor=guild.get_member(row["mentor_id"] or 0))
        text = (f"🎓 {newbie.mention} прошёл испытательный срок и стал 👥 Членом семьи! "
                + ("Перевёл бот автоматически: срок вышел, экзамен сдан, выговоров нет." if auto
                   else f"Решение: {by.mention}"))
        if auto:
            c = await self.where(guild, row)
            if c:
                try:
                    await c.send(text)
                except discord.HTTPException:
                    pass
            await self.close_card(guild, row["id"])
        return text

    # ---------- выслуга новичка ----------
    def newbie_since(self, guild, member):
        """Когда человек стал новичком → (дата UTC или None, строка идущего срока или None).
        Приоритет: идущий испытательный срок → принятая заявка → вход на сервер."""
        db = self.bot.db
        row = db.one("SELECT * FROM mentorships WHERE guild_id=? AND newbie_id=? AND status='active'",
                     guild.id, member.id)
        start = None
        try:
            if row and row["started_at"]:
                start = parse_dt(row["started_at"])
            else:
                app = db.one("SELECT decided_at, created_at FROM applications WHERE guild_id=? AND user_id=? AND "
                             "status='accepted' ORDER BY id DESC", guild.id, member.id)
                if app and (app["decided_at"] or app["created_at"]):
                    start = parse_dt(app["decided_at"] or app["created_at"])
        except (TypeError, ValueError):
            start = None
        start = start or member.joined_at
        if start is not None and start.tzinfo is None:
            start = start.replace(tzinfo=dt.timezone.utc)
        return start, row

    def served(self, guild, member, min_days=None):
        """Отбыл ли новичок срок. Мерка одна с автопереводом: идущий срок — по его due_at (с продлениями
        «⏳ +3 дня»), без строки срока — дата «стал новичком» + срок семьи (/наставник срок, probation:days).
        min_days — срок, явно названный в команде («7 дней или более»), он главнее настройки."""
        start, row = self.newbie_since(guild, member)
        if start is None:
            return False  # не знаем, когда пришёл, — не переводим вслепую
        if min_days is not None:
            return (now() - start).days >= min_days
        if row and row["due_at"]:
            try:
                return parse_dt(row["due_at"]) <= now()
            except (TypeError, ValueError):
                pass
        return (now() - start).days >= self.days(guild)

    # ---------- массовый перевод (речь: promote_newbies) ----------
    def term(self, guild, actor, min_days):
        """Какой срок проверяем: свой в команде, но короче семейного — только у руководства и начальника кадров."""
        own = self.days(guild)
        if min_days is None or (actor is not None and min_days < own and not self.bot.has(actor, config.LEAD + ["hr_head"])):
            return own
        return min_days

    def newbie_pool(self, guild, only_active=True, days=INACTIVE_DAYS, actor=None, min_days=None):
        """Новички семьи, разложенные по причинам (Pool). Мерки те же, что у авто-испытательного срока: выслуга (served),
        выговоры за срок, экзамен (если включён hr:exam), активность как в «Неактиве»."""
        role = self.bot.role(guild, "newbie")
        pool = Pool([], [], [], [], [], [])
        if not role:
            return pool
        boss = min_days is not None and (actor is None or self.bot.has(actor, config.LEAD + ["hr_head"]))
        for m in role.members:
            if m.bot:
                continue
            start, _ = self.newbie_since(guild, m)
            if actor is not None and (m.id == actor.id or not self.bot.outranks(actor, m)):
                pool.higher.append(m)
            elif not self.served(guild, m, min_days) or not (boss or self.served(guild, m)):  # рекрутёр срок не сократит
                pool.fresh.append(m)
            elif start and self.warns_since(guild.id, m.id, start.isoformat()):
                pool.warned.append(m)
            elif not self.exam_ok(guild, m.id) or not self.quest_ok(guild, m.id):
                pool.no_exam.append(m)
            elif only_active and is_inactive(self.bot, guild, m, days):
                pool.idle.append(m)
            else:
                pool.ready.append(m)
        return pool

    def bulk_ids(self, guild, by, only_active=True, min_days=None):
        """Кого переведёт одно подтверждение — ровно этих людей и показываем."""
        return [m.id for m in self.newbie_pool(guild, only_active, actor=by, min_days=clamp_days(min_days)).ready[:BULK_MAX]]

    async def promote_newbies(self, guild, by, only_active=True, days=INACTIVE_DAYS, min_days=None, only=None):
        """Перевести всех подходящих новичков в Члены семьи. Идущий испытательный срок закрывается как пройденный
        (тот же promote, что у кнопки и автоперевода). min_days — срок из команды, иначе срок семьи.
        only — id тех, кого показали перед подтверждением: остальных не трогаем, а этих проверяем ещё раз. → отчёт."""
        min_days = clamp_days(min_days)
        ready, idle, no_exam, fresh, higher, warned = self.newbie_pool(guild, only_active, days, by, min_days)
        ready = [m for m in ready if only is None or m.id in only]
        done, failed, cause = [], [], ""
        for m in ready[:BULK_MAX]:
            try:
                row = self.bot.db.one("SELECT * FROM mentorships WHERE guild_id=? AND newbie_id=? AND status='active'",
                                      guild.id, m.id)
                if row:
                    await self.promote(guild, row, m, by)
                    await self.close_card(guild, row["id"])
                else:
                    await self.bot.set_rank(m, "member", by, reason="Массовый перевод новичков")
                done.append(m.display_name)
            except (RoleError, *livepanel.NET) as e:
                failed.append(m.display_name)
                cause = role_why(e)
        lines = [f"{'🎓' if done else '❌'} Переведены в Члены семьи ({len(done)}): " + (", ".join(done) or "никого")]
        if len(ready) > BULK_MAX:
            lines.append(f"🔁 Ещё {len(ready) - BULK_MAX} — повтори команду.")
        if fresh:
            lines.append(f"⏳ Ещё не отбыли срок ({self.term(guild, by, min_days)} дн.) — {len(fresh)} чел.: "
                         + ", ".join(m.display_name for m in fresh[:20]))
        if warned:
            lines.append(f"⚖️ Выговоры за срок ({len(warned)}): " + ", ".join(m.display_name for m in warned[:20]) +
                         " — решай по каждому отдельно")
        if idle:
            lines.append(f"💤 Пропустил неактивных {days}+ дн. ({len(idle)}): " + ", ".join(m.display_name for m in idle[:20]))
        if no_exam:
            lines.append(f"📕 Без экзамена или данных члена семьи ({len(no_exam)}): " + ", ".join(m.display_name for m in no_exam[:20]))
        if higher:
            lines.append(f"⛔ Не по чину ({len(higher)}): " + ", ".join(m.display_name for m in higher[:10]))
        if failed:
            lines.append(f"⚠️ Не вышло ({cause}): " + ", ".join(failed[:10]))
        if done:
            await self.bot.log(guild, f"🎓 Массовый перевод новичков в Члены семьи ({by.mention}): {', '.join(done)}"[:1900],
                               "hrlog", 0x26A69A)
        return "\n".join(lines)

    @app_commands.command(name="перевести-новичков",
                          description="Перевести в Члены семьи всех новичков, кто отбыл срок, активен и сдал экзамен")
    @app_commands.rename(min_days="мин_дней", all_="и_неактивных")
    @app_commands.describe(min_days="Свой срок вместо срока семьи; короче семейного — только руководство и начальник кадров",
                           all_="Переводить и тех, кто давно не появлялся")
    @app_commands.default_permissions(manage_roles=True)
    @app_commands.guild_only()
    async def promote_cmd(self, inter: discord.Interaction, min_days: app_commands.Range[int, 0, 365] = None,
                          all_: bool = False):
        if not self.bot.has(inter.user, config.HR):
            return await inter.response.send_message("⛔ Это решают кадры и руководство.", ephemeral=True)
        found = self.newbie_pool(inter.guild, not all_, actor=inter.user, min_days=min_days)
        ready, ids = found.ready[:BULK_MAX], [m.id for m in found.ready[:BULK_MAX]]
        skipped = [(f"⏳ Не отбыли срок ({self.term(inter.guild, inter.user, min_days)} дн.)", found.fresh),
                   ("⚖️ Есть выговоры за срок", found.warned), ("💤 Неактивны", found.idle),
                   ("📕 Без экзамена или данных", found.no_exam), ("🔁 Не поместились, повтори команду", found.ready[BULK_MAX:])]
        text = f"🎓 Переведу в Члены семьи: **{len(ready)}** — " + (", ".join(m.display_name for m in ready)[:1200] or "никого")
        text += "".join(f"\n{why}: {len(people)} — {', '.join(m.display_name for m in people[:5])}{'…' if len(people) > 5 else ''}"
                        for why, people in skipped if people)[:700]
        if not ready:
            return await inter.response.send_message(text, ephemeral=True)
        cog, author = self, inter.user

        class Go(discord.ui.View):
            @discord.ui.button(label="Перевести", emoji="✅", style=discord.ButtonStyle.success)
            async def go(self, i: discord.Interaction, _):
                if i.user.id != author.id:
                    return await i.response.send_message("Подтверждает тот, кто запускал.", ephemeral=True)
                self.stop()
                await i.response.edit_message(content="🎓 Перевожу…", view=None)
                report = await cog.promote_newbies(i.guild, author, not all_, min_days=min_days, only=ids)
                await i.followup.send(report[:1990])

        await inter.response.send_message(text, view=Go(timeout=300), ephemeral=True)

    async def set_mentor(self, guild, newbie, mentor, by, anyone=False):
        """Назначить или сменить наставника (mentor=None — подобрать свободного) — для команды, карточки и речи. → текст ответа.
        Есть ли наставник — по mentor_id: ветка остаётся и без него. anyone — человек выбран явно, роль наставника не нужна."""
        db = self.bot.db
        if mentor is not None and (mentor.bot or not (anyone or self.bot.has(mentor, config.MENTORS) or
                                                      any(r.id in self.mentor_ids(guild) for r in mentor.roles))):
            return f"❌ {mentor.display_name} — не наставник (нужна роль 🎓 Наставник)."
        if mentor is not None and mentor.id == newbie.id:
            return "❌ Новичок не может быть наставником самому себе."
        if not self.is_newbie(guild, newbie):
            return f"❌ {newbie.display_name} — не новичок семьи: наставник и испытательный срок только для новичков."
        row = db.one("SELECT * FROM mentorships WHERE guild_id=? AND newbie_id=? AND status='active'", guild.id, newbie.id)
        if row and row["mentor_id"] and not mentor:
            return f"У {newbie.display_name} уже есть наставник — скажи, кого назначить вместо."
        try:
            th = await self.get_thread(guild, row["thread_id"], strict=True) if row and row["thread_id"] else None
        except livepanel.NET:
            return "❌ Discord сейчас не отвечает — попробуй ещё раз через минуту."
        if th is None:  # срока ещё нет, он шёл без наставника или ветку удалили
            r = await self.assign(guild, newbie, mentor, by=by, keep=row)
            return (f"✅ {newbie.display_name}: наставник назначен — <@{r['mentor_id']}>." if r and r["mentor_id"]
                    else "❌ Не назначил: " + self.why_not(guild, newbie))
        mentor = mentor or self.pick_mentor(guild, newbie.id)
        if mentor is None:
            return "❌ Не назначил: нет свободного наставника (роль 🎓 Наставник). Укажи человека сам."
        if mentor.id == row["mentor_id"]:
            return f"{mentor.display_name} и так наставник {newbie.display_name}."
        try:
            await th.add_user(mentor)
        except livepanel.NET as e:
            return f"❌ {mentor.display_name} не попал в ветку новичка: {role_why(e)}"
        db.q("UPDATE mentorships SET mentor_id=? WHERE id=?", mentor.id, row["id"])
        row = db.one("SELECT * FROM mentorships WHERE id=?", row["id"])
        try:
            await th.send(f"🔁 Новый наставник: {mentor.mention} (назначил {by.mention})")
            if row["message_id"]:
                await th.get_partial_message(row["message_id"]).edit(embed=self.card(guild, row), view=self.view(row))
        except livepanel.NET as e:
            log.info("Смена наставника: ветка не обновлена — %s", str(e)[:120])
        await safe_dm(mentor, f"🎓 Тебе передан новичок **{newbie.display_name}**. Ветка: {th.jump_url}")
        await self.bot.log(guild, f"🔁 Наставник {newbie.mention} → {mentor.mention} ({by.mention})", "hrlog", 0x26A69A)
        return f"✅ {newbie.display_name}: новый наставник — {mentor.display_name}."

    async def close_card(self, guild, mid):
        row = self.bot.db.one("SELECT * FROM mentorships WHERE id=?", mid)
        th = await self.get_thread(guild, row["thread_id"])
        if th and row["message_id"]:
            try:
                m = await th.fetch_message(row["message_id"])
                await m.edit(embed=self.card(guild, row), view=None)
                await th.edit(archived=True, locked=True)
            except discord.HTTPException:
                pass

    @ask_loop.before_loop
    @due_loop.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()

    # ---------- команды ----------
    @group.command(name="назначить", description="Назначить (или сменить) наставника новичку")
    @app_commands.rename(newbie="новичок", mentor="наставник")
    @staff_only(config.MENTORS)
    async def assign_cmd(self, inter: discord.Interaction, newbie: discord.Member, mentor: discord.Member = None):
        await inter.response.defer(ephemeral=True)
        await inter.followup.send(await self.set_mentor(inter.guild, newbie, mentor, inter.user, anyone=True), ephemeral=True)

    @group.command(name="срок", description="Длительность испытательного срока для новых новичков (в днях)")
    @app_commands.rename(days="дней")
    @app_commands.describe(days="1–60 дней (по умолчанию 7)")
    @staff_only(config.LEAD + ["hr_head"])
    async def days_cmd(self, inter: discord.Interaction, days: app_commands.Range[int, 1, 60]):
        self.bot.db.gset(inter.guild, "probation:days", int(days))
        self.bot.db.gset(inter.guild, "set:probation_days", int(days))  # то же число, что в /настройки → «Числа»
        auto = self.bot.feature(inter.guild, "hr:auto")
        await inter.response.send_message(
            f"✅ Испытательный срок — **{days} дн.** (для тех, кого примут дальше; у текущих срок не меняется).\n"
            f"По окончании бот {'сам переводит в 👥 Члены семьи, если экзамен сдан и выговоров нет' if auto else 'спрашивает решение у наставника и кадровика'}"
            " — переключается в `/настройки` → «Кадры».", ephemeral=True)
        await self.bot.log(inter.guild, f"⚙️ Испытательный срок: **{days} дн.** ({inter.user.mention})", "hrlog")

    @group.command(name="список", description="Новички на испытательном сроке")
    @staff_only(config.MENTORS + ["recruiter"])
    async def list_cmd(self, inter: discord.Interaction):
        rows = self.bot.db.all("SELECT * FROM mentorships WHERE guild_id=? AND status='active' ORDER BY due_at",
                               inter.guild.id)
        lines = []
        for r in rows:
            done = sum(1 for x in json.loads(r["checklist"] or "[]") if x)
            mentor = f"<@{r['mentor_id']}>" if r["mentor_id"] else "без наставника"
            lines.append(f"<@{r['newbie_id']}> ← {mentor} · {done}/{len(self.bot.checklist(inter.guild))} · "
                         f"решение {discord.utils.format_dt(parse_dt(r['due_at']), 'R')}")
        await inter.response.send_message(embed=self.bot.embed(f"🎓 На испытательном сроке: {len(rows)}",
                                                               "\n".join(lines)[:4000] or "Никого", config.GOLD,
                                                               inter.guild), ephemeral=True)

    @group.command(name="рейтинг", description="Лучшие наставники")
    async def rating_cmd(self, inter: discord.Interaction):
        rows = self.bot.db.all("""SELECT mentor_id, SUM(status='done') ok, SUM(status='failed') bad,
                                  SUM(status='active') act FROM mentorships WHERE guild_id=? AND mentor_id<>0 GROUP BY mentor_id
                                  ORDER BY ok DESC, act DESC LIMIT 15""", inter.guild.id)
        medals = ["🥇", "🥈", "🥉"]
        lines = [f"{medals[i] if i < 3 else f'`{i + 1}.`'} <@{r['mentor_id']}> — 🎓 выпустил: **{r['ok'] or 0}** · "
                 f"сейчас: {r['act'] or 0} · не прошли: {r['bad'] or 0}" for i, r in enumerate(rows)]
        await inter.response.send_message(embed=self.bot.embed("🏆 Рейтинг наставников", "\n".join(lines) or "Пока пусто",
                                                               config.GOLD, inter.guild))


async def setup(bot):
    bot.add_dynamic_items(MentorCheck, MentorStat, MentorDecision, MentorSuggest, MentorAsk)
    await bot.add_cog(Mentorship(bot))
