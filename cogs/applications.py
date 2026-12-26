# -*- coding: utf-8 -*-
"""Заявки в семью: анкета → тест по правилам → ситуационные вопросы → карточка в отдел кадров (+ ИИ-оценка)."""
import asyncio
import datetime as dt
import functools
import json
import logging
import math
import random
import re
import sqlite3
import time
import types

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core import config, images, layout, livepanel, panelart, sensor, surname, uploads
from core.botcore import RoleError, guarded, now, now_iso, parse_dt, role_why, safe_dm, staff_only

log = logging.getLogger("family-bot.apps")
LETTERS = ["🇦", "🇧", "🇨", "🇩"]
STATUS = {
    "exam": ("⏳ Проходит тест", 0x9E9E9E), "exam_failed": ("📕 Тест не сдан", 0x757575),
    "verify": ("🛡 Ждёт подтверждения Discord", 0x9E9E9E),
    "new": ("🟡 Новая", 0xFDD835), "taken": ("🔵 На рассмотрении", 0x1E88E5),
    "interview": ("🟣 Собеседование", 0x8E24AA), "accepted": ("🟢 Принята", 0x43A047),
    "denied": ("🔴 Отклонена", 0xE53935), "blacklisted": ("⛔ Чёрный список", 0x212121),
    "abandoned": ("⚪ Брошена", 0x9E9E9E), "withdrawn": ("⚪ Отозвана кандидатом", 0x9E9E9E),
}
OPEN = ("new", "taken", "interview")
TOPIC_BY_CAT = {"ooc": "проект", "laws": "законы", "family": "семья"}


# ─────────────────────────────── вопросы ───────────────────────────────
def exam_lock(db, gid):
    """Вопросы правит семья: удалили все — стандартные сами не возвращаем."""
    db.gset(gid, "exam:own", 1)


def seed_questions(db, gid):
    """Базовые вопросы из data/exam_questions.json — каждой семье свой набор (его можно править)."""
    if db.gget(gid, "exam:own") or db.one("SELECT COUNT(*) n FROM exam_questions WHERE guild_id=?", gid)["n"]:
        return
    try:
        data = json.loads((config.DATA / "exam_questions.json").read_text(encoding="utf-8"))
    except Exception:
        log.exception("Не удалось загрузить data/exam_questions.json")
        return
    for q in data:
        db.q("INSERT INTO exam_questions(guild_id, question, options, answer, topic, source, created_at) "
             "VALUES(?,?,?,?,?,?,?)", gid, q["q"], json.dumps(q["options"], ensure_ascii=False), 0, q.get("topic", "проект"), "builtin", now_iso())


def pick_questions(db, gid, n):
    seed_questions(db, gid)
    rows = [dict(r) for r in db.all("SELECT * FROM exam_questions WHERE guild_id=? AND enabled=1", gid)]
    if not rows:
        return []
    fam = [r for r in rows if r["topic"] == "семья"]
    other = [r for r in rows if r["topic"] != "семья"]
    k_f = min(len(fam), max(1, round(n * 0.4))) if fam else 0
    chosen = random.sample(fam, k_f) + random.sample(other, min(len(other), n - k_f))
    if len(chosen) < n:
        rest = [r for r in rows if r not in chosen]
        chosen += random.sample(rest, min(len(rest), n - len(chosen)))
    random.shuffle(chosen)
    out = []
    for r in chosen:
        opts = json.loads(r["options"])
        correct = opts[r["answer"]]
        random.shuffle(opts)
        out.append({"id": r["id"], "q": r["question"], "options": opts, "correct": opts.index(correct),
                    "topic": r["topic"]})
    return out


class ExamSession:
    def __init__(self, user_id, app_id, questions, attempt, training=False, conf=None):
        """conf — числа экзамена семьи (Applications.conf): вопросов, нужно верных, минут, пересдача."""
        self.user_id, self.app_id, self.questions = user_id, app_id, questions
        self.attempt, self.training = attempt, training
        self.conf = conf or {"n": config.EXAM_QUESTIONS, "pass": config.EXAM_PASS, "time": config.EXAM_TIME_MIN,
                             "retry": config.EXAM_RETRY_MIN}
        self.idx, self.answers, self.started = 0, [], now()
        self.begun = False  # «Начать тест» уже нажимали: время идёт с первого нажатия, сколько бы окон ни открыли

    @property
    def time_min(self):
        return self.conf["time"]

    @property
    def expired(self):
        return (now() - self.started).total_seconds() > self.time_min * 60

    def need(self):
        total, n, p = len(self.questions), self.conf["n"], min(self.conf["pass"], self.conf["n"])
        if total >= n:
            return min(p, total)
        return math.ceil(p * total / max(n, 1))


VERIFY_TEXT = ("🛡 Можешь подтвердить свой Discord — **по желанию**, отказ ничего не испортит. Бот сверит твои серверы со списком "
               "нежелательных (читы, враждебные семьи); остальные серверы семья не увидит.")
MUST_TEXT = ("Остался последний шаг — **🛡 Подтвердить Discord** (кнопка ниже): после него заявка сама уйдёт рекрутёрам. Бот сверит твои серверы "
             "со списком нежелательных (читы, враждебные семьи); остальные семья не увидит. Не получается — напиши руководству, могут пропустить.")


# ─────────────────────────────── карточка заявки ───────────────────────────────
def history_facts(db, a):
    """Проверенные факты о кандидате из НАШЕЙ базы (только этот сервер): прошлые заявки, отказы и причины, был ли в семье и
    когда ушёл, тот же Static у другого Discord-аккаунта. ИИ для них не нужен."""
    out, gid = [], a["guild_id"]
    prev = db.all("SELECT status, deny_reason, created_at FROM applications WHERE guild_id=? AND user_id=? AND id<>? "
                  "ORDER BY id DESC LIMIT 5", gid, a["user_id"], a["id"])
    denied = [p for p in prev if p["status"] == "denied"]
    if denied:
        out.append(f"раньше отказывали {len(denied)} раз" + (f" (последний: {str(denied[0]['deny_reason'])[:80]})"
                                                              if denied[0]["deny_reason"] else ""))
    if any(p["status"] == "accepted" for p in prev):
        out.append("уже был принят в семью раньше")
    try:
        left = db.one("SELECT text, ts FROM member_log WHERE guild_id=? AND user_id=? AND kind='members' AND "
                      "text LIKE '%покинул сервер%' ORDER BY id DESC LIMIT 1", gid, a["user_id"])
    except sqlite3.Error:  # журнала нет
        left = None
    if left:
        out.append(f"уходил с сервера <t:{left['ts']}:R>")
    if a["static_id"]:
        other = db.one("SELECT user_id, status FROM applications WHERE guild_id=? AND static_id=? AND user_id<>? "
                       "ORDER BY status='denied' DESC, id DESC LIMIT 1", gid, a["static_id"], a["user_id"])
        if other:
            out.append(f"этот Static ID уже указывал другой аккаунт (<@{other['user_id']}>"
                       + (", ему отказали)" if other["status"] == "denied" else ")"))
    return out


def app_embed(bot, a, user, guild):
    label, color = STATUS.get(a["status"], ("?", 0x9E9E9E))
    e = discord.Embed(title=f"Заявка №{a['id']} — {label}", color=color, timestamp=parse_dt(a["created_at"]))
    e.add_field(name="Discord", value=f"<@{a['user_id']}>", inline=True)
    e.add_field(name="Ник", value=a["nick"] or "—", inline=True)
    e.add_field(name="Static ID", value=a["static_id"] or "—", inline=True)
    short = {"age_exp": "Возраст / стаж", "reason": "Почему мы", "online": "Онлайн"}
    for k, label, _h in form_fields(bot.db, a["guild_id"]):
        e.add_field(name=short[k] if label == FORM_FIELDS[k][0] else label[:256], value=(a[k] or "—")[:700], inline=k == "online")
    if user is not None and getattr(user, "created_at", None):
        days = (now() - user.created_at).days
        e.add_field(name="Аккаунт Discord", value=f"{days} дн.{' ⚠️ свежий' if days < 30 else ''}", inline=True)
    if a["exam_total"]:
        wrong = json.loads(a["exam_wrong"] or "[]")
        txt = f"**{a['exam_score']}/{a['exam_total']}** · попытка {a['exam_attempt'] or 1}"
        if wrong:
            txt += "\nОшибки: " + "; ".join(w[:60] for w in wrong[:3]) + ("…" if len(wrong) > 3 else "")
        e.add_field(name="🧠 Тест по правилам", value=txt[:1024], inline=False)
    for item in json.loads(a["situational"] or "[]"):
        e.add_field(name=f"💬 {item['q'][:250]}", value=(item["a"] or "—")[:350], inline=False)
    if col(a, "exam_skipped"):
        e.add_field(name="🧠 Тест пропущен", value=f"по решению <@{a['exam_skip_by']}>" if col(a, "exam_skip_by")
                    else "по решению руководства", inline=False)
    if a["manual"]:
        e.add_field(name="🛂 Принят вручную", value="минуя экзамен — решение руководства", inline=False)
    if facts := history_facts(bot.db, a):  # сразу и без ИИ: его может не быть
        e.add_field(name="📂 По нашей базе", value="\n".join(f"⚠️ {x}" for x in facts)[:1024], inline=False)
    if a["ai_review"]:
        e.add_field(name="🤖 ИИ-оценка", value=a["ai_review"][:1024], inline=False)
    bl = bot.blacklist_find(guild, discord_id=a["user_id"], static=a["static_id"], nick=a["nick"])
    e.add_field(name="⛔ Чёрный список", value=f"⚠️ **В ЧС** — №{bl['id']}: {bl['reason']}"[:1024] if bl else "чисто", inline=True)
    if bot.feature(guild, sensor.FEATURE) or col(a, "sensor"):
        e.add_field(name="🛡 Серверы Discord", value=sensor.verdict(col(a, "sensor")) or "не подтвердил (это по желанию)", inline=False)
    if a["reviewer_id"]:
        e.add_field(name="Рассматривает", value=f"<@{a['reviewer_id']}>", inline=True)
    if a["deny_reason"]:
        e.add_field(name="Причина отказа", value=a["deny_reason"][:1024], inline=False)
    if user is not None:
        e.set_thumbnail(url=user.display_avatar.url)
    e.set_footer(text=bot.brand(guild, config.FOOTER))
    return e


ACTIONS = {
    "take": ("Взять", "✋", discord.ButtonStyle.secondary),
    "interview": ("Собеседование", "🎤", discord.ButtonStyle.primary),
    "accept": ("Принять", "✅", discord.ButtonStyle.success),
    "deny": ("Отклонить", "❌", discord.ButtonStyle.danger),
}
# кнопки не на карточке заявки: «Принять вручную» — под записью «не сдал тест» в кадровом журнале
# «Пробить» — на карточке, только если семья включила hr:sensor
EXTRA_ACTIONS = {"manual": ("Принять вручную", "🛂", discord.ButtonStyle.success),
                 "probe": ("Пробить", "🔎", discord.ButtonStyle.secondary),
                 "pass": ("Пропустить без проверки", "⏭", discord.ButtonStyle.secondary)}


def app_view(app_id, closed=False, probe=False):
    v = discord.ui.View(timeout=None)
    if not closed:
        for a in ACTIONS:
            v.add_item(AppAction(a, app_id))
        if probe:
            v.add_item(AppAction("probe", app_id))
    return v


# ─────────────────────────────── UI ───────────────────────────────
class ApplyPanel(discord.ui.View):
    def __init__(self, exam=True):
        super().__init__(timeout=None)
        if not exam:  # теста у семьи нет — и тренироваться не к чему
            self.remove_item(self.practice)

    @discord.ui.button(label="Подать заявку", emoji="📨", style=discord.ButtonStyle.success, custom_id="apply:open")
    async def open(self, inter: discord.Interaction, _):
        await inter.client.get_cog("Applications").start_apply(inter)

    @discord.ui.button(label="Потренироваться", emoji="🎓", style=discord.ButtonStyle.secondary, custom_id="apply:train")
    async def practice(self, inter: discord.Interaction, _):
        cog = inter.client.get_cog("Applications")
        if not cog.bot.feature(inter.guild, "hr:exam"):  # тест выключили, а старая панель ещё висит
            return await inter.response.send_message("Тест семье сейчас не нужен: заявка обходится без него.", ephemeral=True)
        await cog.training(inter)

    @discord.ui.button(label="Где моя заявка?", emoji="📄", style=discord.ButtonStyle.secondary, custom_id="apply:status")
    async def status(self, inter: discord.Interaction, _):
        cog = inter.client.get_cog("Applications")
        a = cog.waiting_verify(inter.guild.id, inter.user.id)
        view = cog.verify_view(inter.guild, a) if a else WithdrawView() if cog.open_app(inter.guild, inter.user) else None
        await inter.response.send_message(cog.status_text(inter.guild, inter.user), ephemeral=True, view=view or discord.utils.MISSING)


class WithdrawView(discord.ui.View):
    """Под ответом «Где моя заявка?»: передумал — отозвать. Со второго нажатия: первое могло быть случайным."""

    def __init__(self):
        super().__init__(timeout=600)
        self.sure = False

    @discord.ui.button(label="Отозвать заявку", emoji="↩️", style=discord.ButtonStyle.secondary)
    async def b_withdraw(self, inter: discord.Interaction, button):
        if not self.sure:
            self.sure, button.label, button.style = True, "Да, отозвать", discord.ButtonStyle.danger
            return await inter.response.edit_message(content=f"Точно отозвать заявку? Рекрутёры её закроют, а новую можно будет подать через {WITHDRAW_PAUSE} минут.", view=self)
        self.stop()
        await inter.response.defer()
        said = await inter.client.get_cog("Applications").withdraw(inter.guild, inter.user)
        await inter.edit_original_response(content=said, view=None)


WITHDRAW_PAUSE = 30  # минут после отзыва до новой заявки
FORM_KEY = "apply:form"   # вопросы анкеты семьи: {поле: [вопрос, подсказка]}, пустой вопрос — не спрашивать
FORM_FIELDS = {"age_exp": ("Возраст (реальный) и сколько играешь", "19 лет, играю 4 месяца", 100),
               "reason": ("Почему именно мы? Где состоял раньше?", "", 800),
               "online": ("Онлайн в день и в какое время", "3-4 часа, вечером", 100)}
ACCEPT_DM = (f"🎉 Поздравляем! Ты принят в семью **{config.FAMILY}**!\n"
             "Сейчас у тебя ранг 🆕 Новичок — испытательный срок. Скоро за тобой закрепят наставника.")


def form_fields(db, gid, all_=False):
    """[(поле, вопрос, подсказка)] анкеты семьи; all_ — вместе с выключенными (для сайта)."""
    try:
        own = json.loads(db.gget(gid, FORM_KEY) or "{}") if gid else {}
    except ValueError:
        own = {}
    out = []
    for k, (label, hint, _n) in FORM_FIELDS.items():
        v = own.get(k) if isinstance(own, dict) else None
        q, h = (str(v[0]), str(v[1])) if isinstance(v, list) and len(v) == 2 else (label, hint)
        if q or all_:
            out.append((k, q, h))
    return out


FORM_ID = "appform:v1"   # окно анкеты (шаг 1)
SIT_ID = "appsit:"       # окно «вопросы о себе» (шаг 3): appsit:<номер заявки>


def modal_values(data):
    """{custom_id: value} из ответа окна Discord (поля в строках или в «подписях» — ищем вглубь)."""
    out = {}

    def walk(x):
        if isinstance(x, dict):
            if "custom_id" in x and isinstance(x.get("value"), str):
                out[x["custom_id"]] = x["value"]
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    walk((data or {}).get("components") or [])
    return out


def card_name(fam, game_nick, server_nick=None, display=None):
    """Имя нового члена семьи: имя + фамилия СЕМЬИ («Андрей_Егоров» в семье «Легасовы» → «Андрей Легасов», женское имя —
    «Легасова»). Фамилию из названия семьи не вывести — ник на сервере без [ID], иначе как в анкете."""
    words = [w for w in re.split(r"[ _]+", str(game_nick or "").strip()) if w]
    if new := surname.change(" ".join(words), (fam or {}).get("name"), "Имя Фамилия"):
        return new
    if server_nick:
        return re.sub(r"\s*[\[(][^\])]*[\])]\s*$", "", str(server_nick)).strip() or str(server_nick)
    return " ".join(words) or str(display or "")


def col(row, key, default=None):
    """Поле строки базы или словаря; нет такой колонки (старая база, тест) — default."""
    try:
        return row[key] if key in row.keys() else default
    except (AttributeError, IndexError, KeyError):
        return default


async def safe_followup(inter, text):
    """Личный ответ после defer; нажатие уже протухло — False, без ошибки."""
    try:
        await inter.followup.send(text, ephemeral=True)
        return True
    except discord.HTTPException as e:
        log.info("Ответ на нажатие не дошёл — %s", e)
        return False


def step3_pending(a, exam_on):
    """Заявка дошла до шага 3 (тест сдан или выключен), но «вопросы о себе» не отправлены."""
    if not a or a["status"] != "exam" or a["situational"]:
        return False
    return bool(a["exam_total"]) or bool(col(a, "exam_skipped")) or not exam_on


# Окна заявки разбирает слушатель Applications.on_interaction по постоянному custom_id — а не объект окна в памяти
# бота: так анкета не теряется, если человек писал её дольше 20 минут или бот за это время перезапустился
# (/бот обновить). Раньше в обоих случаях Discord показывал «что-то пошло не так», и заявка к нам не приходила.
class ApplicationModal(discord.ui.Modal, title="Заявка в семью · Анкета"):
    nick = discord.ui.TextInput(label="Ник в игре (Имя_Фамилия)", placeholder="Ivan_Ivanov", max_length=32,
                                custom_id="nick")
    static = discord.ui.TextInput(label="Static ID", placeholder="123456", max_length=10, custom_id="static")

    def __init__(self, fields=None):
        super().__init__(timeout=6 * 3600, custom_id=FORM_ID)  # таймаут — только чистка памяти
        for k, label, hint in fields if fields is not None else form_fields(None, 0):
            n = FORM_FIELDS[k][2]
            self.add_item(discord.ui.TextInput(
                label=label[:45], placeholder=hint[:100] or None, max_length=n, custom_id=k,
                style=discord.TextStyle.paragraph if n > 200 else discord.TextStyle.short))

    async def on_submit(self, inter: discord.Interaction):
        pass  # ответ даёт Applications.on_interaction


class StartExamView(discord.ui.View):
    def __init__(self, cog, s):
        super().__init__(timeout=s.time_min * 60)
        self.cog, self.s = cog, s

    @discord.ui.button(label="Начать тест", emoji="▶️", style=discord.ButtonStyle.success)
    async def go(self, inter: discord.Interaction, _):
        if getattr(self.s, "skipped", False):
            return await self.cog.show_skipped(inter, self.s)
        if not self.s.begun:
            self.s.begun, self.s.started = True, now()
        if self.s.idx >= len(self.s.questions):
            return await inter.response.edit_message(content="Этот тест уже закончен.", embed=None, view=None)
        if self.s.expired:
            return await self.cog.time_up(inter, self.s)
        await inter.response.edit_message(embed=self.cog.question_embed(self.s, inter.guild),
                                          view=QuestionView(self.cog, self.s))


class QuestionView(discord.ui.View):
    def __init__(self, cog, s):
        super().__init__(timeout=s.time_min * 60)
        self.cog, self.s = cog, s
        self.idx = s.idx
        for i, _ in enumerate(s.questions[s.idx]["options"]):
            b = discord.ui.Button(emoji=LETTERS[i], style=discord.ButtonStyle.secondary)
            b.callback = self._cb(i)
            self.add_item(b)

    def _cb(self, i):
        async def cb(inter: discord.Interaction):
            if self.s.idx != self.idx:  # двойной клик: на этот вопрос ответ уже принят
                return await inter.response.defer()
            await self.cog.answer(inter, self.s, i)
        return cb


class Step3Button(discord.ui.DynamicItem[discord.ui.Button], template=r"appstep3:(?P<id>\d+)"):
    """«Ответить на вопросы» — постоянная кнопка: работает и через час, и после перезапуска бота."""

    def __init__(self, app_id):
        super().__init__(discord.ui.Button(label="Завершить заявку", emoji="✍️",
                                           style=discord.ButtonStyle.primary, custom_id=f"appstep3:{app_id}"))
        self.app_id = app_id

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(int(match["id"]))

    async def callback(self, inter: discord.Interaction):
        a = inter.client.db.one("SELECT user_id, status, guild_id FROM applications WHERE id=?", self.app_id)
        if not a or a["user_id"] != inter.user.id:
            return await inter.response.send_message("Это не твоя заявка.", ephemeral=True)
        if a["status"] != "exam":
            return await inter.response.send_message("Эта заявка уже отправлена или закрыта — посмотреть: "
                                                     "«Где моя заявка?».", ephemeral=True)
        g = inter.guild or inter.client.get_guild(a["guild_id"])  # кнопка могла прийти в ЛС (тест пропустили)
        n = inter.client.num(g or a["guild_id"], "about_questions")
        cog = inter.client.get_cog("Applications")
        if not n and cog:  # вопросов о себе у семьи нет — заявка уходит сразу
            return await cog.submit(inter, self.app_id, [], g)
        await inter.response.send_modal(SituationalModal(self.app_id, inter.client.situational(g or a["guild_id"]), n or 2))


def step3_view(app_id):
    v = discord.ui.View(timeout=None)
    v.add_item(Step3Button(app_id))
    return v


def situational_pool(pool):
    return list(pool or config.SITUATIONAL)


class SituationalModal(discord.ui.Modal):
    def __init__(self, app_id, pool=None, count=2):
        super().__init__(title="Последний шаг · Вопросы о тебе", timeout=6 * 3600, custom_id=f"{SIT_ID}{app_id}")
        pool = situational_pool(pool)  # вопросы семьи — /настройки → «Тексты»
        for k in random.sample(range(len(pool)), min(count, len(pool))):
            label, ph = pool[k]
            # номер вопроса в custom_id: по нему слушатель восстановит текст вопроса
            self.add_item(discord.ui.TextInput(label=label[:45], placeholder=ph[:100], custom_id=f"q{k}",
                                               style=discord.TextStyle.paragraph, min_length=10, max_length=700))

    async def on_submit(self, inter: discord.Interaction):
        pass  # ответ даёт Applications.on_interaction


def situational_answers(values, pool):
    """Ответы окна шага 3 → [{q, a}] (вопрос — по номеру в custom_id)."""
    pool, out = situational_pool(pool), []
    for cid, val in values.items():
        if not cid.startswith("q") or not cid[1:].isdigit():
            continue
        k = int(cid[1:])
        label, ph = pool[k] if k < len(pool) else ("Вопрос", "")
        out.append({"q": f"{label}. {ph}" if ph else label, "a": val})
    return out


class AppAction(discord.ui.DynamicItem[discord.ui.Button], template=r"app:(?P<action>[a-z]+):(?P<id>\d+)"):
    def __init__(self, action, app_id):
        label, emoji, style = ACTIONS.get(action) or EXTRA_ACTIONS.get(action) or ("?", None,
                                                                                discord.ButtonStyle.secondary)
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style, custom_id=f"app:{action}:{app_id}"))
        self.action, self.app_id = action, app_id

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["action"], int(match["id"]))

    async def callback(self, inter: discord.Interaction):
        await inter.client.get_cog("Applications").act(inter, self.action, self.app_id)


class BlacklistConfirm(discord.ui.View):
    """Кандидат в чёрном списке: принять можно только вторым, явным нажатием руководства."""

    def __init__(self, cog, app_id, card):
        super().__init__(timeout=180)
        self.cog, self.app_id, self.card = cog, app_id, card

    @discord.ui.button(label="Всё равно принять", emoji="⚠️", style=discord.ButtonStyle.danger)
    async def yes(self, inter: discord.Interaction, _):
        self.stop()
        await self.cog.accept_listed(inter, self.app_id, self.card)


class TakeConfirm(discord.ui.View):
    """Заявку уже ведёт другой рекрутёр: забрать её можно только вторым нажатием."""

    def __init__(self, cog, app_id, reviewer_id):
        super().__init__(timeout=180)
        self.cog, self.app_id, self.reviewer_id = cog, app_id, reviewer_id

    @discord.ui.button(label="Забрать себе", emoji="🙋", style=discord.ButtonStyle.primary)
    async def yes(self, inter: discord.Interaction, _):
        self.stop()
        await self.cog.take_over(inter, self.app_id, self.reviewer_id)


class DenyModal(discord.ui.Modal, title="Отклонить заявку"):
    reason = discord.ui.TextInput(label="Причина отказа", style=discord.TextStyle.paragraph, max_length=400)

    def __init__(self, cog, app_id):
        super().__init__()
        self.cog, self.app_id = cog, app_id

    async def on_submit(self, inter: discord.Interaction):
        await self.cog.deny(inter, self.app_id, self.reason.value)


class AddQuestionModal(discord.ui.Modal, title="Новый вопрос экзамена"):
    q = discord.ui.TextInput(label="Вопрос", style=discord.TextStyle.paragraph, max_length=300)
    right = discord.ui.TextInput(label="Правильный ответ", max_length=90)
    w1 = discord.ui.TextInput(label="Неправильный ответ 1", max_length=90)
    w2 = discord.ui.TextInput(label="Неправильный ответ 2", max_length=90)
    w3 = discord.ui.TextInput(label="Неправильный ответ 3", max_length=90)

    def __init__(self, topic):
        super().__init__()
        self.topic = topic

    async def on_submit(self, inter: discord.Interaction):
        opts = [self.right.value, self.w1.value, self.w2.value, self.w3.value]
        cur = inter.client.db.q("INSERT INTO exam_questions(guild_id, question, options, answer, topic, source, "
                                "created_at) VALUES(?,?,?,?,?,?,?)", inter.guild.id, self.q.value, json.dumps(opts, ensure_ascii=False), 0,
                                self.topic, f"user:{inter.user.id}", now_iso())
        await inter.response.send_message(f"✅ Вопрос №{cur.lastrowid} добавлен.", ephemeral=True)


# ─────────────────────────────── COG ───────────────────────────────
class Applications(commands.Cog):
    exam = app_commands.Group(name="экзамен", description="Экзамен по правилам для вступления в семью",
                              default_permissions=discord.Permissions(manage_messages=True))  # участникам — панель

    def __init__(self, bot):
        self.bot = bot
        self.sessions = {}
        livepanel.register("apply", self.refresh_apply)
        self.watch_loop.start()

    def cog_unload(self):
        self.watch_loop.cancel()

    # ---------- «где моя заявка?» ----------
    def open_app(self, g, user):
        return self.bot.db.one("SELECT * FROM applications WHERE guild_id=? AND user_id=? AND status IN ('new','taken','interview') "
                               "ORDER BY id DESC LIMIT 1", g.id, user.id)

    async def withdraw(self, g, user):
        """Кандидат передумал: заявка закрыта, карточка уходит в архив, рекрутёру, который её взял, — строка. → ответ кандидату."""
        db, a = self.bot.db, self.open_app(g, user)
        if not a or not db.q("UPDATE applications SET status='withdrawn', decided_at=? WHERE id=? AND status=?", now_iso(), a["id"], a["status"]).rowcount:
            return "Отзывать нечего: открытой заявки у тебя уже нет."
        db.gdel(g, f"app:taken:{a['id']}")
        review = self.bot.ch(g, "review")
        if review and a["message_id"] and not await self.archive(g, a["id"]):  # архива нет — карточка остаётся, но без кнопок
            try:
                fresh = db.one("SELECT * FROM applications WHERE id=?", a["id"])
                await review.get_partial_message(a["message_id"]).edit(embed=app_embed(self.bot, fresh, g.get_member(user.id), g), view=None)
            except discord.HTTPException:
                pass
        rev = g.get_member(a["reviewer_id"] or 0)
        if rev:
            await safe_dm(rev, f"↩️ Заявка №{a['id']} от {user.mention}: кандидат её отозвал. Делать ничего не нужно.")
        self.next_interview(g)
        self.refresh_panel(g)
        return f"↩️ Заявка №{a['id']} отозвана. Передумаешь — через {WITHDRAW_PAUSE} минут жми «📨 Подать заявку»."

    def withdraw_pause(self, gid, uid):
        """Только что отозвал — новую не сразу: иначе «подать → отозвать» по кругу зовёт рекрутёров без конца. → отказ или None."""
        a = self.bot.db.one("SELECT decided_at, created_at FROM applications WHERE guild_id=? AND user_id=? AND status='withdrawn' ORDER BY id DESC LIMIT 1",
                            gid, uid)
        left = (parse_dt(a["decided_at"] or a["created_at"]) + dt.timedelta(minutes=WITHDRAW_PAUSE) - now()).total_seconds() if a else 0
        return f"⏳ Ты недавно отозвал заявку. Новую можно подать через **{int(left // 60) + 1} мин**." if left > 0 else None

    def status_text(self, g, user):
        """Ответ кандидату: что с его последней заявкой и что делать дальше."""
        a = self.bot.db.one("SELECT * FROM applications WHERE guild_id=? AND user_id=? ORDER BY id DESC LIMIT 1",
                            g.id, user.id)
        if not a:
            return "📄 Заявок от тебя нет. Жми «📨 Подать заявку» — это займёт минут 10."

        def when(iso):
            try:
                return discord.utils.format_dt(parse_dt(iso), "R") if iso else "недавно"
            except (TypeError, ValueError):
                return "недавно"
        st, rev = a["status"], f"<@{a['reviewer_id']}>" if a["reviewer_id"] else None
        head = f"📄 Заявка №{a['id']} · {STATUS.get(st, (st,))[0]}\n"
        if st == "exam" and step3_pending(a, self.bot.feature(g, "hr:exam")):
            return head + ("⚠️ Заявка ещё НЕ отправлена: остался последний шаг — 2 вопроса о себе. Жми «📨 Подать "
                           "заявку» — продолжишь с этого места.")
        if st == "exam":
            return head + "Ты начал анкету, но тест не закончил. Жми «📨 Подать заявку» и пройди заново."
        if st == "verify" and self.bot.db.gget(g, sensor.MUST_KEY) != "1":  # проверка не нужна — просто карточка ещё не ушла
            return head + "Отправляю рекрутёрам — это займёт несколько минут. Ничего делать не нужно."
        if st == "verify":
            return head + f"⚠️ Заявка ещё НЕ отправлена. {MUST_TEXT}"
        if st == "exam_failed":
            retry = self.conf(g)["retry"]
            return head + (f"Тест не сдан {when(a['created_at'])}. Пересдать можно через {retry} мин после попытки — "
                           "снова «📨 Подать заявку». А пока — «🎓 Потренироваться».")
        if st == "new":
            return head + (f"Подана {when(a['created_at'])} и ждёт рекрутёра. Обычно берут за пару часов. "
                           "Личку от участников сервера не закрывай — ответ придёт туда.")
        if st == "taken":
            return head + f"Её рассматривает {rev or 'рекрутёр'}. Жди сообщения в ЛС или вызова на собеседование."
        if st == "interview":
            w = self.bot.ch(g, "waiting")
            return head + (f"Тебя вызвали на собеседование. Зайди в голосовой {w.mention if w else '«Ожидание собеседования»'}"
                           f" — тебя заберёт {rev or 'рекрутёр'}.")
        if st == "accepted":
            return head + f"Принята {when(a['decided_at'])}. Ты уже в семье — добро пожаловать!"
        if st == "denied":
            return head + (f"Отклонена {when(a['decided_at'])}." + (f" Причина: {a['deny_reason']}" if a["deny_reason"] else "")
                           + " Подать снова можно позже — кнопка «📨 Подать заявку» сама скажет, когда.")
        if st == "blacklisted":
            return head + "Заявку принять нельзя."
        if st == "withdrawn" and (wait := self.withdraw_pause(g.id, user.id)):
            return head + wait
        return head + "Эта заявка закрыта. Можно подать новую — «📨 Подать заявку»."

    # ---------- присмотр за заявками ----------
    @tasks.loop(minutes=10)
    @guarded
    async def watch_loop(self):
        """Невзятая заявка дольше app_ping_hours — пинг отделу кадров (один раз); брошенный тест — напоминание
        кандидату через сутки, через 3 дня — заявка «брошена»."""
        sensor.prune(self.bot.db)
        for gid, uid in list(self.sessions):
            self.close_expired(gid, uid)
        for g in list(self.bot.home_guilds):
            try:
                await self.watch(g)
            except Exception:  # noqa: BLE001 — сбой одной семьи не оставляет без присмотра заявки остальных
                log.exception("Присмотр за заявками «%s»", g.name)

    async def watch(self, g):
        db = self.bot.db
        self.surname_init(g)
        hours = self.bot.num(g, "app_ping_hours")
        if hours:
            border = (now() - dt.timedelta(hours=hours)).isoformat()
            for a in db.all("SELECT * FROM applications WHERE guild_id=? AND status='new' AND created_at<?",
                            g.id, border):
                if db.gget(g, f"app:pinged:{a['id']}"):
                    continue
                db.gset(g, f"app:pinged:{a['id']}", 1)
                await self.ping_hr(g, a, hours)
            for a in db.all("SELECT * FROM applications WHERE guild_id=? AND status IN ('taken','interview')", g.id):
                await self.watch_taken(g, a, hours)
        day = (now() - dt.timedelta(days=1)).isoformat()
        old = (now() - dt.timedelta(days=3)).isoformat()
        # бот упал между «отправлена» и карточкой — рекрутёры её не видели (5 минут — чтобы не спутать с отправкой, которая идёт сейчас)
        for a in db.all("SELECT id FROM applications WHERE guild_id=? AND status='new' AND message_id IS NULL AND "
                        "COALESCE(archived, 0)=0 AND created_at<?", g.id, (now() - dt.timedelta(minutes=5)).isoformat()) \
                if self.bot.ch(g, "review") else ():
            db.q("UPDATE applications SET status='verify' WHERE id=?", a["id"])
            await self.deliver(g, a["id"])
        await self.verify_watch(g, day, old)
        for a in db.all("SELECT * FROM applications WHERE guild_id=? AND status='exam' AND created_at<?", g.id, day):
            if (g.id, a["user_id"]) in self.sessions:
                continue  # прямо сейчас проходит тест
            if a["created_at"] < old:
                db.q("UPDATE applications SET status='abandoned' WHERE id=?", a["id"])
                db.gdel(g, f"app:nudged:{a['id']}")
            elif not db.gget(g, f"app:nudged:{a['id']}"):
                db.gset(g, f"app:nudged:{a['id']}", 1)
                m = g.get_member(a["user_id"])
                if m and step3_pending(a, self.bot.feature(g, "hr:exam")):
                    await safe_dm(m, f"📨 Твоя заявка в семью {config.FAMILY} ещё не отправлена: остался последний "
                                     "шаг — 2 вопроса о себе. Нажми «📨 Подать заявку» на сервере — продолжишь с "
                                     "этого места.")
                elif m:
                    await safe_dm(m, f"📨 Ты начал заявку в семью {config.FAMILY}, но не прошёл тест до конца. "
                                     "Вернись на сервер и нажми «📨 Подать заявку» — начнёшь заново, это быстро.")

    async def watch_taken(self, g, a, hours):
        """Взятая и забытая заявка: рекрутёру — напоминание, ещё через столько же (или если он ушёл) — обратно в общую очередь."""
        db, key, t = self.bot.db, f"app:taken:{a['id']}", int(time.time())
        who, _, rest = str(db.gget(g, key) or "").partition(":")
        since, _, told = rest.partition(":")
        if who != str(a["reviewer_id"]) or not since.isdigit():  # только что взяли или передали другому
            return db.gset(g, key, f"{a['reviewer_id']}:{t}:")
        rev, age = g.get_member(a["reviewer_id"] or 0), t - int(since)
        gone = rev is None or not self.bot.has(rev, config.HR)
        if (gone or (told and a["status"] == "taken")) and age >= (hours * 3600 if gone else 2 * hours * 3600):
            db.gdel(g, key)
            if db.q("UPDATE applications SET status='new', reviewer_id=NULL WHERE id=? AND status=?", a["id"], a["status"]).rowcount:
                db.gset(g, f"app:pinged:{a['id']}", 1)
                await self.redraw(g, a["id"])
                await self.ping_hr(g, db.one("SELECT * FROM applications WHERE id=?", a["id"]), hours)
        elif not gone and not told and age >= hours * 3600:
            db.gset(g, key, f"{who}:{since}:1")
            await safe_dm(rev, f"⏰ Заявка №{a['id']} от <@{a['user_id']}> у тебя уже {hours}+ ч. Реши её"
                               + (", иначе она вернётся в общую очередь." if a["status"] == "taken" else ": человек ждёт собеседования."))

    def surname_init(self, g):
        """Один раз на семью: главному серверу фамилия семьи в нике включается сразу (заказ владельца). Остальным — только если бот и
        раньше ставил её при приёме (ник без шаблона, «Легасовы» → «Андрей Легасов»): тумблер показывает то, что уже есть."""
        db = self.bot.db
        if db.gget(g, "surname:init"):
            return
        db.gset(g, "surname:init", 1)
        name = str(self.bot.family(g)["name"] or "").strip()
        was = not db.gget(g, "nick:template") and re.fullmatch(r"[А-ЯЁ][а-яё-]+[ыи]", name) and surname.forms(name) and \
            db.one("SELECT 1 FROM applications WHERE guild_id=? AND status='accepted' LIMIT 1", g.id)
        if db.gget(g, "mod:hr:surname") is None and (self.bot.home_id and self.bot.is_home(g) or was):
            db.gset(g, "mod:hr:surname", 1)

    async def ping_hr(self, g, a, hours):
        c = self.bot.ch(g, "hr_chat") or self.bot.ch(g, "review")
        if not c:
            return
        review = self.bot.ch(g, "review")
        link = f"https://discord.com/channels/{g.id}/{review.id}/{a['message_id']}" if review and a["message_id"] else None
        roles = [r for r in (self.bot.role(g, "recruiter"), self.bot.role(g, "hr_head")) if r]
        try:
            await c.send(content=" ".join(r.mention for r in roles) or None,
                         embed=self.bot.embed("⏰ Заявку никто не взял",
                                              f"Заявка №{a['id']} от <@{a['user_id']}> ({a['nick'] or '—'}) ждёт больше "
                                              f"{hours} ч." + (f"\n[Открыть карточку]({link}) и нажать «✋ Взять»." if link
                                                               else ""), 0xFB8C00, g),
                         allowed_mentions=discord.AllowedMentions(roles=True))
        except discord.HTTPException:
            pass

    @watch_loop.before_loop
    async def _watch_before(self):
        await self.bot.wait_until_ready()

    def conf(self, guild):
        """Числа экзамена семьи (/настройки → «🔢 Числа»)."""
        n = self.bot.num
        return {"n": n(guild, "exam_questions"), "pass": n(guild, "exam_pass"), "time": n(guild, "exam_time"),
                "retry": n(guild, "exam_retry")}  # (guild_id, user_id) -> ExamSession: заявки в разные семьи не мешают друг другу

    def last_step(self, guild):
        """Что осталось человеку после анкеты и теста — по числу вопросов о себе у семьи."""
        n = int(self.bot.num(guild, "about_questions"))
        return (f"**Последний шаг.** Ответь на вопросы о себе ({n}) — честно и развёрнуто, ответы прочитает отдел кадров." if n else
                "**Последний шаг.** Нажми кнопку — и заявка уйдёт к нам.")

    def steps(self, guild):
        """Шаги заявки этой семьи, выключенных этапов нет: (значок, название, коротко — на картинку, целиком — в текст)."""
        c, n = self.conf(guild), int(self.bot.num(guild, "about_questions"))
        need, form = min(c["pass"], c["n"]), 2 + len(form_fields(self.bot.db, guild.id))  # 2 — ник и Static ID
        ask = ("вопрос", "вопроса", "вопросов")
        out = [("apps", "Анкета", f"{form} {panelart.plural(form, *ask)}", "Анкета: ник, Static ID и несколько вопросов")]
        if self.bot.feature(guild, "hr:exam"):
            out.append(("learn", "Тест", f"нужно {need} из {c['n']}",
                        f"Тест по правилам семьи и проекта: {c['n']} вопросов, нужно {need} верных, {c['time']} минут"))
        if n:
            out.append(("me", "О себе", f"{n} {panelart.plural(n, *ask)}", f"Вопросы о тебе: {n}"))
        return out + [("voice", "Собеседование", "с рекрутёром", "Собеседование с рекрутёром")]

    def steps_text(self, guild):
        return "\n".join(f"**Шаг {i}.** {s[3]}" for i, s in enumerate(self.steps(guild), 1))

    def apply_data(self, guild):
        """Для картинки. Канал видят гости: только шаги, сколько людей в семье и как быстро отвечают."""
        db, border = self.bot.db, (now() - dt.timedelta(days=30)).isoformat()
        month = db.one("SELECT COUNT(DISTINCT user_id) n FROM applications WHERE guild_id=? AND status='accepted' AND decided_at>=?",
                       guild.id, border)["n"]
        spans = [(parse_dt(r["decided_at"]) - parse_dt(r["created_at"])).total_seconds() for r in db.all(
            "SELECT created_at, decided_at FROM applications WHERE guild_id=? AND status IN ('accepted','denied') AND COALESCE(manual,0)=0 "
            "AND decided_at IS NOT NULL AND created_at IS NOT NULL ORDER BY decided_at DESC LIMIT 20", guild.id)]
        return {"steps": [s[:3] for s in self.steps(guild)], "members": len(self.bot.family_members(guild)), "month": month,
                "wait": panelart.usual(spans)}

    async def apply_panel(self, guild, edit=False):
        """Своя картинка семьи (сайт → «Тексты») главнее; не загружали — живая: шаги, сколько вас, как быстро отвечаете."""
        bot, exam = self.bot, bool(self.bot.feature(guild, "hr:exam"))
        own, pic = uploads.path(bot.db, guild.id, "apply"), uploads.resolve(bot.db, guild.id, "apply")
        text = (bot.db.gget(guild, "rt:apply") or "").strip()  # свой текст — сайт → «Набор»
        dm = "Ответ придёт в ЛС, так что **не закрывай личку от участников сервера**."

        def embed(live):
            if live:
                train = "**«🎓 Потренироваться»** — пробный тест, ни на что не влияет.\n" if exam else ""
                return bot.embed(None, text or "Жми **«📨 Подать заявку»** — бот проведёт по шагам.\n" + train
                                 + f"**«📄 Где моя заявка?»** — что с ней сейчас.\n\n{dm}", config.COLOR, guild)
            train = "Потренироваться можно кнопкой «🎓 Потренироваться».\n" if exam else ""
            e = bot.embed("📨 Заявка в семью", text or f"Хочешь стать частью семьи **{config.FAMILY}**?\n\n{self.steps_text(guild)}\n\n"
                          f"{train}{dm}", config.COLOR, guild)
            if pic:  # своя с сайта; стандартная — только у домашней
                (e.set_image if pic[2] == "image" else e.set_thumbnail)(url=f"attachment://{pic[1]}")
            return e
        kw = await livepanel.build(bot, guild, "apply", "apply", panelart.apply if own is None else None, self.apply_data(guild), embed,
                                   ApplyPanel(exam), edit)
        if kw and pic and not kw.get("file") and not kw.get("attachments"):
            f = discord.File(pic[0], filename=pic[1])
            kw.update({"attachments": [f]} if edit else {"file": f})
        return kw

    async def refresh_apply(self, guild):
        await livepanel.update(self.bot, guild, "apply", "apply", functools.partial(self.apply_panel, guild))

    async def post_panels(self, guild, repost):
        # 4: кнопка «Где моя заявка?», 5: картинка — своя с сайта (чужим семьям баннер Ульяновых не ставим), 6: «Потренироваться»
        await self.bot.panel_once(guild, "apply", "apply", repost, functools.partial(self.apply_panel, guild), version=6)
        await self.refresh_apply(guild)

    # ---------- шаги заявки ----------
    async def start_apply(self, inter: discord.Interaction):
        bot, db, u = self.bot, self.bot.db, inter.user
        if bot.in_family(u):
            return await inter.response.send_message("Ты уже в семье 🙂", ephemeral=True)
        bl = bot.blacklist_find(inter.guild, discord_id=u.id)
        if bl:
            await bot.log(inter.guild, f"⛔ {u.mention} из чёрного списка (№{bl['id']}) пытался подать заявку", "hrlog")
            return await inter.response.send_message("К сожалению, мы не можем принять твою заявку.", ephemeral=True)
        if s := self.running(inter):  # окно с тестом закрыли или Discord перезапустился — показываем его снова
            going = s.begun or s.answers
            e = self.question_embed(s, inter.guild) if going else self.exam_intro(s, inter.guild)
            return await inter.response.send_message(embed=e, view=(QuestionView if going else StartExamView)(self, s), ephemeral=True)
        gid = inter.guild.id
        half = db.one("SELECT * FROM applications WHERE guild_id=? AND user_id=? AND status='exam' "
                      "ORDER BY id DESC LIMIT 1", gid, u.id)
        if step3_pending(half, bot.feature(inter.guild, "hr:exam")):
            return await inter.response.send_message(
                embed=bot.embed(f"📄 Заявка №{half['id']} почти готова",
                                "Анкета сохранена" + (" и тест сдан" if half["exam_total"] else "") +
                                f". {self.last_step(gid)}",
                                config.GREEN, inter.guild), view=step3_view(half["id"]), ephemeral=True)
        wait = self.waiting_verify(gid, u.id)
        if wait:
            v = self.verify_view(inter.guild, wait)
            if v and db.gget(gid, sensor.MUST_KEY) == "1":
                return await inter.response.send_message(f"📄 Заявка №{wait['id']} почти готова. {MUST_TEXT}", view=v, ephemeral=True)
            await inter.response.send_message(f"✅ Заявка №{wait['id']} отправлена! Ответ придёт в личные сообщения.", ephemeral=True)
            return await self.deliver(inter.guild, wait["id"])  # проверку успели выключить
        pending = db.one(f"SELECT id FROM applications WHERE guild_id=? AND user_id=? AND status IN {OPEN}", gid, u.id)
        if pending:
            return await inter.response.send_message(f"⏳ Твоя заявка №{pending['id']} уже на рассмотрении.",
                                                     ephemeral=True)
        last_fail = db.one("SELECT created_at FROM exam_attempts WHERE guild_id=? AND user_id=? AND passed=0 AND "
                           "training=0 ORDER BY id DESC LIMIT 1", gid, u.id)
        if last_fail:
            left = parse_dt(last_fail["created_at"]) + dt.timedelta(minutes=self.conf(gid)["retry"]) - now()
            if left.total_seconds() > 0:
                return await inter.response.send_message(
                    f"📕 Повторно пройти тест можно через **{int(left.total_seconds() // 60) + 1} мин**. "
                    "А пока — кнопка «🎓 Потренироваться».", ephemeral=True)
        last_deny = db.one("SELECT decided_at, created_at FROM applications WHERE guild_id=? AND user_id=? AND "
                           "status='denied' ORDER BY id DESC LIMIT 1", gid, u.id)
        if last_deny and now() - parse_dt(last_deny["decided_at"] or last_deny["created_at"]) < dt.timedelta(hours=24):
            return await inter.response.send_message("⏳ После отказа повторно подать заявку можно через 24 часа.",
                                                     ephemeral=True)
        if wait_text := self.withdraw_pause(gid, u.id):
            return await inter.response.send_message(wait_text, ephemeral=True)
        await inter.response.send_modal(ApplicationModal(form_fields(db, gid)))

    @commands.Cog.listener()
    async def on_interaction(self, inter: discord.Interaction):
        """Окна заявки (шаги 1 и 3) — по постоянному custom_id, см. ApplicationModal."""
        if inter.type != discord.InteractionType.modal_submit:
            return
        cid = str((inter.data or {}).get("custom_id") or "")
        if cid != FORM_ID and not cid.startswith(SIT_ID):
            return
        if not inter.guild and not cid.startswith(SIT_ID):
            return  # анкету (шаг 1) — только на сервере; шаг 3 можно и из ЛС
        vals = modal_values(inter.data)
        try:
            if cid == FORM_ID:
                await self.anketa_submitted(inter, vals)
            elif cid[len(SIT_ID):].isdigit():
                aid = int(cid[len(SIT_ID):])
                row = self.bot.db.one("SELECT guild_id FROM applications WHERE id=?", aid)
                g = inter.guild or (self.bot.get_guild(row["guild_id"]) if row else None)
                if g is None:
                    return await inter.response.send_message("Заявка не найдена.", ephemeral=True)
                await self.submit(inter, aid, situational_answers(vals, self.bot.situational(g)), g)
        except Exception:
            log.exception("Окно заявки %s от %s", cid, inter.user)
            if not inter.response.is_done():
                try:
                    await inter.response.send_message("⚠️ Не получилось сохранить — нажми ещё раз. Если повторится, "
                                                      "напиши руководству.", ephemeral=True)
                except discord.HTTPException:
                    pass

    async def anketa_submitted(self, inter: discord.Interaction, vals: dict):
        bot, db, u = self.bot, self.bot.db, inter.user

        class F:  # поле анкеты: .value, как у TextInput
            def __init__(self, v):
                self.value = (v or "").strip() or "—"
        m = types.SimpleNamespace(**{k: F(vals.get(k)) for k in ("nick", "static", "age_exp", "reason", "online")})
        static = m.static.value.strip()
        if not static.isdigit():
            return await inter.response.send_message("❌ Static ID должен состоять только из цифр.", ephemeral=True)
        gid = inter.guild.id
        if wait_text := self.withdraw_pause(gid, u.id):  # окно анкеты могло остаться открытым с прошлого раза
            return await inter.response.send_message(wait_text, ephemeral=True)
        bl = bot.blacklist_find(inter.guild, discord_id=u.id, static=static, nick=m.nick.value)
        db.q("UPDATE applications SET status='abandoned' WHERE guild_id=? AND user_id=? AND status='exam'", gid, u.id)
        cur = db.q("INSERT INTO applications(guild_id,user_id,nick,static_id,age_exp,reason,online,status,created_at) "
                   "VALUES(?,?,?,?,?,?,?,?,?)", gid, u.id, m.nick.value.strip(), static, m.age_exp.value, m.reason.value,
                   m.online.value, "blacklisted" if bl else "exam", now_iso())
        app_id = cur.lastrowid
        if bl:
            await bot.log(inter.guild, f"⛔ Заявка №{app_id} от {u.mention} ({m.nick.value}, ID {static}) совпала с "
                                       f"чёрным списком №{bl['id']}: {bl['reason']}", "hrlog", config.RED)
            return await inter.response.send_message("К сожалению, мы не можем принять твою заявку.", ephemeral=True)
        attempt = db.one("SELECT COUNT(*) n FROM exam_attempts WHERE guild_id=? AND user_id=? AND training=0",
                         gid, u.id)["n"] + 1
        # экзамен можно выключить в /настройки → Кадры: тогда анкета сразу идёт к вопросам о себе
        conf = self.conf(gid)
        questions = pick_questions(db, gid, conf["n"]) if bot.feature(inter.guild, "hr:exam") else []
        pre = db.gget(gid, f"exam:skip:{u.id}")
        if pre and questions:  # рекрутер заранее разрешил без теста
            db.gdel(gid, f"exam:skip:{u.id}")
            db.q("UPDATE applications SET exam_skipped=1, exam_skip_by=? WHERE id=?", int(pre), app_id)
            return await inter.response.send_message(
                embed=bot.embed("✅ Анкета сохранена", f"Тест тебе разрешили пропустить. {self.last_step(gid)}", config.GREEN),
                view=step3_view(app_id), ephemeral=True)
        if not questions:
            return await inter.response.send_message(
                embed=bot.embed("✅ Анкета сохранена", self.last_step(gid), config.GREEN),
                view=step3_view(app_id), ephemeral=True)
        s = ExamSession(u.id, app_id, questions, attempt, conf=conf)
        self.sessions[(inter.guild.id if inter.guild else 0, u.id)] = s
        await inter.response.send_message(embed=self.exam_intro(s, inter.guild), view=StartExamView(self, s), ephemeral=True)

    def exam_intro(self, s, guild):
        return self.bot.embed("✅ Анкета сохранена · дальше тест",
                              f"Сейчас будет **{len(s.questions)} вопросов** по правилам семьи и проекта «Россия Онлайн».\n"
                              f"Нужно ответить правильно минимум на **{s.need()}**. На всё — **{s.time_min} минут**.\n\n"
                              "Закрылось окно — нажми «📨 Подать заявку», тест откроется снова. Готов?", config.COLOR, guild)

    def question_embed(self, s, guild):
        q = s.questions[s.idx]
        total = len(s.questions)
        bar = "▰" * s.idx + "▱" * (total - s.idx)
        left = max(0, int(s.time_min * 60 - (now() - s.started).total_seconds()) // 60)
        desc = f"`{bar}`\n\n**{q['q']}**\n\n" + "\n".join(f"{LETTERS[i]}  {o}" for i, o in enumerate(q["options"]))
        e = self.bot.embed(f"🧠 {'Тренировка' if s.training else 'Тест'} · вопрос {s.idx + 1} из {total}", desc,
                           config.COLOR, guild)
        e.set_footer(text=f"Тема: {q['topic']} · осталось ~{left} мин · нужно {s.need()} из {total}")
        return e

    def attempt_row(self, gid, s, score, passed, answers):
        """Попытка — в базу: по ней считаются пауза на пересдачу и история."""
        details = json.dumps([{"q": q["q"], "options": q["options"], "correct": q["correct"],
                               "picked": a, "topic": q.get("topic")} for q, a in zip(s.questions, answers, strict=False)],
                             ensure_ascii=False)
        self.bot.db.q("INSERT INTO exam_attempts(guild_id, user_id, score, total, passed, training, created_at, details, app_id) "
                      "VALUES(?,?,?,?,?,?,?,?,?)", gid, s.user_id, score, len(s.questions), int(passed), int(s.training),
                      now_iso(), details, s.app_id)

    def close_expired(self, gid, uid):
        """Время теста вышло: это несданная попытка (иначе паузу на пересдачу можно обойти, дождавшись конца), заявка — брошена."""
        s = self.sessions.get((gid, uid))
        if s is None or not s.expired:
            return
        self.sessions.pop((gid, uid), None)
        if s.begun or s.answers or not s.app_id:  # вопросы видел; одно вступление — не попытка
            self.attempt_row(gid, s, sum(q["correct"] == a for q, a in zip(s.questions, s.answers, strict=False)), False, s.answers)
        if s.app_id:
            self.bot.db.q("UPDATE applications SET status='abandoned' WHERE id=? AND status='exam'", s.app_id)

    def running(self, inter):
        """Настоящий тест, который человек проходит прямо сейчас (истёкший закрываем), или None."""
        key = (inter.guild.id, inter.user.id)
        self.close_expired(*key)
        s = self.sessions.get(key)
        return s if s and not s.training else None

    async def time_up(self, inter, s):
        self.close_expired(inter.guild.id if inter.guild else 0, s.user_id)
        return await inter.response.edit_message(
            embed=self.bot.embed("⌛ Время вышло", f"Тест не завершён вовремя. Повторить можно через {s.conf['retry']} мин.", config.RED),
            view=None)

    async def answer(self, inter: discord.Interaction, s: ExamSession, i: int):
        if inter.user.id != s.user_id:
            return await inter.response.send_message("Это не твой тест.", ephemeral=True)
        if getattr(s, "skipped", False):
            return await self.show_skipped(inter, s)
        if s.expired:
            return await self.time_up(inter, s)
        if not s.training and self.sessions.get((inter.guild.id if inter.guild else 0, s.user_id)) is not s:
            a = self.bot.db.one("SELECT status FROM applications WHERE id=?", s.app_id) if s.app_id else None
            text = "По твоей заявке уже есть решение: кнопка «Где моя заявка?»." if a and a["status"] not in ("exam", "abandoned") \
                else "Открыт другой тест или этот уже закончен."
            return await inter.response.edit_message(embed=self.bot.embed("Этот тест уже закрыт", text, config.COLOR), view=None)
        s.answers.append(i)
        s.idx += 1
        if s.idx < len(s.questions):
            try:
                return await inter.response.edit_message(embed=self.question_embed(s, inter.guild),
                                                         view=QuestionView(self, s))
            except discord.NotFound:
                # Discord не принял ответ (бот опоздал на 3 с — 10062): экран остался на этом вопросе. Ответ
                # откатываем — человек просто нажмёт ещё раз, а не застрянет на вопросе, который уже «засчитан»
                s.answers.pop()
                s.idx -= 1
                log.info("Экзамен: кнопка не успела (10062), ответ откатил — %s", inter.user)
                return
        await self.finish(inter, s)

    async def finish(self, inter: discord.Interaction, s: ExamSession):
        bot, db = self.bot, self.bot.db
        key = (inter.guild.id if inter.guild else 0, s.user_id)
        if self.sessions.get(key) is s:
            self.sessions.pop(key, None)
        total = len(s.questions)
        wrong = [q for q, a in zip(s.questions, s.answers) if q["correct"] != a]
        score = total - len(wrong)
        need = s.need()
        passed = score >= need
        self.attempt_row(inter.guild.id, s, score, passed, s.answers)
        wrong_text = "\n".join(f"• {q['q']}\n  ✅ {q['options'][q['correct']]}" for q in wrong[:8])
        if s.training:
            e = bot.embed("🎓 Тренировка завершена",
                          f"Результат: **{score}/{total}** — {'✅ сдал бы' if passed else '❌ не сдал бы'} "
                          f"(нужно {need}).\n\n" + (f"**Ошибки:**\n{wrong_text}" if wrong else "Без единой ошибки! 🔥"),
                          config.GREEN if passed else config.RED, inter.guild)
            return await inter.response.edit_message(embed=e, view=None)
        if not s.app_id:  # новичок досдаёт экзамен уже в семье (его приняли вручную)
            await bot.log(inter.guild, f"{'📗' if passed else '📕'} Новичок <@{s.user_id}> "
                                       f"{'сдал' if passed else 'не сдал'} экзамен: {score}/{total}", "hrlog",
                          config.GREEN if passed else config.RED)
            e = bot.embed("✅ Экзамен сдан!" if passed else "📕 Экзамен не сдан",
                          f"Результат: **{score}/{total}**, нужно {need}.\n\n"
                          + ("Теперь после испытательного срока тебя можно переводить в 👥 Члены семьи."
                             if passed else f"**Где ошибся:**\n{wrong_text}\n\nПопробуй снова через "
                                            f"{s.conf['retry']} мин: `/экзамен сдать`"),
                          config.GREEN if passed else config.RED, inter.guild)
            return await inter.response.edit_message(embed=e, view=None)
        row = db.one("SELECT status FROM applications WHERE id=?", s.app_id)
        if row and row["status"] != "exam":  # пока шёл тест, заявку уже решили (приняли вручную) — итог теста её не меняет
            e = bot.embed("Тест больше не нужен", "По твоей заявке уже есть решение: кнопка «Где моя заявка?».", config.COLOR, inter.guild)
            return await inter.response.edit_message(embed=e, view=None)
        db.q("UPDATE applications SET exam_score=?, exam_total=?, exam_attempt=?, exam_wrong=? WHERE id=?",
             score, total, s.attempt, json.dumps([q["q"] for q in wrong], ensure_ascii=False), s.app_id)
        if not passed:
            db.q("UPDATE applications SET status='exam_failed' WHERE id=?", s.app_id)
            hrlog = bot.ch(inter.guild, "hrlog")
            if hrlog:  # руководство может принять и без экзамена — кнопкой прямо отсюда
                v = discord.ui.View(timeout=None)
                v.add_item(AppAction("manual", s.app_id))
                try:
                    await hrlog.send(embed=discord.Embed(
                        description=f"📕 <@{s.user_id}> не сдал тест: {score}/{total} (заявка №{s.app_id}, "
                                    f"попытка {s.attempt}). Принять всё равно — кнопкой ниже.",
                        color=0x607D8B, timestamp=now()), view=v)
                except discord.HTTPException:
                    pass
            e = bot.embed("📕 Тест не сдан",
                          f"Результат: **{score}/{total}**, нужно минимум **{need}**.\n\n**Где ошибся:**\n{wrong_text}\n\n"
                          f"Перечитай #📜・правила. Повторить можно через **{s.conf['retry']} мин**.",
                          config.RED, inter.guild)
            return await inter.response.edit_message(embed=e, view=None)
        e = bot.embed("✅ Тест сдан!",
                      f"Результат: **{score}/{total}**.\n\n{self.last_step(inter.guild.id)}", config.GREEN, inter.guild)
        await inter.response.edit_message(embed=e, view=step3_view(s.app_id))

    # ---------- пропуск теста (рекрутёр/руководство): заявка идёт дальше, к вопросам о себе ----------
    async def show_skipped(self, inter, s):
        e = self.bot.embed("⏭ Тест пропущен", "Руководство разрешило тебе пропустить тест. "
                           + self.last_step(inter.guild), config.GREEN, inter.guild)
        await inter.response.edit_message(embed=e, view=step3_view(s.app_id) if s.app_id else None)

    async def skip_exam(self, guild, user_id, by):
        """Пропустить тест человеку: идёт тест — останавливаем; не сдал или застрял на тесте — заявка снова на шаге 3;
        ещё не подавал — разрешаем заранее (exam:skip:<uid>). → текст для того, кто пропустил."""
        bot, db = self.bot, self.bot.db
        if not bot.has(by, config.EXAM_SKIP):
            return "⛔ Пропустить тест могут только совет семьи, начальник отдела кадров и старший состав."
        member = guild.get_member(user_id)
        if member is not None and bot.in_family(member):
            return "Он уже в семье — тест для вступления не нужен."
        s = self.sessions.get((guild.id, user_id))
        app_id = None
        if s is not None and not s.training:
            s.skipped = True
            self.sessions.pop((guild.id, user_id), None)
            app_id = s.app_id
        if app_id is None:
            row = db.one("SELECT id FROM applications WHERE guild_id=? AND user_id=? AND status IN ('exam','exam_failed') "
                         "AND (situational IS NULL OR situational='') ORDER BY id DESC LIMIT 1", guild.id, user_id)
            app_id = row["id"] if row else None
        name = getattr(member, "mention", f"<@{user_id}>")
        if app_id is None:
            db.gset(guild.id, f"exam:skip:{user_id}", by.id)
            await bot.log(guild, f"⏭ {name}: тест при подаче заявки пропустится (разрешил {by.mention})", "hrlog")
            return "✅ Когда он подаст заявку, теста не будет — сразу вопросы о себе."
        db.q("UPDATE applications SET status='exam', exam_skipped=1, exam_skip_by=? WHERE id=?", by.id, app_id)
        await bot.log(guild, f"⏭ {name}: тест пропущен (заявка №{app_id}, решил {by.mention}) — ждём вопросы о себе",
                      "hrlog")
        if member is not None and (s is None or s.training):
            try:  # тест уже закрыт — кнопку шага 3 присылаем в ЛС
                await member.send(embed=bot.embed("⏭ Тест можно пропустить",
                                                  "Руководство семьи разрешило тебе пропустить тест. "
                                                  + self.last_step(guild), config.GREEN, guild),
                                  view=step3_view(app_id))
            except (discord.HTTPException, AttributeError):
                pass
        return f"✅ Тест пропущен (заявка №{app_id}). Человек сразу перейдёт к вопросам о себе, заявка придёт как обычно."

    @exam.command(name="пропустить", description="Пропустить тест человеку — заявка пойдёт дальше без него")
    @app_commands.rename(member="кто")
    @staff_only(config.EXAM_SKIP)
    async def exam_skip(self, inter: discord.Interaction, member: discord.Member):
        await inter.response.defer(ephemeral=True)
        await inter.followup.send(await self.skip_exam(inter.guild, member.id, inter.user), ephemeral=True)

    async def submit(self, inter: discord.Interaction, app_id, answers, guild=None):
        bot, db = self.bot, self.bot.db
        g = guild or inter.guild  # из ЛС — сервер заявки
        a = db.one("SELECT * FROM applications WHERE id=?", app_id)
        if not a or g is None or a["user_id"] != inter.user.id or a["guild_id"] != g.id:
            return await inter.response.send_message("Это не твоя заявка.", ephemeral=True)
        if a["status"] not in ("exam",):
            return await inter.response.send_message("Эта заявка уже отправлена или устарела — посмотреть: "
                                                     "«Где моя заявка?».", ephemeral=True)
        review = bot.ch(g, "review")
        if not review:
            return await inter.response.send_message("Канал заявок не настроен — сообщи руководству.", ephemeral=True)
        v = self.verify_view(g, a)
        must = bool(v) and db.gget(g, sensor.MUST_KEY) == "1"
        db.q("UPDATE applications SET situational=?, status='verify' WHERE id=?", json.dumps(answers, ensure_ascii=False), app_id)
        if must:
            await inter.response.send_message(f"📄 Заявка №{app_id} почти готова. {MUST_TEXT}", view=v, ephemeral=True)
            return await self.verify_note(g, app_id, inter.user)
        await inter.response.send_message(f"✅ Заявка №{app_id} отправлена! Ответ придёт в личные сообщения."
                                          + (f"\n\n{VERIFY_TEXT}" if v else ""), view=v or discord.utils.MISSING, ephemeral=True)
        await self.deliver(g, app_id, inter.user)

    async def deliver(self, g, app_id, user=None):
        """Заявка готова → карточка рекрутёрам. Ровно один раз: забирает статус verify."""
        bot, db = self.bot, self.bot.db
        review = bot.ch(g, "review")
        if not review:
            log.error("Заявка №%s: нет канала заявок", app_id)
            return False
        if not db.q("UPDATE applications SET status='new', created_at=? WHERE id=? AND guild_id=? AND status='verify'", now_iso(), app_id,
                    g.id).rowcount:
            return False
        a = db.one("SELECT * FROM applications WHERE id=?", app_id)
        user = user or g.get_member(a["user_id"])
        ping = bot.role(g, "recruiter")
        try:
            msg = await review.send(content=ping.mention if ping else None, embed=app_embed(bot, a, user, g),
                                    view=app_view(app_id, probe=bool(bot.feature(g, sensor.FEATURE))),
                                    allowed_mentions=discord.AllowedMentions(roles=True))
        except livepanel.NET as e:  # вернём на полку — watch_loop отправит снова, кандидату ничего делать не нужно
            log.error("Заявка №%s: карточка не ушла в канал заявок — %s. Попробую ещё раз", app_id, str(e)[:200])
            db.q("UPDATE applications SET status='verify' WHERE id=? AND status='new'", app_id)
            return False
        db.q("UPDATE applications SET message_id=? WHERE id=?", msg.id, app_id)
        self.refresh_panel(g)
        self.next_interview(g)
        if bot.ai_for(g).on:
            self.bot.spawn(self.ai_review(g, app_id, msg, g.get_member(a["user_id"]) or user))
        return True

    # ---------- «Подтвердить Discord» (core/webverify) ----------
    @app_commands.command(name="пробить", description="Нет ли человека на серверах из вашего списка: читы, враги")
    @app_commands.rename(member="участник")
    @app_commands.describe(member="Кого проверить; себя — чтобы посмотреть, как это работает")
    @app_commands.guild_only()
    async def probe_cmd(self, inter: discord.Interaction, member: discord.Member):
        a = self.bot.db.one(f"SELECT * FROM applications WHERE guild_id=? AND user_id=? AND status IN {OPEN} ORDER BY id DESC LIMIT 1",
                            inter.guild.id, member.id)
        await sensor.show(inter, member.id, member.display_name, a)

    def verify_view(self, g, a):
        """Кнопка-ссылка кандидату; None — проверка выключена или вход через Discord не настроен."""
        site = self.bot.get_cog("Web") if self.bot.feature(g, sensor.FEATURE) is True else None
        url = site.verify_link(a) if site else None
        if not url:
            return None
        v = discord.ui.View()
        v.add_item(discord.ui.Button(label="Подтвердить Discord", emoji="🛡", url=url))
        return v

    def waiting_verify(self, gid, uid):
        """Заявка, которая ждёт обязательного подтверждения Discord."""
        return self.bot.db.one("SELECT * FROM applications WHERE guild_id=? AND user_id=? AND status='verify' ORDER BY id DESC LIMIT 1",
                               gid, uid)

    async def verify_note(self, g, app_id, user):
        """В кадровый журнал: заявка ждёт проверки — с кнопкой пропуска, если у человека не получается."""
        c = self.bot.ch(g, "hrlog")
        if c:
            v = discord.ui.View(timeout=None)
            v.add_item(AppAction("pass", app_id))
            try:
                await c.send(embed=discord.Embed(description=f"🛡 {user.mention} заполнил заявку №{app_id}, осталось подтвердить Discord. Как "
                                                             "подтвердит — она сама придёт в канал заявок.", color=0x607D8B,
                                                 timestamp=now()), view=v)
            except discord.HTTPException:
                pass

    async def pass_verify(self, inter, app_id):
        db, g = self.bot.db, inter.guild
        a = db.one("SELECT * FROM applications WHERE id=? AND guild_id=?", app_id, g.id)
        if not a or a["status"] != "verify":
            return await inter.response.send_message("Уже не нужно: заявка отправлена или закрыта.", ephemeral=True)
        await inter.response.defer(ephemeral=True)
        db.q("UPDATE applications SET sensor=? WHERE id=?", json.dumps({"skip": inter.user.id}), app_id)
        ok = await self.deliver(g, app_id)
        if ok:
            try:
                await inter.message.edit(view=None)
            except discord.HTTPException:
                pass
        await inter.followup.send("✅ Заявка ушла рекрутёрам без проверки." if ok else "Не вышло: нет канала заявок или её уже отправили.",
                                  ephemeral=True)

    async def verify_watch(self, g, day, old):
        """Ждут подтверждения: проверку выключили — отправить, сутки — напомнить, 3 дня — «брошена»."""
        db = self.bot.db
        for a in db.all("SELECT * FROM applications WHERE guild_id=? AND status='verify'", g.id):
            v, key = self.verify_view(g, a), f"app:nudged:{a['id']}"
            checked = {"n", "skip"} & set(json.loads(a["sensor"] or "{}"))  # проверку прошёл, а карточка тогда не ушла
            if not v or checked or db.gget(g, sensor.MUST_KEY) != "1":
                await self.deliver(g, a["id"])
            elif a["created_at"] < old:
                db.q("UPDATE applications SET status='abandoned' WHERE id=?", a["id"])
                db.gdel(g, key)
            elif a["created_at"] < day and not db.gget(g, key):
                db.gset(g, key, 1)
                m = g.get_member(a["user_id"])
                if m:
                    try:
                        await m.send(f"📨 Заявка №{a['id']} в **{g.name}** ещё не отправлена. {MUST_TEXT}", view=v)
                    except discord.HTTPException:
                        pass

    async def ask_verify(self, g, app_id):
        """Рекрутёр просит кандидата подтвердить Discord — ЛС со ссылкой, не чаще раза в 12 часов."""
        db = self.bot.db
        a = db.one("SELECT * FROM applications WHERE id=? AND guild_id=?", app_id, g.id)
        if not a or a["status"] not in OPEN:
            return "Заявка уже закрыта."
        old = json.loads(a["sensor"] or "{}")
        if "n" in old:
            return "Уже подтвердил — итог в карточке заявки."
        if time.time() - old.get("asked", 0) < 12 * 3600:
            return "Уже просили недавно — подожди ответа."
        v, member = self.verify_view(g, a), g.get_member(a["user_id"])
        if not v:
            return "Не настроен вход через Discord на сайте бота — это делает владелец бота: `/бот сайт`."
        try:
            await member.send(f"По заявке №{app_id} в **{g.name}**. {VERIFY_TEXT}", view=v)
        except (discord.HTTPException, AttributeError):
            return "❌ Личка у человека закрыта или он вышел с сервера."
        db.q("UPDATE applications SET sensor=? WHERE id=?", json.dumps({"asked": int(time.time())}), app_id)
        return "✅ Попросил в личке. Подтвердит — итог сам появится в карточке заявки."

    async def redraw(self, g, app_id):
        """Обновить карточку открытой заявки (человек подтвердил Discord, сменился рекрутёр или статус)."""
        a, review = self.bot.db.one("SELECT * FROM applications WHERE id=? AND guild_id=?", app_id, g.id), self.bot.ch(g, "review")
        if a and review and a["message_id"] and a["status"] in OPEN:
            try:
                await review.get_partial_message(a["message_id"]).edit(embed=app_embed(self.bot, a, g.get_member(a["user_id"]), g))
            except discord.HTTPException:
                pass

    async def ai_review(self, guild, app_id, msg, user):
        bot = self.bot
        a = bot.db.one("SELECT * FROM applications WHERE id=?", app_id)
        system = bot.brand(guild, f"Ты помощник отдела кадров RP-семьи «{config.FAMILY}» (игра «Россия Онлайн», сервер "
                  f"{config.GAME_SERVER}). Оцени кандидата: анкету, тест по правилам и ответы на ситуационные "
                  "вопросы. Будь объективен и краток. Мат и сленг в ответах — не повод для отказа, а грубость, "
                  "желание обманывать, готовность нарушать правила или сливать информацию — повод.\n"
                  f"Правила семьи:\n{bot.rules_text(guild)}\n\n"
                  "«история_по_нашей_базе» — проверенные факты бота (прошлые заявки, отказы, уходы, совпадения Static). "
                  "Учитывай их; ничего сверх них о прошлом кандидата не придумывай.\n"
                  'Формат: {"answers":[{"score":0-10,"comment":"кратко"}], '
                  '"verdict":"принять"|"собеседование"|"отказать", "summary":"2-3 предложения", "red_flags":["..."]}')
        history, created = history_facts(bot.db, a), getattr(user, "created_at", None)
        if created and (now() - created).days < 30:
            history.append(f"аккаунту Discord всего {(now() - created).days} дн.")
        prompt = json.dumps({
            "история_по_нашей_базе": history,
            "анкета": {"ник": a["nick"], "static": a["static_id"], "возраст_и_стаж": a["age_exp"],
                       "почему_мы": a["reason"], "онлайн": a["online"]},
            "тест": f"{a['exam_score']}/{a['exam_total']}, попытка {a['exam_attempt']}",
            "ошибки_в_тесте": json.loads(a["exam_wrong"] or "[]"),
            "ситуационные_вопросы": json.loads(a["situational"] or "[]"),
        }, ensure_ascii=False)
        try:
            data = await bot.ai_for(guild).ask_json(system, prompt, max_tokens=700)
        except Exception as e:
            log.warning("ИИ-оценка заявки: %s", e)
            return
        if not isinstance(data, dict):
            return
        verdict = str(data.get("verdict", "собеседование")).lower()
        icon = {"принять": "🟢", "собеседование": "🟣", "отказать": "🔴"}.get(verdict, "⚪")
        text = f"{icon} **{verdict.capitalize()}** — {data.get('summary', '')}"
        scores = [str(x.get("score", "?")) for x in data.get("answers", []) if isinstance(x, dict)]
        if scores:
            text += f"\nОтветы: {' · '.join(s + '/10' for s in scores)}"
        flags = [str(f) for f in data.get("red_flags", []) if f]
        if flags:
            text += "\n⚠️ " + "; ".join(flags[:4])

        bot.db.q("UPDATE applications SET ai_review=? WHERE id=?", text[:1000], app_id)
        a = bot.db.one("SELECT * FROM applications WHERE id=?", app_id)
        try:
            await msg.edit(embed=app_embed(bot, a, user, guild))
        except discord.HTTPException:
            pass

    # ---------- решения отдела кадров ----------
    async def act(self, inter: discord.Interaction, action, app_id):
        bot, db = self.bot, self.bot.db
        if action != "probe" and not bot.has(inter.user, config.HR):  # «Пробить» — свой список доступа, проверяет sensor.show
            return await inter.response.send_message("⛔ Только отдел кадров.", ephemeral=True)
        a = db.one("SELECT * FROM applications WHERE id=?", app_id)
        if action == "manual":
            return await self.manual_button(inter, a)
        if action == "pass":
            return await self.pass_verify(inter, app_id)
        if action == "probe":
            if not a or a["guild_id"] != inter.guild.id:
                return await inter.response.send_message("Заявка не найдена.", ephemeral=True)
            return await sensor.show(inter, a["user_id"], a["nick"] or f"Заявка №{app_id}", a)
        if not a or a["status"] not in OPEN:
            return await inter.response.send_message("Заявка уже закрыта.", ephemeral=True)
        find = inter.guild.get_member
        member = find(a["user_id"])
        if action == "deny":
            return await inter.response.send_modal(DenyModal(self, app_id))
        if action == "take":
            other = find(a["reviewer_id"]) if a["reviewer_id"] and a["reviewer_id"] != inter.user.id else None
            if other:
                return await inter.response.send_message(
                    f"Заявку №{app_id} уже ведёт {other.mention}{' — идёт собеседование' if a['status'] == 'interview' else ''}. Забрать себе?",
                    view=TakeConfirm(self, app_id, other.id), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            self.take(inter.user, app_id)
        elif action == "interview":
            db.q("UPDATE applications SET status='interview', reviewer_id=? WHERE id=?", inter.user.id, app_id)
            self.stat(inter.guild, app_id, inter.user.id, "called")  # обзвон засчитает перенос в комнату собеседования
        elif action == "accept":
            if not member:
                return await inter.response.send_message("Игрок уже покинул сервер.", ephemeral=True)
            bl = bot.blacklist_find(inter.guild, discord_id=member.id, static=a["static_id"], nick=a["nick"])
            if bl:  # внесли уже после подачи заявки
                text = f"⛔ {member.display_name} в чёрном списке (№{bl['id']}: {bl['reason']}). "
                if bot.has(inter.user, config.LEAD):
                    await inter.response.send_message(text + "Точно принять?", ephemeral=True,
                                                      view=BlacklistConfirm(self, app_id, inter.message))
                else:
                    await inter.response.send_message(text + "Принять может только руководство — или сначала уберите из ЧС.",
                                                      ephemeral=True)
                try:  # на карточке могло остаться старое «чисто»
                    if inter.message is not None:
                        await inter.message.edit(embed=app_embed(bot, a, member, inter.guild))
                except discord.HTTPException as e:
                    log.info("Заявка №%s: карточка не обновлена — %s", app_id, e)
                return
            return await self.finish_accept(inter, a, member)
        a = db.one("SELECT * FROM applications WHERE id=?", app_id)
        try:  # сначала ответить на нажатие (у Discord на это 3 секунды), ЛС — потом
            await inter.response.edit_message(embed=app_embed(bot, a, member, inter.guild),
                                              view=app_view(app_id, probe=bool(bot.feature(inter.guild, sensor.FEATURE))))
        except discord.NotFound:
            pass  # кнопку нажали со старого сообщения — взаимодействие уже протухло
        if action == "interview" and member:
            waiting = bot.ch(inter.guild, "waiting")
            await safe_dm(member, f"🎤 Тебя вызывают на собеседование в семью **{config.FAMILY}**!\n"
                                  f"Зайди в голосовой канал **{waiting.name if waiting else 'Ожидание собеседования'}**"
                                  f" — тебя заберёт {inter.user.display_name}.")
        self.refresh_panel(inter.guild)
        self.next_interview(inter.guild)

    def take(self, by, app_id):
        """Закрепить открытую заявку за рекрутёром; вызванного на собеседование назад в «на рассмотрении» не возвращаем. → вышло ли."""
        return bool(self.bot.db.q("UPDATE applications SET status=CASE status WHEN 'interview' THEN status ELSE 'taken' END, reviewer_id=? "
                                  "WHERE id=? AND status IN ('new','taken','interview')", by.id, app_id).rowcount)

    async def take_over(self, inter, app_id, was):
        """«Забрать себе» чужую заявку (was — кто её вёл, когда спрашивали)."""
        g = inter.guild
        a = self.bot.db.one("SELECT * FROM applications WHERE id=? AND guild_id=?", app_id, g.id)
        if not a or not self.bot.has(inter.user, config.HR) or a["reviewer_id"] != was or not self.take(inter.user, app_id):
            return await inter.response.edit_message(content="Заявка уже закрыта или её ведёт другой человек — посмотри карточку.", view=None)
        await inter.response.edit_message(content=f"✅ Заявка №{app_id} теперь твоя.", view=None)
        await self.redraw(g, app_id)
        self.refresh_panel(g)
        self.next_interview(g)

    async def accept_listed(self, inter, app_id, card):
        """Второе подтверждение: принять человека из чёрного списка (только руководство)."""
        bot, g = self.bot, inter.guild
        a = bot.db.one("SELECT * FROM applications WHERE id=? AND guild_id=?", app_id, g.id)
        member = g.get_member(a["user_id"]) if a else None
        if not bot.has(inter.user, config.LEAD) or not member or a["status"] not in OPEN:
            return await inter.response.edit_message(content="Заявка уже закрыта, человек ушёл или нет прав.", view=None)
        if await self.finish_accept(inter, a, member, card):
            await bot.log(g, f"⚠️ {member.mention} принят, хотя он в чёрном списке — решение {inter.user.mention} "
                             f"(заявка №{app_id})", "hrlog", 0xFB8C00)

    async def finish_accept(self, inter, a, member, card=None):
        """Принять по карточке заявки (card — её сообщение, если нажали не на ней самой). → True, если принят."""
        bot, db, app_id = self.bot, self.bot.db, a["id"]
        # статус — ДО первого await: второй рекрутёр, нажавший одновременно, увидит «закрыта»
        db.q("UPDATE applications SET status='accepted', reviewer_id=?, decided_at=? WHERE id=?",
             inter.user.id, now_iso(), app_id)
        try:
            if card is None:
                await inter.response.defer()
            else:
                await inter.response.edit_message(content=f"Принимаю {member.display_name}…", view=None)
        except discord.HTTPException as e:  # опоздали с ответом на нажатие — заявка уже наша, принимаем до конца
            log.info("Заявка №%s: Discord не принял ответ на нажатие — %s", app_id, e)
        if why := await self.accept(inter.guild, inter.user, a, member):
            db.q("UPDATE applications SET status=?, reviewer_id=?, decided_at=? WHERE id=?",
                 a["status"], a["reviewer_id"], a["decided_at"], app_id)  # не приняли — заявка снова открыта
            if not await safe_followup(inter, why):  # нажатие протухло — причину всё равно должны увидеть
                await bot.log(inter.guild, f"{why} (заявка №{app_id}, {inter.user.mention})", "hrlog", config.RED)
            return False
        self.stat(inter.guild, app_id, inter.user.id, "accepted")
        a = db.one("SELECT * FROM applications WHERE id=?", app_id)
        ways = [card.edit] if card is not None else [inter.edit_original_response, getattr(inter.message, "edit", None)]
        for close in filter(None, ways):  # нажатие протухло — правим само сообщение карточки
            try:
                await close(embed=app_embed(bot, a, member, inter.guild), view=app_view(app_id, True))
                break
            except discord.HTTPException as e:
                log.info("Заявка №%s: карточка не закрылась — %s", app_id, e)
        self.to_archive(inter.guild, app_id)
        return True

    async def accept(self, g, by, a, member, trace=None):
        """Роль новичка, ник, поздравления. → None или почему не принят (тогда ничего не сделано). trace["nick"] — ник не встал, почему."""
        bot = self.bot
        # у семьи нет ранга «Новичок» (сайт → «Роли»: не нужен) — принимаем сразу в члены семьи
        rank = "member" if layout.role_off(bot.db, g, "newbie") else "newbie"
        try:
            await bot.set_rank(member, rank, by, reason=f"Заявка №{a['id']}", silent=True)
        except (RoleError, discord.HTTPException) as e:
            log.warning("Заявка №%s: роль «%s» не выдана — %s", a["id"], rank, e)
            return f"❌ {member.display_name} не принят — роль {'члена семьи' if rank == 'member' else 'новичка'} не выдалась: {role_why(e)}. Исправь и прими ещё раз."
        nick = await self.put_nick(g, a, member, trace)
        await safe_dm(member, (bot.db.gget(g, "rt:accept") or "").strip() or ACCEPT_DM)
        manual = " **вручную, минуя экзамен**" if a["manual"] else ""
        await bot.log(g, f"✅ {member.mention} принят в семью{manual} (заявка №{a['id']}) — {by.mention}", "hrlog",
                      config.GREEN)
        bot.emit(g, "accepted", member=member, by=by, nick=a["nick"], app_id=a["id"])
        self.refresh_panel(g)
        # поздравление в чате — последним и отдельно: не вышло нарисовать или написать — человек всё равно принят
        bot.spawn(self.welcome(g, by, member, card_name(bot.family(g), a["nick"] or nick, None, member.display_name)), name="app-welcome")

    async def put_nick(self, g, a, member, trace=None):
        """Ник принятого: имя и Static из заявки, фамилия семьи (hr:surname), вид — по шаблону. → новый ник или None.
        Не вышло — приём идёт дальше, а в кадровом журнале строка, что поменять вручную. Ник в самой заявке не меняем."""
        nick, why = self.new_nick(g, a["nick"], a["static_id"], member)
        if why:
            why = f"✏️ {member.mention}: фамилию семьи в ник не поставил — {why}. Поменяйте вручную."
        if nick:
            try:
                await member.edit(nick=nick)
            except discord.HTTPException as e:
                log.info("Заявка №%s: ник не поставил — %s", a["id"], e)
                why = (f"✏️ {member.mention}: ник поставить не смог — роль бота ниже или нет права «Управлять никами». "
                       f"Поменяйте вручную на `{nick}`.")
                nick = None
                if trace is not None:
                    trace["nick"] = why.removeprefix("✏️ ")
        if why:
            await self.bot.log(g, why, "hrlog", 0xFB8C00)
        return nick

    async def welcome(self, g, by, member, name):
        """Карточка «Новый член семьи» в общий чат; картинка не вышла — поздравляем словами."""
        bot, chat, kw = self.bot, self.bot.ch(g, "chat"), {}
        if not chat:
            return
        try:
            avatar = await member.display_avatar.replace(size=256, static_format="png").read()
        except (discord.DiscordException, OSError, asyncio.TimeoutError):
            avatar = None
        try:
            bgsrc = uploads.card_bg(bot.db, g.id)  # свой фон с сайта; чужим семьям — без Ульяновых
            card = await asyncio.to_thread(images.welcome_card, avatar, "Новый член семьи", name,
                                           f"Добро пожаловать в семью {bot.family(g)['gen']}!", bgsrc)
            kw["file"] = discord.File(card, filename="new_member.png")
        except Exception:  # noqa: BLE001 — рисование не должно лишать человека поздравления
            log.exception("Карточка нового члена семьи")
        try:
            await chat.send(content=f"🎉 Встречайте нового члена семьи — {member.mention}! Принял: {by.mention}", **kw)
        except discord.HTTPException as e:
            log.warning("Новый член семьи: в общий чат не написал — %s", str(e)[:150])

    # ---------- архив: в «заявках» — только актуальные ----------
    ARCHIVE_DELAY = 20  # сек: нажавший успевает увидеть итог на карточке

    def to_archive(self, g, app_id, delay=None):
        self.bot.spawn(self.archive(g, app_id, self.ARCHIVE_DELAY if delay is None else delay), name="app-archive")

    async def archive(self, g, app_id, delay=0):
        """Решённая заявка: карточку — копией в архив (или кадровый журнал), из канала заявок — убрать."""
        if delay:
            await asyncio.sleep(delay)
        bot, db = self.bot, self.bot.db
        a = db.one("SELECT * FROM applications WHERE id=? AND guild_id=?", app_id, g.id)
        review = bot.ch(g, "review")
        if not a or a["status"] in OPEN or a["archived"] or not a["message_id"] or not review:
            return False
        dest = bot.ch(g, "app_archive") or bot.ch(g, "hrlog")
        if not dest or dest.id == review.id:
            return False
        member = g.get_member(a["user_id"])
        try:
            new = await dest.send(embed=app_embed(bot, a, member, g), allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            return False
        db.q("UPDATE applications SET archived=1, message_id=? WHERE id=?", new.id, app_id)
        try:
            await review.get_partial_message(a["message_id"]).delete()
        except discord.HTTPException:
            pass
        return True

    async def archive_old(self, g):
        """Один раз на старте: перенести уже решённые карточки, которые остались в канале заявок."""
        rows = self.bot.db.all("SELECT id FROM applications WHERE guild_id=? AND archived=0 AND message_id IS NOT NULL "
                               "AND status IN ('accepted','denied') ORDER BY id LIMIT 200", g.id)
        n = 0
        for r in rows:
            n += bool(await self.archive(g, r["id"]))
            await asyncio.sleep(1)
        return n

    def stat(self, g, app_id, reviewer_id, outcome):
        """Решение по заявке → статистика рекрутёров (cogs/recruit.py)."""
        rec = self.bot.get_cog("Recruit")
        if rec:
            rec.record(g, app_id, reviewer_id, outcome)

    def next_interview(self, g):
        """Кандидат мог уже сидеть в ожидании — пересмотреть очередь на собеседование."""
        iv = self.bot.get_cog("Interviews")
        if iv:
            iv.next_soon(g)

    def refresh_panel(self, g):
        """Счётчики заявок на закреплённой панели канала заявок."""
        hub = self.bot.get_cog("Hub")
        if hub:
            self.bot.spawn(hub.refresh_channel(g, "review"))

    # ---------- ручной приём (минуя экзамен) ----------
    def to_accept(self, g, member, nick=None, static=None):
        """Чем закончится ручной приём с такими данными: (незакрытая заявка или None, ник, static) — названные, а нет их — из заявки."""
        static = "".join(ch for ch in str(static or "") if ch.isdigit())[:10] or None
        nick = str(nick or "").strip()[:32] or None
        # незакрытую заявку (в т.ч. «тест не сдан») закрываем приёмом, иначе заводим новую запись
        a = self.bot.db.one("SELECT * FROM applications WHERE guild_id=? AND user_id=? AND status IN "
                            "('exam','exam_failed','verify','new','taken','interview') ORDER BY id DESC LIMIT 1", g.id, member.id)
        return a, nick, static

    def new_nick(self, g, nick, static, member):
        """(ник, который встанет при приёме, или None — останется как есть; что не вышло словами или "")."""
        from cogs.nickcheck import family_nick
        try:
            nick, why = family_nick(self.bot, g, nick, static, member.display_name)
        except Exception:  # noqa: BLE001 — в анкете и нике может быть что угодно
            log.exception("Приём: ник не собрался")
            return None, "ник не собрался, ошибка уже у разработчика"
        return nick if nick and nick != member.display_name else None, why

    async def manual_accept(self, g, by, member, nick=None, static=None):
        """Принять в семью по решению руководства: без экзамена и собеседования. Возвращает (ok, текст)."""
        bot, db = self.bot, self.bot.db
        if member.bot:
            return False, "Ботов в семью не принимаем."
        if bot.in_family(member):
            return False, f"{member.display_name} уже в семье."
        just = (now() - dt.timedelta(minutes=2)).isoformat()
        if db.one("SELECT 1 FROM applications WHERE guild_id=? AND user_id=? AND status='accepted' AND decided_at>?", g.id, member.id, just):
            return False, f"{member.display_name}: его уже принимают прямо сейчас."  # два нажатия — одна заявка и одна оплата
        a, nick, static = self.to_accept(g, member, nick, static)
        bl = bot.blacklist_find(g, discord_id=member.id, static=static, nick=nick) or \
            (a and bot.blacklist_find(g, static=a["static_id"], nick=a["nick"]))  # Static и ник могли назвать только в заявке
        if bl:
            return False, (f"⛔ {member.display_name} в чёрном списке (№{bl['id']}: {bl['reason']}). "
                           "Сначала убери из ЧС.")
        if bot.feature(g, "hr:exam") and not bot.has(by, config.EXAM_SKIP) and not self.exam_passed(g, member.id) and \
                not (a and col(a, "exam_skipped")):  # пропускать тест рекрутёрам нельзя — и в обход, ручным приёмом, тоже
            return False, (f"⛔ {member.display_name} не сдавал тест. Принять без теста могут совет семьи, начальник отдела кадров и старший "
                           "состав — попроси их, или пусть он сдаст тест.")
        if a:
            db.q("UPDATE applications SET status='accepted', manual=1, reviewer_id=?, decided_at=?, "
                 "nick=COALESCE(?, nick), static_id=COALESCE(?, static_id) WHERE id=?",
                 by.id, now_iso(), nick, static, a["id"])
            app_id = a["id"]
        else:
            app_id = db.q("INSERT INTO applications(guild_id,user_id,nick,static_id,status,manual,reviewer_id,"
                          "created_at,decided_at) VALUES(?,?,?,?,'accepted',1,?,?,?)", g.id, member.id, nick, static,
                          by.id, now_iso(), now_iso()).lastrowid
        old, a = a, db.one("SELECT * FROM applications WHERE id=?", app_id)
        trace: dict = {}
        if why := await self.accept(g, by, a, member, trace):
            if old:  # вернуть заявку, какой была
                db.q("UPDATE applications SET status=?, manual=?, reviewer_id=?, decided_at=?, nick=?, static_id=? WHERE id=?",
                     old["status"], old["manual"], old["reviewer_id"], old["decided_at"], old["nick"], old["static_id"], app_id)
            else:
                db.q("DELETE FROM applications WHERE id=?", app_id)
            return False, why
        self.stat(g, app_id, by.id, "accepted")
        review = bot.ch(g, "review")
        if a["message_id"] and review:  # карточка в канале заявок — закрыть кнопки
            try:
                await review.get_partial_message(a["message_id"]).edit(embed=app_embed(bot, a, member, g),
                                                                       view=app_view(app_id, True))
            except discord.HTTPException:
                pass
            self.to_archive(g, app_id)
        note = "" if self.exam_passed(g, member.id) or not bot.feature(g, "hr:exam") else \
            " Экзамен не сдавал — пусть досдаст за испытательный срок: `/экзамен сдать`."
        return True, f"✅ {member.display_name} принят в семью вручную (заявка №{app_id}).{note}" + (f"\n⚠️ {trace['nick']}" if trace.get("nick") else "")

    def exam_passed(self, g, user_id):
        return bool(self.bot.db.one("SELECT 1 FROM exam_attempts WHERE guild_id=? AND user_id=? AND passed=1 AND "
                                    "training=0 LIMIT 1", getattr(g, "id", g), user_id))

    async def manual_button(self, inter, a):
        if not self.bot.has(inter.user, config.HR):
            return await inter.response.send_message("⛔ Только отдел кадров и руководство.", ephemeral=True)
        member = inter.guild.get_member(a["user_id"]) if a else None
        if not member:
            return await inter.response.send_message("Игрок уже покинул сервер.", ephemeral=True)
        await inter.response.defer(ephemeral=True)
        ok, text = await self.manual_accept(inter.guild, inter.user, member)
        if ok:
            try:
                await inter.message.edit(view=None)
            except discord.HTTPException:
                pass
        await inter.followup.send(text, ephemeral=True)

    async def deny(self, inter: discord.Interaction, app_id, reason):
        bot, db = self.bot, self.bot.db
        cur = db.one("SELECT status FROM applications WHERE id=?", app_id)
        if not cur or cur["status"] not in OPEN:  # пока писали причину, заявку уже принял/отклонил другой
            return await inter.response.send_message("Заявка уже закрыта.", ephemeral=True)
        try:  # ЛС и журнал дольше 3 с — сначала отвечаем Discord, иначе 10062 Unknown interaction
            await inter.response.defer()
        except discord.HTTPException:
            pass
        if not db.q("UPDATE applications SET status='denied', reviewer_id=?, deny_reason=?, decided_at=? WHERE id=? AND status IN "
                    "('new','taken','interview')", inter.user.id, reason, now_iso(), app_id).rowcount:
            return await safe_followup(inter, "Заявка уже закрыта.")  # решил другой, пока Discord принимал наш ответ
        self.stat(inter.guild, app_id, inter.user.id, "denied")
        a = db.one("SELECT * FROM applications WHERE id=?", app_id)
        member = inter.guild.get_member(a["user_id"])
        if member:
            await safe_dm(member, f"😔 Твоя заявка в семью **{config.FAMILY}** отклонена.\nПричина: {reason}\n"
                                  "Подать новую можно через 24 часа.")
        self.refresh_panel(inter.guild)
        await bot.log(inter.guild, f"❌ Заявка №{app_id} (<@{a['user_id']}>) отклонена — {inter.user.mention}: {reason}",
                      "hrlog", config.RED)
        try:
            if inter.message:
                await inter.message.edit(embed=app_embed(bot, a, member, inter.guild), view=app_view(app_id, True))
            else:
                await inter.edit_original_response(embed=app_embed(bot, a, member, inter.guild),
                                                   view=app_view(app_id, True))
        except discord.HTTPException:
            pass
        self.to_archive(inter.guild, app_id)

    # ---------- команды ----------
    @app_commands.default_permissions(move_members=True)
    @app_commands.command(name="заявки", description="Открытые заявки и статистика набора")
    @staff_only(config.HR)
    async def apps_cmd(self, inter: discord.Interaction):
        db = self.bot.db
        gid = inter.guild.id
        rows = db.all(f"SELECT * FROM applications WHERE guild_id=? AND status IN {OPEN} ORDER BY id", gid)
        week = (now() - dt.timedelta(days=7)).isoformat()
        acc = db.one("SELECT COUNT(*) n FROM applications WHERE guild_id=? AND status='accepted' AND created_at>?",
                     gid, week)["n"]
        den = db.one("SELECT COUNT(*) n FROM applications WHERE guild_id=? AND status='denied' AND created_at>?",
                     gid, week)["n"]
        att = db.one("SELECT COUNT(*) n, SUM(passed) p FROM exam_attempts WHERE guild_id=? AND training=0 AND "
                     "created_at>?", gid, week)
        top = db.all("""SELECT reviewer_id, COUNT(*) n FROM applications WHERE guild_id=? AND
                        status IN ('accepted','denied') AND created_at>? AND reviewer_id IS NOT NULL
                        GROUP BY reviewer_id ORDER BY n DESC LIMIT 5""", gid, week)
        e = self.bot.embed("📥 Набор в семью", None, config.COLOR, inter.guild)
        e.add_field(name=f"Открытые ({len(rows)})",
                    value="\n".join(f"№{r['id']} <@{r['user_id']}> — {STATUS[r['status']][0]}"
                                    for r in rows)[:1024] or "Нет", inline=False)
        e.add_field(name="За неделю", value=f"✅ принято: {acc}\n❌ отклонено: {den}\n🧠 тестов: {att['n']} "
                                            f"(сдали {att['p'] or 0})", inline=True)
        e.add_field(name="Лучшие рекрутеры", value="\n".join(f"<@{r['reviewer_id']}> — {r['n']}" for r in top) or "—",
                    inline=True)
        await inter.response.send_message(embed=e, ephemeral=True)

    @app_commands.command(name="принять", description="Принять в семью вручную — без экзамена и собеседования")
    @app_commands.rename(member="участник", nick="ник", static="static_id")
    @app_commands.describe(nick="Ник в игре (Имя_Фамилия) — необязательно", static="Static ID — необязательно")
    @app_commands.default_permissions(move_members=True)
    @staff_only(config.HR)
    async def manual_cmd(self, inter: discord.Interaction, member: discord.Member, nick: str = None,
                         static: str = None):
        await inter.response.defer(ephemeral=True)
        ok, text = await self.manual_accept(inter.guild, inter.user, member, nick, static)
        await inter.followup.send(text, ephemeral=True)

    @exam.command(name="сдать", description="Сдать экзамен по правилам (для новичков, принятых без экзамена)")
    async def exam_pass(self, inter: discord.Interaction):
        bot, db, u, g = self.bot, self.bot.db, inter.user, inter.guild
        newbie = bot.role(g, "newbie")
        if not newbie or newbie not in u.roles:
            return await inter.response.send_message(
                "Сдавать экзамен здесь — для новичков на испытательном сроке. Чтобы вступить — подай заявку.",
                ephemeral=True)
        if self.exam_passed(g, u.id):
            return await inter.response.send_message("✅ Экзамен у тебя уже сдан.", ephemeral=True)
        if s := self.running(inter):  # второй экзамен рядом с первым — способ подсмотреть верные ответы
            return await inter.response.send_message(embed=self.question_embed(s, g), view=QuestionView(self, s), ephemeral=True)
        last_fail = db.one("SELECT created_at FROM exam_attempts WHERE guild_id=? AND user_id=? AND passed=0 AND "
                           "training=0 ORDER BY id DESC LIMIT 1", g.id, u.id)
        if last_fail:
            left = parse_dt(last_fail["created_at"]) + dt.timedelta(minutes=self.conf(g)["retry"]) - now()
            if left.total_seconds() > 0:
                return await inter.response.send_message(
                    f"📕 Повторить можно через **{int(left.total_seconds() // 60) + 1} мин**.", ephemeral=True)
        conf = self.conf(g)
        qs = pick_questions(db, g.id, conf["n"])
        if not qs:
            return await inter.response.send_message("Вопросов экзамена пока нет.", ephemeral=True)
        attempt = db.one("SELECT COUNT(*) n FROM exam_attempts WHERE guild_id=? AND user_id=? AND training=0",
                         g.id, u.id)["n"] + 1
        s = ExamSession(u.id, None, qs, attempt, conf=conf)
        self.sessions[(inter.guild.id if inter.guild else 0, u.id)] = s
        await inter.response.send_message(embed=self.question_embed(s, g), view=QuestionView(self, s), ephemeral=True)

    @exam.command(name="тренировка", description="Пройти пробный тест по правилам (ни на что не влияет)")
    async def exam_train(self, inter: discord.Interaction):
        await self.training(inter)

    async def training(self, inter):
        """Пробный тест: кнопка под заявкой — кандидатам (команда им не видна), `/экзамен тренировка` — семье."""
        s = self.sessions.get((inter.guild.id, inter.user.id))
        if s and not s.expired and not s.training:  # в тренировке видны верные ответы
            return await inter.response.send_message("У тебя идёт настоящий тест — сначала закончи его: «📨 Подать заявку».", ephemeral=True)
        conf = self.conf(inter.guild)
        qs = pick_questions(self.bot.db, inter.guild.id, conf["n"])
        if not qs:
            return await inter.response.send_message("Вопросов пока нет.", ephemeral=True)
        s = ExamSession(inter.user.id, None, qs, 0, training=True, conf=conf)
        await inter.response.send_message(embed=self.question_embed(s, inter.guild), view=QuestionView(self, s),
                                          ephemeral=True)

    @exam.command(name="вопросы", description="Список вопросов экзамена")
    @staff_only(config.LEAD + ["hr_head"])
    async def exam_list(self, inter: discord.Interaction):
        db = self.bot.db
        gid = inter.guild.id
        seed_questions(db, gid)
        stats = db.all("SELECT topic, source, COUNT(*) n FROM exam_questions WHERE guild_id=? AND enabled=1 "
                       "GROUP BY topic, source", gid)
        rows = db.all("SELECT id, topic, question FROM exam_questions WHERE guild_id=? AND enabled=1 "
                      "ORDER BY id DESC LIMIT 25", gid)
        txt = "\n".join(f"`{r['id']}` [{r['topic']}] {r['question'][:80]}" for r in rows)
        st = ", ".join(f"{r['topic']}/{r['source'].split(':')[0]}: {r['n']}" for r in stats)
        await inter.response.send_message(embed=self.bot.embed("🧠 Вопросы экзамена", f"**Всего:** {st}\n\n{txt}"[:4000],
                                                               config.COLOR, inter.guild), ephemeral=True)

    @exam.command(name="добавить", description="Добавить свой вопрос в экзамен")
    @app_commands.rename(topic="тема")
    @app_commands.choices(topic=[app_commands.Choice(name=n, value=n) for n in ("семья", "проект", "законы")])
    @staff_only(config.LEAD + ["hr_head"])
    async def exam_add(self, inter: discord.Interaction, topic: app_commands.Choice[str]):
        await inter.response.send_modal(AddQuestionModal(topic.value))

    @exam.command(name="удалить", description="Убрать вопрос из экзамена")
    @app_commands.rename(qid="номер")
    @staff_only(config.LEAD + ["hr_head"])
    async def exam_del(self, inter: discord.Interaction, qid: int):
        self.bot.db.q("UPDATE exam_questions SET enabled=0 WHERE guild_id=? AND id=?", inter.guild.id, qid)
        await inter.response.send_message(f"🗑 Вопрос №{qid} убран.", ephemeral=True)

    @exam.command(name="сгенерировать", description="ИИ составит новые вопросы по базе знаний (законы/правила)")
    @app_commands.rename(cat="раздел", count="количество")
    @app_commands.choices(cat=[app_commands.Choice(name=v, value=k) for k, v in config.KB_CATEGORIES.items()
                               if k != "other"])
    @staff_only(config.LEAD)
    async def exam_gen(self, inter: discord.Interaction, cat: app_commands.Choice[str],
                       count: app_commands.Range[int, 3, 15] = 8):
        bot = self.bot
        ai = bot.ai_for(inter.guild)
        if not ai.on:
            return await inter.response.send_message("ИИ не подключён — бесплатный ключ: `/ии ключ`.", ephemeral=True)
        await inter.response.defer(ephemeral=True, thinking=True)
        gid = inter.guild_id or 0
        await bot.kb.prepare(gid)
        text = bot.kb.sample(gid, [cat.value], max_chars=22000)
        if len(text) < 300:
            return await inter.followup.send("В этом разделе базы знаний пока пусто. Добавь документы: "
                                             "`/база ссылка` или `/база правила-проекта`.", ephemeral=True)
        system = ("Ты составляешь экзамен для вступления в RP-семью на проекте «Россия Онлайн». По тексту ниже составь "
                  f"{count} вопросов с 4 вариантами ответа, ровно один верный. Вопросы однозначные, проверяют знание "
                  "правил, на русском; вопрос до 200 символов, варианты до 90. Не выдумывай того, чего нет в тексте. "
                  'Формат: [{"q":"...","options":["верный","неверный","неверный","неверный"]}] — верный всегда первый.')
        try:
            data = await ai.ask_json(system, text, max_tokens=3000)
        except Exception as e:
            return await inter.followup.send(f"❌ ИИ не ответил: {e}", ephemeral=True)
        added = []
        for q in data if isinstance(data, list) else []:
            opts = q.get("options") if isinstance(q, dict) else None
            if (not isinstance(opts, list) or len(opts) != 4 or len(set(map(str, opts))) != 4
                    or not str(q.get("q", "")).strip()):
                continue
            cur = bot.db.q("INSERT INTO exam_questions(guild_id, question, options, answer, topic, source, created_at) "
                           "VALUES(?,?,?,?,?,?,?)", inter.guild.id, str(q["q"])[:300],
                           json.dumps([str(o)[:90] for o in opts], ensure_ascii=False), 0,
                           TOPIC_BY_CAT.get(cat.value, "проект"), "ai", now_iso())
            added.append(f"`{cur.lastrowid}` {str(q['q'])[:90]}")
        await inter.followup.send(embed=bot.embed(f"🤖 Добавлено вопросов: {len(added)}",
                                                  ("\n".join(added) or "ИИ вернул неподходящий формат, попробуй ещё раз.")
                                                  + "\n\nНеудачный вопрос можно убрать: `/экзамен удалить номер`",
                                                  config.GREEN, inter.guild), ephemeral=True)


async def setup(bot):
    bot.add_view(ApplyPanel())
    bot.add_dynamic_items(AppAction, Step3Button)
    await bot.add_cog(Applications(bot))
