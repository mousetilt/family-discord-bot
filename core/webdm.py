# -*- coding: utf-8 -*-
"""Личка бота: учёт, с кем и когда бот переписывался в ЛС (сам экран — core/webconsole.py, /admin/console).

Текст переписки НЕ храним: читаем историю Discord в момент просмотра; в базе (`dm_peers`) — только с кем, когда и как
человека зовут. Что не показываем даже владельцу бота: ответы на анонимные обращения (иначе видно, кто аноним), ключи и
токены, ссылки входа на сайт и файлы-документы от бота (там копии баз чужих семей).
Честность: человек один раз получает предупреждение, что переписку может читать разработчик (`NOTICE`), это же — в
«Конфиденциальности». Написал владелец — ИИ в этой личке молчит HUMAN_SEC, чтобы не влезать в разговор (`dm_human`).

Discord не отдаёт боту список его переписок. Поэтому старые ищем сами (`dm_scan`) — только по кнопке на пульте: по одному
открываем ЛС с людьми из KNOWN (с ними бот мог переписываться) и смотрим, есть ли там сообщения. Никому ничего не пишем.
Массовое открытие ЛС Discord считает спамом и наказывает бота, поэтому не больше SCAN_DAY человек в сутки, медленно
(SCAN_GAP); попросил притормозить — до завтра не продолжаем. Остальные появятся в списке, когда напишут сами."""
import asyncio
import logging
import re
import time

import discord
from discord.ext import commands

log = logging.getLogger("family-bot.webdm")

SCHEMA = """CREATE TABLE IF NOT EXISTS dm_peers(
    user_id INTEGER PRIMARY KEY, last_ts INTEGER DEFAULT 0, last_in INTEGER DEFAULT 0, seen_ts INTEGER DEFAULT 0,
    noticed INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS dm_scan(user_id INTEGER PRIMARY KEY, ts INTEGER);"""
HUMAN_SEC = 30 * 60
SCAN_GAP = 4          # секунд между проверками старых переписок
SCAN_DAY = 40         # человек за сутки
SCAN_WAIT = "dm:scan_wait"  # до какого времени не продолжаем: Discord сказал «слишком часто»
NOTICE = ("-# 🔒 Эту переписку с ботом может читать и отвечать в ней разработчик бота. Не пиши сюда пароли и личные "
          "данные. Анонимно написать руководству можно кнопкой в канале обращений.")
ANON = re.compile(r"^✉️ Ответ руководства на твоё обращение №")  # cogs/appeals.ReplyModal
LOGIN = re.compile(r"\S*/magic\?t=\S+")
# с кем бот мог переписываться — от самых вероятных
KNOWN = ("SELECT DISTINCT recipient_id u FROM dm_relay", "SELECT DISTINCT user_id u FROM dm_ask_answers",
         "SELECT DISTINCT user_id u FROM applications", "SELECT DISTINCT user_id u FROM web_tickets",
         "SELECT DISTINCT user_id u FROM fines", "SELECT DISTINCT user_id u FROM activity")


def ensure(db):
    db.c.executescript(SCHEMA)
    have = {r["name"] for r in db.all("PRAGMA table_info(dm_peers)")}
    for col in ("name", "avatar"):
        if col not in have:
            db.q(f"ALTER TABLE dm_peers ADD COLUMN {col} TEXT")
    from cogs.appeals import SCHEMA as APPEALS  # secretly смотрит в appeal_replies
    db.c.executescript(APPEALS)


def secretly(message, db):
    """Ответ на анонимное обращение или ответ (Reply) его автора на это письмо — не показываем и не учитываем."""
    ref = getattr(message, "reference", None)
    if ref is not None:
        if db.one("SELECT 1 FROM appeal_replies WHERE msg_id=?", getattr(ref, "message_id", None)):
            return True
        old = getattr(ref, "resolved", None)
        if isinstance(old, discord.Message) and secretly(old, db):
            return True
    return any(ANON.match(str(getattr(e, "title", None) or "")) for e in getattr(message, "embeds", None) or [])


def hide(text):
    """Ключи, токены и ссылки входа → пометка."""
    from cogs.errorwatch import SECRETS
    s = LOGIN.sub("[ссылка входа скрыта]", str(text or ""))
    for rx, sub in SECRETS:
        if sub != "<id>":
            s = rx.sub("[скрыто]" if "\\1" not in sub else sub, s)
    return s


def avatar_of(user, size=64):
    try:
        return str(user.display_avatar.with_size(size).url)
    except AttributeError:
        return ""


class DmLog:
    # ---------- учёт: с кем и когда ----------
    def dm_note(self, user, ts, incoming):
        self.bot.db.q(
            "INSERT INTO dm_peers(user_id, last_ts, last_in, name, avatar) VALUES(?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE "
            "SET last_ts=MAX(last_ts, excluded.last_ts), last_in=MAX(last_in, excluded.last_in), "
            "name=COALESCE(excluded.name, name), avatar=COALESCE(excluded.avatar, avatar)",
            user.id, ts, ts if incoming else 0, str(getattr(user, "display_name", None) or "")[:80] or None,
            avatar_of(user) or None)

    @commands.Cog.listener("on_message")
    async def dm_seen(self, message):
        if message.guild is not None or not isinstance(message.channel, discord.DMChannel):
            return
        mine = message.author.id == self.bot.user.id
        user = getattr(message.channel, "recipient", None) if mine else message.author
        if user is None or (message.author.bot and not mine) or secretly(message, self.bot.db):
            return
        self.dm_note(user, int(message.created_at.timestamp()), not mine)
        self.con_bump(f"u{user.id}")
        if not mine and user.id not in self.owner_ids() and self.bot.db.q(
                "UPDATE dm_peers SET noticed=1 WHERE user_id=? AND noticed=0", user.id).rowcount:
            try:
                await message.channel.send(NOTICE)
            except discord.HTTPException:
                pass

    def dm_paused(self, uid):
        """Разговор ведёт владелец бота — ИИ не отвечает."""
        return time.time() - self.dm_human.get(uid, 0) < HUMAN_SEC

    def dm_unread(self):
        return self.bot.db.one("SELECT COUNT(*) n FROM dm_peers WHERE last_in>seen_ts")["n"]

    def dm_mark(self, uid):
        self.bot.db.q("UPDATE dm_peers SET seen_ts=MAX(last_in, seen_ts) WHERE user_id=?", uid)

    # ---------- кто это ----------
    def dm_member(self, uid):
        for g in self.bot.guilds:
            m = g.get_member(uid)
            if m and not m.bot:
                return m
        return None

    def dm_name(self, uid):
        m = self.dm_member(uid) or self.bot.get_user(uid)
        if m is not None:
            return str(m.display_name)
        r = self.bot.db.one("SELECT name FROM dm_peers WHERE user_id=?", uid)
        return (r["name"] if r else None) or f"Пользователь …{str(uid)[-4:]}"

    async def dm_channel(self, uid):
        user = self.bot.get_user(uid)
        return getattr(user, "dm_channel", None) or await self.bot.create_dm(discord.Object(uid))

    # ---------- старые переписки ----------
    def dm_left(self):
        """Кого ещё не проверили."""
        db = self.bot.db
        ids = {}
        for sql in KNOWN:
            try:
                ids.update({int(r["u"]): None for r in db.all(sql) if r["u"]})
            except Exception:  # noqa: BLE001 — таблицы нет: модуль не запускался
                continue
        done = {r["user_id"] for r in db.all("SELECT user_id FROM dm_scan UNION SELECT user_id FROM dm_peers "
                                             "WHERE name IS NOT NULL")}
        return [u for u in ids if u not in done and u != self.bot.user.id]

    def dm_quota(self):
        """Скольких ещё можно проверить сегодня."""
        now = time.time()
        if now < float(self.bot.db.get(SCAN_WAIT) or 0):
            return 0
        return max(0, SCAN_DAY - self.bot.db.one("SELECT COUNT(*) n FROM dm_scan WHERE ts>?", int(now) - 86400)["n"])

    def dm_scan_state(self):
        """Для пульта: ход поиска, сколько людей не проверено и можно ли продолжить сегодня."""
        return {**self.scan, "left": len(self.dm_left()), "today": self.dm_quota()}

    def dm_scan_start(self):
        """Запустить поиск старых переписок (кнопка на пульте), если он не идёт и есть кого проверять."""
        if self.scan.get("on"):
            return
        left = self.dm_left()[:self.dm_quota()]
        if left:
            self.scan = {"on": True, "done": 0, "total": len(left), "found": 0}
            self.bot.spawn(self.dm_scan(left))

    async def dm_scan(self, ids):
        st = self.scan
        try:
            for uid in ids:
                try:
                    st["found"] += await self.dm_probe(uid)
                except discord.HTTPException as e:
                    if e.code == 40003 or e.status == 429:  # «открываешь ЛС слишком часто»
                        log.info("Поиск переписок: Discord просит подождать — продолжим не раньше завтрашнего дня")
                        self.bot.db.set(SCAN_WAIT, int(time.time()) + 86400)
                        return
                    # иначе аккаунт удалён или недоступен — больше его не проверяем
                self.bot.db.q("INSERT OR REPLACE INTO dm_scan VALUES(?,?)", uid, int(time.time()))
                st["done"] += 1
                await asyncio.sleep(SCAN_GAP)
        finally:
            st["on"] = False
            self.con_bump("dm")

    async def dm_probe(self, uid):
        """Есть ли переписка с человеком → 1/0. Ничего не отправляет."""
        ch = await self.dm_channel(uid)
        last = incoming = None
        async for m in ch.history(limit=20):
            if secretly(m, self.bot.db):
                continue
            last = last or m
            if m.author.id != self.bot.user.id:
                incoming = m
                break
        if last is None:
            return 0
        user = getattr(ch, "recipient", None) or self.bot.get_user(uid) or discord.Object(uid)
        self.dm_note(user, int(last.created_at.timestamp()), False)
        if incoming is not None:  # старое — сразу «прочитано»
            ts = int(incoming.created_at.timestamp())
            self.bot.db.q("UPDATE dm_peers SET last_in=MAX(last_in, ?), seen_ts=MAX(seen_ts, ?) WHERE user_id=?", ts, ts, uid)
        self.con_bump("dm")
        return 1
