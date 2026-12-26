# -*- coding: utf-8 -*-
"""SQLite. Почти все данные привязаны к серверу семьи (guild_id) — так один бот обслуживает несколько семей.
Глобальное: settings (служебное: home_guild, whisper:*, tts:*…), ai_usage.
Настройки сервера (роли, каналы, панели…) — guild_settings, доступ через gget/gset."""
import contextlib
import logging
import os
import shutil
import sqlite3

import discord

log = logging.getLogger("family-bot.db")

SCHEMA_VERSION = 3  # v3: казна (treasury_tx), штрафы (fines) — новые таблицы, данные не трогаются

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS guild_settings(
    guild_id INTEGER, key TEXT, value TEXT, PRIMARY KEY(guild_id, key));
CREATE TABLE IF NOT EXISTS applications(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL DEFAULT 0, user_id INTEGER, nick TEXT,
    static_id TEXT, age_exp TEXT, reason TEXT, online TEXT, status TEXT DEFAULT 'exam',
    reviewer_id INTEGER, deny_reason TEXT, created_at TEXT, message_id INTEGER,
    exam_score INTEGER, exam_total INTEGER, exam_attempt INTEGER, exam_wrong TEXT,
    situational TEXT, ai_review TEXT, decided_at TEXT);
CREATE TABLE IF NOT EXISTS exam_questions(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL DEFAULT 0, question TEXT, options TEXT,
    answer INTEGER, topic TEXT, source TEXT, enabled INTEGER DEFAULT 1, created_at TEXT);
CREATE TABLE IF NOT EXISTS exam_attempts(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL DEFAULT 0, user_id INTEGER, score INTEGER,
    total INTEGER, passed INTEGER, training INTEGER DEFAULT 0, created_at TEXT);
CREATE TABLE IF NOT EXISTS mentorships(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL DEFAULT 0, newbie_id INTEGER, mentor_id INTEGER,
    thread_id INTEGER, message_id INTEGER, checklist TEXT, started_at TEXT, due_at TEXT, status TEXT DEFAULT 'active',
    asked INTEGER DEFAULT 0, voice_start INTEGER DEFAULT 0, closed_at TEXT);
CREATE TABLE IF NOT EXISTS temp_voice(
    channel_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL DEFAULT 0, owner_id INTEGER);
CREATE TABLE IF NOT EXISTS probes(
    guild_id INTEGER NOT NULL DEFAULT 0, user_id INTEGER, asked_by INTEGER, ts INTEGER DEFAULT 0, sensor TEXT,
    PRIMARY KEY(guild_id, user_id));
CREATE TABLE IF NOT EXISTS warns(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL DEFAULT 0, user_id INTEGER, moderator_id INTEGER,
    reason TEXT, created_at TEXT, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS activity(
    guild_id INTEGER NOT NULL DEFAULT 0, user_id INTEGER, voice_seconds INTEGER DEFAULT 0,
    messages INTEGER DEFAULT 0, last_seen TEXT, week_voice INTEGER DEFAULT 0, week_messages INTEGER DEFAULT 0,
    PRIMARY KEY(guild_id, user_id));
CREATE TABLE IF NOT EXISTS events(
    message_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL DEFAULT 0, data TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS vacations(
    guild_id INTEGER NOT NULL DEFAULT 0, user_id INTEGER, until TEXT, reason TEXT, PRIMARY KEY(guild_id, user_id));
CREATE TABLE IF NOT EXISTS flags(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL DEFAULT 0, user_id INTEGER, channel_id INTEGER,
    message_id INTEGER, content TEXT, category TEXT, reason TEXT, status TEXT DEFAULT 'open', created_at TEXT);
CREATE TABLE IF NOT EXISTS kb_docs(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL DEFAULT 0, title TEXT, url TEXT, category TEXT,
    content TEXT, added_by INTEGER, added_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS chronicle(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL DEFAULT 0, kind TEXT, text TEXT, user_id INTEGER,
    created_at TEXT);
CREATE TABLE IF NOT EXISTS relations(
    guild_id INTEGER NOT NULL DEFAULT 0, family TEXT, status TEXT, note TEXT, updated_by INTEGER, updated_at TEXT,
    PRIMARY KEY(guild_id, family));
CREATE TABLE IF NOT EXISTS treaties(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL DEFAULT 0, family TEXT, title TEXT, terms TEXT,
    until TEXT, created_by INTEGER, created_at TEXT, message_id INTEGER, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS negotiations(
    channel_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL DEFAULT 0, family TEXT, requester_id INTEGER,
    purpose TEXT, created_at TEXT, status TEXT DEFAULT 'open');
CREATE TABLE IF NOT EXISTS blacklist(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL DEFAULT 0, discord_id INTEGER, static_id TEXT,
    nick TEXT, reason TEXT, added_by INTEGER, created_at TEXT, until TEXT, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS market(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL DEFAULT 0, user_id INTEGER, kind TEXT,
    category TEXT, title TEXT, price TEXT, price_num INTEGER, description TEXT, message_id INTEGER,
    status TEXT DEFAULT 'active', created_at TEXT, bumped_at TEXT, sold_price INTEGER, sold_at TEXT,
    has_image INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS streams(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL DEFAULT 0, user_id INTEGER, platform TEXT,
    title TEXT, url TEXT, game TEXT, started_at TEXT, ended_at TEXT, message_id INTEGER, channel_id INTEGER,
    manual INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS appeals(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL DEFAULT 0, user_id INTEGER, kind TEXT,
    anon INTEGER, topic TEXT, text TEXT, status TEXT DEFAULT 'open', thread_id INTEGER, message_id INTEGER,
    created_at TEXT, closed_by INTEGER, closed_at TEXT);
CREATE TABLE IF NOT EXISTS persona(
    guild_id INTEGER NOT NULL DEFAULT 0, user_id INTEGER, score INTEGER DEFAULT 0, notes TEXT DEFAULT '[]',
    updated TEXT, PRIMARY KEY(guild_id, user_id));
CREATE TABLE IF NOT EXISTS ai_usage(day TEXT PRIMARY KEY, calls INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS ai_cost(  -- расход Claude (core/aicost); own: 1 — свой ключ семьи, 0 — ключ хоста
    day TEXT, guild_id INTEGER NOT NULL DEFAULT 0, model TEXT, kind TEXT, own INTEGER NOT NULL DEFAULT 0,
    calls INTEGER DEFAULT 0, tin INTEGER DEFAULT 0, tout INTEGER DEFAULT 0, cread INTEGER DEFAULT 0,
    cwrite INTEGER DEFAULT 0, searches INTEGER DEFAULT 0, usd REAL DEFAULT 0,
    PRIMARY KEY(day, guild_id, model, kind, own));
CREATE TABLE IF NOT EXISTS treasury_tx(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, user_id INTEGER, actor_id INTEGER,
    amount INTEGER NOT NULL, kind TEXT NOT NULL, reason TEXT, ts INTEGER NOT NULL);  -- kind: in | out | due
CREATE TABLE IF NOT EXISTS fines(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, actor_id INTEGER,
    amount INTEGER NOT NULL, reason TEXT, paid INTEGER DEFAULT 0, ts INTEGER NOT NULL, paid_ts INTEGER,
    reminded INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS ix_treasury_g ON treasury_tx(guild_id, kind, ts);
CREATE INDEX IF NOT EXISTS ix_fines_g ON fines(guild_id, paid);
CREATE INDEX IF NOT EXISTS ix_applications_g ON applications(guild_id, user_id);
CREATE INDEX IF NOT EXISTS ix_warns_g ON warns(guild_id, user_id);
CREATE INDEX IF NOT EXISTS ix_market_g ON market(guild_id, status);
CREATE INDEX IF NOT EXISTS ix_mentorships_g ON mentorships(guild_id, status);
"""

# Колонки, которые могли появиться в новых версиях (для старых баз)
MIGRATIONS = {
    "applications": {"exam_score": "INTEGER", "exam_total": "INTEGER", "exam_attempt": "INTEGER",
                     "exam_wrong": "TEXT", "situational": "TEXT", "ai_review": "TEXT", "decided_at": "TEXT",
                     "manual": "INTEGER DEFAULT 0",
                     "archived": "INTEGER DEFAULT 0",
                     "exam_skipped": "INTEGER DEFAULT 0", "exam_skip_by": "INTEGER",
                     "sensor": "TEXT"},  # итог «Подтвердить Discord» (core/webverify): {t, n, hits, bad, asked}; тест пропущен по решению HR
    "exam_attempts": {"details": "TEXT", "app_id": "INTEGER"},  # details — JSON: вопрос, варианты, ответ, верный  # 1 — карточка перенесена из «заявок» в архив  # 1 — принят вручную, минуя экзамен
    "mentorships": {"reminded": "INTEGER DEFAULT 0",  # 1 — напомнили на середине срока, 2 — за сутки до конца
                    "asked_ts": "INTEGER DEFAULT 0",  # когда последний раз просили решить судьбу новичка
                    # сколько раз напоминали о решении и где стоит последняя карточка с кнопками
                    "asks": "INTEGER DEFAULT 0", "card_ch": "INTEGER", "card_msg": "INTEGER",
                    # role_off: 1 — срок закрыт, потому что сняли роль новичка (вернут — пойдёт дальше); уход с сервера — 0
                    # вопрос новичка ждёт наставника: ответить в (unix; 0 — вопросов нет) и id первого вопроса без ответа
                    "ask_at": "INTEGER DEFAULT 0", "ask_msg": "INTEGER",
                    "role_off": "INTEGER DEFAULT 0"},
    "warns": {"closed": "TEXT"},  # почему не действует: removed — сняло руководство, expired — сгорел сам; пусто — старая запись
    "events": {"created_at": "TEXT"},
    # private: 1 — закрытый стрим, пусто — комната старше этой колонки; panel_id: сообщение с кнопками, пусто — ещё не
    # ставили, 0 — удалили руками
    "temp_voice": {"private": "INTEGER", "panel_id": "INTEGER"},
}

# Альянс убран из бота (2026.11.29) — его таблицы и настройки удаляются из старых баз при старте
DROPPED_TABLES = ("alliance_families", "alliance_votes", "alliance_ballots", "alliance_bl", "alliance_log",
                  # слежка за онлайном и журнал Telegram: стереть разрешил владелец 25.12.2026
                  "presence_log", "watch_targets", "tg_sessions", "tg_state", "tg_gaps")
DROPPED_SETTINGS = ("DELETE FROM settings WHERE key='alliance_charter' OR key LIKE 'hub:%' OR key='presence:alive' "
                    "OR key LIKE 'watch:%'")

# ---- миграция v1 → v2 (всё на guild_id) ----
# Таблицы, в которые просто добавляется колонка guild_id (первичный ключ не меняется)
ADD_GID = ["applications", "exam_questions", "exam_attempts", "mentorships", "temp_voice", "warns", "events", "flags",
           "kb_docs", "chronicle", "treaties", "negotiations", "blacklist", "market", "streams", "appeals"]
# Таблицы, где ключ был «один на всех» (user_id/family) — пересоздаются с ключом (guild_id, …)
REBUILD = {
    "activity": ("user_id, voice_seconds, messages, last_seen, week_voice, week_messages"),
    "vacations": ("user_id, until, reason"),
    "relations": ("family, status, note, updated_by, updated_at"),
    "persona": ("user_id, score, notes, updated"),
}
# Глобальные ключи settings (остальные переезжают в guild_settings домашнего сервера)
GLOBAL_KEYS = ("home_guild", "bot_avatar_set")  # аватар — у бота один на всех
GLOBAL_PREFIXES = ("whisper:", "tts:", "update:", "dev:", "host:", "web:", "bill:")  # host: — продление хостинга; tts:voice в settings — голос «для всех» по умолчанию; свой у семьи — в guild_settings
ORPHAN = -1  # guild_id «ещё не знаем, чей» — проставится, когда бот узнает свой сервер


def is_global_key(key):
    return key in GLOBAL_KEYS or key.startswith(GLOBAL_PREFIXES)


class DB:
    def __init__(self, path, home_gid=0):
        self.path = path
        self._tx = False  # идёт блок tx(): отдельные записи не фиксируем
        self.c = sqlite3.connect(path)
        self.c.row_factory = sqlite3.Row
        if path != ":memory:":
            # WAL: запись не блокирует чтение и не делает fsync на каждый коммит — бот не тормозит на частых записях
            try:
                self.c.execute("PRAGMA journal_mode=WAL")
                self.c.execute("PRAGMA synchronous=NORMAL")
            except sqlite3.Error as e:
                log.warning("WAL не включился: %s", e)
        self._migrate_legacy(home_gid)
        self.c.executescript(SCHEMA)
        gone = [t for t in DROPPED_TABLES if self._cols(t)]
        for t in gone:
            self.c.execute(f"DROP TABLE IF EXISTS {t}")
        self.c.execute(DROPPED_SETTINGS)
        for table, cols in MIGRATIONS.items():
            have = self._cols(table)
            for col, typ in cols.items():
                if col not in have:
                    self.c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        self.c.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        self.c.commit()
        if gone and path != ":memory:":
            try:  # стёртое не остаётся ни в свободных страницах файла, ни в журнале рядом с ним
                self.c.execute("VACUUM")
                self.c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error as e:
                log.warning("Сжать базу после удаления таблиц не вышло: %s", e)

    # ---------- миграции ----------
    def _cols(self, table):
        return {r["name"] for r in self.c.execute(f"PRAGMA table_info({table})")}

    def _has_table(self, table):
        return bool(self.c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())

    def _migrate_legacy(self, home_gid):
        """Старая база (без guild_id) → всё привязываем к домашнему серверу. Один раз, в одной транзакции,
        перед этим — копия файла базы рядом (*.bak-v1)."""
        if self.c.execute("PRAGMA user_version").fetchone()[0] >= SCHEMA_VERSION:
            return
        if not self._has_table("applications") or "guild_id" in self._cols("applications"):
            return  # новая (пустая) база или уже мигрирована
        if not home_gid:
            r = self.c.execute("SELECT value FROM settings WHERE key='home_guild'").fetchone()
            home_gid = int(r[0]) if r and str(r[0]).isdigit() else 0
        gid = home_gid or ORPHAN
        if self.path != ":memory:" and os.path.isfile(self.path):
            bak = self.path + ".bak-v1"
            if not os.path.exists(bak):
                shutil.copy2(self.path, bak)
                log.warning("Копия базы перед миграцией: %s", bak)
        log.warning("Миграция базы на мультисемейность (guild_id=%s)…", gid)
        c = self.c
        try:
            c.execute("BEGIN")
            for t in ADD_GID:
                if self._has_table(t) and "guild_id" not in self._cols(t):
                    c.execute(f"ALTER TABLE {t} ADD COLUMN guild_id INTEGER NOT NULL DEFAULT 0")
                    c.execute(f"UPDATE {t} SET guild_id=?", (gid,))
            # общие правила проекта (ООС) — для всех семей; остальное — домашнего сервера
            c.execute("UPDATE kb_docs SET guild_id=0 WHERE category='ooc'")
            for t, cols in REBUILD.items():
                if not self._has_table(t) or "guild_id" in self._cols(t):
                    continue
                c.execute(f"ALTER TABLE {t} RENAME TO {t}_v1")
            # новые таблицы создаём из SCHEMA, затем переносим данные
            for stmt in SCHEMA.split(";"):
                s = stmt.strip()
                if s.startswith("CREATE TABLE") and any(f" {t}(" in s for t in list(REBUILD) + ["guild_settings"]):
                    c.execute(s)
            for t, cols in REBUILD.items():
                if self._has_table(f"{t}_v1"):
                    c.execute(f"INSERT INTO {t}(guild_id, {cols}) SELECT ?, {cols} FROM {t}_v1", (gid,))
                    c.execute(f"DROP TABLE {t}_v1")
            for r in c.execute("SELECT key, value FROM settings").fetchall():
                if not is_global_key(r["key"]):
                    c.execute("INSERT OR REPLACE INTO guild_settings(guild_id, key, value) VALUES(?,?,?)",
                              (gid, r["key"], r["value"]))
                    c.execute("DELETE FROM settings WHERE key=?", (r["key"],))
            c.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            log.exception("Миграция базы не удалась — откатил, база не изменена")
            raise
        log.warning("Миграция базы завершена.")

    def adopt_orphans(self, gid):
        """Если при миграции свой сервер был неизвестен — отдаём ему «ничьи» данные."""
        if not gid:
            return
        n = 0
        for t in ADD_GID + list(REBUILD) + ["guild_settings"]:
            n += self.c.execute(f"UPDATE {t} SET guild_id=? WHERE guild_id=?", (gid, ORPHAN)).rowcount
        self.c.commit()
        if n:
            log.warning("Данные старой базы привязаны к серверу %s (%d строк)", gid, n)

    # ---------- запросы ----------
    def q(self, sql, *args):
        cur = self.c.execute(sql, args)
        if not self._tx:
            self.c.commit()
        return cur

    @contextlib.contextmanager
    def tx(self):
        """Несколько записей как одна: либо все, либо ни одной. Внутри — НИКАКИХ await: соединение у бота одно, и чужая запись,
        сделанная за это время, попала бы в эту же операцию (и откатилась бы вместе с ней)."""
        if self._tx:  # вложенный блок — часть внешнего
            yield
            return
        self.c.commit()
        self.c.execute("BEGIN IMMEDIATE")
        self._tx = True
        try:
            yield
            self.c.commit()
        except BaseException:
            self.c.rollback()
            raise
        finally:
            self._tx = False

    @contextlib.contextmanager
    def reader(self):
        """Отдельное соединение «только читать» — для долгих подсчётов в потоке (`to_thread`): основное туда нельзя. Открывать
        в том же потоке, где читаем. База в памяти второго соединения не даёт — вернём себя (считать в главном цикле)."""
        if self.path == ":memory:":
            yield self
            return
        r = DB.__new__(DB)
        r.path, r._tx = self.path, False
        r.c = sqlite3.connect(self.path, timeout=10)
        try:
            r.c.row_factory = sqlite3.Row
            r.c.execute("PRAGMA query_only=1")
            yield r
        finally:
            r.c.close()

    def one(self, sql, *args):
        return self.c.execute(sql, args).fetchone()

    def all(self, sql, *args):
        return self.c.execute(sql, args).fetchall()

    # ---------- глобальные настройки (служебное) ----------
    def get(self, key, default=None):
        r = self.one("SELECT value FROM settings WHERE key=?", key)
        return r["value"] if r else default

    def set(self, key, value):
        self.q("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               key, str(value))

    # ---------- настройки сервера ----------
    def gget(self, gid, key, default=None):
        r = self.one("SELECT value FROM guild_settings WHERE guild_id=? AND key=?", gid_of(gid), key)
        return r["value"] if r else default

    def gset(self, gid, key, value):
        self.q("INSERT INTO guild_settings(guild_id,key,value) VALUES(?,?,?) "
               "ON CONFLICT(guild_id,key) DO UPDATE SET value=excluded.value", gid_of(gid), key, str(value))

    def gdel(self, gid, key):
        self.q("DELETE FROM guild_settings WHERE guild_id=? AND key=?", gid_of(gid), key)

    def touch(self, gid, uid, voice=0, msgs=0):
        now = discord.utils.utcnow().isoformat()
        self.q("""INSERT INTO activity(guild_id, user_id, voice_seconds, messages, last_seen, week_voice, week_messages)
                  VALUES(?,?,?,?,?,?,?)
                  ON CONFLICT(guild_id, user_id) DO UPDATE SET voice_seconds=voice_seconds+excluded.voice_seconds,
                  messages=messages+excluded.messages, last_seen=excluded.last_seen,
                  week_voice=week_voice+excluded.week_voice, week_messages=week_messages+excluded.week_messages""",
               gid_of(gid), uid, voice, msgs, now, voice, msgs)


def gid_of(g):
    """guild / member / interaction / message / int → ID сервера (int)."""
    if isinstance(g, int):
        return g
    if isinstance(g, (discord.Guild, discord.Object)):
        return g.id
    guild = getattr(g, "guild", None)
    if guild is not None:
        return guild.id
    gid = getattr(g, "guild_id", None)
    if isinstance(gid, int):
        return gid
    raise TypeError(f"Не могу определить сервер из {type(g).__name__}")
