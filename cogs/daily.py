# -*- coding: utf-8 -*-
"""Ежедневные дела бота.
• Резервная копия базы — раз в сутки владельцу сервера в ЛС (в базе есть авторы анонимных обращений, поэтому
  в каналы сервера её не кладём). Плюс полная копия на самом хосте (папка backups/, последние 7 дней).
• Восстановление — /бот копия восстановить_из:<дата> или файл:<zip из ЛС> (владелец домашнего сервера, с
  подтверждением): перед заменой — снимок текущей базы, ключи ИИ/форума/GitHub сохраняются, затем перезапуск.
• Сводка Главе в ЛС раз в N суток (/настройки → «Числа»: digest_days): заявки, обращения, испытательные сроки, неактив, выговоры.
• Выговоры снимаются сами через N дней без новых выговоров (warn_days)."""
import asyncio
import datetime as dt
import errno
import importlib.util
import io
import json
import logging
import os
import shutil
import sqlite3
import struct
import tempfile
import time
import zipfile

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core import config, livepanel, secret
from core.botcore import guarded, now, parse_dt, safe_dm, staff_only

LZMA = importlib.util.find_spec("_lzma") is not None  # Python изредка собирают без него
if LZMA:
    import lzma

log = logging.getLogger("family-bot.daily")
BACKUP_HOUR = 2    # UTC: 05:00 по Москве
DIGEST_HOUR = 7    # UTC: 10:00 по Москве
INACTIVE_DAYS = 5


BACKUP_DIR = os.path.join(os.path.dirname(os.path.abspath(config.DB_PATH)), "backups")
KEEP_HOST = 7
BACKUP_TRIES = 3  # попыток копии для ЛС за сутки, раз в час
TMP_PREFIX = "tmp-copy-"  # рабочие папки make_backup внутри backups/
# LZMA жмёт базу заметно лучше Deflate (вложение в ЛС — до 10 МБ)
ZIP_METHOD = zipfile.ZIP_LZMA if LZMA else zipfile.ZIP_DEFLATED


class LightLzma:
    """Сжатие LZMA для zip с маленьким словарём: у zipfile настройка одна — самая тяжёлая (≈95 МБ памяти, минута
    процессора хостинга). Здесь около 20 МБ и впятеро быстрее, а открывает такой архив любой распаковщик."""
    DICT = 2 << 20

    def __init__(self):
        flt = {"id": lzma.FILTER_LZMA1, "preset": 2, "dict_size": self.DICT, "lc": 3, "lp": 0, "pb": 2}
        self.head = struct.pack("<BBHBI", 9, 4, 5, (2 * 5 + 0) * 9 + 3, self.DICT)  # версия, длина и свойства — по формату zip
        self.c = lzma.LZMACompressor(lzma.FORMAT_RAW, filters=[flt])

    def compress(self, data):
        head, self.head = self.head, b""
        return head + self.c.compress(data)

    def flush(self):
        return self.compress(b"") + self.c.flush()


def zip_base(path):
    """Файл базы → zip в памяти."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", ZIP_METHOD) as z:
        info = zipfile.ZipInfo.from_file(path, "family.db")
        info.compress_type = ZIP_METHOD
        with open(path, "rb") as src, z.open(info, "w") as dst:
            if LZMA:
                dst._compressor = LightLzma()
            shutil.copyfileobj(src, dst, 1 << 20)
    buf.seek(0)
    return buf


def sweep(folder=BACKUP_DIR):
    """Недоделанные копии: бот упал или хостинг его остановил посреди работы — место они занимают зря."""
    try:
        junk = [f for f in os.listdir(folder) if f.startswith(TMP_PREFIX) or f.endswith(".db.tmp")]
    except OSError:
        return
    for f in junk:
        path = os.path.join(folder, f)
        try:
            if os.path.isdir(path):
                shutil.rmtree(path)
            else:
                os.remove(path)
        except OSError as e:
            log.warning("Не убрал остаток прошлой копии %s: %s", f, e)


def host_backup(path, folder=BACKUP_DIR, name=None, keep=KEEP_HOST, spare=None):
    """Полная копия базы на хосте (вместе с ключами — она лежит там же, где сама база). Старше keep дней — удаляем.
    spare — файл, который трогать нельзя: из него сейчас будут восстанавливать."""
    os.makedirs(folder, exist_ok=True)
    name = name or f"family-{now().date().isoformat()}.db"
    dst_path = os.path.join(folder, name)
    tmp = dst_path + ".tmp"
    src = sqlite3.connect(path)
    try:
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    os.replace(tmp, dst_path)
    for prefix, n in (("family-", keep), ("prerestore-", 2)):
        old = sorted(f for f in os.listdir(folder) if f.startswith(prefix) and f.endswith(".db"))
        for f in old[:-n]:
            if spare and os.path.abspath(os.path.join(folder, f)) == os.path.abspath(spare):
                continue
            try:
                os.remove(os.path.join(folder, f))
            except OSError:
                pass
    return dst_path


def host_backups(folder=BACKUP_DIR):
    """Копии на хосте, новые первыми: [(имя файла, дата)]."""
    try:
        files = sorted((f for f in os.listdir(folder) if f.startswith("family-") and f.endswith(".db")), reverse=True)
    except OSError:
        return []
    return [(f, f[len("family-"):-3]) for f in files]


def undo_points(folder=BACKUP_DIR):
    """Снимки «до восстановления», новые первыми: [(имя файла, когда сделан)]."""
    try:
        files = sorted((f for f in os.listdir(folder) if f.startswith("prerestore-") and f.endswith(".db")), reverse=True)
    except OSError:
        return []
    return [(f, f[len("prerestore-"):-3]) for f in files]


def one_family(path):
    """Это копия, где оставлены данные одной семьи? У копий без пометки (прежних версий) в settings пусто: в полной базе там
    хотя бы номер главного сервера."""
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        if c.execute("SELECT 1 FROM sqlite_master WHERE name=?", (INFO,)).fetchone():
            return c.execute("SELECT kind FROM backup_info").fetchone()[0] == "family"
        return not c.execute("SELECT 1 FROM settings LIMIT 1").fetchone()
    finally:
        c.close()


def check_copy(path):
    """Файл — целая база этого бота? Иначе ValueError с понятной причиной."""
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        raise ValueError("файл не открывается как база") from None
    try:
        if c.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("файл повреждён")
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"guild_settings", "settings", "applications"} <= tables:
            raise ValueError("это не база этого бота")
    except sqlite3.DatabaseError:
        raise ValueError("файл не открывается как база") from None
    finally:
        c.close()


def restore_into(conn, path):
    """Заменить содержимое живой базы копией. Секреты (ключи ИИ, форум, токен GitHub) берём из ТЕКУЩЕЙ базы: в копиях из
    ЛС их нет, а в копиях с хоста они могут быть старыми и уже нечитаемыми. Из копии — только то, чего в текущей нет или
    что в ней не читается."""
    check_copy(path)
    keys = SECRET_GUILD_KEYS + tuple(k for ks in SECRET_WITH.values() for k in ks)
    now_g = {(r[0], r[1]): r[2] for r in conn.execute("SELECT guild_id, key, value FROM guild_settings WHERE key IN "
                                                      f"({','.join('?' * len(keys))})", keys)}
    now_all = {r[0]: r[1] for r in conn.execute("SELECT key, value FROM settings WHERE key IN "
                                                f"({','.join('?' * len(SECRET_KEYS))})", SECRET_KEYS)}
    conn.commit()
    src = sqlite3.connect(path)
    try:
        src.backup(conn)
    finally:
        src.close()
    drop_jobs(conn)
    conn.execute(f"DROP TABLE IF EXISTS {INFO}")  # пометка копии — живой базе она ни к чему
    for (gid, key), value in now_g.items():
        if key not in SECRET_GUILD_KEYS or not secret.decrypt(value) and conn.execute(
                "SELECT 1 FROM guild_settings WHERE guild_id=? AND key=?", (gid, key)).fetchone():
            continue
        for k in (key, *SECRET_WITH.get(key, ())):
            conn.execute("DELETE FROM guild_settings WHERE guild_id=? AND key=?", (gid, k))
            if (gid, k) in now_g:
                conn.execute("INSERT INTO guild_settings(guild_id, key, value) VALUES(?,?,?)", (gid, k, now_g[gid, k]))
    for key in ACCESS_KEYS:  # ключ отозвали или заменили — старая копия с хоста не должна его оживить
        if key not in now_all:
            conn.execute("DELETE FROM settings WHERE key=?", (key,))
    for key, value in now_all.items():
        if not secret.decrypt(value) and conn.execute("SELECT 1 FROM settings WHERE key=?", (key,)).fetchone():
            continue
        conn.execute("DELETE FROM settings WHERE key=?", (key,))
        conn.execute("INSERT INTO settings(key, value) VALUES(?,?)", (key, value))
    conn.commit()


def unpack_upload(data: bytes, folder):
    """Вложение из ЛС (zip с family.db или сам .db) → путь к файлу базы во folder."""
    path = os.path.join(folder, "upload.db")
    if data[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = [n for n in z.namelist() if n.endswith(".db")]
            if not names:
                raise ValueError("в архиве нет файла базы")
            if z.getinfo(names[0]).file_size > 200 * 1024 * 1024:
                raise ValueError("база в архиве слишком большая")
            with open(path, "wb") as f:
                f.write(z.read(names[0]))
    else:
        with open(path, "wb") as f:
            f.write(data)
    return path


def drop(folder):
    """Убрать папку с загруженной копией: в ней вся база."""
    if folder:
        shutil.rmtree(folder, ignore_errors=True)


class RestoreConfirm(discord.ui.View):
    def __init__(self, cog, user_id, path, label, folder=None):
        super().__init__(timeout=120)
        self.cog, self.user_id, self.path, self.label, self.folder = cog, user_id, path, label, folder

    async def on_timeout(self):
        drop(self.folder)

    async def interaction_check(self, inter):
        return inter.user.id == self.user_id

    @discord.ui.button(label="Да, восстановить", style=discord.ButtonStyle.danger, emoji="♻️")
    async def yes(self, inter: discord.Interaction, _):
        self.stop()
        await inter.response.edit_message(content=f"♻️ Восстанавливаю базу из «{self.label}»…", view=None)
        await self.cog.do_restore(inter, self.path, self.label, self.folder)

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.secondary)
    async def no(self, inter: discord.Interaction, _):
        self.stop()
        drop(self.folder)
        await inter.response.edit_message(content="Отменил — база не тронута.", view=None)


SECRET_GUILD_KEYS = ("forum:pass", "forum:cookies", "ai:groq", "ai:gemini", "ai:claude", "ai:cloudflare", "dev:gh_token", "game:key")
# что относится к самому секрету: пароль форума без своего логина и сессии бесполезен, отметка «не пускает» — о нём же
SECRET_WITH = {"forum:pass": ("forum:login", "forum:cookies", "forum:auth_fail"), "game:key": ("game:bad", "game:bad_ts")}
ACCESS_KEYS = ("web:mcp_hash", "web:mcp_user", "web:api_hash", "web:api_user", "web:mcp_act")  # ключи «бот в твоём Claude» и объявлений: отпечаток и хозяин; можно ли готовить действия
SECRET_KEYS = ("dev:gh_token", "forum:pass", "forum:cookies", "web:secret", "bill:cryptopay", "bill:polar", *ACCESS_KEYS)


INFO = "backup_info"  # пометка внутри копии: full — вся база бота, family — выгрузка одной семьи

# из копии для ЛС: бот скачает или посчитает это заново сам, а места занимает больше всего остального
REFETCH = ("msg_cache", "kb_vec", "game_arena")


def drop_jobs(conn):
    """Карточки «Выполнить» из Claude владельца (core/mcpactions): в копию не уходят и из старой копии не оживают."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mcp_jobs'").fetchone():
        conn.execute("DELETE FROM mcp_jobs")


def slim(conn):
    """Убрать из копии то, что восстановится само: кэш сообщений, векторы базы знаний, матчи арены и историю цен рынка
    (последний день остаётся)."""
    have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for t in REFETCH:
        if t in have:
            conn.execute(f"DELETE FROM {t}")
    if "game_prices" in have:
        for gid, kind, day in conn.execute("SELECT guild_id, kind, MAX(day) FROM game_prices GROUP BY guild_id, kind").fetchall():
            conn.execute("DELETE FROM game_prices WHERE guild_id=? AND kind=? AND day<>?", (gid, kind, day))
    conn.commit()


def make_backup(path, only_gid=None, home_gid=None):
    """Целостная копия базы (даже если бот в этот момент пишет) → zip в памяти.
    only_gid — оставить только данные этой семьи (владельцу чужого сервера — не вся база бота).
    Работаем в backups/ рядом с базой: системная временная папка на хостинге бывает диском в памяти, да ещё маленьким."""
    home = os.path.join(os.path.dirname(os.path.abspath(path)), "backups")
    os.makedirs(home, exist_ok=True)
    # своя папка на каждую копию: плановая и ручная могут делаться одновременно
    with tempfile.TemporaryDirectory(prefix=TMP_PREFIX, dir=home, ignore_cleanup_errors=True) as folder:
        full, tmp = os.path.join(folder, "full.db"), os.path.join(folder, "family.db")
        src = sqlite3.connect(path)
        try:
            dst = sqlite3.connect(full)
            try:
                src.backup(dst)
                dst.execute("PRAGMA journal_mode=OFF")  # файл одноразовый: журнал отката только занимал бы место
                have = {r[0] for r in dst.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                # анонимные обращения: в копии автора нет (её получает владелец сервера — обычно Глава,
                # а панель обещает, что руководство не узнает, кто написал). В живой базе он остаётся — для ответа в ЛС.
                if "appeals" in have:
                    dst.execute("UPDATE appeals SET user_id=NULL WHERE anon=1")
                slim(dst)
                drop_jobs(dst)
                # секреты не уходят ни в одну копию (копия — вложение в ЛС Discord): пароль и сессия форума,
                # ключи ИИ всех семей, токен GitHub разработчика. После восстановления их вводят заново
                for table, keys in (("guild_settings", SECRET_GUILD_KEYS), ("settings", SECRET_KEYS)):
                    if table in have:
                        dst.execute(f"DELETE FROM {table} WHERE key IN ({','.join('?' * len(keys))})", keys)
                if only_gid:
                    strip_foreign(dst, only_gid)
                dst.execute(f"CREATE TABLE {INFO}(kind TEXT, guild_id INTEGER, ts INTEGER)")
                dst.execute(f"INSERT INTO {INFO} VALUES(?,?,?)", ("family" if only_gid else "full", only_gid or home_gid, int(time.time())))
                dst.commit()
                # DELETE и UPDATE оставляют старые данные в файле — их можно было прочесть; в новый файл они не попадают
                dst.execute("VACUUM INTO ?", (tmp,))
            finally:
                dst.close()
        finally:
            src.close()
        os.remove(full)
        return zip_base(tmp)


def strip_foreign(conn, gid):
    """Удаляет из копии всё, что не относится к семье gid: чужие семьи и служебное. Следы удалённого убирает make_backup."""
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                         "AND name NOT LIKE 'sqlite_%'")]
    for t in tables:
        if "guild_id" in {r[1] for r in conn.execute(f"PRAGMA table_info({t})")}:
            conn.execute(f"DELETE FROM {t} WHERE guild_id<>?", (gid,))
        else:  # чьи это данные, по таблице не видно — значит, не этой семьи (личное владельца бота, общие настройки, чужие ID)
            conn.execute(f"DELETE FROM {t}")
    drop_jobs(conn)
    conn.commit()


class Daily(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.digest_fails = {}  # (guild_id, день) → сколько раз сводка не собралась
        self.hourly.start()

    def cog_unload(self):
        self.hourly.cancel()

    @tasks.loop(hours=1)
    @guarded
    async def hourly(self):
        for g in self.bot.home_guilds:
            for job in (self.expire_warns, self.backup, self.digest):
                try:
                    await job(g)
                except Exception:
                    log.exception("Ежедневная задача %s", job.__name__)

    @hourly.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()
        await asyncio.to_thread(sweep)

    # ---------- резервная копия ----------
    async def owner(self, guild):
        if guild.owner:
            return guild.owner
        try:
            return await self.bot.fetch_user(guild.owner_id)
        except discord.HTTPException:
            return None

    async def send_backup(self, guild):
        owner = await self.owner(guild)
        if not owner:
            return False
        # домашнему серверу — вся база (для восстановления бота), остальным семьям — только их данные
        only = None if self.bot.is_home(guild) else guild.id
        buf = await asyncio.to_thread(make_backup, config.DB_PATH, only, None if only else guild.id)
        size = buf.getbuffer().nbytes
        if size > 9 * 1024 * 1024:
            return await safe_dm(owner, f"💾 База семьи {config.FAMILY} выросла до {size // 1024 // 1024} МБ — в ЛС уже не "
                                        "помещается. Скачай файл family.db с хостинга вручную.")
        name = f"{'family-data' if only else 'family'}-{now().strftime('%Y-%m-%d')}.zip"
        what = ("Это выгрузка данных только вашей семьи — чтобы они были и у вас, а не полная база бота: восстановить из неё бота нельзя. "
                if only else "Храни её у себя: если хостинг потеряет данные, базу можно вернуть из этого файла. ")
        sent = await safe_dm(owner, f"💾 {'Данные' if only else 'Резервная копия базы'} семьи {config.FAMILY} за "
                                    f"{now().strftime('%d.%m.%Y')}. {what}Никому не пересылай — внутри заявки, выговоры и обращения.",
                             file=discord.File(buf, filename=name))
        if sent and not only:  # когда ушла последняя полная копия и сколько весила — для «Статуса»
            self.bot.db.set("backup:last", json.dumps({"ts": int(time.time()), "size": size}))
        return sent

    async def backup(self, guild):
        t = now()
        db, day = self.bot.db, str(t.date())
        if self.bot.is_home(guild) and t.hour >= BACKUP_HOUR and db.get("backup:host") != day:
            try:
                await asyncio.to_thread(host_backup, config.DB_PATH)
                db.set("backup:host", day)
            except (OSError, sqlite3.Error) as e:
                log.error("Копия базы на хосте не сделана: %s", e)
                was, _, n = str(db.get("backup:host_fails") or "").partition("=")
                n = int(n) + 1 if was == day and n.isdigit() else 1
                db.set("backup:host_fails", f"{day}={n}")
                if n >= BACKUP_TRIES:  # через час — ещё раз, но не весь день
                    db.set("backup:host", day)
        if t.hour < BACKUP_HOUR or db.gget(guild, "backup:day") == day or not self.bot.feature(guild, "service:backup"):
            return
        db.q("DELETE FROM guild_settings WHERE guild_id=? AND key GLOB 'backup:20*'", guild.id)  # прежде — по ключу на каждый день
        db.gset(guild, "backup:day", day)
        try:
            sent = await self.send_backup(guild)
        except Exception as e:  # noqa: BLE001 — нет места, база занята, сбой сети: копия за день пропасть не должна
            return await self.backup_failed(guild, day, e)
        self.bot.db.gdel(guild, "backup:fails")
        if not sent:
            await self.bot.log(guild, "💾 Не смог отправить владельцу сервера резервную копию базы — открой ЛС от "
                                      "участников сервера. Вручную: `/бот копия`.", color=0xFB8C00)

    async def backup_failed(self, guild, key, e):
        """Копия не сделана: через час попробуем снова (не больше BACKUP_TRIES раз за сутки), владельцу — одно ЛС."""
        log.error("Копия базы для ЛС не сделана (%s): %s", guild.id, e, exc_info=e)
        db = self.bot.db
        day, _, n = str(db.gget(guild, "backup:fails") or "").partition("=")
        n = int(n) + 1 if day == key and n.isdigit() else 1
        db.gset(guild, "backup:fails", f"{key}={n}")
        if n < BACKUP_TRIES:
            db.gdel(guild, "backup:day")
        if n > 1:
            return
        full = isinstance(e, OSError) and e.errno == errno.ENOSPC or "disk is full" in str(e)
        text = (f"⚠️ Резервная копия базы семьи {config.FAMILY} за сегодня пока не сделана: "
                f"{'на диске хостинга не хватило места' if full else 'на хостинге что-то помешало'}. Сама база цела, бот работает. "
                f"В ближайшие часы попробую ещё {BACKUP_TRIES - 1} раза и пришлю файл сюда. Не придёт — сделай вручную: `/бот копия`.")
        owner = await self.owner(guild)
        if not (owner and await safe_dm(owner, text)):
            await self.bot.log(guild, text, color=0xFB8C00)

    @app_commands.command(name="копия", description="Копия базы в ЛС; или восстановить базу из копии (владелец)")
    @app_commands.rename(src="восстановить_из", upload="файл")
    @app_commands.describe(src="Восстановить из копии на хосте (последние 7 дней) — только домашний сервер",
                           upload="Восстановить из файла копии, который бот присылал в ЛС (zip)")
    @app_commands.default_permissions(administrator=True)
    async def backup_cmd(self, inter: discord.Interaction, src: str = None, upload: discord.Attachment = None):
        if inter.user.id != inter.guild.owner_id:
            return await inter.response.send_message("⛔ Копию базы получает только владелец сервера.", ephemeral=True)
        if src or upload:
            return await self.ask_restore(inter, src, upload)
        await inter.response.defer(ephemeral=True)
        try:
            ok = await self.send_backup(inter.guild)
        except (OSError, sqlite3.Error) as e:
            log.error("Копия базы вручную не сделана: %s", e, exc_info=e)
            return await inter.followup.send("❌ Копия не сделана: на хостинге не хватило места или база была занята. "
                                             "Сама база цела — попробуй через несколько минут.", ephemeral=True)
        await inter.followup.send("💾 Отправил в ЛС." if ok else "❌ Не смог написать в ЛС — открой личные сообщения "
                                  "от участников сервера.", ephemeral=True)

    @backup_cmd.autocomplete("src")
    async def _src_auto(self, inter: discord.Interaction, current: str):
        found = [(f"Копия за {d}", f) for f, d in host_backups()] + \
                [(f"До восстановления {d[6:8]}.{d[4:6]} {d[9:11]}:{d[11:13]} UTC", f) for f, d in undo_points()]
        return [app_commands.Choice(name=n, value=f) for n, f in found if current.lower() in n.lower()][:25]

    async def ask_restore(self, inter, src, upload):
        if not self.bot.is_home(inter.guild):
            return await inter.response.send_message("⛔ Восстановить базу можно только на домашнем сервере бота — "
                                                     "она общая на все семьи.", ephemeral=True)
        await inter.response.defer(ephemeral=True, thinking=True)
        folder = None
        try:
            if upload:
                if upload.size > 25 * 1024 * 1024:
                    raise ValueError("файл больше 25 МБ")
                folder = tempfile.mkdtemp(prefix="restore_")
                path = await asyncio.to_thread(unpack_upload, await upload.read(), folder)
                label = upload.filename
            else:
                name = os.path.basename(src)
                path = os.path.join(BACKUP_DIR, name)
                if not (name.startswith(("family-", "prerestore-")) and os.path.isfile(path)):
                    raise ValueError("такой копии на хосте нет")
                label = f"копия за {name[len('family-'):-3]}" if name.startswith("family-") else "база до прошлого восстановления"
            await asyncio.to_thread(check_copy, path)
            if await asyncio.to_thread(one_family, path):
                raise ValueError("это выгрузка данных одной семьи, а не полная база: остальные семьи и настройки бота пропали бы")
        except (ValueError, OSError, zipfile.BadZipFile) as e:
            drop(folder)
            return await inter.followup.send(f"❌ Не могу восстановить: {e}.", ephemeral=True)
        await inter.followup.send(
            f"⚠️ Заменить ВСЮ базу бота копией «{label}»? Всё, что было после неё (заявки, выговоры, казна…), "
            "пропадёт. Текущую базу сохраню рядом на всякий случай, ключи ИИ и форума останутся. Потом бот "
            "перезапустится.", view=RestoreConfirm(self, inter.user.id, path, label, folder), ephemeral=True)

    async def do_restore(self, inter, path, label, folder=None):
        try:
            await asyncio.to_thread(host_backup, config.DB_PATH, BACKUP_DIR,
                                    f"prerestore-{now().strftime('%Y%m%d-%H%M%S')}.db", spare=path)
            restore_into(self.bot.db.c, path)
        except (ValueError, OSError, sqlite3.Error) as e:
            log.error("Восстановление базы из «%s» не удалось: %s", label, e)
            return await inter.followup.send(f"❌ Не получилось: {e}. База не изменилась.", ephemeral=True)
        finally:
            drop(folder)
        log.warning("База восстановлена из «%s» (%s)", label, inter.user)
        await inter.followup.send(f"✅ База восстановлена из «{label}». Перезапускаюсь…", ephemeral=True)
        from cogs.maintenance import restart
        await restart(self.bot)

    @app_commands.command(name="ошибки", description="Последние ошибки бота из журнала (руководство)")
    @app_commands.default_permissions(administrator=True)
    async def errors_cmd(self, inter: discord.Interaction):
        if not self.bot.is_home(inter.guild) or (inter.user.id != inter.guild.owner_id
                                                  and not self.bot.has(inter.user, ["leader", "deputy"])):
            return await inter.response.send_message("⛔ Журнал ошибок общий для всех семей — только для руководства "
                                                     "домашнего сервера бота.", ephemeral=True)
        try:
            with open(config.ERR_LOG, "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - 60_000))
                data = f.read()
        except OSError:
            data = b""
        if not data.strip():
            return await inter.response.send_message("✅ Журнал ошибок пуст.", ephemeral=True)
        tail = data.decode("utf-8", "replace")[-1500:]
        await inter.response.send_message(f"Последние записи журнала (полный — файлом):\n```\n{tail}\n```", ephemeral=True,
                                          file=discord.File(io.BytesIO(data), filename="errors.log"))

    # ---------- авто-снятие выговоров ----------
    async def expire_warns(self, guild):
        days = self.bot.num(guild, "warn_days")
        if days <= 0:
            return
        db = self.bot.db
        border = (now() - dt.timedelta(days=days)).isoformat()
        rows = db.all("SELECT user_id, COUNT(*) n, MAX(created_at) last FROM warns WHERE guild_id=? AND active=1 "
                      "GROUP BY user_id HAVING MAX(created_at)<?", guild.id, border)
        for r in rows:
            db.q("UPDATE warns SET active=0, closed='expired' WHERE guild_id=? AND user_id=? AND active=1", guild.id, r["user_id"])
            await self.bot.log(guild, f"⚪ С <@{r['user_id']}> автоматически сняты выговоры ({r['n']}): "
                                      f"{days} дн. без новых нарушений.", "warns")
            m = guild.get_member(r["user_id"])
            if m:
                await safe_dm(m, f"⚪ Твои выговоры в семье {config.FAMILY} сняты: {days} дн. без новых "
                                 "нарушений. Так держать!")

    # ---------- сводка Главе ----------
    def build_digest(self, guild):
        bot, db, t = self.bot, self.bot.db, now()
        every = self.bot.num(guild, "digest_days")
        since = (t - dt.timedelta(days=max(every, 1))).isoformat()
        e = bot.embed(f"🗞 Сводка по семье {config.FAMILY}", None, config.GOLD, guild)
        fam = bot.family_members(guild)
        gid = guild.id
        joined = db.one("SELECT COUNT(*) n FROM applications WHERE guild_id=? AND status='accepted' AND decided_at>?",
                        gid, since)["n"]
        e.description = f"В семье **{len(fam)}** чел." + (f" · новых за период: **{joined}**" if joined else "")

        apps = db.all("SELECT id, user_id, status, created_at FROM applications WHERE guild_id=? AND "
                      "status IN ('new','taken','interview') ORDER BY id", gid)
        if apps:
            names = {"new": "🟡 ждёт", "taken": "🔵 взята", "interview": "🟣 собеседование"}
            e.add_field(name=f"📥 Открытые заявки ({len(apps)})",
                        value="\n".join(f"№{a['id']} <@{a['user_id']}> — {names[a['status']]} · "
                                        f"<t:{int(parse_dt(a['created_at']).timestamp())}:R>" for a in apps[:8])[:1024],
                        inline=False)
        appeals = db.all("SELECT id, topic, created_at FROM appeals WHERE guild_id=? AND status='open' ORDER BY id", gid)
        if appeals:
            e.add_field(name=f"📬 Обращения без ответа ({len(appeals)})",
                        value="\n".join(f"№{a['id']} {a['topic']} · <t:{int(parse_dt(a['created_at']).timestamp())}:R>"
                                        for a in appeals[:8])[:1024], inline=False)
        soon = (t + dt.timedelta(days=2)).isoformat()
        ms = db.all("SELECT newbie_id, mentor_id, due_at FROM mentorships WHERE guild_id=? AND status='active' "
                    "AND due_at<? ORDER BY due_at", gid, soon)
        if ms:
            e.add_field(name=f"🎓 Испытательный срок: пора решать ({len(ms)})",
                        value="\n".join(f"<@{m['newbie_id']}> (наставник <@{m['mentor_id']}>) — "
                                        f"<t:{int(parse_dt(m['due_at']).timestamp())}:R>" for m in ms[:8])[:1024],
                        inline=False)
        vac = bot.role(guild, "vacation")
        border = t - dt.timedelta(days=INACTIVE_DAYS)
        idle = []
        for m in fam:
            if (vac and vac in m.roles) or m.voice:
                continue
            a = db.one("SELECT last_seen FROM activity WHERE guild_id=? AND user_id=?", gid, m.id)
            last = parse_dt(a["last_seen"]) if a and a["last_seen"] else None
            if not last or last < border:
                idle.append(m)
        if idle:
            e.add_field(name=f"💤 Не появлялись {INACTIVE_DAYS}+ дн. ({len(idle)})",
                        value=(", ".join(m.mention for m in idle[:15]) + ("…" if len(idle) > 15 else ""))[:1024]
                        + "\nПодробно: `/неактив`", inline=False)
        from core.people import at_risk
        risky = [(m, r) for m in fam if (r := at_risk(bot, guild, m))]
        if risky:
            e.add_field(name=f"⚠️ На грани неактива ({len(risky)})",
                        value="\n".join(f"{m.mention} — {r}" for m, r in risky[:8])[:1000]
                        + "\nНаписать им: «Швейцар, кто на грани неактива» → кнопка «Написать им в ЛС»", inline=False)
        today = self.today_events(guild)
        if today:
            e.add_field(name=f"📅 Ближайшие сутки ({len(today)})", value="\n".join(today)[:1024], inline=False)
        forum = self.forum_lines(guild, since)
        if forum:
            e.add_field(name="⚖️ Суды и жалобы", value="\n".join(forum)[:1024], inline=False)
        warns = db.all("SELECT user_id, COUNT(*) n FROM warns WHERE guild_id=? AND active=1 GROUP BY user_id "
                       "ORDER BY n DESC", gid)
        if warns:
            e.add_field(name=f"⚖️ С активными выговорами ({len(warns)})",
                        value=", ".join(f"<@{w['user_id']}> ×{w['n']}" for w in warns[:12])[:1024], inline=False)
        flags = db.one("SELECT COUNT(*) n FROM flags WHERE guild_id=? AND status='open'", gid)["n"]
        market = db.one("SELECT COUNT(*) n FROM market WHERE guild_id=? AND status='active'", gid)["n"]
        tr = bot.get_cog("Treasury")
        money = tr.digest_line(guild) if tr else None
        game = bot.get_cog("Game")
        rate = game.digest_line(guild) if game else None
        if rate:
            e.add_field(name="🎮 В игре", value=rate[:1024], inline=False)
        e.add_field(name="Прочее", value=f"🛡 Жалоб и флагов модерации без решения: **{flags}**\n"
                                         f"🛒 Объявлений на рынке: **{market}**\n"
                                         f"💎 Бустов сервера: **{guild.premium_subscription_count or 0}**"
                                         + (f"\n{money}" if money else ""), inline=False)
        if len(e.fields) == 1 and not flags:
            e.description += "\n\n✅ Всё разобрано: открытых заявок, обращений и просроченных сроков нет."
        rep = bot.ch(guild, "reports")
        if rep and bot.feature(guild, "reports:weekly"):  # анализ недели ИИ — там, здесь только «что требует решения»
            e.add_field(name="📊 Разбор недели", value=f"Еженедельный отчёт с советами — в {rep.mention}", inline=False)
        e.set_footer(text=f"Сводка приходит раз в {every or '—'} сут. · {bot.brand(guild, config.FOOTER)}")
        return e

    def today_events(self, guild):
        """Сборы и отложенные объявления на ближайшие 24 часа — строками."""
        import json
        t0 = int(now().timestamp())
        out = []
        for r in self.bot.db.all("SELECT message_id, data FROM events WHERE guild_id=?", guild.id):
            try:
                d = json.loads(r["data"])
            except (TypeError, ValueError):
                continue
            ts = d.get("ts")
            if isinstance(ts, int) and t0 - 600 <= ts <= t0 + 86400:
                out.append((ts, f"📣 <t:{ts}:t> {str(d.get('what', 'сбор'))[:60]} — идут: {len(d.get('yes') or [])}"))
        try:
            for r in self.bot.db.all("SELECT title, text, run_at FROM scheduled WHERE guild_id=? AND status='wait' "
                                     "AND run_at BETWEEN ? AND ?", guild.id, t0, t0 + 86400):
                out.append((r["run_at"], f"🗓 <t:{r['run_at']}:t> объявление: {(r['title'] or r['text'] or '')[:60]}"))
        except Exception:  # noqa: BLE001 — модуля автоматизации может не быть
            pass
        return [s for _, s in sorted(out)][:8]

    def forum_lines(self, guild, since_iso):
        """Новые дела на форуме за период и сколько ещё на рассмотрении против семьи."""
        fw = self.bot.get_cog("ForumWatch")
        if not fw or not self.bot.feature(guild, "forum"):
            return []
        try:
            border = int(parse_dt(since_iso).timestamp())
            rows = self.bot.db.all("SELECT * FROM forum_cases WHERE guild_id=? AND role='defendant'", guild.id)
        except Exception:  # noqa: BLE001
            return []
        fresh = [r for r in rows if (r["created_ts"] or 0) >= border]
        open_ = [r for r in rows if fw.case_status(guild, r) == "pending"]
        out = [f"🆕 [{(r['title'] or 'дело')[:60]}]({r['url']})" if r["url"] else f"🆕 {(r['title'] or 'дело')[:60]}"
               for r in fresh[:5]]
        if open_:
            out.append(f"⏳ На рассмотрении против семьи: **{len(open_)}**")
        return out

    def digest_view(self, guild):
        """Кнопки-ссылки на каналы: работают и в ЛС (там у кнопок действий нет сервера)."""
        v = discord.ui.View(timeout=None)
        for key, label in (("review", "📥 Заявки"), ("appeals", "📬 Обращения"), ("forumwatch", "⚖️ Суды"),
                           ("botcmd", "🔧 Бот-команды")):
            c = self.bot.ch(guild, key)
            if c:
                v.add_item(discord.ui.Button(label=label, url=c.jump_url))
        return v if v.children else None

    async def digest(self, guild):
        every = self.bot.num(guild, "digest_days")
        if every <= 0 or not self.bot.feature(guild, "reports:digest"):
            return
        t = now()
        last = self.bot.db.gget(guild, "digest:last")
        if t.hour < DIGEST_HOUR or (last and (t - parse_dt(last)).total_seconds() < every * 86400 - 3600):
            return
        key = (guild.id, t.date())
        try:
            e, v = self.build_digest(guild), self.digest_view(guild)
        except Exception:
            self.digest_fails[key] = self.digest_fails.get(key, 0) + 1
            if self.digest_fails[key] >= BACKUP_TRIES:  # до этого — ещё попытка через час
                self.bot.db.gset(guild, "digest:last", t.isoformat())
            raise
        kw = {"embed": e, **({"view": v} if v else {})}
        role = self.bot.role(guild, "leader")
        targets = [m for m in (role.members if role else []) if not m.bot]
        if not targets and guild.owner:
            targets = [guild.owner]
        got = [await safe_dm(m, **kw) for m in targets]
        c = None if any(got) else self.bot.ch(guild, "council_chat") or self.bot.ch(guild, "botcmd")
        if c:  # ЛС закрыты у всех — сводка в канал руководства
            try:
                await c.send(**kw, allowed_mentions=discord.AllowedMentions.none())
            except livepanel.NET as ex:
                log.warning("Сводка «%s» не дошла никуда: %s", guild.name, ex)
        self.bot.db.gset(guild, "digest:last", t.isoformat())

    @app_commands.command(name="сводка", description="Сводка по семье: заявки, обращения, сроки, неактив, выговоры")
    @app_commands.default_permissions(manage_messages=True)
    @staff_only(config.LEAD)
    async def digest_cmd(self, inter: discord.Interaction):
        v = self.digest_view(inter.guild)
        await inter.response.send_message(embed=self.build_digest(inter.guild), ephemeral=True,
                                          **({"view": v} if v else {}))


async def setup(bot):
    await bot.add_cog(Daily(bot))
