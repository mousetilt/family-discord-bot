# -*- coding: utf-8 -*-
"""Казна семьи (Фаза 2, docs/СПЕЦ_КАЗНА.md). Внутриигровые вирты, НЕ реальные деньги.
• Баланс = приходы + взносы − расходы (таблица treasury_tx, всё по guild_id).
• Членские взносы: сумма и период (неделя/месяц) в guild_settings dues:amount / dues:period; кто сдал, кто должен.
  Освобождены: в отпуске и новички на испытательном.
• Вести и видеть казну — config.TREASURY (Глава, зам, совет, казначей, старший состав). Взнос настраивают Глава/зам.
• Управление: речью («Швейцар, внеси в казну 50к от Пети») и кнопками /панель → Казна. /казна — ярлык, скрыт у рядовых.
• Каждая операция — в канал казны (ch:treasury_log, иначе кадровый журнал) с чеком-картинкой; над закреплённой панелью
  канала — табло (рисунки — core/panelart, ставит их Hub). Тумблер картинок казны — treasury:cards.
Модуль «treasury» в /настройки, по умолчанию включён."""
import asyncio
import contextvars
import datetime as dt
import io
import json
import logging

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from core import config, livepanel, panelart
from core.botcore import answer_after, guarded, now, safe_dm
from core.family import keep
from core.parse import fmt_amount as fmt, is_zero, parse_amount  # noqa: F401 — их берут и другие коги

log = logging.getLogger("family-bot.treasury")
TREASURY = config.TREASURY
DUES_SETTERS = ["leader", "deputy"]  # взнос и ставки зарплат настраивают Глава и заместитель
FINERS = TREASURY + ["hr_head"]  # штраф выписывают ещё и кадры (вместе с выговором); оплату отмечает казна
RATE_ROLES = list(config.ROSTER_ORDER)  # роли, на которые можно поставить ставку зарплаты
ROLE_CHOICES = [app_commands.Choice(name=config.ROLE_NAMES[k], value=k) for k in RATE_ROLES][:25]
PERIODS = {"week": "неделю", "month": "месяц"}
NET = (discord.DiscordException, aiohttp.ClientError, OSError)  # Discord не ответил или отказал: деньги к этому времени уже записаны

PENDING_SCHEMA = """
CREATE TABLE IF NOT EXISTS treasury_pending(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, actor_id INTEGER NOT NULL, kind TEXT NOT NULL,
    payload TEXT, summary TEXT, ts INTEGER NOT NULL, status TEXT DEFAULT 'wait', channel_id INTEGER, message_id INTEGER,
    nudged INTEGER DEFAULT 0);
"""  # nudged — казначею напомнили, что заявка скоро сгорит
RECOUNT_SCHEMA = """
CREATE TABLE IF NOT EXISTS treasury_recounts(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, actor_id INTEGER, before INTEGER, actual INTEGER,
    moved INTEGER DEFAULT 0, tx_id INTEGER, ts INTEGER NOT NULL, undone INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS treasury_archive(
    id INTEGER, guild_id INTEGER NOT NULL, user_id INTEGER, actor_id INTEGER, amount INTEGER NOT NULL, kind TEXT NOT NULL,
    reason TEXT, ts INTEGER NOT NULL, recount_id INTEGER NOT NULL, archived_ts INTEGER);
CREATE INDEX IF NOT EXISTS ix_treasury_archive ON treasury_archive(guild_id, recount_id);
"""
RECOUNT_REASON = "перерасчёт: остаток в казне"
PENDING_TTL = 48 * 3600  # операция «себе» ждёт второго подтверждения не дольше двух суток
PENDING_NUDGE = 6 * 3600  # за столько до срока напоминаем казначею
CLAIMS = ("due_claim", "fine_claim")  # «я сдал» от самого участника
WRITTEN = contextvars.ContextVar("treasury_written", default=None)  # номера операций, записанных за одно подтверждение


class SecondConfirm(discord.ui.DynamicItem[discord.ui.Button], template=r"trp:(?P<a>ok|no):(?P<id>\d+)"):
    """Операция казны «себе» (выплата себе, свой штраф): подтверждает ДРУГОЙ человек из казны."""

    def __init__(self, a, pid):
        super().__init__(discord.ui.Button(label="Подтвердить" if a == "ok" else "Отклонить",
                                           emoji="✅" if a == "ok" else "✖️",
                                           style=discord.ButtonStyle.success if a == "ok" else discord.ButtonStyle.danger,
                                           custom_id=f"trp:{a}:{pid}"))
        self.a, self.pid = a, pid

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["a"], int(match["id"]))

    async def callback(self, inter: discord.Interaction):
        await inter.client.get_cog("Treasury").decide_pending(inter, self.pid, self.a == "ok")


def msk_now():
    return now().astimezone(dt.timezone(dt.timedelta(hours=config.GATHER_UTC_OFFSET)))


def period_start(period):
    """Начало текущего периода взносов (по Москве) → unix-время."""
    t = msk_now().replace(hour=0, minute=0, second=0, microsecond=0)
    t = t.replace(day=1) if period == "month" else t - dt.timedelta(days=t.weekday())
    return int(t.timestamp())


def clean(s, n=200):
    return " ".join(str(s or "").split())[:n]


class OverdraftView(discord.ui.View):
    """Расход больше баланса — только после явного подтверждения."""

    def __init__(self, cog, author_id, amount, reason):
        super().__init__(timeout=180)
        self.cog, self.author_id, self.amount, self.reason = cog, author_id, amount, reason

    async def interaction_check(self, inter):
        if inter.user.id != self.author_id:
            await inter.response.send_message("Подтвердить может только тот, кто проводит расход.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Да, провести (казна уйдёт в минус)", style=discord.ButtonStyle.danger, emoji="⚠️")
    async def yes(self, inter, _):
        self.stop()
        await inter.response.defer()
        text = await self.cog.spend(inter.guild, inter.user, self.amount, self.reason)
        await inter.edit_original_response(content=text, view=None)

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.secondary)
    async def no(self, inter, _):
        self.stop()
        await inter.response.edit_message(content="Отменено. Казна не тронута.", view=None)


class DueAgainView(discord.ui.View):
    """Взнос за период уже закрыт — ещё один записываем только после явного подтверждения."""

    def __init__(self, cog, author_id, member, amount):
        super().__init__(timeout=180)
        self.cog, self.author_id, self.member, self.amount = cog, author_id, member, amount

    @discord.ui.button(label="Да, сдал ещё раз — записать", style=discord.ButtonStyle.danger, emoji="⚠️")
    async def yes(self, inter, _):
        if inter.user.id != self.author_id:
            return await inter.response.send_message("Подтвердить может только тот, кто отмечает взнос.", ephemeral=True)
        self.stop()
        await inter.response.defer()
        text = await self.cog.take_due(inter.guild, inter.user, self.member, self.amount, again=True)
        await inter.edit_original_response(content=text, view=None)

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.secondary)
    async def no(self, inter, _):
        self.stop()
        await inter.response.edit_message(content="Отменено. Казна не тронута.", view=None)


class RecountView(discord.ui.View):
    """Подтверждение перерасчёта: старые операции уходят в архив, казна начинается с реального остатка."""

    def __init__(self, cog, author_id, actual):
        super().__init__(timeout=300)
        self.cog, self.author_id, self.actual = cog, author_id, actual

    async def interaction_check(self, inter):
        if inter.user.id != self.author_id:
            await inter.response.send_message("Подтвердить может только тот, кто делает перерасчёт.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Да, пересчитать казну", style=discord.ButtonStyle.danger, emoji="🔄")
    async def yes(self, inter, _):
        self.stop()
        await inter.response.edit_message(content="🔄 Пересчитываю…", view=None)
        text = await self.cog.recount(inter.guild, inter.user, self.actual)
        await inter.edit_original_response(content=text)

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.secondary)
    async def no(self, inter, _):
        self.stop()
        await inter.response.edit_message(content="Отменено. Казна не тронута.", view=None)


class PayView(discord.ui.View):
    """Подтверждение выплаты зарплат (показывает список и сумму)."""

    def __init__(self, cog, author_id, pairs, reason, ranks=False, seen=None):
        super().__init__(timeout=300)
        self.seen = seen  # отметки «уже платили» на момент расчёта (Treasury.marks)
        self.cog, self.author_id, self.pairs, self.reason, self.ranks = cog, author_id, pairs, reason, ranks

    async def interaction_check(self, inter):
        if inter.user.id != self.author_id:
            await inter.response.send_message("Подтвердить может только тот, кто проводит выплату.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Выплатить", style=discord.ButtonStyle.success, emoji="💸")
    async def yes(self, inter, _):
        self.stop()
        await inter.response.edit_message(content="💸 Выплачиваю…", view=None)
        text = await self.cog.payout(inter.guild, inter.user, self.pairs, self.reason, self.ranks, seen=self.seen)
        await inter.edit_original_response(content=text)

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.secondary)
    async def no(self, inter, _):
        self.stop()
        await inter.response.edit_message(content="Отменено. Казна не тронута.", view=None)


def treasury_only(keys=None):
    async def pred(inter: discord.Interaction):
        cog = inter.client.get_cog("Treasury")
        return bool(cog) and await cog.gate(inter, None, keys or TREASURY)
    pred.keys = keys or TREASURY  # type: ignore[attr-defined]  # как у staff_only: лишнюю кнопку панель не покажет
    return app_commands.check(pred)


class Treasury(commands.Cog):
    group = app_commands.Group(name="казна", description="Казна семьи: баланс, приход, расход, взносы",
                               default_permissions=discord.Permissions(manage_messages=True), guild_only=True)

    def __init__(self, bot):
        self.bot = bot
        bot.db.c.executescript(PENDING_SCHEMA)
        bot.db.c.executescript(RECOUNT_SCHEMA)
        have = {r[1] for r in bot.db.c.execute("PRAGMA table_info(treasury_pending)")}
        for col, kind in (("channel_id", "INTEGER"), ("message_id", "INTEGER"), ("nudged", "INTEGER DEFAULT 0")):
            if col not in have:  # база прежней версии
                bot.db.c.execute(f"ALTER TABLE treasury_pending ADD COLUMN {col} {kind}")
        bot.db.c.commit()
        self.remind_loop.start()

    def cog_unload(self):
        self.remind_loop.cancel()

    # ---------- доступ ----------
    def allowed(self, member, keys=TREASURY):
        return isinstance(member, discord.Member) and (member.id == member.guild.owner_id or self.bot.has(member, keys))

    def why_not(self, guild, member, act=None, keys=TREASURY):
        """Причина отказа (или None)."""
        if not self.bot.feature(guild, "treasury"):
            return "❌ Казна у семьи выключена — Глава может включить: `/настройки` → «Казна»."
        if act and not self.bot.feature(guild, f"treasury:{act}"):
            return "❌ Эта часть казны выключена в `/настройки` → «Казна»."
        if not self.allowed(member, keys):
            return "⛔ Казна — не твоя забота: её ведут Глава, заместитель, совет, казначей и старший состав."
        return None

    async def gate(self, inter, act=None, keys=TREASURY):
        why = self.why_not(inter.guild, inter.user, act, keys)
        if why and not inter.response.is_done():
            await inter.response.send_message(why, ephemeral=True)
        return why is None

    # ---------- данные ----------
    def balance(self, gid):
        r = self.bot.db.one("SELECT COALESCE(SUM(CASE WHEN kind='out' THEN -amount ELSE amount END), 0) b "
                            "FROM treasury_tx WHERE guild_id=?", gid)
        return int(r["b"] or 0)

    def dues(self, guild):
        db = self.bot.db
        amount = int(db.gget(guild, "dues:amount") or 0)
        period = db.gget(guild, "dues:period") or "week"
        return amount, (period if period in PERIODS else "week")

    def record(self, guild, kind, amount, actor, user_id=None, reason=""):
        """Строка операции — без журнала и без ожиданий: пачку таких пишут внутри db.tx()."""
        rid = self.bot.db.q("INSERT INTO treasury_tx(guild_id, user_id, actor_id, amount, kind, reason, ts) "
                            "VALUES(?,?,?,?,?,?,?)", guild.id, user_id, actor.id, int(amount), kind, clean(reason, 200),
                            int(now().timestamp())).lastrowid
        if (done := WRITTEN.get()) is not None:
            done.append(rid)
        return rid

    async def tx(self, guild, kind, amount, actor, user_id=None, reason=""):
        reason = clean(reason, 200)
        rid = self.record(guild, kind, amount, actor, user_id, reason)
        sign = {"in": "➕ Приход", "out": "➖ Расход", "due": "✅ Взнос"}[kind]
        who = f" от <@{user_id}>" if user_id and kind != "out" else ""
        bal = self.balance(guild.id)
        text = (f"{sign} **{fmt(amount)}**{who}" + (f" — {reason}" if reason else "")
                + f"\nПровёл: {actor.mention} · баланс: **{fmt(bal)}**")
        m = guild.get_member(user_id) if user_id else None
        await self.journal(guild, text, config.GREEN if kind != "out" else 0xFB8C00,
                           card=dict(kind=kind, amount=amount, who=m.display_name if m and kind != "out" else "",
                                     reason=reason, actor=actor.display_name, balance=bal))
        log.info("Казна «%s»: %s %s (%s)", guild.name, kind, amount, actor)
        return rid

    def cards_on(self, guild):
        return self.bot.feature(guild, "treasury:cards")

    async def draw(self, guild, fn, data):
        """Рисунок казны в оформлении семьи (core/panelart) → JPEG или None. Решает только тумблер treasury:cards."""
        if not self.cards_on(guild):
            return None
        try:
            look = await livepanel.look(self.bot, guild, "ch_treasury_log")
            if fn is panelart.receipt:  # свой заголовок — у табло; на чеке написано, что это за операция
                look["design"] = {k: v for k, v in look["design"].items() if k not in ("title", "sub")}
            return await asyncio.to_thread(fn, look, data)
        except Exception:  # noqa: BLE001 — без картинки запись и панель всё равно уйдут
            log.exception("Картинка казны %s", fn.__name__)
            return None

    async def tell(self, member, text):
        """ЛС о деньгах, которые уже записаны: обрыв связи — не повод показать ошибку и провести операцию второй раз."""
        try:
            await safe_dm(member, text)
        except NET as e:
            log.info("Казна: ЛС %s не дошло — %s", member.id, str(e)[:120])

    async def journal(self, guild, text, color=config.GOLD, card=None):
        """Запись в журнал казны; card — данные для чека (core/panelart.receipt), он встаёт над текстом. Сбой Discord здесь не
        ошибка операции: деньги уже записаны, и человек не должен проводить их второй раз."""
        key = "treasury_log" if self.bot.ch(guild, "treasury_log") else "hrlog"
        try:
            jpg = await self.draw(guild, panelart.receipt, {**card, "when": int(now().timestamp())}) if card else None
            c = self.bot.ch(guild, key) if jpg else None
            if c:
                kw = livepanel.attach({"embed": discord.Embed(description=text, color=color, timestamp=now())}, jpg, "chek.jpg")
                try:
                    await c.send(**kw)
                except discord.HTTPException as e:
                    log.warning("Чек казны на «%s» не ушёл: %s", guild.name, str(e)[:150])
                    c = None
            if not c:
                await self.bot.log(guild, text, key, color)
            hub = self.bot.get_cog("Hub")
            if hub:  # баланс и должники на закреплённой панели казны
                await hub.refresh_channel(guild, "treasury_log")
        except NET as e:
            log.warning("Журнал казны на «%s»: Discord не ответил — %s", guild.name, str(e)[:150])
        except Exception:  # деньги уже записаны: наша ошибка в чеке или панели — не «операция не вышла», иначе её повторят
            log.exception("Журнал казны на «%s»: операция записана, а сообщение о ней — нет", guild.name)

    def debtors(self, guild):
        """[(участник, сдал)] — кто не сдал взнос за текущий период полностью. Без взноса — пусто."""
        need, period = self.dues(guild)
        if need <= 0:
            return []
        since = period_start(period)
        paid = {r["user_id"]: int(r["s"]) for r in self.bot.db.all(
            "SELECT user_id, SUM(amount) s FROM treasury_tx WHERE guild_id=? AND kind='due' AND ts>=? GROUP BY user_id",
            guild.id, since)}
        free = [r for r in (self.bot.role(guild, "vacation"), self.bot.role(guild, "newbie")) if r]
        out = []
        for m in self.bot.family_members(guild):
            if m.bot or any(r in m.roles for r in free):
                continue
            got = paid.get(m.id, 0)
            if got < need:
                out.append((m, got))
        return out

    # ---------- действия (общие для команд, кнопок и речи) ----------
    async def deposit(self, guild, actor, amount, reason, from_member=None):
        await self.tx(guild, "in", amount, actor, from_member.id if from_member else None, reason)
        return (f"➕ В казну **{fmt(amount)}**" + (f" от {from_member.display_name}" if from_member else "")
                + (f" — {clean(reason)}" if reason else "") + f". Баланс: **{fmt(self.balance(guild.id))}**.")

    async def spend(self, guild, actor, amount, reason):
        await self.tx(guild, "out", amount, actor, None, reason)
        bal = self.balance(guild.id)
        return (f"➖ Из казны **{fmt(amount)}**" + (f" — {clean(reason)}" if reason else "")
                + f". Баланс: **{fmt(bal)}**" + (" ⚠️ казна в минусе!" if bal < 0 else "."))

    def due_got(self, guild, uid):
        """Сколько человек уже сдал взносами за текущий период."""
        return int(self.bot.db.one("SELECT COALESCE(SUM(amount), 0) s FROM treasury_tx WHERE guild_id=? AND kind='due' AND user_id=? "
                                   "AND ts>=?", guild.id, uid, period_start(self.dues(guild)[1]))["s"])

    def due_closed(self, guild, uid):
        """Взнос за текущий период сдан полностью?"""
        need = self.dues(guild)[0]
        return bool(need) and self.due_got(guild, uid) >= need

    def second(self, guild, actor):
        """Есть ли в семье ещё кто-то с доступом к казне — кому подтвердить операцию «себе»."""
        return any(not m.bot and m.id != actor.id and self.allowed(m) for m in guild.members)

    async def take_due(self, guild, actor, member, amount=None, confirmed=False, again=False):
        """confirmed — свой взнос уже подтвердил другой человек; again — период закрыт, но взнос записываем ещё раз."""
        need, period = self.dues(guild)
        amount = amount or need
        if not amount:
            return "❌ Сумма взноса не настроена — укажи сумму или настрой взнос (Глава/зам)."
        if not again and self.due_closed(guild, member.id):
            return (f"⚠️ {member.display_name}: взнос за {PERIODS[period]} уже закрыт (сдано {fmt(self.due_got(guild, member.id))}) — "
                    "второй раз не записал.")
        alone = member.id == actor.id and not self.second(guild, actor)
        if not confirmed and member.id == actor.id and not alone:  # свой взнос «сдан» — только чужими руками
            return await self.second_confirm(guild, actor, "due_self", {"uid": member.id, "amount": int(amount), "again": again},
                                             f"отметить свой членский взнос за {PERIODS[period]} сданным: **{fmt(amount)}**")
        await self.tx(guild, "due", amount, actor, member.id,
                      f"членский взнос за {PERIODS[period]}" + (" · подтвердить некому — отметил сам" if alone else ""))
        got = self.due_got(guild, member.id)
        tail = (f" Сдано за {PERIODS[period]}: {fmt(got)} из {fmt(need)}." if need and got < need
                else f" Взнос за {PERIODS[period]} закрыт ✅." if need else "")
        return f"✅ Взнос {member.display_name}: **{fmt(amount)}**.{tail}"

    def set_dues(self, guild, amount, period):
        self.bot.db.gset(guild, "dues:amount", int(amount))
        self.bot.db.gset(guild, "dues:period", period)
        self.bot.db.gset(guild, "dues:since", int(now().timestamp()))
        if not amount:
            return "⚙️ Членский взнос отключён: сдавать ничего не нужно, должников нет."
        return f"⚙️ Членский взнос: **{fmt(amount)}** в {PERIODS[period]}. Прошлые периоды не меняются."

    def balance_text(self, guild):
        need, period = self.dues(guild)
        text = f"💰 В казне: **{fmt(self.balance(guild.id))}**"
        if need and self.bot.feature(guild, "treasury:dues"):
            text += f"\nВзнос: {fmt(need)} в {PERIODS[period]} · должников: **{len(self.debtors(guild))}**"
        return text

    def debtors_text(self, guild):
        need, period = self.dues(guild)
        if not need:
            return "Членский взнос не настроен. Глава или заместитель: «Швейцар, взнос 100к в неделю» или кнопка панели."
        rows = self.debtors(guild)
        if not rows:
            return f"✅ Взнос за {PERIODS[period]} ({fmt(need)}) сдали все. Красавцы."
        text, shown = f"📋 Не сдали взнос за {PERIODS[period]} ({fmt(need)}) — {len(rows)} чел.:", 0
        for m, got in rows:
            line = f"\n• {m.mention}" + (f" — сдал {fmt(got)} из {fmt(need)}" if got else "")
            if len(text) + len(line) > 1900:  # сообщение Discord — до 2000 знаков
                break
            text, shown = text + line, shown + 1
        return text + (f"\n…и ещё {len(rows) - shown}" if shown < len(rows) else "")

    def history_text(self, guild, limit=15):
        rows = self.bot.db.all("SELECT * FROM treasury_tx WHERE guild_id=? ORDER BY id DESC LIMIT ?", guild.id, limit)
        if not rows:
            return "🧾 Операций пока не было."
        icon = {"in": "➕", "out": "➖", "due": "✅"}
        lines = ["🧾 Последние операции:"]
        for r in rows:
            who = f" · <@{r['user_id']}>" if r["user_id"] else ""
            lines.append(f"{icon.get(r['kind'], '•')} <t:{r['ts']}:d> **{fmt(r['amount'])}**{who}"
                         f"{' — ' + r['reason'] if r['reason'] else ''} (провёл <@{r['actor_id']}>)")
        return "\n".join(lines)[:1900]

    def report_text(self, guild, period="month"):
        since = period_start(period) if period in PERIODS else 0
        db, gid = self.bot.db, guild.id
        sums = self.sums(gid, since)
        top = db.all("SELECT user_id, SUM(amount) s FROM treasury_tx WHERE guild_id=? AND ts>=? AND kind IN ('in','due') "
                     "AND user_id IS NOT NULL GROUP BY user_id ORDER BY s DESC LIMIT 5", gid, since)
        name = {"week": "эту неделю", "month": "этот месяц"}.get(period, "всё время")
        lines = [f"📊 Казна за {name}",
                 f"Баланс сейчас: **{fmt(self.balance(gid))}**",
                 f"➕ Приход: {fmt(sums.get('in', 0))} · ✅ Взносы: {fmt(sums.get('due', 0))} · "
                 f"➖ Расход: {fmt(sums.get('out', 0))}"]
        if top:
            lines.append("🏅 Больше всех внесли: " + ", ".join(f"<@{r['user_id']}> ({fmt(r['s'])})" for r in top))
        if self.dues(guild)[0] and self.bot.feature(guild, "treasury:dues"):
            lines.append(f"📋 Должников по взносу сейчас: {len(self.debtors(guild))}")
        return "\n".join(lines)

    def sums(self, gid, since):
        """Сколько пришло, ушло и сдано взносами с момента since: {kind: сумма}. Остаток после перерасчёта — не доход и не расход."""
        return {r["kind"]: int(r["s"]) for r in self.bot.db.all(
            "SELECT kind, SUM(amount) s FROM treasury_tx WHERE guild_id=? AND ts>=? AND COALESCE(reason, '')<>? GROUP BY kind",
            gid, since, RECOUNT_REASON)}

    def balances(self, gid, days=30):
        """Баланс по дням: [(«24.12», сумма)] от days дней назад до сейчас — каким его тогда показывал бот. Операции, ушедшие в
        архив при перерасчёте, считаются до него: иначе график рос бы с нуля."""
        db, t = self.bot.db, int(now().timestamp())
        start, msk = t - days * 86400, dt.timezone(dt.timedelta(hours=config.GATHER_UTC_OFFSET))
        counts = db.all("SELECT id, ts FROM treasury_recounts WHERE guild_id=? AND undone=0", gid)
        # era — каким перерасчётом операция убрана в архив (не убрана — очень большой номер), d — с какого дня она видна
        rows = db.all("SELECT MAX(0, (ts - ? + 86399) / 86400) d, era, SUM(v) s FROM (SELECT ts, CASE WHEN kind='out' THEN -amount ELSE "
                      "amount END v, 9000000000 era FROM treasury_tx WHERE guild_id=? UNION ALL SELECT ts, CASE WHEN kind='out' THEN -amount "
                      "ELSE amount END v, recount_id era FROM treasury_archive WHERE guild_id=?) GROUP BY 1, 2", start, gid, gid)
        out = []
        for i in range(days + 1):
            edge = start + i * 86400
            last = max((c["id"] for c in counts if c["ts"] <= edge), default=0)
            out.append((dt.datetime.fromtimestamp(edge, msk).strftime("%d.%m"), sum(r["s"] for r in rows if r["d"] <= i and r["era"] > last)))
        return out

    # ---------- перерасчёт ----------
    def recount_keep(self, guild):
        """С какого момента оставить взносы (текущий период — чтобы никто не стал должником), их сумма."""
        need, period = self.dues(guild)
        since = period_start(period) if need else int(now().timestamp()) + 1
        r = self.bot.db.one("SELECT COALESCE(SUM(amount), 0) s, COUNT(*) n FROM treasury_tx WHERE guild_id=? "
                            "AND kind='due' AND ts>=?", guild.id, since)
        return since, int(r["s"] or 0), int(r["n"] or 0)

    def recount_preview(self, guild, actual):
        before = self.balance(guild.id)
        n = self.bot.db.one("SELECT COUNT(*) n FROM treasury_tx WHERE guild_id=?", guild.id)["n"]
        _, kept, kn = self.recount_keep(guild)
        diff = actual - before
        lines = ["🔄 **Перерасчёт казны**",
                 f"По боту сейчас: **{fmt(before)}** · на самом деле: **{fmt(actual)}** · разница: "
                 f"**{'+' if diff >= 0 else '−'}{fmt(abs(diff))}**",
                 f"• все операции ({n - kn} шт.) уйдут в архив — казна начнётся с чистого листа с остатком "
                 f"**{fmt(actual)}**;",
                 "• неоплаченные штрафы и настройки взноса остаются как есть;"]
        if kn:
            lines.append(f"• взносы текущего периода ({kn} шт., {fmt(kept)}) остаются — никто не станет должником;")
        lines.append("• передумали — `/казна отменить-перерасчёт` вернёт всё как было.")
        return "\n".join(lines)

    async def recount(self, guild, actor, actual):
        """Обнулить и пересчитать казну: история → архив, остаток = реальная сумма. → текст."""
        db, gid, t = self.bot.db, guild.id, int(now().timestamp())
        before = self.balance(gid)
        since, kept, _ = self.recount_keep(guild)
        cond = "guild_id=? AND NOT (kind='due' AND ts>=?)"
        with db.tx():
            rid = db.q("INSERT INTO treasury_recounts(guild_id, actor_id, before, actual, ts) VALUES(?,?,?,?,?)",
                       gid, actor.id, before, int(actual), t).lastrowid
            db.q(f"INSERT INTO treasury_archive(id, guild_id, user_id, actor_id, amount, kind, reason, ts, recount_id, "
                 f"archived_ts) SELECT id, guild_id, user_id, actor_id, amount, kind, reason, ts, ?, ? FROM treasury_tx "
                 f"WHERE {cond}", rid, t, gid, since)
            moved = db.q(f"DELETE FROM treasury_tx WHERE {cond}", gid, since).rowcount
            start = int(actual) - kept
            tx_id = self.record(guild, "in" if start > 0 else "out", abs(start), actor, None, RECOUNT_REASON) if start else None
            db.q("UPDATE treasury_recounts SET moved=?, tx_id=? WHERE id=?", moved, tx_id, rid)
        bal = self.balance(gid)
        diff = bal - before
        await self.journal(guild, f"🔄 **Перерасчёт казны** №{rid}: было по боту **{fmt(before)}** → стало **{fmt(bal)}** "
                                  f"({'+' if diff >= 0 else '−'}{fmt(abs(diff))}). Операций в архиве: {moved}.\n"
                                  f"Провёл: {actor.mention}", config.GOLD,
                           card=dict(kind="recount", amount=bal, who="", reason=f"было {fmt(before)}",
                                     actor=actor.display_name, balance=bal,
                                     extra=f"Разница {'+' if diff >= 0 else '−'}{fmt(abs(diff))} · операций в архиве: {moved}"))
        log.info("Казна «%s»: перерасчёт %s → %s (%s)", guild.name, before, bal, actor)
        return (f"🔄 Казна пересчитана: **{fmt(bal)}** (было по боту {fmt(before)}). {moved} старых операций — в архиве. "
                f"Отменить — `/казна отменить-перерасчёт`.")

    async def recount_undo(self, guild, actor):
        db, gid = self.bot.db, guild.id
        r = db.one("SELECT * FROM treasury_recounts WHERE guild_id=? ORDER BY id DESC LIMIT 1", gid)
        if not r or r["undone"]:
            return "Отменять нечего: последнего перерасчёта нет или он уже отменён."
        with db.tx():
            if r["tx_id"]:
                db.q("DELETE FROM treasury_tx WHERE id=? AND guild_id=?", r["tx_id"], gid)
            db.q("INSERT INTO treasury_tx(id, guild_id, user_id, actor_id, amount, kind, reason, ts) SELECT id, guild_id, "
                 "user_id, actor_id, amount, kind, reason, ts FROM treasury_archive WHERE guild_id=? AND recount_id=?",
                 gid, r["id"])
            db.q("DELETE FROM treasury_archive WHERE guild_id=? AND recount_id=?", gid, r["id"])
            db.q("UPDATE treasury_recounts SET undone=1 WHERE id=?", r["id"])
        bal = self.balance(gid)
        await self.journal(guild, f"↩️ Перерасчёт №{r['id']} отменён — история вернулась, баланс **{fmt(bal)}**.\n"
                                  f"Отменил: {actor.mention}")
        return f"↩️ Перерасчёт отменён: все операции вернулись, в казне **{fmt(bal)}**."

    def board_data(self, guild):
        """Данные для табло казны (core/panelart.treasury)."""
        db, gid, t = self.bot.db, guild.id, int(now().timestamp())
        week = self.sums(gid, t - 7 * 86400)
        need, period = self.dues(guild)
        dues_on = bool(need) and self.bot.feature(guild, "treasury:dues")
        fines = self.unpaid(guild) if self.bot.feature(guild, "treasury:fines") else []
        msk = dt.timezone(dt.timedelta(hours=config.GATHER_UTC_OFFSET))
        recent = []
        for r in db.all("SELECT * FROM treasury_tx WHERE guild_id=? ORDER BY id DESC LIMIT 5", gid):
            m = guild.get_member(r["user_id"]) if r["user_id"] else None
            reason = str(r["reason"] or "")
            kind = ("salary" if r["kind"] == "out" and reason.startswith("зарплата") else
                    "recount" if reason == RECOUNT_REASON else r["kind"])
            recent.append((kind, r["amount"], m.display_name if m else "", reason,
                           dt.datetime.fromtimestamp(r["ts"], msk).strftime("%d.%m")))
        return {"balance": self.balance(gid), "week_in": week.get("in", 0), "week_out": week.get("out", 0), "week_due": week.get("due", 0),
                "dues": f"Взнос {fmt(need)} в {PERIODS[period]}" if dues_on else None,
                "debtors": len(self.debtors(guild)) if dues_on else None,
                "fines_people": len({r["user_id"] for r in fines}), "fines_sum": sum(int(r["amount"]) for r in fines),
                "points": self.balances(gid), "recent": recent, "updated": t}

    async def board_jpg(self, guild, data=None):
        """Табло казны → JPEG или None (картинки казны выключены или рисование не вышло)."""
        return await self.draw(guild, panelart.treasury, data or self.board_data(guild)) if self.cards_on(guild) else None

    def digest_line(self, guild):
        """Строка для сводки (или None, если казна выключена)."""
        if not self.bot.feature(guild, "treasury"):
            return None
        line = f"💰 Казна: {fmt(self.balance(guild.id))}"
        if self.dues(guild)[0] and self.bot.feature(guild, "treasury:dues"):
            line += f" · должников по взносу: {len(self.debtors(guild))}"
        if self.bot.feature(guild, "treasury:fines"):
            rows = self.unpaid(guild)
            if rows:
                line += (f"\n🧾 Неоплаченных штрафов: {len({r['user_id'] for r in rows})} чел. на "
                         f"{fmt(sum(int(r['amount']) for r in rows))}")
        return line

    # ---------- зарплаты ----------
    def has_role(self, member, key):
        """Реально ли у человека роль key (без «админ видит всё», как в bot.has)."""
        ids = self.bot.role_ids(member.guild, [key])
        return any(r.id in ids for r in member.roles)

    def rates(self, guild):
        out = {}
        for k in RATE_ROLES:
            try:
                v = int(self.bot.db.gget(guild, f"salary:{k}") or 0)
            except ValueError:
                v = 0
            if v > 0:
                out[k] = v
        return out

    def set_rate(self, guild, key, amount):
        if amount:
            self.bot.db.gset(guild, f"salary:{key}", int(amount))
            return f"💸 Ставка «{config.ROLE_NAMES[key]}»: **{fmt(amount)}**."
        self.bot.db.gdel(guild, f"salary:{key}")
        return f"💸 Ставка «{config.ROLE_NAMES[key]}» убрана."

    def payroll(self, guild):
        """Зарплата по ставкам: каждому — наибольшая ставка из его ролей. Отпускники не получают."""
        rates, vac = self.rates(guild), self.bot.role(guild, "vacation")
        out = []
        for m in self.bot.family_members(guild):
            if vac and vac in m.roles:
                continue
            best = max((v for k, v in rates.items() if self.has_role(m, k)), default=0)
            if best:
                out.append((m, best))
        return out

    def role_members(self, guild, key):
        vac = self.bot.role(guild, "vacation")
        return [m for m in self.bot.family_members(guild) if self.has_role(m, key) and not (vac and vac in m.roles)]

    def rates_text(self, guild):
        rates = self.rates(guild)
        if not rates:
            return ("💸 Ставки не заданы. Глава/зам: кнопка «Ставка» или «Швейцар, ставка рекрутёрам 30к». "
                    "Каждый получает наибольшую ставку из своих ролей.")
        pay = self.payroll(guild)
        lines = ["💸 Ставки (каждому — наибольшая из его ролей):"]
        lines += [f"• {config.ROLE_NAMES[k]} — {fmt(v)}" for k, v in rates.items()]
        lines.append(f"Выплата по ставкам сейчас: {len(pay)} чел. на **{fmt(sum(a for _, a in pay))}** · "
                     f"в казне {fmt(self.balance(guild.id))}")
        last = self.bot.db.gget(guild, "salary:last")
        if last:
            lines.append(f"Последняя выплата по ставкам: <t:{last}:R>")
        return "\n".join(lines)

    def pay_preview(self, guild, pairs, reason, safe=str, spent=0):
        """safe — см. describe; spent — сколько до этой выплаты уйдёт из казны тем же нажатием."""
        total = sum(a for _, a in pairs)
        bal = self.balance(guild.id) - spent
        names = ", ".join(f"{safe(m.display_name)} ({fmt(a)})" for m, a in pairs[:20]) + ("…" if len(pairs) > 20 else "")
        text = f"💸 Выплата «{safe(clean(reason, 80))}»: {len(pairs)} чел. на **{fmt(total)}**\n{names}"
        if total > bal:
            text += f"\n⚠️ В казне только {fmt(bal)} — казна уйдёт в минус."
        return text

    # ---------- «я сдал взнос / оплатил штраф» от самого участника ----------
    SHOT_SYSTEM = ("Ты проверяешь скриншот из RP-игры «Россия Онлайн»: человек показывает, что перевёл деньги "
                   "(взнос в казну семьи или оплату штрафа). Найди на картинке перевод или оплату. Верни JSON: "
                   '{"is_payment": true|false, "amount": число в виртах или null, "to": "кому (ник)" или null, '
                   '"from": "от кого" или null, "when": "дата/время, если видно" или null, '
                   '"note": "что на скрине, до 100 знаков"}. Не выдумывай: чего не видно — null.')

    async def read_shot(self, guild, mime, data):
        """Скрин перевода → строка «что видит ИИ» для казначея (или None). Только подсказка, не решение."""
        ai = self.bot.ai_for(guild)
        if not ai.on or not data:
            return None
        try:
            d = await ai.ask_json(self.SHOT_SYSTEM, "Что на скриншоте?", max_tokens=300, light=True,
                                  images=[(mime or "image/png", data)])
        except Exception as e:  # noqa: BLE001 — нет Gemini, лимит, битая картинка: просто без подсказки
            log.info("Казна: скрин не прочитан — %s", str(e)[:120])
            return None
        if not isinstance(d, dict):
            return None
        if d.get("is_payment") is False:
            return "🤖 На скрине перевода не видно" + (f": {clean(d.get('note'), 100)}" if d.get("note") else "")
        bits = []
        try:
            if d.get("amount") not in (None, ""):
                bits.append(f"сумма **{fmt(int(float(str(d['amount']).replace(' ', ''))))}**")
        except (TypeError, ValueError):
            pass
        for k, w in (("to", "кому"), ("from", "от"), ("when", "когда")):
            if d.get(k):
                bits.append(f"{w}: {clean(d[k], 40)}")
        return "🤖 На скрине: " + (", ".join(bits) or clean(d.get("note"), 100) or "не разобрал")

    async def claim(self, guild, member, what="due", amount_text=None, image=None):
        """Участник сам сообщает «сдал взнос» / «оплатил штраф». Ничего не проводим — заявка казначею с кнопками
        (treasury_pending), подтверждает человек из казны. image — (имя файла, mime, байты) скрина."""
        if not self.bot.feature(guild, "treasury"):
            return "💰 Казна у семьи выключена."
        db, fid = self.bot.db, None
        amount = parse_amount(amount_text) if amount_text else None
        if what == "fine":
            if not self.bot.feature(guild, "treasury:fines"):
                return "💰 Штрафы у семьи выключены."
            f = db.one("SELECT * FROM fines WHERE guild_id=? AND user_id=? AND paid=0 ORDER BY id LIMIT 1",
                       guild.id, member.id)
            if not f:
                return "✅ За тобой нет неоплаченных штрафов."
            fid, amount = f["id"], f["amount"]
            head = f"оплатил штраф №{fid} — **{fmt(amount)}** ({clean(f['reason'], 80)})"
        else:
            if not self.bot.feature(guild, "treasury:dues"):
                return "💰 Взносы у семьи выключены."
            need, period = self.dues(guild)
            amount = amount or need
            if not amount:
                return "Членский взнос в семье не настроен — сдавать пока нечего."
            if self.due_closed(guild, member.id):
                return f"✅ Твой взнос за {PERIODS[period]} уже отмечен. Сдал вперёд — скажи казначею."
            head = f"сдал членский взнос за {PERIODS[period]} — **{fmt(amount)}**"
        dup = db.one("SELECT id FROM treasury_pending WHERE guild_id=? AND actor_id=? AND kind=? AND status='wait' "
                     "AND ts>?", guild.id, member.id, f"{what}_claim", int(now().timestamp()) - PENDING_TTL)
        if dup:
            return f"⏳ Твоя заявка №{dup['id']} уже ждёт казначея — дождись решения."
        # заявка — до чтения скрина (ИИ думает секунды): второе нажатие увидит, что она уже есть
        pid = db.q("INSERT INTO treasury_pending(guild_id, actor_id, kind, payload, summary, ts) VALUES(?,?,?,?,?,?)",
                   guild.id, member.id, f"{what}_claim", json.dumps({"uid": member.id, "amount": amount, "fid": fid}),
                   f"{member.mention} {head}"[:900], int(now().timestamp())).lastrowid
        seen = await self.read_shot(guild, image[1], image[2]) if image else None
        summary = f"{member.mention} {head}" + (f"\n{seen}" if seen else "") + ("" if image else "\n📎 Без скрина")
        db.q("UPDATE treasury_pending SET summary=? WHERE id=?", summary[:900], pid)
        livepanel.touch(self.bot, guild, "hub_lead")  # «Подтвердить в казне» на панели руководства
        c = self.bot.ch(guild, "treasury_log") or self.bot.ch(guild, "hrlog")
        if not c:
            db.q("UPDATE treasury_pending SET status='fail' WHERE id=?", pid)
            return "❌ Канала казны нет — скажи казначею лично."
        v = discord.ui.View(timeout=None)
        v.add_item(SecondConfirm("ok", pid))
        v.add_item(SecondConfirm("no", pid))
        who = " ".join(r.mention for r in (self.bot.role(guild, "treasurer"),) if r)
        e = self.bot.embed(f"🧾 Заявка №{pid}: {'оплата штрафа' if fid else 'взнос'}", keep(db, guild.id, summary) +
                           "\n\nПроверь в игре и подтверди — бот проведёт сам. Ждёт 2 суток.", 0xFB8C00, guild)
        kw = {}
        if image:
            e.set_image(url=f"attachment://{image[0]}")
            kw["file"] = discord.File(io.BytesIO(image[2]), filename=image[0])
        try:
            self.posted(pid, await c.send(content=who or None, embed=e, view=v, allowed_mentions=discord.AllowedMentions(roles=True),
                                          **kw))
        except NET:
            db.q("UPDATE treasury_pending SET status='fail' WHERE id=?", pid)
            return "❌ Не смог отправить заявку в канал казны — скажи казначею лично."
        return (f"🧾 Заявка №{pid} ушла казначею: {head.replace('**', '')}. Подтвердят — напишу в ЛС."
                + ("" if image else " В следующий раз прикладывай скрин перевода — так быстрее."))

    # ---------- премия за сбор ----------
    def bonus_mark(self, gid, mid, by):
        """Отметка «премия за сбор выдана» в карточке сбора (by=None — снять)."""
        r = self.bot.db.one("SELECT data FROM events WHERE message_id=? AND guild_id=?", mid, gid)
        if r:
            d = json.loads(r["data"])
            d["bonus_paid"] = by
            self.bot.db.q("UPDATE events SET data=? WHERE message_id=? AND guild_id=?", json.dumps(d), mid, gid)

    def bonus_waiting(self, gid, mid):
        """Премия ждёт второго подтверждения → номер операции; «expired» — не дождалась (операция закрыта); иначе None."""
        for r in self.bot.db.all("SELECT id, payload, ts FROM treasury_pending WHERE guild_id=? AND kind='payout' AND "
                                 "status='wait'", gid):
            if json.loads(r["payload"] or "{}").get("event") != mid:
                continue
            if int(now().timestamp()) - r["ts"] <= PENDING_TTL:
                return r["id"]
            self.bot.db.q("UPDATE treasury_pending SET status='expired' WHERE id=?", r["id"])
            return "expired"
        return None

    # ---------- второе подтверждение операций «себе» ----------
    def posted(self, pid, msg):
        """Где стоит заявка с кнопками: сгорит — кнопки уберём."""
        self.bot.db.q("UPDATE treasury_pending SET channel_id=?, message_id=? WHERE id=?", msg.channel.id, msg.id, pid)

    async def expire_pending(self, g):
        """Заявки старше двух суток закрываем и говорим автору; за несколько часов до срока — напоминаем казначею."""
        db, t = self.bot.db, int(now().timestamp())
        for r in db.all("SELECT * FROM treasury_pending WHERE guild_id=? AND status='wait' AND ts<?", g.id, t - PENDING_TTL + PENDING_NUDGE):
            ch = g.get_channel_or_thread(r["channel_id"]) if r["channel_id"] else None
            msg = ch.get_partial_message(r["message_id"]) if ch and r["message_id"] else None
            try:
                if t - r["ts"] <= PENDING_TTL:
                    if msg and not r["nudged"]:
                        db.q("UPDATE treasury_pending SET nudged=1 WHERE id=?", r["id"])
                        role = self.bot.role(g, "treasurer")
                        await msg.reply(f"⏰ {role.mention if role else ''} Заявка №{r['id']} сгорит <t:{r['ts'] + PENDING_TTL}:R> — "
                                        "подтвердите или отклоните.", allowed_mentions=discord.AllowedMentions(roles=True))
                    continue
                if not db.q("UPDATE treasury_pending SET status='expired' WHERE id=? AND status='wait'", r["id"]).rowcount:
                    continue
                if event := json.loads(r["payload"] or "{}").get("event"):
                    self.bonus_mark(g.id, event, None)
                livepanel.touch(self.bot, g, "hub_lead")
                m = g.get_member(r["actor_id"])
                if m:
                    await safe_dm(m, f"⌛ Казна за 2 суток не ответила на заявку №{r['id']} — она закрыта, ничего не записано. "
                                     + ("Отправь ещё раз: `/сдал`." if r["kind"] in CLAIMS else "Если нужно — проведи операцию заново."))
                if msg:
                    await msg.edit(content="⌛ Не подтвердили за 2 суток — отменено.", view=None)
            except NET as e:
                log.info("Казна: заявка №%s — %s", r["id"], str(e)[:150])

    async def second_confirm(self, guild, actor, kind, payload, summary):
        """Операция, где проводящий — сам получатель. Не проводим: в канал казны с кнопками для другого человека."""
        cur = self.bot.db.q("INSERT INTO treasury_pending(guild_id, actor_id, kind, payload, summary, ts) "
                            "VALUES(?,?,?,?,?,?)", guild.id, actor.id, kind, json.dumps(payload), summary[:900],
                            int(now().timestamp()))
        livepanel.touch(self.bot, guild, "hub_lead")
        pid = cur.lastrowid
        key = "treasury_log" if self.bot.ch(guild, "treasury_log") else "hrlog"
        c = self.bot.ch(guild, key)
        if not c:
            self.bot.db.q("UPDATE treasury_pending SET status='fail' WHERE id=?", pid)
            return "❌ Операцию «себе» должен подтвердить другой человек из казны, а канала казны нет — /настройка."
        v = discord.ui.View(timeout=None)
        v.add_item(SecondConfirm("ok", pid))
        v.add_item(SecondConfirm("no", pid))
        who = " ".join(r.mention for r in (self.bot.role(guild, k) for k in ("leader", "deputy", "treasurer")) if r)
        e = self.bot.embed(f"🔐 Нужно второе подтверждение №{pid}",
                           f"{actor.mention} проводит операцию **себе**:\n{keep(self.bot.db, guild.id, summary)}\n\n"
                           "Подтвердить может любой другой человек с доступом к казне. Ждёт 2 суток.",
                           0xFB8C00, guild)
        try:
            self.posted(pid, await c.send(content=who or None, embed=e, view=v, allowed_mentions=discord.AllowedMentions(roles=True)))
        except NET:
            self.bot.db.q("UPDATE treasury_pending SET status='fail' WHERE id=?", pid)
            return "❌ Не смог отправить операцию на подтверждение — проверь права бота в канале казны."
        return f"🔐 Это операция себе — ушла на подтверждение другому человеку из казны (№{pid}, канал {c.mention})."

    def written(self, guild, done, fid=None):
        """Операция на самом деле попала в базу? done — номера записей (откатились — их там нет), fid — отменённый штраф."""
        db = self.bot.db
        if fid:
            return bool(db.one("SELECT 1 FROM fines WHERE guild_id=? AND id=? AND paid=-1", guild.id, int(fid)))
        return any(db.one("SELECT 1 FROM treasury_tx WHERE guild_id=? AND id=?", guild.id, x) for x in done)

    async def decide_pending(self, inter, pid, ok):
        g, db = inter.guild, self.bot.db
        r = db.one("SELECT * FROM treasury_pending WHERE guild_id=? AND id=?", g.id, pid) if g else None
        if not r or r["status"] != "wait":
            return await inter.response.send_message("Уже решено.", ephemeral=True)
        p = json.loads(r["payload"] or "{}")
        event = p.get("event")  # премия за сбор: не состоялась — снимаем отметку «выдана»
        if int(now().timestamp()) - r["ts"] > PENDING_TTL:
            if event:
                self.bonus_mark(g.id, event, None)
            db.q("UPDATE treasury_pending SET status='expired' WHERE id=?", pid)
            return await inter.response.edit_message(content="⌛ Не подтвердили за 2 суток — отменено.", view=None)
        if not self.allowed(inter.user):
            return await inter.response.send_message("⛔ Подтверждает человек с доступом к казне.", ephemeral=True)
        if ok and inter.user.id == r["actor_id"] and not (r["kind"] in ("due_self", "due_claim") and not self.second(g, inter.user)):
            return await inter.response.send_message("⛔ Себе подтвердить нельзя — нужен другой человек из казны. "
                                                     "Отклонить свою операцию можно.", ephemeral=True)
        livepanel.touch(self.bot, g, "hub_lead")  # решено — на панели руководства больше не ждёт
        if not ok:
            db.q("UPDATE treasury_pending SET status='no' WHERE id=?", pid)
            if event:
                self.bonus_mark(g.id, event, None)
            if r["kind"] in CLAIMS:
                m = g.get_member(r["actor_id"])
                if m:
                    await safe_dm(m, f"✖️ Казна не подтвердила твою заявку №{pid}. Уточни у {inter.user.display_name}.")
            return await inter.response.edit_message(content=f"✖️ Отклонено ({inter.user.mention}). Казна не тронута.",
                                                     view=None)
        db.q("UPDATE treasury_pending SET status='ok' WHERE id=?", pid)
        try:
            await inter.response.edit_message(content=f"✅ Подтвердил {inter.user.mention} — провожу…", view=None)
        except NET as e:  # Discord не принял ответ (10062, обрыв связи), но решение принято — деньги проводим
            log.warning("Казна: операция №%s подтверждена, ответ на кнопку не ушёл — %s", pid, str(e)[:150])
        actor = g.get_member(r["actor_id"]) or inter.user
        WRITTEN.set(done := [])
        try:
            if r["kind"] == "payout":
                pairs = [(g.get_member(uid), a) for uid, a in p.get("pairs", [])]
                text = await self.payout(g, actor, pairs, f"{p.get('reason', 'выплата')} (подтвердил {inter.user.display_name})",
                                         p.get("ranks", False), confirmed=True, after=p.get("after"), seen=p.get("seen"))
                if event and text.startswith("❌"):
                    self.bonus_mark(g.id, event, None)
            elif r["kind"] == "fine_cancel":
                text = await self.fine_cancel(g, inter.user, p.get("fid"), confirmed=True)
            else:
                m = g.get_member(p.get("uid", 0))
                if not m:
                    text = "Человек ушёл с сервера — не провожу."
                elif r["kind"] in ("due_claim", "due_self"):
                    text = await self.take_due(g, inter.user, m, p.get("amount"), confirmed=True, again=bool(p.get("again")))
                else:  # закрываем ровно те штрафы, что были в заявке: выписанные позже она не касается
                    ids = p["fids"] if "fids" in p else [f["id"] for f in self.unpaid(g, m.id) if f["id"] == p.get("fid") or
                                                         (not p.get("fid") and f["ts"] <= r["ts"])]
                    text = await self.fine_paid(g, inter.user, m, ids, confirmed=True)
                if m and r["kind"] in CLAIMS:
                    await safe_dm(m, f"✅ Казна рассмотрела заявку №{pid}: {text}")
        except Exception as e:
            log.exception("Казна: подтверждённая операция №%s", pid)
            if self.written(g, done, p.get("fid") if r["kind"] == "fine_cancel" else None):  # упало уже после записи
                text = "⚠️ Операция записана, но сообщение о ней не вышло. Повторять не нужно."
            else:
                text = f"❌ Не получилось, казна не тронута: {str(e)[:150]}"
                db.q("UPDATE treasury_pending SET status='fail' WHERE id=?", pid)
                if event:
                    self.bonus_mark(g.id, event, None)
        try:
            await inter.followup.send(text[:1900])
        except NET:  # ответить на кнопку уже нельзя — итог сообщением в тот же канал
            await self.bot.log(g, text[:1900], "treasury_log" if self.bot.ch(g, "treasury_log") else "hrlog", config.GOLD)

    def marks(self, guild, ranks=False, after=None):
        """Отметки «до какого времени уже заплачено», которые сдвинет такая выплата: {ключ: значение сейчас}."""
        return {k: int(self.bot.db.gget(guild, k) or 0) for k in (["salary:last"] if ranks else []) + list(after or {})}

    def paid_twice(self, guild, marks, seen, confirmed):
        """Почему эту выплату проводить нельзя: за тот же период уже заплатили или такая же ждёт подтверждения. → текст или None."""
        for k, at in marks.items():
            if k in (seen or {}) and seen[k] != at:
                return f"❌ Эту выплату уже провели <t:{at}:R>, пока твоя ждала. Казна не тронута — посчитай заново, если нужно ещё."
        if not marks or confirmed:
            return None
        for r in self.bot.db.all("SELECT id, payload FROM treasury_pending WHERE guild_id=? AND kind='payout' AND status='wait' AND ts>=?",
                                 guild.id, int(now().timestamp()) - PENDING_TTL):
            p = json.loads(r["payload"] or "{}")
            if marks.keys() & self.marks(guild, p.get("ranks"), p.get("after")).keys():
                return (f"❌ Такая выплата уже ждёт второго подтверждения (№{r['id']}, канал казны). Подтвердите её или отклоните — "
                        "вторую не провожу.")
        return None

    async def payout(self, guild, actor, pairs, reason, ranks=False, confirmed=False, after=None, event=None, seen=None):
        """Выплаты из казны: каждому — расход с пометкой «зарплата», уведомление в ЛС, одна запись в журнал.
        Если среди получателей сам проводящий — сначала второе подтверждение (confirmed=True — уже подтверждено).
        event — номер сбора, за который премия: не подтвердят — отметка «выдана» снимется. seen — marks() на момент расчёта."""
        reason = clean(reason, 120) or "зарплата"
        pairs = [(m, int(a)) for m, a in pairs if m and a and a > 0]
        if not pairs:
            return "❌ Некому платить: никого не нашёл или ставки не заданы."
        marks = self.marks(guild, ranks, after)
        if why := self.paid_twice(guild, marks, seen, confirmed):
            return why
        if not confirmed and any(m.id == actor.id for m, _ in pairs):
            return await self.second_confirm(guild, actor, "payout",
                                             {"pairs": [[m.id, a] for m, a in pairs], "reason": reason, "ranks": ranks,
                                              "after": after or {}, "event": event, "seen": marks},
                                             self.pay_preview(guild, pairs, reason))
        total = sum(a for _, a in pairs)
        with self.bot.db.tx():  # либо выплата всем, либо никому: иначе повтор заплатил бы части людей дважды
            for m, a in pairs:
                self.record(guild, "out", a, actor, m.id, f"зарплата: {reason}")
            if ranks:
                self.bot.db.gset(guild, "salary:last", int(now().timestamp()))
            for k, v in (after or {}).items():  # отметки «оплачено до» и т.п. — только когда деньги реально ушли
                self.bot.db.gset(guild, k, v)
        fam = self.bot.family(guild)["name"]
        for m, a in pairs:
            await self.tell(m, f"💸 Тебе выплата из казны семьи {fam}: **{fmt(a)}** — {keep(self.bot.db, guild.id, reason)}.")
        bal = self.balance(guild.id)
        await self.journal(guild, f"💸 Выплата «{reason}»: {len(pairs)} чел. на **{fmt(total)}**\n"
                                  + ", ".join(f"{m.mention} {fmt(a)}" for m, a in pairs[:30])
                                  + f"\nПровёл: {actor.mention} · баланс: **{fmt(bal)}**", 0xFB8C00,
                           card=dict(kind="salary", amount=total, who=f"{len(pairs)} чел.", reason=reason,
                                     actor=actor.display_name, balance=bal,
                                     extra=", ".join(m.display_name for m, _ in pairs[:8])))
        log.info("Казна «%s»: выплата %s × %d = %s (%s)", guild.name, reason, len(pairs), total, actor)
        return (f"💸 Выплачено {len(pairs)} чел. на **{fmt(total)}** — {reason}. Баланс: **{fmt(bal)}**"
                + (" ⚠️ казна в минусе!" if bal < 0 else "."))

    # ---------- штрафы ----------
    def unpaid(self, guild, user_id=None):
        if user_id:
            return self.bot.db.all("SELECT * FROM fines WHERE guild_id=? AND user_id=? AND paid=0 ORDER BY id",
                                   guild.id, user_id)
        return self.bot.db.all("SELECT * FROM fines WHERE guild_id=? AND paid=0 ORDER BY user_id, id", guild.id)

    async def fine(self, guild, actor, member, amount, reason):
        reason = clean(reason, 200) or "без причины"
        cur = self.bot.db.q("INSERT INTO fines(guild_id, user_id, actor_id, amount, reason, ts) VALUES(?,?,?,?,?,?)",
                            guild.id, member.id, actor.id, int(amount), reason, int(now().timestamp()))
        fid = cur.lastrowid
        total = sum(int(r["amount"]) for r in self.unpaid(guild, member.id))
        await self.tell(member, f"💸 Тебе штраф в семье {self.bot.family(guild)['name']}: **{fmt(amount)}** — {keep(self.bot.db, guild.id, reason)} "
                                f"(№{fid}).\nВсего неоплачено: {fmt(total)}. Сдай казначею или руководству.")
        await self.journal(guild, f"🧾 Штраф №{fid}: {member.mention} — **{fmt(amount)}** · {reason}\n"
                                  f"Выписал: {actor.mention} · всего на нём: {fmt(total)}", 0xE53935,
                           card=dict(kind="fine", amount=amount, who=member.display_name, reason=f"№{fid} · {reason}",
                                     actor=actor.display_name, extra=f"Всего неоплачено у него: {fmt(total)}"))
        log.info("Казна «%s»: штраф %s %s (%s)", guild.name, member, amount, actor)
        return f"🧾 Штраф №{fid} {member.display_name}: **{fmt(amount)}** — {reason}. Неоплачено у него: {fmt(total)}."

    async def fine_paid(self, guild, actor, member, fid=None, confirmed=False):
        """Штраф оплачен. fid — номер, список номеров или None (все неоплаченные)."""
        only = None if fid is None else {int(x) for x in (fid if isinstance(fid, (list, tuple)) else [fid])}
        rows = [r for r in self.unpaid(guild, member.id) if only is None or r["id"] in only]
        if not rows:
            return f"❌ У {member.display_name} нет неоплаченных штрафов" + (f" с №{fid}" if isinstance(fid, int) else "") + "."
        total = sum(int(r["amount"]) for r in rows)
        nums = ", ".join(f"№{r['id']}" for r in rows)
        if not confirmed and member.id == actor.id:  # свой штраф «оплачен» — только чужими руками
            return await self.second_confirm(guild, actor, "fine_paid", {"uid": member.id, "fids": [r["id"] for r in rows]},
                                             f"отметить свои штрафы оплаченными ({nums}): {fmt(total)}")
        with self.bot.db.tx():
            for r in rows:
                self.bot.db.q("UPDATE fines SET paid=1, paid_ts=? WHERE id=?", int(now().timestamp()), r["id"])
                self.record(guild, "in", r["amount"], actor, member.id, f"штраф №{r['id']}: {r['reason']}")
        bal = self.balance(guild.id)
        await self.journal(guild, f"✅ Оплачены штрафы {member.mention} ({nums}): **{fmt(total)}** → в казну\n"
                                  f"Отметил: {actor.mention} · баланс: **{fmt(bal)}**", config.GREEN,
                           card=dict(kind="fine_paid", amount=total, who=member.display_name, reason=nums,
                                     actor=actor.display_name, balance=bal))
        return f"✅ {member.display_name} оплатил {nums} — **{fmt(total)}** ушло в казну."

    async def fine_cancel(self, guild, actor, fid, confirmed=False):
        r = self.bot.db.one("SELECT * FROM fines WHERE guild_id=? AND id=? AND paid=0", guild.id, int(fid))
        if not r:
            return f"❌ Неоплаченного штрафа №{fid} нет."
        if not confirmed and r["user_id"] == actor.id:  # свой штраф отменить — только чужими руками
            return await self.second_confirm(guild, actor, "fine_cancel", {"fid": int(fid)},
                                             f"отменить свой штраф №{fid} на {fmt(r['amount'])} — {r['reason']}")
        self.bot.db.q("UPDATE fines SET paid=-1, paid_ts=? WHERE id=?", int(now().timestamp()), r["id"])
        m = guild.get_member(r["user_id"])
        await self.journal(guild, f"↩️ Штраф №{r['id']} (<@{r['user_id']}>, {fmt(r['amount'])}) отменён — "
                                  f"{actor.mention}",
                           card=dict(kind="fine_cancel", amount=r["amount"], who=m.display_name if m else "",
                                     reason=f"№{r['id']} · {r['reason']}", actor=actor.display_name))
        return f"↩️ Штраф №{r['id']} отменён."

    def fines_text(self, guild):
        rows = self.unpaid(guild)
        if not rows:
            return "✅ Неоплаченных штрафов нет."
        per = {}
        for r in rows:
            per.setdefault(r["user_id"], []).append(r)
        total = sum(int(r["amount"]) for r in rows)
        lines = [f"🧾 Неоплаченные штрафы: {len(per)} чел. на **{fmt(total)}**"]
        for uid, rs in list(per.items())[:25]:
            lines.append(f"• <@{uid}> — {fmt(sum(int(r['amount']) for r in rs))}: "
                         + "; ".join(f"№{r['id']} {fmt(r['amount'])} {r['reason'][:40]}" for r in rs[:4]))
        return "\n".join(lines)[:1900]

    @tasks.loop(minutes=30)
    @guarded
    async def remind_loop(self):
        """Раз в день (после 12:00 МСК) — ЛС тем, у кого неоплаченные штрафы. И табло: начался новый период взносов —
        число должников другое, хотя операций не было."""
        hub = self.bot.get_cog("Hub")
        for g in self.bot.home_guilds:
            await self.expire_pending(g)
            if hub:
                await hub.refresh_channel(g, "treasury_log")
        t = msk_now()
        if t.hour < 12:
            return
        day = t.strftime("%Y-%m-%d")
        for g in self.bot.home_guilds:
            if self.bot.feature(g, "treasury:dues") and self.bot.feature(g, "treasury:remind"):
                try:
                    await self.remind_dues(g)
                except Exception:
                    log.exception("Напоминание о взносах «%s»", g.name)
            if not self.bot.feature(g, "treasury:fines") or not self.bot.feature(g, "treasury:remind"):
                continue
            if self.bot.db.gget(g, "fines:reminded") == day:
                continue
            self.bot.db.gset(g, "fines:reminded", day)
            per = {}
            for r in self.unpaid(g):
                per.setdefault(r["user_id"], []).append(r)
            fam = self.bot.family(g)["name"]
            for uid, rs in per.items():
                m = g.get_member(uid)
                if not m:
                    continue
                await safe_dm(m, f"⏰ Напоминаю: на тебе неоплаченные штрафы в семье {fam} — "
                                 f"**{fmt(sum(int(r['amount']) for r in rs))}** ("
                                 + "; ".join(f"№{r['id']} {keep(self.bot.db, g.id, r['reason'][:60])}" for r in rs[:5])
                                 + "). Сдай казначею или руководству.")

    async def remind_dues(self, g):
        """За 2 дня до конца периода взносов — один раз ЛС тем, кто ещё не сдал (или сдал не всё)."""
        need, period = self.dues(g)
        if not need:
            return
        start = dt.datetime.fromtimestamp(period_start(period), msk_now().tzinfo)
        if period == "month":
            end = (start.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
        else:
            end = start + dt.timedelta(days=7)
        if (end - msk_now()).total_seconds() > 2 * 86400:
            return
        key = f"dues:reminded:{start:%Y-%m-%d}"
        if self.bot.db.gget(g, key):
            return
        self.bot.db.gset(g, key, 1)
        fam = self.bot.family(g)["name"]
        for m, got in self.debtors(g):
            await safe_dm(m, f"⏰ Напоминаю про членский взнос в семье {fam}: **{fmt(need)}** за {PERIODS[period]}"
                             + (f" (сдано {fmt(got)})" if got else "")
                             + f". Период закрывается <t:{int(end.timestamp())}:R>. Сдай казначею или руководству.")

    @remind_loop.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()

    # ---------- речь (вызывает assistant.py) ----------
    def owed(self, guild, a, who):
        """Какие штрафы человека закроет fine_paid: закреплённые, названный по номеру или все неоплаченные."""
        return [r for r in self.unpaid(guild, who.id)
                if (r["id"] in a["_fines"] if "_fines" in a else not a.get("id") or str(r["id"]) == str(a["id"]))]

    def fix(self, guild, a, who):
        """Закрепить до «Выполнить» то, что за время ожидания могло бы измениться: какие штрафы оплачены (`_fines`), сколько взнос, кому и
        сколько выплатить по ставкам или роли (`_pairs`): заплатим ровно показанным."""
        if a["type"] in ("salary_ranks", "salary_role"):
            a.pop("_pairs", None)
            a["_pairs"] = [[m.id, n] for m, n in self.pay_pairs(guild, a)]
        elif a["type"] == "fine_paid" and who:
            a["_fines"] = [r["id"] for r in self.owed(guild, a, who)]
        elif a["type"] == "treasury_due" and a.get("amount") in (None, "") and (need := self.dues(guild)[0]):
            a["amount"] = str(need)

    def pay_pairs(self, guild, a):
        """Кому и сколько выплатит действие salary_*: [(человек, сумма)]. Закреплены (fix) — ровно эти."""
        if "_pairs" in a:
            return [(m, n) for i, n in a["_pairs"] if (m := guild.get_member(i))]
        t, amount = a.get("type"), parse_amount(a.get("amount"))
        if t == "salary_ranks":
            return self.payroll(guild)
        people = self.role_members(guild, a.get("role")) if t == "salary_role" else a.get("_members") or []
        return [(m, amount) for m in people] if amount and t in ("salary_role", "salary_pay") else []

    def waits(self, guild, a, who=None):
        """Операция «себе»: сразу не пройдёт, её проведёт другой человек из казны (second_confirm). a["_author"] — кто проводит."""
        me, t = a.get("_author"), a.get("type")
        if me is None:
            return False
        if t == "treasury_due":
            return who is not None and who.id == me.id and self.second(guild, me)
        return t == "fine_paid" and who is not None and who.id == me.id or any(m.id == me.id for m, _ in self.pay_pairs(guild, a))

    def outflow(self, guild, a, who=None):
        """На сколько действие сразу уменьшит казну (приход — со знаком минус). Любое действие помощника, не только казны."""
        t, amount = a.get("type"), parse_amount(a.get("amount")) or 0
        if t == "car_status":
            return parse_amount(a.get("cost")) or 0
        if self.waits(guild, a, who):
            return 0
        if t == "fine_paid" and who:
            return -sum(int(r["amount"]) for r in self.owed(guild, a, who))
        sign = {"treasury_out": 1, "treasury_in": -1, "treasury_due": -1}.get(t, 0)
        return sign * amount or sum(x for _, x in self.pay_pairs(guild, a))

    def describe(self, guild, a, who=None, safe=str):
        """Строка для окна «Подтверди». safe — чем обработать чужие слова (см. Assistant.describe)."""
        text = self._describe(guild, a, who, safe)
        return text + ("\n🔐 Операция себе: проведёт другой человек из казны" if self.waits(guild, a, who) else "")

    def _describe(self, guild, a, who, safe):
        t = a.get("type")
        amount, spent, name = parse_amount(a.get("amount")), a.get("_spent") or 0, safe(who.display_name) if who else None
        s = fmt(amount) if amount else "❓сумма"
        if t == "treasury_in":
            return f"➕ В казну {s}" + (f" от {name}" if who else "") + f" — {safe(clean(a.get('reason'), 100))}"
        if t == "treasury_out":
            warn = " ⚠️ больше баланса — казна уйдёт в минус" if amount and amount > self.balance(guild.id) - spent else ""
            return f"➖ Расход из казны {s} — {safe(clean(a.get('reason'), 100))}{warn}"
        if t == "treasury_due":
            again = " ⚠️ за этот период уже сдано — запишу ещё один" if who and self.due_closed(guild, who.id) else ""
            if a.get("amount") in (None, "") and (need := self.dues(guild)[0]):
                s = fmt(need)
            return f"✅ Взнос {name or '❓кто'}: {s}{again}"
        if t == "dues_set":
            if is_zero(a.get("amount")):
                return "⚙️ Отключить членский взнос"
            return f"⚙️ Взнос {s} в {PERIODS.get(a.get('period'), 'неделю')}"
        if t == "fine_add":
            return f"🧾 Штраф {name or '❓кому'}: {s} — {safe(clean(a.get('reason'), 100))}"
        if t == "fine_paid":
            if not who:
                return "✅ ❓кто оплатил штраф"
            rows = self.owed(guild, a, who)
            if not rows:
                return f"✅ {name} оплатил штраф: неоплаченных у него нет"
            nums = ", ".join(f"№{r['id']} — {fmt(r['amount'])}" for r in rows)
            return f"✅ {name} оплатил {nums}" + (f", всего {fmt(sum(int(r['amount']) for r in rows))}" if len(rows) > 1 else "") + " → в казну"
        if t == "salary_rate_set":
            key = a.get("role")
            return f"💸 Ставка «{config.ROLE_NAMES.get(key, '❓роль')}»: {'убрать' if self.no_rate(a) else s}"
        if t == "salary_ranks":
            text = self.pay_preview(guild, self.pay_pairs(guild, a), clean(a.get("reason"), 80) or "по ставкам", safe, spent)
            last = self.bot.db.gget(guild, "salary:last")
            if last and int(now().timestamp()) - int(last) < 6 * 86400:
                text += f" ⚠️ по ставкам уже платили <t:{last}:R> — не задвоить бы"
            return text
        if t == "salary_role":
            key = a.get("role")
            if key not in RATE_ROLES or not amount:
                return f"💸 Выплата роли — {config.ROLE_NAMES.get(key, '❓роль') if key in RATE_ROLES else '❓роль'} по {s}"
            return (self.pay_preview(guild, self.pay_pairs(guild, a), a.get("reason") or config.ROLE_NAMES[key], safe, spent)
                    + f"\nКому: все с ролью {config.ROLE_NAMES[key]}")
        if t == "salary_pay":
            people = a.get("_members") or ([who] if who else [])
            if not people or not amount:
                return f"💸 Выплата {', '.join(safe(m.display_name) for m in people) or '❓кому'} по {s}"
            return self.pay_preview(guild, [(m, amount) for m in people], a.get("reason") or "разовая выплата", safe, spent)
        return t

    @staticmethod
    def no_rate(a):
        """Ставку просят убрать (пусто или явный ноль), а не назвали сумму, которую мы не поняли."""
        return a.get("amount") in (None, "") or is_zero(a.get("amount"))

    async def speech(self, guild, actor, a, who=None):
        """Выполняет действие казны из речи. Возвращает строку-итог."""
        t = a.get("type")
        act = {"treasury_due": "dues", "dues_set": "dues", "treasury_debtors": "dues"}.get(t)
        if t.startswith("salary_"):
            act = "salary"
        if t.startswith("fine_"):
            act = "fines"
        keys = DUES_SETTERS if t in ("dues_set", "salary_rate_set") else FINERS if t in ("fine_add", "fine_list") \
            else TREASURY
        why = self.why_not(guild, actor, act, keys)
        if why:
            return why
        if t == "fine_list":
            return self.fines_text(guild)
        if t == "fine_paid":
            if not who:
                return "❌ Не понял, кто оплатил штраф — назови ник точнее."
            fid = a["_fines"] if "_fines" in a else a.get("id")  # `_fines` — ровно те, что были на карточке
            try:
                fid = fid if isinstance(fid, list) else int(fid) if fid else None
            except (TypeError, ValueError):
                fid = None
            return await self.fine_paid(guild, actor, who, fid)
        if t == "fine_add":
            amount = parse_amount(a.get("amount"))
            if not who or who.bot:
                return "❌ Не понял, кому штраф — назови ник точнее."
            if not amount:
                return "❌ Не понял сумму штрафа. Пиши как в игре: 30к, 1кк."
            return await self.fine(guild, actor, who, amount, a.get("reason") or "")
        if t == "treasury_balance":
            return self.balance_text(guild)
        if t == "treasury_debtors":
            return self.debtors_text(guild)
        if t == "salary_rates":
            return self.rates_text(guild)
        amount = parse_amount(a.get("amount"))
        if t == "salary_ranks":
            return await self.payout(guild, actor, self.pay_pairs(guild, a), clean(a.get("reason"), 80) or "по ставкам",
                                     ranks=True, seen=a.get("_seen"))
        if t == "salary_rate_set":
            if a.get("role") not in RATE_ROLES:
                return "❌ Не понял, для какой роли ставка."
            if not amount and not self.no_rate(a):
                return f"❌ Не понял сумму «{clean(a.get('amount'), 40)}» — ставку не трогаю. Пиши как в игре: 30к, 1.5кк."
            return self.set_rate(guild, a["role"], amount)
        if t in ("salary_role", "salary_pay") and not amount:
            return "❌ Не понял сумму на человека. Пиши как в игре: 50к, 1.5кк."
        if t == "salary_role":
            if a.get("role") not in RATE_ROLES:
                return "❌ Не понял, какой роли платить."
            return await self.payout(guild, actor, self.pay_pairs(guild, a),
                                     a.get("reason") or config.ROLE_NAMES[a["role"]])
        if t == "salary_pay":
            people = a.get("_members") or ([who] if who else [])
            if not people:
                return "❌ Не понял, кому платить — назови ник точнее."
            return await self.payout(guild, actor, [(m, amount) for m in people], a.get("reason") or "разовая выплата")
        if t == "treasury_due":
            if not who:
                return "❌ Не понял, кто сдал взнос — назови ник точнее."
            if not amount and a.get("amount") not in (None, ""):
                return f"❌ Не понял сумму взноса «{clean(a.get('amount'), 40)}». Пиши как в игре: 50к, 1.5кк."
            return await self.take_due(guild, actor, who, amount, again=True)  # про «уже сдано» сказали до «Выполнить»
        if t == "dues_set" and is_zero(a.get("amount")):
            return self.set_dues(guild, 0, a.get("period") if a.get("period") in PERIODS else self.dues(guild)[1])
        if not amount:
            return "❌ Не понял сумму. Пиши как в игре: 50к, 1.5кк, 200000."
        if t == "treasury_in":
            return await self.deposit(guild, actor, amount, a.get("reason") or "", who)
        if t == "treasury_out":
            return await self.spend(guild, actor, amount, a.get("reason") or "")
        if t == "dues_set":
            period = a.get("period") if a.get("period") in PERIODS else "week"
            return self.set_dues(guild, amount, period)
        return "❌ Не понял, что сделать с казной."

    # ---------- команды (ярлык; в основном — кнопки панели) ----------
    async def _amount(self, inter, raw):
        n = parse_amount(raw)
        if not n:
            await inter.response.send_message("❌ Сумма непонятная. Пиши как в игре: `50к`, `1.5кк`, `200000`.",
                                              ephemeral=True)
        return n

    @group.command(name="баланс", description="Сколько в казне и сколько должников")
    @treasury_only()
    async def c_balance(self, inter: discord.Interaction):
        await inter.response.send_message(self.balance_text(inter.guild), ephemeral=True)

    @group.command(name="внести", description="Приход в казну (вирты)")
    @app_commands.rename(amount="сумма", reason="за_что", member="от_кого")
    @app_commands.describe(amount="Например 50к, 1.5кк, 200000")
    @treasury_only()
    async def c_in(self, inter: discord.Interaction, amount: str, reason: str, member: discord.Member = None):
        n = await self._amount(inter, amount)
        if n:
            await answer_after(inter, self.deposit(inter.guild, inter.user, n, reason, member),
                                              ephemeral=True)

    @group.command(name="расход", description="Расход из казны (вирты)")
    @app_commands.rename(amount="сумма", reason="на_что")
    @app_commands.describe(amount="Например 20к, 1кк")
    @treasury_only()
    async def c_out(self, inter: discord.Interaction, amount: str, reason: str):
        n = await self._amount(inter, amount)
        if not n:
            return
        bal = self.balance(inter.guild.id)
        if n > bal:
            return await inter.response.send_message(
                f"⚠️ В казне {fmt(bal)}, а расход {fmt(n)} — казна уйдёт в минус. Точно?",
                view=OverdraftView(self, inter.user.id, n, reason), ephemeral=True)
        await answer_after(inter, self.spend(inter.guild, inter.user, n, reason), ephemeral=True)

    @app_commands.command(name="сдал", description="Сообщить казне: я сдал взнос или оплатил штраф (можно со скрином)")
    @app_commands.rename(what="что", amount="сумма", shot="скрин")
    @app_commands.describe(amount="Если не указать — взнос по ставке семьи / сумма штрафа", shot="Скриншот перевода в игре")
    @app_commands.choices(what=[app_commands.Choice(name="Членский взнос", value="due"),
                                app_commands.Choice(name="Штраф", value="fine")])
    @app_commands.guild_only()
    async def claim_cmd(self, inter: discord.Interaction, what: app_commands.Choice[str] = None, amount: str = None,
                        shot: discord.Attachment = None):
        if not self.bot.in_family(inter.user):
            return await inter.response.send_message("Это для членов семьи.", ephemeral=True)
        await inter.response.defer(ephemeral=True, thinking=True)
        image = None
        if shot and (shot.content_type or "").startswith("image/") and shot.size <= 8 * 1024 * 1024:
            try:
                image = (shot.filename or "shot.png", shot.content_type, await shot.read())
            except discord.HTTPException:
                image = None
        await inter.followup.send(await self.claim(inter.guild, inter.user, what.value if what else "due", amount, image),
                                  ephemeral=True)

    @group.command(name="взнос", description="Отметить, что участник сдал членский взнос")
    @app_commands.rename(member="участник", amount="сумма")
    @app_commands.describe(amount="Пусто — сумма взноса по умолчанию")
    @treasury_only()
    async def c_due(self, inter: discord.Interaction, member: discord.Member, amount: str = None):
        if not await self.gate(inter, "dues"):
            return
        n = None
        if amount:
            n = await self._amount(inter, amount)
            if not n:
                return
        if self.due_closed(inter.guild, member.id):
            return await inter.response.send_message(
                f"⚠️ {member.display_name} за этот период уже сдал {fmt(self.due_got(inter.guild, member.id))}. Точно записать ещё один взнос?",
                view=DueAgainView(self, inter.user.id, member, n), ephemeral=True)
        await answer_after(inter, self.take_due(inter.guild, inter.user, member, n), ephemeral=True)

    @group.command(name="должники", description="Кто не сдал членский взнос за текущий период")
    @treasury_only()
    async def c_debtors(self, inter: discord.Interaction):
        if not await self.gate(inter, "dues"):
            return
        await inter.response.send_message(self.debtors_text(inter.guild), ephemeral=True,
                                          allowed_mentions=discord.AllowedMentions.none())

    @group.command(name="история", description="Последние 15 операций казны")
    @treasury_only()
    async def c_history(self, inter: discord.Interaction):
        await inter.response.send_message(self.history_text(inter.guild), ephemeral=True,
                                          allowed_mentions=discord.AllowedMentions.none())

    @group.command(name="отчёт", description="Приход, расход, взносы и топ вкладчиков за период")
    @app_commands.rename(period="период")
    @app_commands.choices(period=[app_commands.Choice(name="Эта неделя", value="week"),
                                  app_commands.Choice(name="Этот месяц", value="month"),
                                  app_commands.Choice(name="Всё время", value="all")])
    @treasury_only()
    async def c_report(self, inter: discord.Interaction, period: app_commands.Choice[str] = None):
        await inter.response.defer(ephemeral=True, thinking=True)
        kw = {}
        png = await self.balance_chart(inter.guild)
        if png:
            kw["file"] = discord.File(io.BytesIO(png), filename="balance.png")
        await inter.followup.send(self.report_text(inter.guild, period.value if period else "month"), ephemeral=True,
                                  allowed_mentions=discord.AllowedMentions.none(), **kw)

    async def balance_chart(self, guild, days=30):
        """График баланса казны по дням за последние N дней (PNG) или None, если операций мало."""
        n = self.bot.db.one("SELECT COUNT(*) n FROM treasury_tx WHERE guild_id=? AND ts>=?", guild.id,
                            int(now().timestamp()) - days * 86400)["n"]
        if n < 2:
            return None
        from core.charts import line_png
        return await asyncio.to_thread(line_png, self.balances(guild.id, days), f"Баланс казны за {days} дней")

    @group.command(name="настроить-взнос", description="Сумма членского взноса и период (Глава/зам)")
    @app_commands.rename(amount="сумма", period="период")
    @app_commands.describe(amount="Например 100к; 0 — взноса нет")
    @app_commands.choices(period=[app_commands.Choice(name="В неделю", value="week"),
                                  app_commands.Choice(name="В месяц", value="month")])
    @treasury_only()
    async def c_dues(self, inter: discord.Interaction, amount: str, period: app_commands.Choice[str]):
        if not await self.gate(inter, "dues", DUES_SETTERS):
            return
        n = 0 if is_zero(amount) else await self._amount(inter, amount)
        if n is not None:
            text = self.set_dues(inter.guild, n, period.value)
            await inter.response.send_message(text, ephemeral=True)
            await self.journal(inter.guild, f"{text}\nНастроил: {inter.user.mention}")

    @group.command(name="перерасчёт", description="Обнулить и пересчитать казну: старт с реального остатка (Глава/зам)")
    @app_commands.rename(amount="сколько_на_самом_деле")
    @app_commands.describe(amount="Сколько денег в казне по факту, как в игре: 12кк, 500к, 0")
    @treasury_only()
    async def c_recount(self, inter: discord.Interaction, amount: str):
        if not await self.gate(inter, None, DUES_SETTERS):
            return
        raw = str(amount).strip()
        n = 0 if raw in ("0", "ноль", "пусто") else parse_amount(raw)
        if n is None or (not n and raw not in ("0", "ноль", "пусто")):
            return await inter.response.send_message("❌ Сумма непонятная. Пиши как в игре: `12кк`, `500к`, `0`.",
                                                     ephemeral=True)
        await inter.response.send_message(self.recount_preview(inter.guild, int(n)),
                                          view=RecountView(self, inter.user.id, int(n)), ephemeral=True)

    @group.command(name="отменить-перерасчёт", description="Вернуть казну как было до последнего перерасчёта (Глава/зам)")
    @treasury_only()
    async def c_recount_undo(self, inter: discord.Interaction):
        if not await self.gate(inter, None, DUES_SETTERS):
            return
        await inter.response.defer(ephemeral=True)
        await inter.followup.send(await self.recount_undo(inter.guild, inter.user), ephemeral=True)

    # ---------- штрафы ----------
    @group.command(name="штраф", description="Выписать штраф участнику (в ЛС придёт уведомление)")
    @app_commands.rename(member="участник", amount="сумма", reason="за_что")
    @treasury_only(FINERS)
    async def c_fine(self, inter: discord.Interaction, member: discord.Member, amount: str, reason: str):
        if not await self.gate(inter, "fines", FINERS):
            return
        if member.bot:
            return await inter.response.send_message("Боту штраф не выписать 🙂", ephemeral=True)
        n = await self._amount(inter, amount)
        if n:
            await answer_after(inter, self.fine(inter.guild, inter.user, member, n, reason),
                                              ephemeral=True)

    @group.command(name="штрафы", description="Кто не оплатил штрафы")
    @treasury_only(FINERS)
    async def c_fines(self, inter: discord.Interaction):
        if await self.gate(inter, "fines", FINERS):
            await inter.response.send_message(self.fines_text(inter.guild), ephemeral=True,
                                              allowed_mentions=discord.AllowedMentions.none())

    @group.command(name="штраф-оплачен", description="Отметить оплату штрафа — деньги уходят в казну")
    @app_commands.rename(member="участник", fid="номер")
    @app_commands.describe(fid="Номер штрафа; пусто — все неоплаченные штрафы участника")
    @treasury_only()
    async def c_fine_paid(self, inter: discord.Interaction, member: discord.Member, fid: int = None):
        if await self.gate(inter, "fines"):
            await answer_after(inter, self.fine_paid(inter.guild, inter.user, member, fid),
                                              ephemeral=True)

    @group.command(name="штраф-отменить", description="Отменить ошибочный штраф по номеру")
    @app_commands.rename(fid="номер")
    @treasury_only()
    async def c_fine_cancel(self, inter: discord.Interaction, fid: int):
        if await self.gate(inter, "fines"):
            await answer_after(inter, self.fine_cancel(inter.guild, inter.user, fid), ephemeral=True)

    # ---------- зарплаты ----------
    @group.command(name="ставки", description="Ставки зарплат по ролям и сколько уйдёт на выплату")
    @treasury_only()
    async def c_rates(self, inter: discord.Interaction):
        if await self.gate(inter, "salary"):
            await inter.response.send_message(self.rates_text(inter.guild), ephemeral=True)

    @group.command(name="ставка", description="Ставка зарплаты для роли (Глава/зам). 0 — убрать")
    @app_commands.rename(role="роль", amount="сумма")
    @app_commands.choices(role=ROLE_CHOICES)
    @treasury_only()
    async def c_rate(self, inter: discord.Interaction, role: app_commands.Choice[str], amount: str):
        if not await self.gate(inter, "salary", DUES_SETTERS):
            return
        n = 0 if is_zero(amount) else await self._amount(inter, amount)
        if n is None:
            return
        text = self.set_rate(inter.guild, role.value, n)
        await inter.response.send_message(text, ephemeral=True)
        await self.journal(inter.guild, f"{text}\nНастроил: {inter.user.mention}")

    @group.command(name="зарплата", description="Выплатить зарплату всем по ставкам (с подтверждением)")
    @treasury_only()
    async def c_payroll(self, inter: discord.Interaction):
        if not await self.gate(inter, "salary"):
            return
        pairs = self.payroll(inter.guild)
        if not pairs:
            return await inter.response.send_message(self.rates_text(inter.guild), ephemeral=True)
        text = self.pay_preview(inter.guild, pairs, "по ставкам")
        last = self.bot.db.gget(inter.guild, "salary:last")
        if last and int(now().timestamp()) - int(last) < 6 * 86400:
            text += f"\n⚠️ По ставкам уже платили <t:{last}:R> — не задвоить бы."
        await inter.response.send_message(text[:1900], view=PayView(self, inter.user.id, pairs, "по ставкам", True, self.marks(inter.guild, True)),
                                          ephemeral=True)

    @group.command(name="выплатить", description="Разовая выплата участнику: за ивент, за работу…")
    @app_commands.rename(member="участник", amount="сумма", reason="за_что")
    @treasury_only()
    async def c_pay(self, inter: discord.Interaction, member: discord.Member, amount: str, reason: str):
        if not await self.gate(inter, "salary"):
            return
        n = await self._amount(inter, amount)
        if not n:
            return
        pairs = [(member, n)]
        if n > self.balance(inter.guild.id):
            return await inter.response.send_message(self.pay_preview(inter.guild, pairs, reason),
                                                     view=PayView(self, inter.user.id, pairs, reason), ephemeral=True)
        await answer_after(inter, self.payout(inter.guild, inter.user, pairs, reason), ephemeral=True)

    @group.command(name="выплатить-роли", description="Выплатить всем с ролью по одной сумме (организаторам, рекрутерам…)")
    @app_commands.rename(role="роль", amount="сумма", reason="за_что")
    @app_commands.choices(role=ROLE_CHOICES)
    @treasury_only()
    async def c_pay_role(self, inter: discord.Interaction, role: app_commands.Choice[str], amount: str, reason: str):
        if not await self.gate(inter, "salary"):
            return
        n = await self._amount(inter, amount)
        if not n:
            return
        pairs = [(m, n) for m in self.role_members(inter.guild, role.value)]
        if not pairs:
            return await inter.response.send_message(f"❌ С ролью «{role.name}» в семье никого нет.", ephemeral=True)
        await inter.response.send_message(self.pay_preview(inter.guild, pairs, reason)[:1900],
                                          view=PayView(self, inter.user.id, pairs, reason), ephemeral=True)


async def setup(bot):
    bot.add_dynamic_items(SecondConfirm)
    await bot.add_cog(Treasury(bot))
