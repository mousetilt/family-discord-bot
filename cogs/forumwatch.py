# -*- coding: utf-8 -*-
"""Форум-монитор: жалобы, иски и обращения против семьи на форуме «Россия Онлайн». Модуль «forum» (по умолчанию выкл).
• Аккаунт форума семьи (/форум вход, модалка) — бот входит им и ТОЛЬКО читает. Пароль — секрет семьи: не
  показывается, не логируется, вырезается из копий базы. Неверный пароль/двухфакторка → стоп и сообщение в бот-команды.
• Раз в N минут (/форум интервал, по умолч. 12): 1-я страница каждого раздела (core.forum.SECTIONS), новые/обновлённые
  темы — читаем (не больше MAX_READS за цикл, паузы 2 с, одна сессия). Кэш тем — forum_threads(thread_id, last_ts).
• Фамилия семьи во всех формах + Глава по имени/статику/должности (core.forum.analyze), роль — ИИ (ask_json),
  без ИИ — эвристика. Ответчик/обвиняемый → карточка в «⚖・суды-и-жалобы» + пинг; остальное — тихий лог (forum_cases).
• Дело: новые ответы — ветка под карточкой, переезд в «рассмотренные/отклонённые» или замок — статус в карточке.
• Без повторов: forum_cases.notified_status — статусы, о которых уже сказали; result_post — id поста, из которого уже
  взят итог (ИИ разбирает решение один раз на пост). Новое дело — одна карточка, новые ответы — одно короткое
  сообщение в ветке, новый статус/решение — один раз. Ничего не изменилось — молчим."""
import asyncio
import json
import logging
import re
import time

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from core import config, projects
from core.botcore import guarded
from core.family import set_module
from core.forum import (BASE, HEAD_TITLES, KIND_ICON, LAW_SECTIONS, ROLE_RANK, SECTIONS, STATUS, ForumClient,
                        LoginError, analyze, case_number, beside, find_person, named_near, norm, same_name, status_from,
                        surname_rx, surname_stem, thread_id, thread_url, titles_rx)
from core.kb import FetchBlocked, LoginRequired, NoAccess, SiteError
from core.secret import PREFIX, decrypt, encrypt
from core.legal import SECTION_TEMPLATE, diff_line

log = logging.getLogger("family-bot.forumwatch")
MANAGERS = ["leader", "deputy"]
MAX_READS = 30          # тем за цикл (остальное — в следующий)
FIRST_DAYS = 30         # при первом проходе старше этого не читаем
CASE_POLL_H = 6         # активное дело, которое не видно в списках, проверяем напрямую раз в столько часов
DEFAULT_INTERVAL = 12
NET = (aiohttp.ClientError, asyncio.TimeoutError, OSError)  # связь с форумом, а не сама тема
READ_TRIES = 3          # тема не разбирается — после стольких попыток больше не берём
NET_TRIES = 20          # то же, если не отвечает сервер: перебой в пару часов тему не теряет
NET_ROW = 3             # столько тем подряд не открылось — форум лежит, цикл прекращаем
TRUST_SEC = 24 * 3600   # проверка старше — «чисто» по ней не говорим
MANUAL = "Заведено вручную"  # начало текста дела, которое завёл человек, а не монитор
COLORS = {"pending": 0xF9A825, "reviewed": 0x43A047, "rejected": 0x616161, "closed": 0x455A64}
ROLE_RU = {"defendant": "ответчик / обвиняемый", "plaintiff": "заявитель", "witness": "свидетель", "mention": "упоминание"}
WANT_RU = {"open": "не рассмотренные", "reviewed": "рассмотренные / отклонённые / закрытые", "all": ""}
OTHER_RU = {"open": "Рассмотренных и закрытых — {n} (спроси «чем кончилось»).",
            "reviewed": "Ещё на рассмотрении — {n}.", "all": ""}

SCHEMA = """
CREATE TABLE IF NOT EXISTS forum_threads(
    guild_id INTEGER NOT NULL, thread_id INTEGER NOT NULL, forum_id INTEGER, title TEXT, author TEXT,
    last_ts INTEGER DEFAULT 0, seen_ts INTEGER DEFAULT 0, harvested INTEGER DEFAULT 0,
    tries INTEGER DEFAULT 0,
    PRIMARY KEY(guild_id, thread_id));
CREATE TABLE IF NOT EXISTS forum_cases(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, thread_id INTEGER NOT NULL, forum_id INTEGER,
    title TEXT, url TEXT, kind TEXT, role TEXT, defendant TEXT, member_id INTEGER, head INTEGER DEFAULT 0,
    applicant TEXT, summary TEXT, case_no TEXT, status TEXT DEFAULT 'pending', body TEXT, decision TEXT,
    channel_id INTEGER, message_id INTEGER, dthread_id INTEGER, last_post_ts INTEGER DEFAULT 0,
    checked_ts INTEGER DEFAULT 0, created_ts INTEGER, updated_ts INTEGER, notified_status TEXT, result TEXT,
    result_post INTEGER DEFAULT 0, outcome TEXT, verdict TEXT, verdict_for TEXT, unsent TEXT, UNIQUE(guild_id, thread_id));
CREATE INDEX IF NOT EXISTS ix_forum_cases_g ON forum_cases(guild_id, role, status);
CREATE TABLE IF NOT EXISTS forum_people(
    guild_id INTEGER NOT NULL, name TEXT NOT NULL, static_id TEXT, user_id INTEGER, head INTEGER DEFAULT 0,
    PRIMARY KEY(guild_id, name));
"""

# известные дела семьи Ульяновых на момент запуска (домашний сервер, один раз)
KNOWN_PEOPLE = [("Юлиан Ульянов", "104589", 1), ("Ваня Ульянов", "64524", 0), ("Феликс Ульянов", None, 0)]
KNOWN_CASES = [
    {"thread_id": 47492, "forum_id": 1491, "kind": "иск", "case_no": "58", "status": "reviewed",
     "title": "Иск №58 в Верховный суд", "defendant": "Ваня Ульянов (64524), заместитель начальника ФСО",
     "applicant": "Иса Мавроди", "summary": "Иск Исы Мавроди против Вани Ульянова в Верховный суд"},
    {"thread_id": 47339, "forum_id": 1497, "kind": "иск", "case_no": "99", "status": "reviewed",
     "title": "Иск №99 в Районный суд", "defendant": "Ваня Ульянов (64524), заместитель начальника ФСО",
     "applicant": "Иса Мавроди", "summary": "Иск Исы Мавроди против Вани Ульянова в Районный суд"},
    {"thread_id": 47770, "forum_id": 1487, "kind": "прокуратура", "case_no": "220", "status": "reviewed",
     "title": "Обращение в Генпрокуратуру №220", "defendant": "Феликс Ульянов", "applicant": "Леонид Вишневский",
     "summary": "Незаконная выдача 5 звёзд розыска"},
    {"thread_id": 46522, "forum_id": None, "kind": "жалоба", "case_no": "", "status": "pending", "head": 1,
     "title": "Жалоба на лидера правительства", "defendant": "Лидер Правительства (Глава семьи)", "applicant": "",
     "summary": "Прокуратура ведёт расследование, материалы готовят к передаче в суд"},
]

CLASSIFY = (
    "Ты разбираешь темы форума RP-проекта «Россия Онлайн»: жалобы, иски в суд, обращения в прокуратуру. "
    "Нужно понять, в какой роли там член семьи {family} (фамилия {stem} в любой форме и латиницей) или Глава семьи "
    "({head}; должности: {titles}). Известные члены семьи: {people}.\n"
    "Верни JSON: {{\"role\":\"defendant|plaintiff|witness|mention\",\"who\":\"член семьи, как он назван\","
    "\"head\":true|false,\"applicant\":\"кто подал (ник)\",\"summary\":\"о чём дело: что вменяют и при каких "
    "обстоятельствах, 1–2 предложения до 300 знаков\","
    "\"case_no\":\"номер иска/жалобы/обращения или пусто\"}}.\n"
    "defendant — на него жалуются, он ответчик/обвиняемый/нарушитель, обжалуют его действия; plaintiff — он сам подал; "
    "witness — свидетель; mention — просто упомянут. head=true, если дело против Главы (по имени или должности). "
    "Ничего не выдумывай.")

RESULT = (
    "Ты читаешь последние сообщения темы форума RP-проекта «Россия Онлайн» (жалоба / иск в суд / обращение в "
    "прокуратуру). Наш человек: {who}, его роль в деле: {role}. Статус темы: {status}. Найди ИТОГ: что решили суд, "
    "прокуратура или администрация.\n"
    "Верни JSON: {{\"decided\":true|false,\"outcome\":\"что решили, 1–2 предложения, до 300 знаков\","
    "\"penalty\":\"наказание / штраф / отказ / оправдан — или пусто\",\"by\":\"кто решил (суд, прокурор, ник)\","
    "\"short\":\"итог ОДНОЙ короткой строкой до 90 знаков: «суд отклонил жалобу», «иск удовлетворён, штраф 50к», "
    "«оправдан», «отправлено на доработку»\",\"verdict\":\"good|bad|neutral\"}}.\n"
    "verdict — для НАШЕГО человека. Если он ответчик/обвиняемый: good — жалоба/иск отклонены, отказано, оправдан, "
    "производство прекращено, решили в его пользу; bad — жалобу/иск удовлетворили против него, признан виновным, "
    "наказание, штраф, снятие с должности, проиграл; neutral — частично, на доработку, непонятно. Если он заявитель — "
    "наоборот (удовлетворили — good, отклонили — bad). Свидетель или просто упомянут — neutral.\n"
    "decided=false, если решения пока нет (ходатайства, вопросы, переносы). Только то, что написано в тексте, "
    "ничего не выдумывай.")
DECISION_RX = re.compile(r"решени|решил|постанов|приговор|удовлетвор|отказ|отклон|штраф|наказан|оправда|виновн|"
                         r"прекра[тщ]", re.I)
FINAL = ("reviewed", "rejected", "closed")
VERDICT_DOT = {"good": "🟢", "bad": "🔴", "neutral": "🟡"}
ROLE_FOR_AI = {"defendant": "ответчик / обвиняемый", "plaintiff": "заявитель (сам подал)", "witness": "свидетель",
               "mention": "просто упомянут"}
# эвристика без ИИ: «не удовлетворено» — это отказ, поэтому сначала вырезаем «хорошие» слова, потом ищем «плохие»
_V_NEUTRAL = re.compile(r"частичн|на\s+доработк|доработ|без\s+движени|перенес[её]н|отложен|приостановл", re.I)
_V_GOOD = re.compile(r"в\s+удовлетворени\w*(?:\s+[\w-]+){0,3}\s+отказ\w*|отказ\w*\s+в\s+удовлетворени\w*|"
                     r"не\s*удовлетвор\w*|отказ\w*|отклон\w*|оправда\w*|не\s*виновн\w*|невиновн\w*|прекра[тщ]\w*|"
                     r"нарушени\w*\s+не\s+(?:выявлен|обнаружен|найден|установлен)\w*|не\s+подтвердил\w*|"
                     r"состав\w*\s+(?:нарушения\s+|правонарушения\s+|преступления\s+)?(?:нет|отсутству\w*)", re.I)
_V_BAD = re.compile(r"удовлетвор|виновн|наказан|штраф|сня[тл]|снятие|уволен|увольн|арест|лишени|лишить|выговор|"
                    r"\bбан\b|заблокир|предупреждени|деморган|тюрьм|выдан\w*\s+(?:срок|наказ)", re.I)
_NOUN = {"жалоба": ("жалоба", "отклонена", "удовлетворена"), "иск": ("иск", "отклонён", "удовлетворён"),
         "апелляция": ("апелляция", "отклонена", "удовлетворена"),
         "прокуратура": ("обращение", "отклонено", "удовлетворено")}


def guess_verdict(text, status, role, kind=""):
    """Итог и вердикт без ИИ (по ключевым словам ответа и разделу). → (короткий итог, good|bad|neutral)."""
    t = norm(text or "").lower().replace("ё", "е")
    noun, no, yes = _NOUN.get(kind or "", ("жалоба", "отклонена", "удовлетворена"))
    if _V_NEUTRAL.search(t):
        v, out = "neutral", ("частично удовлетворено" if re.search(r"частичн", t) else "отправлено на доработку"
                             if re.search(r"доработ", t) else "решение отложено")
    else:
        good = bool(_V_GOOD.search(t))
        bad = bool(_V_BAD.search(_V_GOOD.sub(" ", t)))
        if status == "rejected" or (good and not bad):
            v = "good"
            out = "оправдан" if re.search(r"оправда", t) else f"{noun} {no}"
        elif bad and not good:
            v = "bad"
            extra = [w for rx, w in ((r"штраф", "штраф"), (r"сня[тл]|снятие|уволен|увольн", "снятие"),
                                     (r"выговор", "выговор"), (r"арест|деморган|тюрьм", "арест"),
                                     (r"\bбан\b|заблокир", "бан")) if re.search(rx, t)]
            out = f"{noun} {yes}" + (", " + ", ".join(extra[:2]) if extra else "")
        else:
            v, out = "neutral", ("закрыто, итог неясен — см. тему" if status == "closed" else "итог неясен — см. тему")
    if role == "plaintiff" and v != "neutral":
        v = "bad" if v == "good" else "good"  # сам подал: отказ — плохо для нас
    elif role in ("witness", "mention"):
        v = "neutral"
    return out, v


def verdict_sig(text):
    """Подпись текста решения: поменялся последний ответ в теме — вердикт пересчитываем, нет — берём из кэша."""
    t = norm(text or "")
    return f"{len(t)}:{t[:40]}:{t[-40:]}" if t else ""


def notified(c):
    """Статусы дела, о которых уже оповестили (старые записи без отметки — текущий статус считаем сказанным)."""
    raw = c["notified_status"]
    if raw is None:
        return {c["status"] or "pending"}
    return {x for x in raw.split(",") if x}


def decision_post(posts, applicant, after_id=0, final=False):
    """Пост с решением новее after_id: последний не от заявителя, где есть слова решения; если тема закрыта
    (рассмотрена/отклонена) — просто последний ответ не от заявителя."""
    cand = [p for p in posts if p["id"] > (after_id or 0) and p["author"] != (applicant or "") and p["text"].strip()]
    hit = [p for p in cand if DECISION_RX.search(p["text"])]
    if hit:
        return hit[-1]
    return cand[-1] if final and cand else None


def note_part(text, limit):
    """Начало текста не длиннее limit: режем между новостями, иначе — по строке, иначе — как есть."""
    if len(text) <= limit:
        return text
    for sep in ("\n\n", "\n"):
        cut = text.rfind(sep, 1, limit)
        if cut > 0:
            return text[:cut]
    return text[:limit]


def is_manager(bot, inter):
    return bool(inter.guild) and (inter.user.id == inter.guild.owner_id or bot.has(inter.user, MANAGERS))


class AccountModal(discord.ui.Modal, title="Общий аккаунт форума (только чтение)"):
    login = discord.ui.TextInput(label="Логин или почта общего аккаунта семьи", max_length=120,
                                 placeholder="«-» — забыть аккаунт")
    password = discord.ui.TextInput(label="Пароль (хранится зашифрованным)", max_length=200, required=False)

    def __init__(self, cog):
        super().__init__()
        self.cog = cog

    async def on_submit(self, inter: discord.Interaction):
        cog, g, db = self.cog, inter.guild, self.cog.bot.db
        if self.login.value.strip() == "-":
            for k in ("forum:login", "forum:pass", "forum:cookies", "forum:auth_fail"):
                db.gdel(g, k)
            await cog.drop_client(g.id)
            return await inter.response.send_message("🔌 Аккаунт форума отключён, слежка остановлена.", ephemeral=True)
        if not self.password.value:
            return await inter.response.send_message("Нужен пароль.", ephemeral=True)
        await inter.response.defer(ephemeral=True, thinking=True)
        client = ForumClient(self.login.value.strip(), self.password.value)
        try:
            await client.sign_in()
            await client.forum_page(next(iter(SECTIONS)))  # видит ли аккаунт закрытые разделы
        except LoginError as e:
            return await inter.followup.send(f"❌ Не вошёл: {e}. Ничего не сохранил.", ephemeral=True)
        except (LoginRequired, NoAccess):
            return await inter.followup.send("❌ Вошёл, но аккаунт не видит разделы жалоб и судов — у него мало прав "
                                             "на форуме. Ничего не сохранил.", ephemeral=True)
        except Exception as e:  # noqa: BLE001 — сеть, анти-флуд
            return await inter.followup.send(f"❌ Форум не ответил: {str(e)[:150]}. Попробуй позже.", ephemeral=True)
        finally:
            await client.close()
        try:
            db.gset(g, "forum:login", self.login.value.strip())
            db.gset(g, "forum:pass", encrypt(self.password.value))
            db.gset(g, "forum:cookies", encrypt(json.dumps(client.cookies)))  # дальше ходим кукой, пароль — запасной
        except RuntimeError as e:
            return await inter.followup.send(f"❌ Не могу зашифровать пароль: {e}. Ничего не сохранил.", ephemeral=True)
        for k in ("forum:auth_fail", "forum:nologin_told"):
            db.gdel(g, k)
        set_module(db, g, "forum", True)
        await cog.drop_client(g.id)
        ch = await cog.ensure_channel(g)
        cog.seed(g)
        await inter.followup.send(
            "✅ Вошёл на форум, разделы жалоб и судов видны. Модуль «⚖️ Суды и жалобы» включён.\n"
            f"Канал: {ch.mention if ch else '— не смог создать, укажи: `/форум канал`'}\n"
            "Первая проверка уже идёт (первый раз — дольше: смотрю последние 30 дней).\n"
            "Пароль и сессия хранятся зашифрованными (ключ — в окружении хоста, не в базе), бот только читает форум.",
            ephemeral=True)
        cog.bot.spawn(cog.check_safe(g, manual=True))


class ForumWatch(commands.Cog):
    group = app_commands.Group(name="форум", description="Суды и жалобы против семьи на форуме", guild_only=True,
                               default_permissions=discord.Permissions(manage_messages=True))
    people_group = app_commands.Group(name="участники", description="Кого из семьи искать на форуме", parent=group)

    def __init__(self, bot):
        self.bot = bot
        bot.db.c.executescript(SCHEMA)
        bot.db.c.commit()
        try:  # практика для юриста: тема уже взята в базу (столбец добавлен после первого выпуска)
            bot.db.c.execute("ALTER TABLE forum_threads ADD COLUMN harvested INTEGER DEFAULT 0")
            bot.db.c.commit()
        except Exception:  # noqa: BLE001 — уже есть
            pass
        if "tries" not in {r[1] for r in bot.db.c.execute("PRAGMA table_info(forum_threads)")}:  # неудачных чтений подряд
            bot.db.c.execute("ALTER TABLE forum_threads ADD COLUMN tries INTEGER DEFAULT 0")
            bot.db.c.commit()
        for col, typ in (("notified_status", "TEXT"), ("result", "TEXT"), ("result_post", "INTEGER DEFAULT 0"),
                         ("outcome", "TEXT"), ("verdict", "TEXT"), ("verdict_for", "TEXT"), ("unsent", "TEXT")):
            try:  # отметки «уже оповестили» (добавлены позже); старым делам — текущий статус, чтобы не заспамить
                bot.db.c.execute(f"ALTER TABLE forum_cases ADD COLUMN {col} {typ}")
                if col == "notified_status":
                    bot.db.c.execute("UPDATE forum_cases SET notified_status=status")
                bot.db.c.commit()
            except Exception:  # noqa: BLE001 — уже есть
                pass
        self.clients = {}           # guild_id -> (логин, пароль, ForumClient)
        self.net_lock = asyncio.Lock()  # к форуму ходим строго по очереди, даже если семей с аккаунтом несколько
        self.backoff = {}           # guild_id -> до какого времени не ходить (анти-флуд)
        self.watch_loop.start()

    async def cog_unload(self):
        self.watch_loop.cancel()
        for _, _, c in self.clients.values():
            await c.close()

    # ---------- настройки ----------
    def creds(self, g):
        """(логин, пароль) общего аккаунта или None. Пароль в базе — зашифрован (core.secret)."""
        db = self.bot.db
        lg, raw = db.gget(g, "forum:login"), db.gget(g, "forum:pass")
        if not (lg and raw):
            return None
        pw = decrypt(raw)
        if pw is None:  # сменили DISCORD_TOKEN/FORUM_SECRET — старый шифр не читается
            if not db.gget(g, "forum:auth_fail"):
                db.gset(g, "forum:auth_fail", "не могу расшифровать пароль (сменился ключ на хосте) — /форум вход заново")
            return None
        if not str(raw).startswith(PREFIX):
            try:
                db.gset(g, "forum:pass", encrypt(pw))  # пароль из прошлой версии лежал открыто — шифруем
            except RuntimeError:
                pass
        return lg, pw

    def client(self, g, creds):
        """Клиент общего аккаунта (или гость при creds=None). Куки сессии — из базы, зашифрованные."""
        key = creds or (None, None)
        cur = self.clients.get(g.id)
        if cur and (cur[0], cur[1]) == key:
            return cur[2]
        db = self.bot.db
        try:
            cookies = json.loads(decrypt(db.gget(g, "forum:cookies")) or "{}") if creds else {}
        except (TypeError, ValueError):
            cookies = {}

        def save(ck, gid=g.id):
            try:
                db.gset(gid, "forum:cookies", encrypt(json.dumps(ck)))
            except RuntimeError:
                pass
        c = ForumClient(key[0], key[1], cookies=cookies, on_cookies=save)
        self.clients[g.id] = (key[0], key[1], c)
        return c

    async def drop_client(self, gid):
        cur = self.clients.pop(gid, None)
        if cur:
            await cur[2].close()

    def interval(self, g):
        try:
            return max(5, min(120, int(self.bot.db.gget(g, "forum:interval") or DEFAULT_INTERVAL)))
        except (TypeError, ValueError):
            return DEFAULT_INTERVAL

    def stem(self, g):
        return self.bot.db.gget(g, "forum:surname") or surname_stem(self.bot.family(g).get("name")
                                                                   if hasattr(self.bot, "family") else config.FAMILY)

    def matchers(self, g):
        db = self.bot.db
        rx = surname_rx(self.stem(g))
        titles = db.gget(g, "forum:titles")
        hrx = titles_rx(titles) if titles else None
        ignore = [w.strip() for w in (db.gget(g, "forum:ignore") or "").split(",") if w.strip()]
        return rx, hrx, self.people(g, rx), ignore

    def people(self, g, rx=None):
        """Члены семьи для сверки: ручной список (/форум участники) + ростер бота (ник/анкета с фамилией семьи)."""
        db = self.bot.db
        rx = rx or surname_rx(self.stem(g))
        out = {}
        for r in db.all("SELECT * FROM forum_people WHERE guild_id=?", g.id):
            out[norm(r["name"]).lower()] = {"name": r["name"], "static": r["static_id"], "user_id": r["user_id"],
                                            "head": bool(r["head"])}
        leader = self.bot.role(g, "leader")
        for m in self.bot.family_members(g):
            app = db.one("SELECT nick, static_id FROM applications WHERE guild_id=? AND user_id=? "
                         "AND static_id IS NOT NULL ORDER BY id DESC LIMIT 1", g.id, m.id)
            name = norm((app["nick"] if app and app["nick"] else m.display_name).split("[")[0])
            if not name or not (rx and rx.search(name)):
                continue
            st = app["static_id"] if app else (re.findall(r"\d{4,7}", m.display_name) or [None])[0]
            same = out.get(name.lower()) or next((p for p in out.values() if st and p["static"] == str(st)), None)
            if same:
                same["user_id"] = same["user_id"] or m.id
                same["static"] = same["static"] or st
            else:
                out[name.lower()] = {"name": name, "static": st, "user_id": m.id,
                                     "head": bool(leader and leader in m.roles)}
        if not any(p["head"] for p in out.values()) and leader:
            for p in out.values():
                mem = g.get_member(p["user_id"] or 0)
                if mem and leader in mem.roles:
                    p["head"] = True
        return list(out.values())

    def head_members(self, g):
        ids = [p["user_id"] for p in self.people(g) if p["head"] and p["user_id"]]
        ms = [m for m in (g.get_member(i) for i in ids) if m]
        if not ms:
            leader = self.bot.role(g, "leader")
            ms = list(leader.members) if leader else []
        return ms[:2]

    def seed(self, g):
        """Известные дела и люди из ТЗ — один раз, только домашнему серверу Ульяновых."""
        db = self.bot.db
        if db.gget(g, "forum:seeded") or not self.bot.is_home(g) or self.stem(g).lower() != "ульянов":
            return
        for name, st, head in KNOWN_PEOPLE:
            db.q("INSERT OR IGNORE INTO forum_people(guild_id, name, static_id, head) VALUES(?,?,?,?)", g.id, name, st,
                 head)
        db.gset(g, "forum:titles", db.gget(g, "forum:titles") or HEAD_TITLES)
        db.gset(g, "forum:ignore", db.gget(g, "forum:ignore") or "Сакрадов, АДМ-41, АДМ-46")
        now = int(time.time())
        for c in KNOWN_CASES:
            db.q("INSERT OR IGNORE INTO forum_cases(guild_id, thread_id, forum_id, title, url, kind, role, defendant, "
                 "head, applicant, summary, case_no, status, notified_status, created_ts, updated_ts) "
                 "VALUES(?,?,?,?,?,?,'defendant',?,?,?,?,?,?,?,?,?)", g.id, c["thread_id"], c["forum_id"], c["title"],
                 thread_url(c["thread_id"]), c["kind"], c["defendant"], c.get("head", 0), c["applicant"], c["summary"],
                 c["case_no"], c["status"], c["status"], now, now)
        db.gset(g, "forum:seeded", "1")

    # ---------- канал и карточки ----------
    async def ensure_channel(self, g):
        ch = self.bot.ch(g, "forumwatch")
        if ch:
            return ch
        if self.bot.db.gget(g, "choff:forumwatch"):  # семья сказала «канал не нужен» (сайт → Каналы)
            return self.bot.ch(g, "council_chat") or self.bot.ch(g, "botcmd")
        self.bot.db.gdel(g, "auto:forumwatch")
        try:
            from cogs.server_setup import ensure_new_channels
            await ensure_new_channels(self.bot, g)
        except Exception:  # noqa: BLE001 — сервер не собран и т.п.: ниже — запасной вариант
            log.warning("forumwatch: автосоздание канала не вышло", exc_info=True)
        ch = self.bot.ch(g, "forumwatch")
        if ch:
            return ch
        try:
            near = self.bot.ch(g, "lawyer")
            ch = await g.create_text_channel("⚖・суды-и-жалобы", category=near.category if near else None,
                                             topic="Жалобы, иски и обращения против семьи на форуме — следит бот",
                                             reason="Форум-монитор")
            self.bot.db.gset(g, "ch:forumwatch", ch.id)
            return ch
        except discord.HTTPException:
            return None

    def who_line(self, g, c):
        who = c["defendant"] or "—"
        mem = g.get_member(c["member_id"] or 0)
        if mem:
            who += f" · {mem.mention}"
        return ("👑 Глава семьи · " if c["head"] else "") + who

    def card(self, g, c):
        sec = SECTIONS.get(c["forum_id"], ("раздел форума", "", ""))[0]
        kind = c["kind"] or "дело"
        e = discord.Embed(title=f"{KIND_ICON.get(kind, '⚖️')} {kind.capitalize()}: {c['title']}"[:256], url=c["url"],
                          color=COLORS.get(c["status"], config.COLOR))
        e.add_field(name="Против кого", value=self.who_line(g, c)[:1024], inline=True)
        e.add_field(name="Кто подал", value=(c["applicant"] or "—")[:1024], inline=True)
        e.add_field(name="Статус", value=STATUS.get(c["status"], c["status"]), inline=True)
        e.add_field(name="Раздел", value=sec, inline=True)
        if c["case_no"]:
            e.add_field(name="Номер", value=f"№{c['case_no']}", inline=True)
        e.add_field(name="Суть", value=(c["summary"] or "—")[:1024], inline=False)
        if c["result"]:
            dot = VERDICT_DOT.get(c["verdict"], "🏁") if c["status"] in FINAL else "🏁"
            e.add_field(name=f"{dot} Итог", value=c["result"][:1024], inline=False)
        elif c["decision"] and c["status"] in FINAL:
            e.add_field(name="Решение / последний ответ", value=c["decision"][:700], inline=False)
        e.set_footer(text=f"Форум · тема {c['thread_id']} · обновления — в ветке под карточкой · "
                          f"{self.bot.brand(g, config.FOOTER)}")
        return e

    async def post_card(self, g, case_id, ping=False):
        db = self.bot.db
        c = db.one("SELECT * FROM forum_cases WHERE guild_id=? AND id=?", g.id, case_id)
        ch = self.bot.ch(g, "forumwatch")
        if not c or not ch or c["message_id"]:
            return
        content = None
        if ping and self.bot.feature(g, "forum:ping"):
            targets = self.head_members(g) if c["head"] else [m for m in [g.get_member(c["member_id"] or 0)] if m]
            if targets:
                content = " ".join(m.mention for m in targets) + " — на форуме дело против тебя, глянь."
        try:
            msg = await ch.send(content, embed=self.card(g, c),
                                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
        except discord.HTTPException as e:
            log.warning("forumwatch: карточка не ушла: %s", e)
            return
        db.q("UPDATE forum_cases SET channel_id=?, message_id=? WHERE id=?", ch.id, msg.id, c["id"])

    async def add_manual_case(self, g, a, actor):
        """Завести дело вручную (по скрину или словам; только после «Выполнить»). Ссылка на тему видна — реальный
        thread_id (цикл форума потом сам подтянет статус и итог); нет — отрицательный, форум по нему не читаем.
        → текст для ответа."""
        db = self.bot.db
        defendant = " ".join(str(a.get("defendant") or "").split())[:120]
        if not defendant:
            return "❌ Не понял, на кого дело."
        static = re.sub(r"\D", "", str(a.get("static") or ""))[:10]
        url = str(a.get("url") or "")
        m = re.search(r"/threads/(?:[^/]*\.)?(\d+)", url)
        tid = int(m.group(1)) if m else None
        if tid and db.one("SELECT id FROM forum_cases WHERE guild_id=? AND (thread_id=? OR url=?)", g.id, tid, thread_url(tid)):
            return "ℹ️ Это дело уже есть в списке."
        case_no = str(a.get("case_no") or "").strip()[:20]
        if case_no and db.one("SELECT id FROM forum_cases WHERE guild_id=? AND case_no=? AND defendant LIKE ?", g.id,
                              case_no, defendant.split()[0] + "%"):
            return f"ℹ️ Дело №{case_no} на {defendant} уже есть в списке."
        link = thread_url(tid) if tid else (url or None)
        if tid is None or self.not_a_case(g, tid):
            tid = self.free_id(g)
        srx = surname_rx(self.stem(g))
        ours = len(defendant.split()) < 2 or bool(srx and srx.search(norm(defendant))) or bool(static)
        who = find_person(self.people(g), f"{defendant} {static}", srx) if ours else None  # «Ваня Мавроди» — не наш Ваня
        kind = str(a.get("kind") or "жалоба").lower()[:20]
        title = str(a.get("title") or f"{kind.capitalize()} на {defendant}")[:200]
        now = int(time.time())
        cur = db.q("INSERT OR IGNORE INTO forum_cases(guild_id, thread_id, forum_id, title, url, kind, role, defendant, "
                   "member_id, head, applicant, summary, case_no, status, body, checked_ts, created_ts, updated_ts, "
                   "notified_status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   g.id, tid, None, title, link, kind, "defendant",
                   (defendant + (f" ({static})" if static else ""))[:150], who.get("user_id") if who else None,
                   int(bool(who and who.get("head"))), str(a.get("applicant") or "?")[:100],
                   str(a.get("summary") or title)[:300], str(a.get("case_no") or "")[:20] or None, "pending",
                   f"{MANUAL} ({actor.display_name}). {str(a.get('section') or '')}"[:4000], now, now, now,
                   "pending")
        if not cur.lastrowid:
            return "ℹ️ Это дело уже есть в списке."
        log.info("Форум «%s»: дело #%s заведено вручную (%s)", g.name, cur.lastrowid, actor)
        try:
            await self.post_card(g, cur.lastrowid)
        except Exception:  # noqa: BLE001 — карточка не встала, но дело записано
            log.exception("Форум: карточка ручного дела")
        return f"⚖️ Дело заведено: {title}" + (" — тему форума буду отслеживать сам." if tid > 0 else
                                               " (ссылка не на тему жалоб или судов — статус обновляйте сами)." if link
                                               else " (без ссылки на тему — статус обновляйте сами).")

    def free_id(self, g):
        """Номер для дела без темы форума — отрицательный: такие цикл форума не читает."""
        low = self.bot.db.one("SELECT MIN(thread_id) m FROM forum_cases WHERE guild_id=?", g.id)
        return min(-1, ((low["m"] if low else 0) or 0) - 1)

    def not_a_case(self, g, tid):
        """Уже знаем, что тема — не жалоба и не суд (закон, правила, другой раздел)?"""
        t = self.bot.db.one("SELECT forum_id FROM forum_threads WHERE guild_id=? AND thread_id=?", g.id, tid)
        if t and t["forum_id"]:
            return t["forum_id"] not in SECTIONS
        doc = self.kb_doc_by_thread(g, tid, shared=True)
        return bool(doc and doc["category"] != "practice")

    async def post_missing_cards(self, g):
        for c in self.bot.db.all("SELECT id FROM forum_cases WHERE guild_id=? AND role='defendant' AND message_id IS NULL "
                                 "ORDER BY id", g.id):
            await self.post_card(g, c["id"])

    async def card_message(self, g, c):
        ch = g.get_channel(c["channel_id"] or 0)
        if not ch or not c["message_id"]:
            return None
        try:
            return await ch.fetch_message(c["message_id"])
        except discord.HTTPException:
            return None

    async def lost_card(self, g, c):
        """Карточку или её канал точно удалили (а не «Discord не ответил»)?"""
        try:
            ch = g.get_channel(c["channel_id"] or 0) or await g.fetch_channel(c["channel_id"] or 0)
            await ch.fetch_message(c["message_id"] or 0)
        except discord.NotFound:
            return True
        except discord.HTTPException:
            return False
        return False

    async def dthread(self, g, c):
        """Ветка обновлений под карточкой (создаётся при первом обновлении). Через неделю тишины ветка уходит в архив и
        пропадает из кэша — тогда берём её по номеру: первое же сообщение само её открывает."""
        tid = c["dthread_id"] or 0
        t = g.get_thread(tid) or g.get_channel(tid)
        if t:
            return t
        if tid:
            try:
                return await g.fetch_channel(tid)
            except discord.NotFound:
                pass  # ветку удалили — сделаем новую
            except discord.HTTPException:
                return None
        msg = await self.card_message(g, c)
        if not msg:
            return None
        try:
            t = await msg.create_thread(name=f"Дело: {c['title']}"[:95], auto_archive_duration=10080)
        except discord.HTTPException as e:
            if e.code != 160004:  # «ветка уже есть»: её номер — номер самой карточки
                return None
            try:
                t = await g.fetch_channel(msg.id)
            except discord.HTTPException:
                return None
        self.bot.db.q("UPDATE forum_cases SET dthread_id=? WHERE id=?", t.id, c["id"])
        return t

    async def refresh_card(self, g, case_id, note=None):
        db = self.bot.db
        c = db.one("SELECT * FROM forum_cases WHERE guild_id=? AND id=?", g.id, case_id)
        if not c or c["role"] != "defendant":
            return
        msg = await self.card_message(g, c)
        if msg:
            try:
                await msg.edit(embed=self.card(g, c))
            except discord.HTTPException:
                pass
        if not note:
            return
        if not msg and c["message_id"] and await self.lost_card(g, c):  # есть новость, а карточки нет — ставим новую
            db.q("UPDATE forum_cases SET message_id=NULL, dthread_id=NULL WHERE id=?", c["id"])
            await self.post_card(g, c["id"])
            c = db.one("SELECT * FROM forum_cases WHERE id=?", c["id"])
        # новость сначала в базу: не дошла (Discord лежит, бот перезапустили) — уйдёт в следующий цикл
        text = ((c["unsent"] + "\n\n" if c["unsent"] else "") + note)[-6000:]
        db.q("UPDATE forum_cases SET unsent=? WHERE id=?", text, c["id"])
        await self.send_note(g, c, text)

    async def send_note(self, g, c, text):
        """Новости по делу — в ветку под карточкой; не вышло — в канал дел, со ссылкой на тему. Длинное — частями, от старых
        к новым; из очереди (unsent) уходит только отправленное. → всё ли дошло."""
        t = await self.dthread(g, c)
        ch = self.bot.ch(g, "forumwatch") or g.get_channel(c["channel_id"] or 0)
        head = f"⚖️ **{c['title'][:150]}** · {c['defendant'] or '?'}\n{'<' + c['url'] + '>' if c['url'] else ''}\n"
        while text:
            for where, top in ((t, ""), (ch, head)):
                if not where:
                    continue
                part = note_part(text, 1900 - len(top))
                try:
                    await where.send(top + part, allowed_mentions=discord.AllowedMentions.none())
                    break
                except discord.HTTPException as e:
                    log.warning("forumwatch: новость по делу #%s не ушла — %s", c["id"], e)
            else:
                return False
            text = text[len(part):].lstrip()
            self.bot.db.q("UPDATE forum_cases SET unsent=? WHERE id=?", text or None, c["id"])
        return True

    async def resend_notes(self, g):
        """Новости, которые в прошлый раз не удалось отправить."""
        for c in self.bot.db.all("SELECT * FROM forum_cases WHERE guild_id=? AND unsent IS NOT NULL ORDER BY id LIMIT 10", g.id):
            await self.send_note(g, c, c["unsent"])

    # ---------- проверка ----------
    def trust(self, g):
        """Можно ли верить тому, что бот знает о форуме. → (когда разделы последний раз прочитаны целиком — 0, если ни разу;
        что мешает сказать «чисто», или пустая строка)."""
        db = self.bot.db
        ok = int(db.gget(g, "forum:last_ok") or 0)
        why = str(db.gget(g, "forum:auth_fail") or db.gget(g, "forum:last_err") or "")
        if ok and not why and time.time() - ok > TRUST_SEC:
            why = "с тех пор форум не проверялся"
        return ok, why[:300]

    def last_try_ok(self, g):
        """Последняя проверка дошла до конца?"""
        db = self.bot.db
        return int(db.gget(g, "forum:last_ok") or 0) >= int(db.gget(g, "forum:last") or 0) > 0

    async def check_safe(self, g, manual=False):
        try:
            return await self.check(g, manual)
        except (asyncio.TimeoutError, aiohttp.ClientError) as e:  # форум не ответил — сеть, не баг; следующий цикл повторит
            log.warning("forumwatch: форум не ответил (%s)", type(e).__name__)
            self.bot.db.gset(g, "forum:last_err", "форум не ответил")
            return "⏳ Форум не ответил вовремя — попробую в следующий раз."
        except Exception:  # noqa: BLE001
            log.exception("forumwatch: проверка упала")
            self.bot.db.gset(g, "forum:last_err", "проверка упала — ошибка ушла разработчику")
            return "❌ Проверка упала — ошибка ушла разработчику."

    async def check(self, g, manual=False):
        db = self.bot.db
        creds = self.creds(g)  # None — гость: смотрим то, что видно без входа
        if db.gget(g, "forum:auth_fail") and not manual:
            return f"Вход на форум не работает: {db.gget(g, 'forum:auth_fail')}"
        self.seed(g)
        rx, hrx, people, ignore = self.matchers(g)
        if not rx and not hrx:
            return "Не знаю, какую фамилию искать."
        client = self.client(g, creds)
        now = int(time.time())
        db.gset(g, "forum:last", now)
        first = not db.one("SELECT 1 FROM forum_threads WHERE guild_id=? LIMIT 1", g.id)
        st = {"lists": 0, "read": 0, "new": 0, "upd": 0}
        err = None
        async with self.net_lock:
            try:
                changes, sticky, hidden, bad, row = [], {}, [], [], 0
                for fid in SECTIONS:
                    for page in range(1, 3 if first else 2):
                        try:
                            items = await client.forum_page(fid, page)
                        except (LoginRequired, NoAccess):
                            hidden.append(fid)  # этот раздел аккаунту не виден — остальные смотрим
                            break
                        except (LoginError, FetchBlocked):
                            raise
                        except Exception as e:  # noqa: BLE001 — один раздел не открылся: остальные всё равно смотрим
                            net = isinstance(e, (*NET, SiteError))
                            log.log(logging.WARNING if net else logging.ERROR, "forumwatch: раздел %s не прочитан (%s)", fid,
                                    type(e).__name__, exc_info=None if net else e)
                            bad.append(fid)
                            row += 1
                            if row >= NET_ROW:
                                raise asyncio.TimeoutError from e
                            break
                        row = 0
                        st["lists"] += 1
                        sticky.setdefault(fid, []).extend(it for it in items if it.get("sticky"))
                        for it in items:
                            if not it.get("sticky"):
                                changes += self.remember(g, fid, it, now - FIRST_DAYS * 86400)
                        if len(items) < 10:
                            break
                if len(hidden) == len(SECTIONS):
                    raise LoginRequired("ни один раздел не виден")
                if hidden:
                    err = "аккаунту не видны разделы: " + ", ".join(SECTIONS[f][0] for f in hidden[:5])
                if bad:
                    err = "не открылись разделы: " + ", ".join(SECTIONS[f][0] for f in bad[:5]) + (f"; {err}" if err else "")
                else:
                    db.gset(g, "forum:last_ok", now)
                moved = set()
                for case_id, status, fid in changes:
                    # статус в карточке правим молча; оповещение (один раз) и итог — при чтении темы ниже
                    db.q("UPDATE forum_cases SET notified_status=COALESCE(notified_status, status), status=?, "
                         "forum_id=?, updated_ts=? WHERE id=?", status, fid, now, case_id)
                    await self.refresh_card(g, case_id)
                    moved.add(case_id)
                todo = [("thread", r) for r in db.all(
                    "SELECT t.* FROM forum_threads t LEFT JOIN forum_cases c ON c.guild_id=t.guild_id AND "
                    "c.thread_id=t.thread_id WHERE t.guild_id=? AND t.last_ts>t.seen_ts AND t.forum_id NOT IN "
                    f"({','.join(str(f) for f in LAW_SECTIONS)}) "
                    "ORDER BY COALESCE(t.tries, 0), (c.id IS NOT NULL) DESC, t.last_ts DESC LIMIT ?", g.id, MAX_READS)]
                seen = {r["thread_id"] for _, r in todo}
                for c in db.all("SELECT * FROM forum_cases WHERE guild_id=? AND status='pending' AND checked_ts<? "
                                "AND thread_id>0 ORDER BY checked_ts LIMIT 5", g.id, now - CASE_POLL_H * 3600):
                    if c["thread_id"] not in seen:
                        todo.append(("case", c))
                        seen.add(c["thread_id"])
                late = [c["id"] for c in db.all(  # статус сменился, но тему тогда прочитать не вышло — итог ещё не взят
                    "SELECT id FROM forum_cases WHERE guild_id=? AND thread_id>0 AND status<>'pending' AND "
                    "','||notified_status||',' NOT LIKE '%,'||status||',%' ORDER BY checked_ts LIMIT 5", g.id)]
                for cid in [*late, *(i for i in moved if i not in late)]:  # дело переехало / сменило статус — читаем тему сразу, чтобы взять итог
                    c = db.one("SELECT * FROM forum_cases WHERE id=?", cid)
                    if c and c["thread_id"] not in seen:
                        todo.insert(0, ("case", c))
                        seen.add(c["thread_id"])
                row = 0  # не открылось подряд
                for kind, r in todo[:MAX_READS + 5]:
                    try:
                        await self.read(g, client, r["thread_id"], r if kind == "thread" else None,
                                        rx, hrx, people, ignore, st)
                        row = 0
                    except (LoginError, FetchBlocked):
                        raise
                    except LoginRequired:
                        self.drop_thread(g, r["thread_id"])  # тема закрыта даже для аккаунта — не долбим
                    except Exception as e:  # noqa: BLE001 — одна кривая тема не должна ронять цикл
                        net = self.failed(g, r["thread_id"], e)
                        row = row + 1 if net else 0
                        if row >= NET_ROW:
                            raise asyncio.TimeoutError from e
                left = sum(r["n"] for r in db.all("SELECT forum_id, COUNT(*) AS n FROM forum_threads WHERE guild_id=? AND "
                                                  "last_ts>seen_ts GROUP BY forum_id", g.id)
                           if r["forum_id"] not in LAW_SECTIONS)
                if left:
                    err = (f"{err}; " if err else "") + f"ещё не прочитано тем: {left} — дочитаю в следующие проверки"
                if self.bot.feature(g, "lawyer"):
                    await self.harvest(g, client, sticky, st)
            except LoginError as e:
                err = f"не вхожу на форум: {e}"
                db.gset(g, "forum:auth_fail", str(e)[:200])
                await self.drop_client(g.id)
                await self.alert(g, f"⚖️ Форум-монитор остановлен: {e}.\nПоправь данные: `/форум вход`.")
            except NET as e:  # форум не ответил — сеть, не баг; непрочитанное осталось в очереди
                log.warning("forumwatch: форум не ответил (%s)", type(e).__name__)
                err = "форум не отвечает — непрочитанное проверю в следующий раз"
            except FetchBlocked:
                err = "форум попросил сбавить обороты (анти-флуд) — продолжу через 30 минут"
                self.backoff[g.id] = time.time() + 1800
            except LoginRequired:
                if creds:
                    err = "аккаунт не видит разделы жалоб и судов"
                    await self.alert(g, "⚖️ Форум-монитор: аккаунт форума вошёл, но не видит разделы жалоб и судов.")
                else:
                    err = "без входа разделы жалоб и судов не видны — владелец сервера: `/форум вход`"
                    self.backoff[g.id] = time.time() + 6 * 3600  # гостем раз в 6 часов, не чаще
                    await self.tell_owner(g)
        db.gset(g, "forum:last_err", err or "")
        await self.post_missing_cards(g)
        await self.resend_notes(g)
        try:  # итог и вердикт решённым делам, где их ещё нет (≤3 за цикл, по сохранённому тексту — без сети)
            await self.fill_verdicts(g)
        except Exception:  # noqa: BLE001
            log.warning("forumwatch: вердикты не посчитаны", exc_info=True)
        res = (f"Просмотрено разделов: {st['lists']}, тем прочитано: {st['read']}, новых дел: {st['new']}, "
               f"обновлений: {st['upd']}." + (f" Для юриста: {st['kb']}." if st.get("kb") else ""))
        return res + (f"\n⚠️ {err}" if err else "")

    def drop_thread(self, g, tid, practice=False):
        """Больше не брать тему (пока в ней не напишут): закрыта для аккаунта или попытки кончились."""
        db = self.bot.db
        if practice:  # это был сбор практики для юриста — слежка за делом ни при чём
            db.q("UPDATE forum_threads SET harvested=1, tries=0 WHERE guild_id=? AND thread_id=?", g.id, tid)
            return
        db.q("UPDATE forum_threads SET seen_ts=last_ts, tries=0 WHERE guild_id=? AND thread_id=?", g.id, tid)
        db.q("UPDATE forum_cases SET checked_ts=?, notified_status=CASE WHEN ','||notified_status||',' LIKE '%,'||status||',%' "
             "THEN notified_status ELSE notified_status||','||status END WHERE guild_id=? AND thread_id=?", int(time.time()),
             g.id, tid)

    def failed(self, g, tid, e, practice=False):
        """Тему не прочитали: остаётся в очереди, но не вечно (READ_TRIES; если не отвечал сервер — NET_TRIES).
        → виновата ли связь."""
        net = isinstance(e, NET) or (isinstance(e, SiteError) and e.status >= 500)
        db = self.bot.db
        t = db.one("SELECT COALESCE(tries, 0)+1 AS n FROM forum_threads WHERE guild_id=? AND thread_id=?", g.id, tid)
        n = t["n"] if t else 1
        if net:
            log.info("forumwatch: тема %s не открылась (%s), попытка %s", tid, type(e).__name__, n)
        else:
            log.warning("forumwatch: тема %s не разобрана, попытка %s", tid, n, exc_info=e)
            db.q("UPDATE forum_cases SET checked_ts=? WHERE guild_id=? AND thread_id=?", int(time.time()), g.id, tid)
        if n >= (NET_TRIES if net else READ_TRIES):
            log.warning("forumwatch: тему %s больше не беру — %s попыток", tid, n)
            self.drop_thread(g, tid, practice)
        else:
            db.q("UPDATE forum_threads SET tries=? WHERE guild_id=? AND thread_id=?", n, g.id, tid)
        return net

    # ---------- для юриста: судебная практика, формы документов, законы ----------
    def kb_doc_by_thread(self, g, tid, shared=False):
        """Документ базы по теме форума: свой, а с shared — ещё и общий для всех семей (guild_id=0)."""
        for r in self.bot.db.all("SELECT id, guild_id, url, title, category, content FROM kb_docs WHERE guild_id IN (?, ?) "
                                 "AND url LIKE ? ORDER BY guild_id DESC", g.id, 0 if shared else g.id, f"%{tid}/%"):
            if thread_id(r["url"]) == tid:
                return r
        return None

    def kb_put(self, g, tid, title, category, content):
        """Тема форума → база юриста семьи; документ уже есть — обновляем на месте. Общий документ (guild_id=0) читают
        все семьи, поэтому его правит только главный сервер и только законом; практика и формы — всегда в свою базу.
        → старый текст (None — документа не было)."""
        old = self.kb_doc_by_thread(g, tid, shared=category == "laws")
        if old and not old["guild_id"] and not self.bot.is_home(g):
            return content  # закон у семьи уже есть — общий, его обновит главный сервер
        try:
            if old:
                if (old["content"] or "") != content:
                    self.bot.kb.check_size(old["guild_id"], content, old["id"])
                    self.bot.db.q("UPDATE kb_docs SET title=?, category=?, content=?, updated_at=? WHERE id=?", title[:200],
                                  category, content, discord.utils.utcnow().isoformat(), old["id"])
                    self.bot.kb.invalidate()
                return old["content"] or ""
            self.bot.kb.add(g.id, title[:200], thread_url(tid), category, content, 0)
        except ValueError as e:  # база семьи заполнена — форум следим дальше
            log.warning("forumwatch: «%s» не записан в базу юриста — %s", title[:60], e)
            return content
        return None

    async def practice_doc(self, g, tid):
        """Тема-практика заново (как при сборе): заявление + последний ответ, раздел и итог. Для восстановления
        документов «Практика», которые перезаписали постами одного автора. → текст."""
        async with self.net_lock:
            cl = self.client(g, self.creds(g))
            meta, posts = await cl.thread(tid)
            if meta["pages"] > 1:
                posts = posts[:1] + (await cl.thread(tid, latest=True))[1]
        if not posts or not posts[0]["text"]:
            raise ValueError("В теме почти нет текста.")
        fid = meta["forum_id"]
        return self.practice_text(SECTIONS.get(fid, ("",))[0], status_from(fid, meta["prefix"], meta["locked"]),
                                  thread_url(tid), posts)

    @staticmethod
    def practice_text(sec, status, url, posts):
        first = posts[0]
        ans = [p for p in posts[1:] if p["author"] != first["author"] and p["text"]]
        out = (f"Раздел: {sec}. Итог: {STATUS.get(status, status)}. Тема: {url}\n"
               f"Заявление ({first['author'] or 'заявитель'}):\n{first['text'][:2500]}")
        if ans:
            out += f"\n\nРешение / ответ ({ans[-1]['author'] or 'ответ'}):\n{ans[-1]['text'][:2500]}"
        return out

    async def harvest(self, g, client, sticky, st):
        db, now = self.bot.db, int(time.time())
        got = {"practice": 0, "forms": 0, "laws": 0}
        # 1) судебная практика: рассмотренные/отклонённые темы — по 3 за цикл, каждую один раз
        closed = [f for f, s in SECTIONS.items() if s[2] != "pending"]
        for r in db.all(f"SELECT * FROM forum_threads WHERE guild_id=? AND harvested=0 AND forum_id IN "
                        f"({','.join('?' * len(closed))}) ORDER BY COALESCE(tries, 0), last_ts DESC LIMIT 3", g.id, *closed):
            try:
                meta, posts = await client.thread(r["thread_id"])
                if meta["pages"] > 1:
                    posts = posts[:1] + (await client.thread(r["thread_id"], latest=True))[1]
            except (LoginError, FetchBlocked):
                raise
            except LoginRequired:
                self.drop_thread(g, r["thread_id"], practice=True)
                continue
            except Exception as e:  # noqa: BLE001
                self.failed(g, r["thread_id"], e, practice=True)
                if isinstance(e, NET):
                    raise
                continue
            db.q("UPDATE forum_threads SET harvested=1, tries=0 WHERE guild_id=? AND thread_id=?", g.id, r["thread_id"])
            if posts and posts[0]["text"]:
                fid = meta["forum_id"] or r["forum_id"]
                if fid not in SECTIONS:  # тему успели унести в другой раздел
                    continue
                self.kb_put(g, r["thread_id"], f"Практика: {meta['title'] or r['title']}", "practice",
                            self.practice_text(SECTIONS.get(fid, ("",))[0], status_from(fid, meta["prefix"],
                                               meta["locked"]), thread_url(r["thread_id"]), posts))
                got["practice"] += 1
        # дела семьи с решением — тоже практика (без сети)
        for c in db.all("SELECT * FROM forum_cases WHERE guild_id=? AND status<>'pending' AND decision<>''", g.id):
            if c["thread_id"] <= 0 or c["forum_id"] not in SECTIONS:
                continue  # раздел неизвестен — может быть чем угодно, в практику не берём
            body = (f"Раздел: {SECTIONS.get(c['forum_id'], ('',))[0]}. Итог: {STATUS.get(c['status'])}. "
                    f"Тема: {c['url']}\nДело против: {c['defendant']}. Подал: {c['applicant']}. Суть: {c['summary']}\n"
                    f"Заявление:\n{(c['body'] or '')[:2000]}\n\nРешение / ответ:\n{c['decision']}")
            self.kb_put(g, c["thread_id"], f"Практика: {c['title']}", "practice", body)
        # 2) формы документов: закреплённые темы судов/прокуратуры — раз в неделю
        if now - int(db.gget(g, "forum:forms_ts") or 0) > 7 * 86400:
            for fid in SECTION_TEMPLATE:
                for it in sticky.get(fid, [])[:3]:
                    if not re.search(r"форм|образ|шаблон|подач|порядок|правила", it["title"], re.I):
                        continue
                    try:
                        title, content = await client.document(it["id"], max_pages=1)
                    except (LoginError, FetchBlocked, *NET):
                        raise  # отметку «за неделю сделано» не ставим — формы возьмём в следующий раз
                    except Exception:  # noqa: BLE001
                        continue
                    if len(content) > 40:
                        self.kb_put(g, it["id"], f"Форма: {SECTIONS[fid][0]} — {title}", "forms", content)
                        got["forms"] += 1
            db.gset(g, "forum:forms_ts", now)
        # 3) законы (1471) и указы (1474): список — раз в 3 дня, новые/изменённые темы — до 8 за цикл
        if now - int(db.gget(g, "forum:laws_ts") or 0) > 3 * 86400:
            for fid in LAW_SECTIONS:
                for page in (1, 2):
                    try:
                        items = await client.forum_page(fid, page)
                    except (LoginRequired, NoAccess):
                        break
                    for it in items:
                        self.remember(g, fid, it, 0)
                    if len(items) < 10:
                        break
            db.gset(g, "forum:laws_ts", now)
        init = not db.gget(g, "forum:laws_init")  # первая загрузка — без отчёта «что изменилось»
        changed, added = [], []
        rows = db.all(f"SELECT * FROM forum_threads WHERE guild_id=? AND forum_id IN "
                      f"({','.join(str(f) for f in LAW_SECTIONS)}) AND last_ts>seen_ts ORDER BY COALESCE(tries, 0), "
                      "last_ts DESC LIMIT 8",
                      g.id)
        for r in rows:
            try:
                title, content = await client.document(r["thread_id"])
            except (LoginError, FetchBlocked):
                raise
            except LoginRequired:
                self.drop_thread(g, r["thread_id"])
                continue
            except Exception as e:  # noqa: BLE001
                self.failed(g, r["thread_id"], e)
                if isinstance(e, NET):
                    raise
                continue
            db.q("UPDATE forum_threads SET seen_ts=last_ts, tries=0 WHERE guild_id=? AND thread_id=?", g.id, r["thread_id"])
            if len(content) < 50:
                continue
            prefix = LAW_SECTIONS.get(r["forum_id"], "")
            title = title if title.startswith(prefix) else prefix + title
            old = self.kb_put(g, r["thread_id"], title, "laws", content[:300000])
            got["laws"] += 1
            if old is None:
                added.append(title)
            elif old != content[:300000]:
                changed.append(diff_line(title, old, content))
        if init and not db.one(f"SELECT 1 FROM forum_threads WHERE guild_id=? AND forum_id IN "
                               f"({','.join(str(f) for f in LAW_SECTIONS)}) AND last_ts>seen_ts LIMIT 1", g.id) \
                and db.gget(g, "forum:laws_ts"):
            db.gset(g, "forum:laws_init", "1")
        elif not init and (changed or added):
            text = "📜 **Обновилась законодательная база** (юрист уже знает):\n" + "\n".join(
                [f"• {x}" for x in changed] + [f"• новый документ: «{x}»" for x in added])
            for key in ("botcmd", "lawyer"):
                ch = self.bot.ch(g, key)
                if ch:
                    try:
                        await ch.send(text[:1900])
                    except discord.HTTPException:
                        pass
        parts = [f"{k} +{v}" for k, v in (("практика", got["practice"]), ("формы", got["forms"]),
                                          ("законы", got["laws"])) if v]
        if parts:
            st["kb"] = ", ".join(parts)

    def cases_context(self, g, question):
        """Дела против семьи для юриста. → (текст для ИИ, просят ли защиту по конкретному делу)."""
        db = self.bot.db
        rows = db.all("SELECT * FROM forum_cases WHERE guild_id=? AND role='defendant' ORDER BY (status='pending') "
                      "DESC, updated_ts DESC LIMIT 12", g.id)
        if not rows:
            return "", False
        q = norm(question)
        target = None
        for c in rows:
            if c["case_no"] and re.search(rf"(?<!\d){re.escape(c['case_no'])}(?!\d)", q):
                target = c
                break
        if target is None:
            p = find_person(self.people(g), q, surname_rx(self.stem(g)))
            if p:
                mine = [c for c in rows if (p["user_id"] and c["member_id"] == p["user_id"]) or
                        norm(p["name"]).lower() in norm(c["defendant"]).lower() or (p["head"] and c["head"])]
                target = mine[0] if mine else None
        if target is None and re.search(r"глав|премьер|лидер\w* правительств", q, re.I):
            target = next((c for c in rows if c["head"]), None)
        active = [c for c in rows if c["status"] == "pending"] + [c for c in rows if c["status"] != "pending"][:3]
        lines = [f"• «{c['title']}» — против {c['defendant']}, подал {c['applicant'] or '?'}, "
                 f"{STATUS.get(c['status'], c['status'])}, {c['url']}" for c in active]
        text = "ДЕЛА ПРОТИВ СЕМЬИ НА ФОРУМЕ (знай о них; упоминай, только если вопрос о них):\n" + "\n".join(lines)
        if target:
            text += (f"\n\nПОДРОБНО ПО ДЕЛУ «{target['title']}» ({target['url']}):\nПротив: {target['defendant']}\n"
                     f"Подал: {target['applicant']}\nСуть: {target['summary']}\n"
                     f"Статус: {STATUS.get(target['status'], target['status'])}\n"
                     f"Текст заявления:\n{(target['body'] or '— не загружен')[:2500]}\n"
                     f"Последний ответ / решение:\n{(target['decision'] or '—')[:1200]}")
        wants = bool(target) and bool(re.search(r"дел|защит|что делать|иск|жалоб|суд|прокурат|позици|ответ",
                                                q, re.I))
        return text, wants

    def case_card(self, g, case_id):
        """Полная карточка дела семьи для документа юриста (любая роль). → текст или "" (нет такого)."""
        try:
            c = self.bot.db.one("SELECT * FROM forum_cases WHERE guild_id=? AND id=?", g.id, int(case_id))
        except (TypeError, ValueError):
            return ""
        if not c:
            return ""
        st = self.case_status(g, c)
        _dot, outcome = self.case_verdict(c, c["role"], st)
        return (f"ДЕЛО, ПО КОТОРОМУ СОСТАВЛЯЕМ ДОКУМЕНТ — «{c['title']}» ({c['url'] or 'без ссылки'}):\n"
                f"Вид: {c['kind'] or '?'}" + (f", №{c['case_no']}" if c["case_no"] else "") + "\n"
                f"Наш человек: {c['defendant']} — {ROLE_RU.get(c['role'], c['role'])}\n"
                f"Подал: {c['applicant'] or '?'}\nСтатус: {STATUS.get(st, st)}" +
                (f", итог: {outcome}" if st != "pending" else "") + f"\nСуть: {c['summary'] or '—'}\n"
                f"Текст заявления:\n{(c['body'] or '— не загружен')[:3000]}\n"
                f"Последний ответ / решение:\n{(c['decision'] or '—')[:1500]}")

    async def fetch_doc(self, g, url):
        """Закрытая тема форума аккаунтом семьи (для /база). → (название, текст, ссылка) или None (нет аккаунта)."""
        creds, tid = self.creds(g), thread_id(url)
        if not creds or not tid:
            return None
        async with self.net_lock:
            title, content = await self.client(g, creds).document(tid)
        if len(content) < 50:
            raise ValueError("В теме почти нет текста.")
        return title, content, thread_url(tid)

    # ---------- проверка человека: «проверь меня / Петю по форуму» ----------
    def identity(self, g, member, game_name=None, static=None):
        """Кто человек по игре — молча из того, что бот уже знает: анкета (ник + статик), ручной список форума,
        Discord-ник, прозвища. → (полные имена «Имя Фамилия», статики, как назвать в ответе)."""
        db = self.bot.db
        names, statics = [(game_name or "", False)], [re.sub(r"\D", "", str(static or ""))]  # (имя, строго?)
        if member is not None:
            for r in db.all("SELECT nick, static_id FROM applications WHERE guild_id=? AND user_id=? "
                            "ORDER BY id DESC LIMIT 5", g.id, member.id):
                names.append((r["nick"] or "", False))
                statics.append(str(r["static_id"] or ""))
            for r in db.all("SELECT name, static_id FROM forum_people WHERE guild_id=? AND user_id=?", g.id,
                            member.id):
                names.append((r["name"], False))
                statics.append(str(r["static_id"] or ""))
            # Discord-ник и прозвища — игровое имя, только если похоже на «Имя Фамилия» (с заглавных), а не «cool_guy»
            names.append((member.display_name.split("[")[0], True))
            statics += re.findall(r"(?<!\d)\d{4,7}(?!\d)", member.display_name)
            names += [(x, True) for x in (db.gget(g, f"alias:{member.id}") or "").split(",")]
        full, seen = [], set()
        for n, strict in names:
            n = " ".join(re.sub(r"[^A-Za-zА-Яа-яЁё\- ]", " ", norm(n).replace("\n", " ")).split())
            words = n.split()
            if len(words) < 2 or n.lower() in seen:  # искать можно только «Имя Фамилия»
                continue
            if strict and not all(w[0].isupper() for w in words[:2]):
                continue
            seen.add(n.lower())
            full.append(n)
        st = list(dict.fromkeys(x for x in statics if x and len(x) >= 3 and x.isdigit()))
        label = member.display_name if member is not None else (full[0] if full else (game_name or "?"))
        return full, st, label

    @staticmethod
    def _names_in(text, name):
        """«Имя Фамилия» (в любом падеже, латиницей) в тексте: фамилия + имя рядом с ней."""
        last = name.split()[-1].lower()
        rx = surname_rx(re.sub(r"(а|ой|ая|ий)$", "", last) if len(last) > 5 else last)
        first = name.split()[0].lower()
        return any(same_name(first, w.lower()) for m in (rx.finditer(text) if rx else [])
                   for w in beside(text, m.start(), m.end()))

    def person_hits(self, g, member, names, statics, cases=None, heads=None):
        """Дела форума, где фигурирует человек. → [(дело, роль)]: роль относительно ЭТОГО человека.
        cases/heads — заранее выбранные (сводка по семье проверяет многих подряд)."""
        db = self.bot.db
        if heads is None:
            heads = {p["user_id"] for p in self.people(g) if p["head"] and p["user_id"]}
        if cases is None:
            cases = db.all("SELECT * FROM forum_cases WHERE guild_id=? ORDER BY (status='pending') DESC, "
                           "updated_ts DESC", g.id)
        out = []
        for c in cases:
            dfd = norm(c["defendant"] or "")
            text = norm("\n".join([c["title"] or "", c["body"] or ""]))
            role = None
            if member is not None and (c["member_id"] == member.id or (c["head"] and member.id in heads)):
                role = c["role"]
            elif any(re.search(rf"(?<!\d){re.escape(s)}(?!\d)", dfd) for s in statics) or \
                    any(self._names_in(dfd, n) for n in names):
                role = c["role"]  # он и есть тот, на кого дело
            else:
                for s in statics:
                    if re.search(rf"(?<!\d){re.escape(s)}(?!\d)", text):
                        res = analyze(c["title"] or "", c["body"] or "", c["applicant"] or "", None,
                                      [{"name": names[0] if names else "", "static": s}])
                        role = res["role"] if res else "mention"
                        break
                if role is None:
                    for n in names:
                        if self._names_in(text, n) or self._names_in(norm(c["applicant"] or ""), n):
                            last = n.split()[-1].lower()
                            rx = surname_rx(re.sub(r"(а|ой|ая|ий)$", "", last) if len(last) > 5 else last)
                            res = analyze(c["title"] or "", c["body"] or "", c["applicant"] or "", rx,
                                          [{"name": n, "static": None}])
                            role = res["role"] if res else "mention"
                            break
            if role:
                out.append((c, role))
        return out

    def maybe_hits(self, g, names, statics, hits):
        """Дела против «Ульянова» без имени: ни к кому не привязаны, и кто это — из текста не понять. Человеку из семьи
        о таком говорим «возможно, про тебя», а не «чисто». Названо другое имя — дело не его."""
        rx, people = surname_rx(self.stem(g)), self.people(g)
        if not rx or not (any(rx.search(n) for n in names) or any(s == str(p["static"]) for p in people for s in statics)):
            return []
        known, out = {c["thread_id"] for c, _, _ in hits}, []
        for c in self.bot.db.all("SELECT * FROM forum_cases WHERE guild_id=? AND role='defendant' AND member_id IS NULL AND "
                                 "COALESCE(head, 0)=0 ORDER BY (status='pending') DESC, updated_ts DESC", g.id):
            if c["thread_id"] in known or not rx.search(norm(c["defendant"] or "")) or named_near(c["defendant"], rx):
                continue
            res = analyze(c["title"] or "", c["body"] or "", c["applicant"] or "", rx, people)
            if not res or not (res["who"] or named_near(res["name"], rx)):
                out.append(c)
        return out

    # ---------- статус дела для фильтра «не рассмотренные / рассмотренные» ----------
    def case_status(self, g, c):
        """Статус дела СЕЙЧАС. Раздел темы главнее: тему перенесли в «рассмотренные/отклонённые» — дело не открыто,
        даже если в записи дела ещё «на рассмотрении» (список раздела видели раньше, чем перечитали тему). Дальше —
        то, что бот вычитал из самой темы при чтении последних постов (префикс «Рассмотрено/Отказано», замок)."""
        t = self.bot.db.one("SELECT forum_id FROM forum_threads WHERE guild_id=? AND thread_id=?", g.id,
                            c["thread_id"])
        for fid in ((t["forum_id"] if t else None), c["forum_id"]):
            sec = SECTIONS.get(fid, ("", "", "pending"))[2] if fid else "pending"
            if sec != "pending":
                return sec
        return c["status"] or "pending"

    @staticmethod
    def status_fits(st, want):
        """open — только на рассмотрении; reviewed — рассмотрено/отклонено/закрыто; all — все."""
        if want == "open":
            return st == "pending"
        if want == "reviewed":
            return st != "pending"
        return True

    @staticmethod
    def case_verdict(c, role, st):
        """(кружок, короткий итог) для строки дела. На рассмотрении — ⚪ без итога. Решено — из кэша forum_cases
        (outcome/verdict, ИИ уже считал один раз); кэша ещё нет — эвристика по сохранённому ответу, без ИИ."""
        if st == "pending":
            return "⚪", STATUS["pending"]
        v, out = c["verdict"], c["outcome"]
        if not v or not out:
            out, v = guess_verdict(c["decision"] or c["result"] or "", st, c["role"], c["kind"])
        if role != c["role"]:  # роль именно этого человека (свидетель в чужом деле и т.п.)
            v = "neutral" if role in ("witness", "mention") else v
        return VERDICT_DOT.get(v, "🟡"), out

    def _case_line(self, c, role, st):
        sec = SECTIONS.get(c["forum_id"], ("раздел форума",))[0].split(" · ")[0]
        dot, out = self.case_verdict(c, role, st)
        return (f"{dot} {KIND_ICON.get(c['kind'], '⚖️')} {(c['kind'] or 'дело').capitalize()} · {sec} · "
                f"подал {c['applicant'] or '?'} — **{out}**\n"
                f"   [{c['title'][:70]}]({c['url']}) · {ROLE_RU.get(role, role)}")

    def person_report(self, g, member, game_name=None, static=None, self_check=True, status="all"):
        """Ответ на «проверь меня по форуму»: дела с ролью, статусом и ссылкой — или «чисто». Только реальные данные.
        status: open — только не рассмотренные, reviewed — только рассмотренные/отклонённые/закрытые, all — все."""
        db = self.bot.db
        status = status if status in WANT_RU else "all"
        names, statics, label = self.identity(g, member, game_name, static)
        you = "тебя" if self_check else label
        if not names and not statics:
            dn = member.display_name if member is not None else (game_name or "?")
            return (f"По нику «{dn}» не понять, кто {'ты' if self_check else 'это'} в игре, а анкеты с статиком нет. "
                    f"{'Кто ты' if self_check else 'Кто это'} по игре — Имя Фамилия и статик?")
        hits = [(c, role, self.case_status(g, c)) for c, role in self.person_hits(g, member, names, statics)]
        fit = [h for h in hits if self.status_fits(h[2], status)]
        last, why = self.trust(g)
        ident = ", ".join(names[:2]) + (f", static {statics[0]}" if statics else "")
        head = f"🔎 Форум по **{label}**" + (f" ({ident})" if ident else "") + \
            (f" — только {WANT_RU[status]}" if status != "all" else "") + ":"
        lines, size = [], 0
        for i, (c, role, st) in enumerate(fit[:8]):
            ln = self._case_line(c, role, st)
            if size + len(ln) > 1350:  # ответ режется на 1900 — не обрываем строку на полуслове
                lines.append(f"… и ещё {len(fit) - i} — все в канале «суды и жалобы»")
                break
            lines.append(ln)
            size += len(ln) + 1
        maybe = [(c, self.case_status(g, c)) for c in self.maybe_hits(g, names, statics, hits)]
        maybe = [(c, st) for c, st in maybe if self.status_fits(st, status)]
        asks = []
        for i, (c, st) in enumerate(maybe):
            ln = self._case_line(c, "defendant", st)
            if i == 3 or (i or size) and size + len(ln) > 1350:
                asks.append(f"… и ещё {len(maybe) - i} — в канале «суды и жалобы»")
                break
            asks.append(ln)
            size += len(ln) + 1
        asks = (f"❓ Возможно, про {you}: в деле только фамилия, без имени — уточните, кто это:\n" + "\n".join(asks)) if asks else ""
        titles = []
        known = {c["thread_id"] for c, _, _ in hits} | {c["thread_id"] for c, _ in maybe}
        for t in db.all("SELECT thread_id, title, forum_id FROM forum_threads WHERE guild_id=? ORDER BY last_ts DESC "
                        "LIMIT 2000", g.id):
            tt = norm(t["title"] or "")
            if t["thread_id"] not in known and \
                    self.status_fits(SECTIONS.get(t["forum_id"], ("", "", "pending"))[2], status) and \
                    (any(re.search(rf"(?<!\d){re.escape(s)}(?!\d)", tt) for s in statics)
                     or any(self._names_in(tt, n) for n in names)):
                titles.append(f"· [{t['title'][:70]}]({thread_url(t['thread_id'])})")
            if len(titles) >= 5:
                break
        if not last:
            return (head + "\n" + "".join(x + "\n" for x in (*lines, asks) if x) +
                    f"{self.never(why)}, так что «чисто» сказать не могу.")
        if lines:
            body = "\n".join(lines) + (f"\n⚠️ Нового могу не знать: {why}." if why else "")
        elif asks:
            body = f"⚠️ Нового могу не знать: {why}." if why else f"Других дел против {you} не вижу."
        elif why:
            what = f"{WANT_RU[status]} " if status != "all" else ""
            body = (f"Точно не скажу: {why}. В том, что удалось прочитать, {what}жалоб, исков и обращений против {you} нет — "
                    f"но целиком форум прочитан <t:{last}:R>.")
        else:
            what = f"{WANT_RU[status]} " if status != "all" else ""
            body = f"Чисто: {what}жалоб, исков и обращений против {you} не вижу."
            rest = len(hits) - len(fit)
            if rest:
                body += " " + OTHER_RU[status].format(n=rest)
        if asks:
            body = f"{body}\n{asks}" if lines else f"{asks}\n{body}"
        if titles:
            body += "\nУпоминается в заголовках тем:\n" + "\n".join(titles)
        rx = surname_rx(self.stem(g))
        note = f"\n-# Жалобы, суды и прокуратура, что бот видел на форуме · последняя проверка <t:{last}:R>"
        if not any(rx and rx.search(n) for n in names) and not any(
                s == str(p["static"]) for p in self.people(g) for s in statics):
            note += " · не из семьи: вижу только темы, где упомянута семья"
        return head + "\n" + body + note

    @staticmethod
    def never(why):
        return "Форум ещё ни разу не удалось прочитать — " + (
            why or "вход не настроен (владелец сервера: `/форум вход`)")

    def family_report(self, g, status="all"):
        """«На кого-то из семьи есть не рассмотренные жалобы?» — дела по ВСЕМ отслеживаемым: участники семьи (анкета,
        ник, статик), ручной список форума и дела, которые не удалось привязать к человеку. По людям, только реальное."""
        db = self.bot.db
        status = status if status in WANT_RU else "all"
        last, why = self.trust(g)
        what = f" — только {WANT_RU[status]}" if status != "all" else ""
        head = f"🔎 Форум по всей семье{what}:"
        if not last:
            return head + f"\n{self.never(why)}, так что «чисто у всех» сказать не могу."
        cases = db.all("SELECT * FROM forum_cases WHERE guild_id=? ORDER BY (status='pending') DESC, updated_ts DESC",
                       g.id)
        people = self.people(g)
        heads = {p["user_id"] for p in people if p["head"] and p["user_id"]}
        groups, taken = {}, set()
        checked = 0

        def add(label, c, role):
            taken.add(c["thread_id"])
            got = groups.setdefault(label, {})
            if c["thread_id"] not in got:
                got[c["thread_id"]] = (c, role, self.case_status(g, c))

        members = [m for m in self.bot.family_members(g) if not getattr(m, "bot", False)]
        ids = {m.id for m in members}
        for m in members:
            names, statics, label = self.identity(g, m)
            checked += 1
            for c, role in self.person_hits(g, m, names, statics, cases, heads):
                add(label, c, role)
        for r in db.all("SELECT name, static_id, user_id FROM forum_people WHERE guild_id=?", g.id):
            if r["user_id"] and r["user_id"] in ids:
                continue  # уже проверен как участник
            names, statics, label = self.identity(g, None, r["name"], r["static_id"])
            if not names and not statics:
                continue
            checked += 1
            for c, role in self.person_hits(g, None, names, statics, cases, heads):
                add(label, c, role)
        for c in cases:  # монитор хранит только дела, где фигурирует семья, — ничего не теряем
            if c["thread_id"] not in taken:
                label = c["defendant"] if c["role"] == "defendant" and (c["defendant"] or "—") != "—" \
                    else "без привязки к человеку"
                add(label, c, c["role"])
        fit, total = {}, 0
        for label, got in groups.items():
            total += len(got)
            rows = [h for h in got.values() if self.status_fits(h[2], status)]
            if rows:
                fit[label] = rows
        # сначала те, на кого открытые дела в роли ответчика
        order = sorted(fit, key=lambda k: (-sum(1 for _, r, s in fit[k] if r == "defendant" and s == "pending"),
                                           -sum(1 for _, r, _ in fit[k] if r == "defendant"), k.lower()))
        out = []
        size, shown = 0, 0
        for label in order[:12]:
            rows = fit[label]
            block = [f"**{label}**"] + ["  " + self._case_line(c, role, st) for c, role, st in rows[:4]]
            if len(rows) > 4:
                block.append(f"  … и ещё {len(rows) - 4}")
            text = "\n".join(block)
            if out and size + len(text) > 1450:  # ответ режется на 1900 — лучше честное «и ещё», чем обрыв
                break
            out.append(text)
            size += len(text) + 1
            shown += 1
        if len(order) > shown:
            out.append(f"… и ещё {len(order) - shown} чел. — все дела в канале «суды и жалобы»")
        if out:
            body = "\n".join(out) + (f"\n⚠️ Нового могу не знать: {why}." if why else "")
        elif why:
            w = f"{WANT_RU[status]} " if status != "all" else ""
            body = (f"Точно не скажу: {why}. В том, что удалось прочитать, {w}жалоб, исков и обращений ни на кого из семьи "
                    f"нет — но целиком форум прочитан <t:{last}:R>.")
        else:
            w = f"{WANT_RU[status]} " if status != "all" else ""
            body = f"Чисто у всех: {w}жалоб, исков и обращений ни на кого из семьи не вижу."
            if total:
                body += " " + OTHER_RU[status].format(n=len({t for got in groups.values() for t in got}))
        n_cases = len({c["thread_id"] for rows in fit.values() for c, _, _ in rows})
        note = (f"\n-# Дел: {n_cases} у {len(fit)} чел. · проверил {checked} чел. · жалобы, суды и прокуратура, что "
                f"бот видел на форуме · последняя проверка <t:{last}:R>")
        return head + "\n" + body + note

    def fresh_later(self, g, channel, member, game_name=None, static=None, self_check=True, status="all",
                    report=None):
        """«Посвежее»: проверка форума в фоне, потом — новый ответ в тот же канал. report — свой отчёт (сводка по
        семье), иначе отчёт по человеку."""
        if self.net_lock.locked():
            return "⏳ Форум как раз проверяется — если что-то всплывёт, придёт в канал дел."
        last = int(self.bot.db.gget(g, "forum:last") or 0)
        if time.time() - last < 180:
            return ("-# Форум проверял пару минут назад — данные свежие." if self.last_try_ok(g) else
                    "-# Пару минут назад форум прочитать не удалось — попробую ещё раз чуть позже.")

        async def run():
            await self.check_safe(g, manual=True)
            try:
                text = report() if report else self.person_report(g, member, game_name, static, self_check, status)
                top = "🔄 Свежая проверка:" if self.last_try_ok(g) else \
                    "⚠️ Свежая проверка не удалась, вот что известно с прошлых раз:"
                await channel.send(f"{top}\n{text}"[:1900])
            except discord.HTTPException:
                pass
            except Exception:  # noqa: BLE001
                log.exception("forumwatch: свежая проверка — отчёт не собрался")
        self.bot.spawn(run())
        return "🔄 Запустил свежую проверку форума — допишу сюда через пару минут."

    def remember(self, g, fid, it, cutoff):
        """Кэш темы из списка раздела. → [(case_id, новый статус, раздел)] для дел, у которых статус поменялся."""
        db = self.bot.db
        last = it["last_ts"] or int(time.time())
        row = db.one("SELECT * FROM forum_threads WHERE guild_id=? AND thread_id=?", g.id, it["id"])
        if row is None:
            db.q("INSERT INTO forum_threads(guild_id, thread_id, forum_id, title, author, last_ts, seen_ts) "
                 "VALUES(?,?,?,?,?,?,?)", g.id, it["id"], fid, it["title"], it["author"], last,
                 last if last < cutoff else 0)  # старьё при первом проходе не читаем
        else:
            db.q("UPDATE forum_threads SET forum_id=?, title=?, last_ts=? WHERE guild_id=? AND thread_id=?", fid,
                 it["title"], max(last, row["last_ts"] or 0), g.id, it["id"])
        c = db.one("SELECT id, status, forum_id FROM forum_cases WHERE guild_id=? AND thread_id=?", g.id, it["id"])
        if c:
            status = status_from(fid, it["prefix"], it["locked"])
            if status != c["status"] or fid != c["forum_id"]:
                return [(c["id"], status, fid)]
        return []

    async def read(self, g, client, tid, trow, rx, hrx, people, ignore, st):
        db = self.bot.db
        now = int(time.time())
        c = db.one("SELECT * FROM forum_cases WHERE guild_id=? AND thread_id=?", g.id, tid)
        if c:
            meta, posts = await client.thread(tid, latest=True)
            st["read"] += 1
            if c["forum_id"] is None and meta["forum_id"] and meta["forum_id"] not in SECTIONS \
                    and str(c["body"] or "").startswith(MANUAL):
                log.info("forumwatch: дело #%s — ссылка не на тему жалоб или судов, тему не читаем", c["id"])
                db.q("UPDATE forum_cases SET thread_id=?, checked_ts=? WHERE id=?", self.free_id(g), now, c["id"])
                return
            last = c["last_post_ts"] or 0
            new = [p for p in posts if p["ts"] > last] if last else []  # дело только что заведено/импорт — без спама
            status = status_from(meta["forum_id"] or c["forum_id"], meta["prefix"], meta["locked"])
            decision = c["decision"]
            if status != "pending" and posts:
                ans = [p for p in posts if p["author"] != (c["applicant"] or "")] or posts
                decision = ans[-1]["text"][:1500]
            top = max([p["ts"] for p in posts] + [last])
            was = c["status"]
            told = notified(c)
            fresh_status = status not in told  # о таком статусе ещё не говорили (смена туда-обратно — молча)
            told.add(status)
            db.q("UPDATE forum_cases SET last_post_ts=?, status=?, forum_id=COALESCE(?, forum_id), decision=?, "
                 "notified_status=?, checked_ts=?, updated_ts=? WHERE id=?", top, status, meta["forum_id"], decision,
                 ",".join(sorted(told)), now, now, c["id"])
            db.q("UPDATE forum_threads SET seen_ts=last_ts, tries=0 WHERE guild_id=? AND thread_id=?", g.id, tid)
            if c["role"] != "defendant":
                return
            if not c["message_id"]:
                await self.post_card(g, c["id"])
            c = db.one("SELECT * FROM forum_cases WHERE id=?", c["id"])
            # итог: новый пост с решением (или тема закрыта) — ИИ разбирает его один раз (result_post = id поста)
            res = None
            dp = decision_post(new if new else posts, c["applicant"], c["result_post"] or 0,
                               final=status in FINAL and (fresh_status or not c["result"]))
            if dp and (new or status in FINAL):
                res = await self.extract_result(g, c, posts, dp, status)
                db.q("UPDATE forum_cases SET result_post=?, result=COALESCE(?, result) WHERE id=?", dp["id"],
                     res, c["id"])
            loud = bool(new or fresh_status or (res and new))
            if not loud and not res:
                if status != was:
                    await self.refresh_card(g, c["id"])  # статус вернулся к уже сказанному — только карточка
                return  # ничего нового — молчим
            notes = []
            if fresh_status and status != "pending":
                notes.append(f"📌 Статус дела: **{STATUS.get(status, status)}** "
                             f"({SECTIONS.get(meta['forum_id'] or c['forum_id'], ('раздел форума',))[0]})")
            if res and (new or fresh_status):
                v = (db.one("SELECT verdict FROM forum_cases WHERE id=?", c["id"]) or {"verdict": None})["verdict"]
                dot = VERDICT_DOT.get(v, "🏁") if status in FINAL else "🏁"
                notes.append(f"{dot} **Итог:** {res}\n<{BASE}/posts/{dp['id']}/>")
            other = [p for p in new if not (res and dp and p["id"] == dp["id"])]
            if other:
                p = other[-1]
                more = f" (+ ещё {len(other) - 1})" if len(other) > 1 else ""
                notes.append(f"💬 Новый ответ{more}: **{p['author'] or 'кто-то'}** · <t:{p['ts']}:R>\n"
                             f"{p['text'][:300]}{'…' if len(p['text']) > 300 else ''}\n<{BASE}/posts/{p['id']}/>")
            if notes:
                st["upd"] += 1
            await self.refresh_card(g, c["id"], "\n\n".join(notes) if notes else None)
            return
        again = bool(trow and trow["seen_ts"])
        meta, posts = await client.thread(tid, latest=again)
        st["read"] += 1
        if again:
            posts = [p for p in posts if p["ts"] > trow["seen_ts"]]
        done = ("UPDATE forum_threads SET seen_ts=last_ts, tries=0 WHERE guild_id=? AND thread_id=?", g.id, tid)
        title = meta["title"] or (trow["title"] if trow else "")
        author = trow["author"] if trow else (posts[0]["author"] if posts else "")
        text = "\n\n".join(p["text"] for p in posts[:10])
        res = analyze(title, text, author, rx, people, hrx, ignore)
        if not res:
            db.q(*done)
            return
        fid = meta["forum_id"] or (trow["forum_id"] if trow else None)
        sec, kind = SECTIONS.get(fid, ("раздел форума", "жалоба", ""))[:2]
        info = await self.classify(g, title, text, author, sec, res, people)
        who = res["who"] or (None if res["unsure"] else find_person(people, info.get("who") or "", rx))
        head = bool(res["head"] or info.get("head") or (who and who.get("head")))
        defendant = (who["name"] if who else info.get("who") or res["name"]) or "—"
        if res["unsure"] and not who:  # «Алекс Ульянов», а в семье и Александр, и Алексей — не гадаем
            defendant = f"{defendant[:110]} — уточните, кто это"
        if head and not who:
            defendant = f"{defendant} (Глава семьи)"
        cur = db.q("INSERT OR IGNORE INTO forum_cases(guild_id, thread_id, forum_id, title, url, kind, role, defendant, "
                   "member_id, head, applicant, summary, case_no, status, body, last_post_ts, checked_ts, created_ts, "
                   "updated_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   g.id, tid, fid, title[:200], thread_url(tid), kind, info["role"], defendant[:150],
                   who.get("user_id") if who else None, int(head), (info.get("applicant") or author)[:100],
                   (info.get("summary") or title)[:300], info.get("case_no") or case_number(title),
                   status_from(fid, meta["prefix"], meta["locked"]), text[:4000],
                   max([p["ts"] for p in posts] or [now]), now, now, now)
        db.q(*done)  # «прочитано» — только когда дело записано: перезапуск посреди разбора тему не теряет
        if info["role"] == "defendant" and cur.lastrowid:
            st["new"] += 1
            status = status_from(fid, meta["prefix"], meta["locked"])
            db.q("UPDATE forum_cases SET notified_status=? WHERE id=?", status, cur.lastrowid)
            if status in FINAL:  # дело уже решено — итог сразу в карточку (одно сообщение, без отдельного поста)
                c = db.one("SELECT * FROM forum_cases WHERE id=?", cur.lastrowid)
                dp = decision_post(posts, c["applicant"], final=True)
                if dp:
                    res = await self.extract_result(g, c, posts, dp, status)
                    db.q("UPDATE forum_cases SET result_post=?, result=? WHERE id=?", dp["id"], res, c["id"])
            await self.post_card(g, cur.lastrowid, ping=True)
        elif cur.lastrowid:
            db.q("UPDATE forum_cases SET notified_status=status WHERE id=?", cur.lastrowid)

    async def extract_result(self, g, c, posts, dp, status):
        """Итог дела из поста с решением: ИИ (строгий JSON) → «что решили · наказание · кто». Без ИИ / решения нет —
        None (при закрытой теме — начало поста как есть)."""
        plain = (dp["text"][:300] + ("…" if len(dp["text"]) > 300 else "")) if status in FINAL else None
        tail = [p for p in posts if p["id"] <= dp["id"]][-4:] or [dp]
        text = "\n\n".join(f"[{p['author'] or '?'}]: {p['text'][:1500]}" for p in tail)
        data = await self.ask_verdict(g, c, text, status)
        sig = verdict_sig(c["decision"] or dp["text"])
        if not isinstance(data, dict) or not data.get("decided"):
            if status in FINAL:  # решение есть по разделу/замку, а ИИ нет или не понял — эвристика по ответу
                self.save_verdict(c, *guess_verdict(dp["text"], status, c["role"], c["kind"]), sig)
            return plain if (status in FINAL or not isinstance(data, dict)) else None
        self.save_verdict(c, *self.verdict_from(data, dp["text"], status, c), sig)
        parts = [str(data.get("outcome") or "").strip()[:300]]
        if str(data.get("penalty") or "").strip():
            parts.append("Наказание / итог: " + str(data["penalty"]).strip()[:150])
        if str(data.get("by") or "").strip():
            parts.append("Решил: " + str(data["by"]).strip()[:80])
        out = " · ".join(x for x in parts if x)
        return out or plain

    async def ask_verdict(self, g, c, text, status):
        """ИИ читает решающие посты → JSON (decided, outcome, short, verdict…) или None (ИИ нет / лимит / сеть)."""
        ai = self.bot.ai_for(g)
        if not getattr(ai, "on", False):
            return None
        try:
            return await ai.ask_json(RESULT.format(who=c["defendant"] or "член семьи",
                                                   role=ROLE_FOR_AI.get(c["role"], "ответчик / обвиняемый"),
                                                   status=STATUS.get(status, status)),
                                     f"Тема: {c['title']}\nСуть: {c['summary'] or '—'}\n\nСообщения:\n{text[:5000]}",
                                     max_tokens=350, light=True, smart=True)
        except Exception as e:  # noqa: BLE001 — лимит/сеть: без ИИ
            log.info("forumwatch: ИИ не вытащил итог (%s)", type(e).__name__)
            return None

    @staticmethod
    def verdict_from(data, text, status, c):
        """Ответ ИИ → (короткий итог, вердикт); кривое поле — добираем эвристикой, роль свидетеля — всегда neutral."""
        h_out, h_v = guess_verdict(text, status, c["role"], c["kind"])
        v = str(data.get("verdict") or "").strip().lower()
        v = v if v in VERDICT_DOT else h_v
        if c["role"] in ("witness", "mention"):
            v = "neutral"
        short = " ".join(str(data.get("short") or "").split())[:90] or \
            " ".join(str(data.get("outcome") or "").split())[:90] or h_out
        return short, v

    def save_verdict(self, c, outcome, verdict, sig):
        self.bot.db.q("UPDATE forum_cases SET outcome=?, verdict=?, verdict_for=? WHERE id=?", (outcome or "")[:120],
                      verdict if verdict in VERDICT_DOT else "neutral", sig, c["id"])

    async def fill_verdicts(self, g, limit=3):
        """Итог и вердикт для решённых дел, где их ещё нет (старые записи, свидетели/заявители — их тема не идёт через
        extract_result) или поменялся последний ответ. По сохранённому тексту решения, без сети; ИИ — один раз на
        решение, дальше берём из кэша."""
        db = self.bot.db
        done = 0
        for c in db.all("SELECT * FROM forum_cases WHERE guild_id=? AND COALESCE(decision, '')<>'' "
                        "ORDER BY updated_ts DESC LIMIT 200", g.id):
            st = self.case_status(g, c)
            sig = verdict_sig(c["decision"])
            if st not in FINAL or (c["verdict"] and c["verdict_for"] == sig):
                continue
            data = await self.ask_verdict(g, c, f"[ответ]: {c['decision'][:3000]}", st)
            if isinstance(data, dict) and data.get("decided"):
                self.save_verdict(c, *self.verdict_from(data, c["decision"], st, c), sig)
            else:
                self.save_verdict(c, *guess_verdict(c["decision"], st, c["role"], c["kind"]), sig)
            done += 1
            if done >= limit:
                break
        return done

    async def classify(self, g, title, text, author, section, res, people):
        """Роль члена семьи в теме: ИИ (строгий JSON), без ИИ или при ошибке — эвристика analyze()."""
        base = {"role": res["role"], "who": res["name"], "head": res["head"], "applicant": author,
                "summary": title[:150], "case_no": case_number(title)}
        ai = self.bot.ai_for(g)
        if not getattr(ai, "on", False):
            return base
        heads = [p["name"] for p in people if p.get("head")]
        system = CLASSIFY.format(family=self.bot.family(g).get("name") if hasattr(self.bot, "family") else config.FAMILY,
                                 stem=self.stem(g), head=", ".join(heads) or "неизвестно",
                                 titles=self.bot.db.gget(g, "forum:titles") or "—",
                                 people=", ".join(f"{p['name']} ({p['static'] or 'статик ?'})" for p in people)[:600]
                                 or "—")
        try:
            data = await ai.ask_json(system, f"Раздел: {section}\nЗаголовок: {title}\nАвтор темы: {author}\n\n"
                                             f"Текст:\n{text[:4000]}", max_tokens=350)
        except Exception as e:  # noqa: BLE001 — лимит/сеть: эвристика
            log.info("forumwatch: ИИ не разобрал тему (%s) — эвристика", type(e).__name__)
            return base
        if not isinstance(data, dict):
            return base
        out = dict(base)
        if data.get("role") in ROLE_RANK:
            out["role"] = data["role"]
        for k in ("who", "applicant", "summary", "case_no"):
            if isinstance(data.get(k), str) and data[k].strip():
                out[k] = data[k].strip()[:300]
        out["head"] = bool(data.get("head")) or base["head"]
        return out

    async def tell_owner(self, g):
        """Один раз: владельцу сервера в ЛС — без входа форум закрыт, нужен /форум вход."""
        db = self.bot.db
        if db.gget(g, "forum:nologin_told"):
            return
        db.gset(g, "forum:nologin_told", "1")
        text = ("⚖️ Форум-монитор: разделы жалоб и судов на forum.russia.online видны только после входа. "
                f"Введи общий аккаунт семьи на сервере «{g.name}»: `/форум вход` (только владелец сервера; бот только "
                "читает, пароль хранится зашифрованным).")
        owner = g.owner
        if owner is None and g.owner_id:
            try:
                owner = await self.bot.fetch_user(g.owner_id)
            except discord.HTTPException:
                owner = None
        if owner:
            try:
                await owner.send(text)
                return
            except discord.HTTPException:
                pass
        await self.alert(g, text)

    async def alert(self, g, text):
        ch = self.bot.ch(g, "botcmd") or self.bot.ch(g, "council_chat")
        if ch:
            try:
                await ch.send(text)
            except discord.HTTPException:
                pass

    @tasks.loop(minutes=1)
    @guarded
    async def watch_loop(self):
        db = self.bot.db
        for g in list(self.bot.home_guilds):
            if not self.bot.feature(g, "forum:watch") or db.gget(g, "forum:auth_fail"):
                continue
            if not projects.forum_ok(db, g.id):  # разделы форума известны не для всех проектов и серверов
                continue
            if time.time() < self.backoff.get(g.id, 0):
                continue
            if time.time() - int(db.gget(g, "forum:last") or 0) < self.interval(g) * 60:
                continue
            await self.check_safe(g)

    @watch_loop.before_loop
    async def before(self):
        await self.bot.wait_until_ready()

    # ---------- команды ----------
    async def deny(self, inter):
        await inter.response.send_message("⛔ Только Глава, заместитель или владелец сервера.", ephemeral=True)

    @group.command(name="вход", description="Общий аккаунт семьи на форуме — только владелец сервера (бот только читает)")
    async def account(self, inter: discord.Interaction):
        if inter.user.id != inter.guild.owner_id:
            return await inter.response.send_message("⛔ Вход на форум вводит только владелец сервера.", ephemeral=True)
        if not projects.forum_ok(self.bot.db, inter.guild.id):
            return await inter.response.send_message("ℹ️ " + projects.why_no_forum(self.bot.db, inter.guild.id) +
                                                     "\nПроект и сервер — в `/семья профиль`.", ephemeral=True)
        await inter.response.send_modal(AccountModal(self))

    @group.command(name="канал", description="Канал для карточек дел (без канала — создам «⚖・суды-и-жалобы»)")
    @app_commands.rename(channel="канал", lead_only="только_руководство")
    async def set_channel(self, inter: discord.Interaction, channel: discord.TextChannel = None,
                          lead_only: bool = False):
        if not is_manager(self.bot, inter):
            return await self.deny(inter)
        await inter.response.defer(ephemeral=True, thinking=True)
        g, db = inter.guild, self.bot.db
        if channel:
            db.gset(g, "ch:forumwatch", channel.id)
            db.gset(g, "chmap:forumwatch", "1")  # своё — сборка сервера не трогает
            ch = channel
        else:
            ch = await self.ensure_channel(g)
        if not ch:
            return await inter.followup.send("❌ Не смог создать канал — у бота нет прав. Укажи готовый канал.",
                                             ephemeral=True)
        if lead_only:
            try:
                for key in config.FAMILY_PLUS:
                    if key in config.LEAD:
                        continue
                    r = self.bot.role(g, key)
                    if r:
                        await ch.set_permissions(r, view_channel=False, reason="Суды и жалобы — только руководство")
                for key in config.LEAD:
                    r = self.bot.role(g, key)
                    if r:
                        await ch.set_permissions(r, view_channel=True, reason="Суды и жалобы — руководство")
                db.gset(g, "chmap:forumwatch", "1")
            except discord.HTTPException:
                return await inter.followup.send(f"⚠️ Канал {ch.mention} задан, но права поменять не смог.",
                                                 ephemeral=True)
        self.seed(g)
        await self.post_missing_cards(g)
        await inter.followup.send(f"✅ Карточки дел — в {ch.mention}" + (" (видит только руководство)." if lead_only
                                                                         else "."), ephemeral=True)

    @group.command(name="интервал", description="Как часто проверять форум (минут, 5–120)")
    @app_commands.rename(minutes="минут")
    async def set_interval(self, inter: discord.Interaction, minutes: app_commands.Range[int, 5, 120]):
        if not is_manager(self.bot, inter):
            return await self.deny(inter)
        self.bot.db.gset(inter.guild, "forum:interval", minutes)
        await inter.response.send_message(f"⏱ Проверяю форум раз в {minutes} мин.", ephemeral=True)

    @group.command(name="проверить", description="Проверить форум прямо сейчас")
    async def check_now(self, inter: discord.Interaction):
        if not self.bot.has(inter.user, config.LEAD) and inter.user.id != inter.guild.owner_id:
            return await self.deny(inter)
        if not self.creds(inter.guild):
            return await inter.response.send_message("Аккаунт форума не подключён: `/форум вход`.", ephemeral=True)
        if self.net_lock.locked():
            return await inter.response.send_message("⏳ Проверка уже идёт — результат будет в канале дел.",
                                                      ephemeral=True)
        await inter.response.defer(ephemeral=True, thinking=True)
        res = await self.check_safe(inter.guild, manual=True)
        await inter.followup.send(f"🔎 {res}", ephemeral=True)

    @group.command(name="дела", description="Активные дела против семьи (и тихий лог упоминаний)")
    @app_commands.rename(everything="с_упоминаниями")
    async def cases(self, inter: discord.Interaction, everything: bool = False):
        if not self.bot.has(inter.user, config.CORE):
            return await inter.response.send_message("⛔ Только для семьи.", ephemeral=True)
        g, db = inter.guild, self.bot.db
        self.seed(g)
        rows = db.all("SELECT * FROM forum_cases WHERE guild_id=? AND role='defendant' ORDER BY "
                      "(status='pending') DESC, updated_ts DESC LIMIT 20", g.id)
        lines = []
        for c in rows:
            link = f"[{c['title'][:70]}]({c['url']})"
            lines.append(f"{STATUS.get(c['status'], c['status'])[:2]} {KIND_ICON.get(c['kind'], '⚖️')} {link} — "
                         f"{('👑 ' if c['head'] else '') + (c['defendant'] or '?')[:50]}")
        if everything:
            quiet = db.all("SELECT * FROM forum_cases WHERE guild_id=? AND role<>'defendant' ORDER BY id DESC LIMIT 10",
                           g.id)
            if quiet:
                lines += ["", "**Тихий лог (не ответчик):**"] + [
                    f"· [{c['title'][:60]}]({c['url']}) — {c['defendant'] or '?'}: {ROLE_RU.get(c['role'], c['role'])}"
                    for c in quiet]
        last = self.trust(g)[0]
        state = ("🔴 вход не работает: " + db.gget(g, "forum:auth_fail")) if db.gget(g, "forum:auth_fail") else \
            ("🟢 слежу" if self.creds(g) and self.bot.feature(g, "forum:watch") else "⚪ выключено (`/форум вход`)")
        head = f"{state} · раз в {self.interval(g)} мин" + (f" · форум прочитан <t:{last}:R>" if last else
                                                                   " · форум ещё ни разу не прочитан")
        if db.gget(g, "forum:last_err"):
            head += f"\n⚠️ {db.gget(g, 'forum:last_err')}"
        await inter.response.send_message(embed=self.bot.embed("⚖️ Дела на форуме", head + "\n\n" + (
            "\n".join(lines) or "Дел против семьи не найдено."), config.COLOR, g), ephemeral=True)

    @group.command(name="исключения", description="Кого/что не отслеживать (через запятую; «-» — очистить)")
    @app_commands.rename(words="слова")
    async def ignore(self, inter: discord.Interaction, words: str = None):
        if not is_manager(self.bot, inter):
            return await self.deny(inter)
        db = self.bot.db
        if words:
            db.gset(inter.guild, "forum:ignore", "" if words.strip() == "-" else words.strip()[:500])
        cur = db.gget(inter.guild, "forum:ignore") or "—"
        await inter.response.send_message(f"🚫 Не отслеживаю темы со словами: {cur}", ephemeral=True)

    @group.command(name="должности", description="Должности Главы, жалобы на которые тоже ловить (через запятую)")
    @app_commands.rename(titles="должности")
    async def head_titles(self, inter: discord.Interaction, titles: str = None):
        if not is_manager(self.bot, inter):
            return await self.deny(inter)
        db = self.bot.db
        if titles:
            db.gset(inter.guild, "forum:titles", "" if titles.strip() == "-" else titles.strip()[:300])
        await inter.response.send_message(f"👑 Должности Главы: {db.gget(inter.guild, 'forum:titles') or '—'}",
                                          ephemeral=True)

    @people_group.command(name="список", description="Кого из семьи ищу на форуме")
    async def people_list(self, inter: discord.Interaction):
        if not self.bot.has(inter.user, config.CORE):
            return await inter.response.send_message("⛔ Только для семьи.", ephemeral=True)
        ps = self.people(inter.guild)
        lines = [f"{'👑 ' if p['head'] else '· '}{p['name']} · `{p['static'] or '—'}`"
                 + (f" · <@{p['user_id']}>" if p["user_id"] else "") for p in ps]
        await inter.response.send_message(embed=self.bot.embed(
            f"👥 Ищу на форуме: фамилия «{self.stem(inter.guild)}» во всех формах",
            ("\n".join(lines) or "Список пуст — ищу просто по фамилии.") +
            "\n\n-# Ростер берётся из ников и анкет семьи; добавить вручную — `/форум участники добавить`.",
            config.COLOR, inter.guild), ephemeral=True)

    @people_group.command(name="добавить", description="Добавить члена семьи для поиска на форуме")
    @app_commands.rename(name="имя_фамилия", static="статик", member="участник", head="глава")
    async def people_add(self, inter: discord.Interaction, name: str, static: str = None,
                         member: discord.Member = None, head: bool = False):
        if not is_manager(self.bot, inter):
            return await self.deny(inter)
        name = norm(name).replace("\n", " ")[:60]
        st = re.sub(r"\D", "", static or "")[:9] or None
        db = self.bot.db
        if head:
            db.q("UPDATE forum_people SET head=0 WHERE guild_id=?", inter.guild.id)
        db.q("INSERT OR REPLACE INTO forum_people(guild_id, name, static_id, user_id, head) VALUES(?,?,?,?,?)",
             inter.guild.id, name, st, member.id if member else None, int(head))
        await inter.response.send_message(f"✅ {'👑 ' if head else ''}{name} · `{st or '—'}`"
                                          + (f" · {member.mention}" if member else "") + " — ищу на форуме.",
                                          ephemeral=True)

    @people_group.command(name="убрать", description="Убрать из ручного списка")
    @app_commands.rename(name="имя_фамилия")
    async def people_del(self, inter: discord.Interaction, name: str):
        if not is_manager(self.bot, inter):
            return await self.deny(inter)
        n = self.bot.db.q("DELETE FROM forum_people WHERE guild_id=? AND name=?", inter.guild.id, name).rowcount
        await inter.response.send_message("🗑 Убрал." if n else "Такого в ручном списке нет.", ephemeral=True)

    @people_del.autocomplete("name")
    async def people_ac(self, inter: discord.Interaction, current: str):
        rows = self.bot.db.all("SELECT name FROM forum_people WHERE guild_id=? ORDER BY name", inter.guild.id)
        cur = (current or "").lower()
        return [app_commands.Choice(name=r["name"], value=r["name"]) for r in rows if cur in r["name"].lower()][:25]


async def setup(bot):
    await bot.add_cog(ForumWatch(bot))
