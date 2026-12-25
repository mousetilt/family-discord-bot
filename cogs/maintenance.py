# -*- coding: utf-8 -*-
"""Служебная панель владельца: статус, перезапуск, обновление кода из GitHub, горячая
перезагрузка модуля. ТОЛЬКО для Главы/заместителя (или владельца сервера).
БЕЗ выполнения произвольного кода/команд — только эти фиксированные действия.

Обновления (data/changelog.json — список версий, новые сверху: v, title, added, fixed, members):
• update_loop раз в 10 мин читает changelog.json с GitHub. Есть версия, которой у нас нет, — один раз пишет
  владельцу домашнего сервера (ЛС + канал бот-команд) «что нового» с кнопкой «Обновить бота» (upd:go).
• После перезапуска на новой версии каждой семье в канал бот-команд — «Бот обновлён: что нового»
  с кнопкой «Опубликовать в объявлениях» (upd:pub:<v>) — текст members для рядовых.
Выпуск версии: запись в НАЧАЛО data/changelog.json → commit → push.

Плохое обновление (launcher.py): новый код ставится только после «Проверки бота» на GitHub; через ALIVE_SEC после готовности
ставим отметку «этот коммит жив» (still_alive). Дважды упал при запуске — launcher сам вернул прежний код, а мы пишем об этом
владельцу. Тот же коммит больше не берётся; если дело было не в коде, повторный /бот обновить спросит и попробует ещё раз
(RetryBanned).

Хостинг (платный, тариф надо продлевать вручную раз в host:days дней, по умолчанию 30):
• host:renewed — когда продлили (unix). Кнопка «✅ Продлил» (host:ok) в ЛС и в /бот статус ставит «сейчас»,
  «⚙️ Срок тарифа» (host:cfg) — модалка с числом дней. Напоминания владельцу домашнего сервера: за сутки, за 6 ч и
  за час до отключения (host:warned — какая ступень уже отправлена). Тумблер service:hosting.
• Память: из cgroup контейнера (лимит хоста), иначе /proc. Сторож: занято > 85% дольше 10 мин — тревога."""
import asyncio
import os
import re
import shutil
import sys
import time

import json
import logging

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

import launcher
from core import aicost, config, secret
from core.ai import SHORT
from core.botcore import guarded, owner_ids
from cogs.errorwatch import clean

log = logging.getLogger("family-bot.maintenance")
REMOTE_CHANGELOG = "https://raw.githubusercontent.com/mousetilt/family-discord-bot/main/data/changelog.json"

START_TS = time.time()
ALIVE_SEC = 60  # столько проработали после готовности — код живой
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # папка с bot.py


def _fmt_uptime(sec):
    sec = int(sec)
    d, sec = divmod(sec, 86400)
    h, sec = divmod(sec, 3600)
    m, _ = divmod(sec, 60)
    parts = []
    if d:
        parts.append(f"{d} д")
    if h:
        parts.append(f"{h} ч")
    parts.append(f"{m} мин")
    return " ".join(parts)


async def _run(cmd, cwd=ROOT, timeout=120):
    """Запускает ФИКСИРОВАННУЮ команду (git/pip) и возвращает (код, вывод). Не для ввода пользователя."""
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 1, "⏳ Превышено время ожидания."
    return proc.returncode, (out or b"").decode("utf-8", "replace")


def load_changelog(text=None):
    """Список версий (новые сверху). Битый файл — пустой список, бот из-за него не падает."""
    try:
        if text is None:
            with open(os.path.join(ROOT, "data", "changelog.json"), encoding="utf-8") as f:
                text = f.read()
        data = json.loads(text)
        return [e for e in data if isinstance(e, dict) and e.get("v")] if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def newer(entries, since):
    """Записи новее версии since (список новые сверху). since нет в списке — до трёх последних."""
    vs = [e["v"] for e in entries]
    if since in vs:
        return entries[:vs.index(since)]
    return entries[:3]


def entry_text(e, members=False):
    if members:
        return str(e.get("members") or "")[:3900]
    out = []
    if e.get("added"):
        out.append("**✨ Добавили**\n" + "\n".join(f"• {x}" for x in e["added"]))
    if e.get("fixed"):
        out.append("**🛠 Починили**\n" + "\n".join(f"• {x}" for x in e["fixed"]))
    return "\n\n".join(out)[:3900]


class UpdateButton(discord.ui.DynamicItem[discord.ui.Button], template=r"upd:(?P<a>go|pub):(?P<v>[\w.\-]*)"):
    def __init__(self, a, v=""):
        label, emoji, style = {"go": ("Обновить бота", "⬇️", discord.ButtonStyle.success),
                               "pub": ("Опубликовать в объявлениях", "📢", discord.ButtonStyle.primary)}[a]
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style, custom_id=f"upd:{a}:{v}"[:100]))
        self.a, self.v = a, v

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["a"], match["v"])

    async def callback(self, inter: discord.Interaction):
        cog = inter.client.get_cog("Maintenance")
        if self.a == "go":
            await cog.do_update(inter)
        else:
            await cog.publish(inter, self.v)


HOST_DAYS = 30  # тариф помесячный
HOST_STAGES = ((1, 24 * 3600, "через сутки"), (2, 6 * 3600, "через 6 часов"), (3, 3600, "в течение часа"))
MEM_ALERT = 0.85


def _read(path):
    try:
        with open(path, encoding="ascii") as f:
            return f.read().strip()
    except (OSError, UnicodeDecodeError):
        return None


def file_cache(stat, key):
    """Сколько из «занятого» — кэш файлов, который ядро отдаст само (memory.stat; так же вычитает docker stats)."""
    m = re.search(rf"^{key} (\d+)$", _read(stat) or "", re.M)
    return int(m[1]) if m else 0


def mem_usage():
    """(занято байт, лимит байт или None). Сначала cgroup контейнера (так считает хостинг), потом /proc. Кэш файлов не в счёт:
    он растёт до самого лимита у любого долго работающего бота и ничему не мешает."""
    v2, v1 = "/sys/fs/cgroup/", "/sys/fs/cgroup/memory/"
    for cur, lim, stat, key in ((v2 + "memory.current", v2 + "memory.max", v2 + "memory.stat", "inactive_file"),
                                (v1 + "memory.usage_in_bytes", v1 + "memory.limit_in_bytes", v1 + "memory.stat",
                                 "total_inactive_file")):
        c, m = _read(cur), _read(lim)
        if c and c.isdigit():
            limit = int(m) if m and m.isdigit() and int(m) < 1 << 50 else None  # «max» / огромное — без лимита
            return max(0, int(c) - file_cache(stat, key)), limit
    st = _read("/proc/self/status") or ""
    for ln in st.splitlines():
        if ln.startswith("VmRSS:"):
            try:
                return int(ln.split()[1]) * 1024, None
            except (IndexError, ValueError):
                break
    return None, None


def mem_line():
    used, limit = mem_usage()
    if used is None:
        return None
    mb = lambda b: f"{b / 1048576:.0f} МБ"  # noqa: E731
    if limit:
        pct = used / limit
        return f"{'🟥' if pct > MEM_ALERT else '🟩'} Память: {mb(used)} из {mb(limit)} ({pct:.0%})"
    return f"🟩 Память процесса: {mb(used)}"


def crash_reason(last):
    """Причина падения из памяти launcher — без ключей, ID и разметки: её видит руководство."""
    return clean(str(last.get("why") or "")).replace("`", "'")[:200]


def update_lines():
    """Чем кончилось последнее обновление кода и почему не ставится новое — для «Статуса»."""
    st = launcher.load_state()
    last, skip, out = st["last"], st["skip"], []
    sha, ts = str(last.get("sha") or "")[:7], last.get("ts")
    when = f" <t:{int(ts)}:R>" if isinstance(ts, (int, float)) else ""
    if last.get("result") == "back":
        out.append(f"↩️ Последнее обновление: возвращено{when} — код `{sha}` не запустился, работаю на "
                   f"`{str(last.get('to') or '')[:7]}`")
        if last.get("why"):
            out.append(f"   причина: {crash_reason(last)}")
    elif last.get("result") == "ok":
        out.append(f"⬆️ Последнее обновление: поднялось{when} (код `{sha}`)")
    else:
        out.append("⬆️ Последнее обновление: ещё не отмечено")
    if skip.get("why"):
        out.append(f"   ⏸ новый код `{str(skip.get('sha') or '')[:7]}` не поставлен: {skip['why']}")
    if st["pip"]:
        out.append("   ⚠️ библиотеки для нынешнего кода не поставились, работаю на прежних — повторю при перезапуске")
    return out


def backup_line(raw):
    """raw — settings backup:last, JSON {ts, size} (пишет daily.send_backup)."""
    try:
        d = json.loads(raw or "")
        return f"💾 Копия базы: ушла владельцу <t:{int(d['ts'])}:R>, {int(d['size']) / 1048576:.1f} МБ"
    except (ValueError, TypeError, KeyError):
        return "💾 Копия базы: ещё не отправлялась — сделать сейчас: `/бот копия`"


class HostButton(discord.ui.DynamicItem[discord.ui.Button], template=r"host:(?P<a>ok|cfg)"):
    def __init__(self, a):
        label, emoji, style = {"ok": ("Продлил хостинг", "✅", discord.ButtonStyle.success),
                               "cfg": ("Срок тарифа", "⚙️", discord.ButtonStyle.secondary)}[a]
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style, custom_id=f"host:{a}"))
        self.a = a

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["a"])

    async def callback(self, inter: discord.Interaction):
        cog = inter.client.get_cog("Maintenance")
        if not cog.host_admin(inter.user):
            return await inter.response.send_message("⛔ Только владелец или Глава/зам домашнего сервера бота.",
                                                     ephemeral=True)
        if self.a == "ok":
            cog.host_renewed()
            return await inter.response.send_message(f"✅ Записал: хостинг продлён. Напомню "
                                                     f"<t:{int(cog.host_until()) - 24 * 3600}:R>.", ephemeral=True)
        await inter.response.send_modal(HostDays(cog))


class HostDays(discord.ui.Modal, title="Срок тарифа хостинга"):
    days = discord.ui.TextInput(label="На сколько дней продлевается хостинг", placeholder="30", max_length=2)

    def __init__(self, cog):
        super().__init__()
        self.cog = cog
        self.days.default = str(cog.host_days())

    async def on_submit(self, inter: discord.Interaction):
        try:
            d = max(1, min(60, int(self.days.value.strip())))
        except ValueError:
            return await inter.response.send_message("Нужно число дней, например 30.", ephemeral=True)
        self.cog.bot.db.set("host:days", d)
        self.cog.bot.db.set("host:warned", 0)
        await inter.response.send_message(f"⚙️ Срок тарифа: {d} дн. Отключение ≈ <t:{int(self.cog.host_until())}:R>.",
                                          ephemeral=True)


class RetryBanned(discord.ui.View):
    """Код уже ставился и не запустился: поставить его ещё раз только после «да»."""

    def __init__(self, cog, user_id, sha):
        super().__init__(timeout=120)
        self.cog, self.user_id, self.sha = cog, user_id, sha

    async def interaction_check(self, inter):
        return inter.user.id == self.user_id

    @discord.ui.button(label="Да, попробовать ещё раз", style=discord.ButtonStyle.danger, emoji="⬇️")
    async def yes(self, inter: discord.Interaction, _):
        self.stop()
        await inter.response.edit_message(content=f"⬇️ Пробую код `{self.sha[:7]}` ещё раз…", view=None)
        await self.cog.retry_banned(inter, self.sha)

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.secondary)
    async def no(self, inter: discord.Interaction, _):
        self.stop()
        await inter.response.edit_message(content="Отменил — работаю на прежнем коде.", view=None)


def host_view():
    v = discord.ui.View(timeout=None)
    v.add_item(HostButton("ok"))
    v.add_item(HostButton("cfg"))
    return v


async def restart(bot, via_launcher=False):
    """Закрыться и перезапуститься — единственный путь (перезапуск, обновление, восстановление базы). Что-то не закрылось за
    20 секунд (открытое прослушивание войса, зависший голос) — ждать не будем."""
    await asyncio.sleep(1.5)  # дать ответу дойти
    try:
        await asyncio.wait_for(bot.close(), timeout=20)
    except Exception:  # noqa: BLE001 — всё равно перезапускаемся
        log.info("Перезапуск: закрылось не всё", exc_info=True)
    _restart_in_place(**({"via_launcher": True} if via_launcher else {}))


def _restart_in_place(via_launcher=False):
    """Перезапускает текущий процесс бота на месте (не зависит от авто-рестарта хоста).
    via_launcher=True — через launcher.py, который перед стартом подтянет код из GitHub."""
    pc = bool(os.getenv("SHVEICAR_PC"))
    bat = os.name == "nt" and bool(os.getenv("SHVEICAR_BAT"))  # запущены из start.bat: он и поднимет заново
    if pc or bat or via_launcher:
        launcher.forgive_start()  # старт посчитают заново, а этот прервали мы сами — код ни при чём
    if pc or bat:  # на Windows процессом управляет тот, кто запустил (run_pc.py, start.bat): обновит и поднимет сам
        logging.shutdown()         # (execv на Windows создаёт новый процесс, и запустились бы два бота)
        os._exit(76 if bat and via_launcher and not pc else 75)  # 76 — start.bat сначала поставит новый код
    script = "launcher.py" if via_launcher and os.path.isfile(os.path.join(ROOT, "launcher.py")) else "bot.py"
    os.execv(sys.executable, [sys.executable, "-u", os.path.join(ROOT, script)])


class Maintenance(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._announced = False
        self._alerted, self._voice_down, self._offline_since, self._probe_ts = set(), None, None, 0.0
        self._mem_high = None
        self.update_loop.start()
        self.watchdog.start()

    def cog_unload(self):
        self.update_loop.cancel()
        self.watchdog.cancel()

    def home(self):
        return next((g for g in self.bot.guilds if self.bot.is_home(g)), None)

    # ---------- сторож (watchdog) ----------
    def problems(self):
        """[(ключ, что, с какого времени, почему)] — что сейчас не работает."""
        out, home = [], self.home()
        ai = self.bot.ai_for(home) if home else self.bot.ai
        if ai.on and getattr(ai, "fail_since", None):
            out.append(("ai", "🤖 ИИ", ai.fail_since, getattr(ai, "fail_reason", "")))
        j = self.bot.get_cog("Jarvis")
        if j and getattr(j, "whisper_fail_since", None):
            out.append(("whisper", "🎙 Распознавание речи", j.whisper_fail_since, j.whisper_fail_reason))
        music = self.bot.get_cog("Music")
        dn = getattr(music, "dn", None)
        if dn is not None and not dn.is_ready():
            self._voice_down = self._voice_down or time.time()
            out.append(("voice", "🔊 Голосовой модуль", self._voice_down, "не подключён к Discord"))
        else:
            self._voice_down = None
        used, limit = mem_usage()
        if used and limit and used / limit > MEM_ALERT:
            self._mem_high = self._mem_high or time.time()
            out.append(("mem", "🧠 Память", self._mem_high, f"занято {used / limit:.0%} лимита хостинга"))
        else:
            self._mem_high = None
        return out

    def health_line(self):
        now_ = time.time()
        bad = self.problems()
        if not bad:
            return "🐕 Сторож: всё работает"
        return "🐕 Сторож: " + "; ".join(f"{t} не работает {int((now_ - s) // 60)} мин ({r[:80]})"
                                        for _, t, s, r in bad)

    # ---------- хостинг ----------
    def host_admin(self, user):
        home = self.home()
        if not home:
            return False
        m = home.get_member(user.id)
        return user.id == home.owner_id or (m is not None and self.bot.has(m, ["leader", "deputy"]))

    def host_days(self):
        try:
            return max(1, min(60, int(self.bot.db.get("host:days") or HOST_DAYS)))
        except (TypeError, ValueError):
            return HOST_DAYS

    def host_renewed(self, ts=None):
        self.bot.db.set("host:renewed", int(ts or time.time()))
        self.bot.db.set("host:warned", 0)

    def host_until(self):
        try:
            renewed = int(self.bot.db.get("host:renewed") or 0)
        except (TypeError, ValueError):
            renewed = 0
        return (renewed or time.time()) + self.host_days() * 86400

    def host_line(self):
        if not self.bot.db.get("host:renewed"):
            return "🖥 Хостинг: дата продления не отмечена — нажми «✅ Продлил хостинг»"
        return (f"🖥 Хостинг: продлён <t:{int(self.bot.db.get('host:renewed'))}:R>, "
                f"отключится ≈ <t:{int(self.host_until())}:R>")

    async def host_check(self):
        """Напомнить владельцу домашнего сервера продлить хостинг (за сутки, 6 ч и час)."""
        home = self.home()
        if not home or not self.bot.feature(home, "service:hosting"):
            return
        db = self.bot.db
        if not db.get("host:renewed"):
            self.host_renewed()  # первый запуск: считаем от него; владелец поправит кнопкой
            await self.host_dm(home, "🖥 Хостинг бота", "Хостинг надо продлевать вручную. Я буду напоминать "
                               f"за сутки до отключения (тариф — {self.host_days()} дн., считаю от сейчас).\n"
                               "Продлил — жми «✅ Продлил хостинг», и я начну отсчёт заново.")
            return
        left = self.host_until() - time.time()
        try:
            warned = int(db.get("host:warned") or 0)
        except (TypeError, ValueError):
            warned = 0
        stage = max((n for n, sec, _ in HOST_STAGES if left <= sec), default=0)
        if not stage and warned:
            db.set("host:warned", 0)  # срок отодвинулся (сменили число дней тарифа) — напоминаем заново
        if stage <= warned:
            return
        when = dict((n, w) for n, _, w in HOST_STAGES)[stage]
        db.set("host:warned", stage)
        await self.host_dm(home, "⏰ Продли хостинг бота",
                           f"Оплаченный срок закончится **{when}** (≈ <t:{int(self.host_until())}:t>). "
                           "Не продлишь — бот выключится у всех семей.\nЗайди на хостинг, продли сервер и нажми "
                           "«✅ Продлил хостинг».")

    async def host_dm(self, home, title, text):
        if not home.owner:
            return
        try:
            await home.owner.send(embed=self.bot.embed(title, text, config.GOLD, home), view=host_view())
        except discord.HTTPException:
            c = self.bot.ch(home, "botcmd")
            if c:
                try:
                    await c.send(content=home.owner.mention, embed=self.bot.embed(title, text, config.GOLD, home),
                                 view=host_view())
                except discord.HTTPException:
                    pass

    async def alert(self, text):
        """Главе домашнего сервера (владельцу и роли Главы) в ЛС + в бот-команды."""
        home = self.home()
        if not home or not self.bot.feature(home, "service:watchdog"):
            return
        e = self.bot.embed("🐕 Сторож", text, config.GOLD, home)
        people = {home.owner} | set(getattr(self.bot.role(home, "leader"), "members", []))
        for m in filter(None, people):
            if not m.bot:
                try:
                    await m.send(embed=e)
                except discord.HTTPException:
                    pass
        c = self.bot.ch(home, "botcmd")
        if c:
            try:
                await c.send(embed=e)
            except discord.HTTPException:
                pass

    @tasks.loop(minutes=2)
    @guarded
    async def watchdog(self):
        now_ = time.time()
        try:
            await self.host_check()
        except Exception:
            log.exception("Напоминание о хостинге")
        home = self.home()
        ai = self.bot.ai_for(home) if home else self.bot.ai
        if ai.on and getattr(ai, "fail_since", None) and now_ - self._probe_ts >= 300:
            # ИИ числится упавшим — проверим сами крошечным запросом (иначе флаг висит, пока никто не спросит)
            self._probe_ts = now_
            try:
                await ai.ask("Ответь одним словом: ок", "проверка связи", max_tokens=5, light=True)
            except Exception:
                pass
        for g in self.bot.home_guilds:
            await self.key_refused(g, self.bot.ai_for(g))
        bad = {k: (t, s, r) for k, t, s, r in self.problems()}
        for k, (t, s, r) in bad.items():
            if now_ - s >= 600 and k not in self._alerted:
                self._alerted.add(k)
                await self.alert(f"⚠️ {t}: {r} уже **{int((now_ - s) // 60)} мин**. Если дойдёт до предела, хостинг перезапустит "
                                 "бота сам. Освободить память: `/бот перезапуск`." if k == "mem" else
                                 f"⚠️ {t} не работает уже **{int((now_ - s) // 60)} мин**.\nПричина: {r or '—'}\n"
                                 "Если не пройдёт само — `/бот перезапуск`, а для ИИ проверь ключ: `/ии статус`.")
        for k in list(self._alerted):
            if k not in bad:
                self._alerted.discard(k)
                name = dict(ai="🤖 ИИ", whisper="🎙 Распознавание речи", voice="🔊 Голосовой модуль").get(k, k)
                await self.alert("✅ 🧠 Память снова в норме." if k == "mem" else f"✅ {name} снова работает.")

    async def key_refused(self, g, ai):
        """Провайдер отверг ключ семьи или на счёте пусто: отвечает запасной, и сами об этом не узнают — говорим один раз."""
        db, told = self.bot.db, self.bot.db.gget(g, "ai:refused")
        prov = ai.provider if ai.provider in ai.refused else next(iter(ai.refused), None)
        if prov is None:
            if told in ai.good:  # снова отвечает — о новом отказе скажем опять
                db.gdel(g, "ai:refused")
        elif told != prov and (self.bot.is_home(g) or secret.read(db, f"ai:{prov}", g.id)):  # ключ хоста чужой семье не починить
            db.gset(g, "ai:refused", prov)
            await self.bot.log(g, f"🤖 **{SHORT[prov]}** не отвечает: {ai.refused[prov]}\n" + (
                "Пока отвечает запасной ИИ." if len(ai.keys) > 1 else "Помощник пока молчит."), "botcmd", 0xFB8C00)

    @watchdog.before_loop
    async def _wd_before(self):
        await self.bot.wait_until_ready()

    @commands.Cog.listener("on_disconnect")
    async def _wd_disconnect(self):
        self._offline_since = self._offline_since or time.time()

    @commands.Cog.listener("on_resumed")
    async def _wd_resumed(self):
        await self._wd_back()

    @commands.Cog.listener("on_ready")
    async def _wd_ready(self):
        await self._wd_back()

    async def _wd_back(self):
        since, self._offline_since = self._offline_since, None
        if since and time.time() - since >= 600:
            await self.alert(f"📡 Бот был без связи с Discord **{int((time.time() - since) // 60)} мин** "
                             f"(с <t:{int(since)}:t>). Сейчас всё снова на связи.")

    # ---------- уведомления об обновлениях ----------
    @tasks.loop(minutes=10)
    @guarded
    async def update_loop(self):
        """На GitHub есть версия, которой у нас нет, — один раз на каждую новую версию пишем владельцу."""
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20),
                                             headers={"User-Agent": "family-bot-updater"}) as s:
                async with s.get(REMOTE_CHANGELOG) as r:
                    if r.status != 200:
                        return
                    remote = load_changelog(await r.text())
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return
        local = load_changelog()
        if not remote or remote[0]["v"] in {e["v"] for e in local}:
            return  # у нас уже эта версия
        top = remote[0]["v"]
        if self.bot.db.get("update:notified") == top:
            return
        home = self.home()
        if not home:
            return
        fresh = newer(remote, local[0]["v"] if local else None)
        e = self.bot.embed(f"⬇️ Доступно обновление бота · {fresh[0].get('title', top)}",
                           "\n\n".join(entry_text(x) for x in fresh[:3])[:3700]
                           + "\n\nНажми кнопку — бот подтянет код и перезапустится (~20 сек). Или команда `/бот обновить`.",
                           config.GOLD, home)
        e.set_footer(text=f"Версия {top}")
        # только ЛС владельцу (не в бот-команды) и ОДНО сообщение: пока не обновился — правим прошлое уведомление
        sent = False
        v = discord.ui.View(timeout=None)
        v.add_item(UpdateButton("go"))
        old = str(self.bot.db.get("update:msg") or "")
        if old.count(":") == 1 and home.owner:
            try:
                ch_id, msg_id = (int(x) for x in old.split(":"))
                dm = home.owner.dm_channel or await home.owner.create_dm()
                if dm.id == ch_id:
                    await dm.get_partial_message(msg_id).edit(embed=e, view=v)
                    sent = True
            except (ValueError, discord.HTTPException):
                sent = False
        if not sent and home.owner:
            try:
                m = await home.owner.send(embed=e, view=v)
                self.bot.db.set("update:msg", f"{m.channel.id}:{m.id}")
                sent = True
            except discord.HTTPException:
                pass
        if sent:
            self.bot.db.set("update:notified", top)
            log.warning("Доступно обновление %s — владельцу сообщено", top)

    @update_loop.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()
        await asyncio.sleep(60)  # пусть сначала поднимется всё остальное

    @commands.Cog.listener()
    async def on_ready(self):
        """Запустились на новой версии. Семьям в Discord больше НЕ пишем (решение владельца 2026.12.02: не засорять
        ЛС и каналы) — «что нового» только на сайте (/changelog). Включить обратно — `settings` `update:announce`=1."""
        if self._announced:
            return
        self._announced = True
        self.bot.spawn(self.still_alive(), name="still-alive")
        entries = load_changelog()
        if not entries:
            return
        top = entries[0]["v"]
        self.bot.spawn(self.close_update_notice(top), name="update-notice")
        loud = self.bot.db.get("update:announce") == "1"
        for g in list(self.bot.home_guilds):
            db = self.bot.db
            seen = db.gget(g, "changelog:seen")
            if seen == top:
                continue
            db.gset(g, "changelog:seen", top)
            if not loud:
                continue
            c = self.bot.ch(g, "botcmd")
            if not c or not db.gget(g, "role:leader"):
                continue  # сервер ещё не собран — новостей не шлём
            fresh = newer(entries, seen)
            e = self.bot.embed(f"🎩 Бот обновлён · {fresh[0].get('title', top)}",
                               "\n\n".join(entry_text(x) for x in fresh[:3])[:3700], config.GOLD, g)
            e.set_footer(text=f"Версия {top}")
            v = discord.ui.View(timeout=None)
            if any(x.get("members") for x in fresh):
                e.description += "\n\n📢 Рассказать семье — кнопкой ниже (пост в объявления)."
                v.add_item(UpdateButton("pub", top))
            try:
                await c.send(embed=e, view=v)
            except discord.HTTPException:
                pass

    async def still_alive(self):
        """Минута после готовности прошла: этот код рабочий. Если launcher вернул прежний или не смог поставить библиотеки
        нового — один раз сказать владельцу."""
        await asyncio.sleep(ALIVE_SEC)
        if self.bot.is_closed():
            return
        await asyncio.to_thread(launcher.mark_alive)
        st, home = await asyncio.to_thread(launcher.load_state), self.home()
        if not home:
            return
        last, libs = st["last"], st["libs"]
        if libs.get("sha") and not libs.get("told"):
            text = (f"Для нового кода `{str(libs['sha'])[:7]}` не установились библиотеки: кончилось место на диске хостинга или "
                    "не ответил сервер библиотек. Я остался на прежней версии, все данные на месте.\nПроверь место в панели "
                    "хостинга и нажми `/бот обновить` — попробую ещё раз. Чем кончилось — в `/бот статус`.")
            if await self.tell_owner(home, "📦 Обновление не поставилось", text):
                await asyncio.to_thread(launcher.mark_told, "libs")
        skip = st["skip"]
        if skip.get("fail") and not skip.get("told"):
            text = (f"Нажали «Обновить», а новый код `{str(skip.get('sha'))[:7]}` не поставился — работаю на прежнем, все данные на "
                    f"месте.\nПричина: {crash_reason(skip)}\nПопробуй ещё раз: `/бот обновить`. Повторится — проверь место на диске в "
                    "панели хостинга.")
            if await self.tell_owner(home, "⬇️ Обновление не поставилось", text):
                await asyncio.to_thread(launcher.mark_told, "skip")
        if last.get("result") != "back" or last.get("told"):
            return
        cl = load_changelog()
        text = (f"Обновление не поднялось, вернул версию **{cl[0]['v'] if cl else '—'}** (код `{str(last.get('to'))[:7]}`).\n"
                f"Новый код `{str(last.get('sha'))[:7]}` не запустился, больше его не беру. Все данные на месте.\n"
                + (f"Причина: {crash_reason(last)}\n" if last.get("why") else "")
                + "Когда на GitHub появится исправленный, поставь его как обычно: `/бот обновить`. Дело было не в коде "
                "(бота останавливали, кончилось место) — та же команда спросит и попробует этот ещё раз.")
        if await self.tell_owner(home, "↩️ Вернул прежнюю версию", text):
            await asyncio.to_thread(launcher.mark_told)

    async def tell_owner(self, home, title, text):
        """Владельцу в ЛС, а закрыты — в бот-команды. → дошло ли."""
        e = self.bot.embed(title, text, config.GOLD, home)
        for target in (home.owner, self.bot.ch(home, "botcmd")):
            if target is None:
                continue
            try:
                await target.send(embed=e)
            except discord.HTTPException as err:
                log.warning("Не сказал владельцу об обновлении: %s", err)
                continue
            return True
        return False

    async def close_update_notice(self, top):
        """Обновились — уведомление в ЛС владельца больше не актуально: убираем кнопку, следующее будет новым."""
        old = str(self.bot.db.get("update:msg") or "")
        if old.count(":") != 1:
            return
        told = self.bot.db.get("update:notified")
        if told and told not in {x["v"] for x in load_changelog()}:
            return  # новая версия не встала, работаем на прежней — кнопка ещё нужна
        self.bot.db.set("update:msg", "")
        try:
            ch_id, msg_id = (int(x) for x in old.split(":"))
            ch = self.bot.get_channel(ch_id) or await self.bot.fetch_channel(ch_id)
            await ch.get_partial_message(msg_id).edit(content=f"✅ Обновлено до версии {top}.", embed=None, view=None)
        except (ValueError, AttributeError, discord.HTTPException):
            pass

    async def publish(self, inter: discord.Interaction, ver):
        """Пост «что нового» для рядовых в канал объявлений (Глава/зам/совет)."""
        g = inter.guild
        if not g or not self.bot.has(inter.user, config.LEAD):
            return await inter.response.send_message("⛔ Публикует руководство семьи.", ephemeral=True)
        entries = load_changelog()
        vs = [x["v"] for x in entries]
        # эта версия и более ранние, которые семье ещё не публиковали (до трёх) — одним постом
        todo = [x for x in entries[vs.index(ver):vs.index(ver) + 3] if x.get("members")
                and not self.bot.db.gget(g, f"changelog:pub:{x['v']}")] if ver in vs else []
        c = self.bot.ch(g, "news")
        if not c:
            return await inter.response.send_message("Нет канала объявлений.", ephemeral=True)
        if not todo:
            return await inter.response.send_message("✅ Уже опубликовано.", ephemeral=True)
        e = todo[-1]  # заголовок — по самой крупной (ранней) из публикуемых
        text = "\n\n".join(entry_text(x, True) for x in reversed(todo))[:3900]
        emb = self.bot.embed(f"🎩 Швейцар обновился · {e.get('title', ver)}", self.bot.brand(g, text), config.GOLD, g)
        news = self.bot.role(g, "n_news")
        try:
            await c.send(content=news.mention if news else None, embed=emb,
                         allowed_mentions=discord.AllowedMentions(roles=True))
        except discord.HTTPException:
            return await inter.response.send_message("❌ Не смог написать в объявления — проверь права бота.",
                                                     ephemeral=True)
        for x in todo:
            self.bot.db.gset(g, f"changelog:pub:{x['v']}", inter.user.id)
        await inter.response.send_message(f"📢 Опубликовано в {c.mention}.", ephemeral=True)
        try:
            await inter.message.edit(view=None)
        except discord.HTTPException:
            pass

    def _allowed(self, inter):
        # бот один на все семьи: перезапуск/обновление — только с домашнего сервера
        return bool(inter.guild) and self.bot.is_home(inter.guild) and (inter.user.id == inter.guild.owner_id
                                      or self.bot.has(inter.user, ["leader", "deputy"]))

    async def _deny(self, inter):
        await inter.response.send_message("⛔ Только для Главы и заместителя домашнего сервера бота.", ephemeral=True)

    # ---------- статус ----------
    @app_commands.command(name="статус", description="Состояние бота: ИИ, аптайм, голос (руководство)")
    @app_commands.default_permissions(administrator=True)
    async def status_cmd(self, inter: discord.Interaction):
        if not self._allowed(inter):
            return await self._deny(inter)
        await inter.response.defer(ephemeral=True, thinking=True)  # git log — до 5 с
        ai = self.bot.ai_for(inter.guild)  # на домашнем — с учётом ключей из /ии ключ
        lines = [f"**Состояние «{self.bot.user.display_name}»**"]
        lines.append(f"⏱ Аптайм: {_fmt_uptime(time.time() - START_TS)}")
        lines.append(f"🌐 Серверов: {len(self.bot.guilds)} · пинг: {round(self.bot.latency * 1000)} мс")
        # версия кода — чтобы видеть, дошло ли обновление (сверить с последним коммитом на GitHub)
        ver = "неизвестна (нет git)"
        if os.path.isdir(os.path.join(ROOT, ".git")) and shutil.which("git"):
            try:
                code, out = await asyncio.wait_for(_run(["git", "log", "-1", "--format=%h · %s · %cr"]), 5)
                if code == 0 and out.strip():
                    ver = f"`{out.strip()[:120]}`"
            except Exception:
                pass
        cl = load_changelog()
        lines.append(f"🧩 Версия: **{cl[0]['v']}** · код {ver}" if cl else f"🧩 Версия кода: {ver}")
        lines += await asyncio.to_thread(update_lines)
        lines.append(backup_line(self.bot.db.get("backup:last")))
        # ИИ
        if ai and getattr(ai, "on", False):
            lines.append(f"🤖 ИИ: **{ai.name}**, модель `{ai.models[0]}`"
                         + (f" (резерв — {ai.backup})" if getattr(ai, "backup", None) else ""))
            now = time.monotonic()
            cooling = [m for (p, m), until in getattr(ai, "cool", {}).items() if until > now]
            dead = [m for (p, m) in getattr(ai, "dead", set())]
            if cooling:
                lines.append(f"   ⏳ на кулдауне (лимит): {', '.join(sorted(set(cooling)))}")
            if dead:
                lines.append(f"   ❌ недоступны у провайдера: {', '.join(sorted(set(dead)))}")
            if not cooling and not dead:
                lines.append("   ✅ все модели в строю")
        else:
            lines.append("🤖 ИИ: выключен (нет ключа)")
        lines += aicost.status(self.bot, inter.guild)
        # голос
        music = self.bot.get_cog("Music")  # голос работает через отдельный клиент disnake, а не discord.py
        dn = getattr(music, "dn", None)
        vcs = list(dn.voice_clients) if dn is not None and dn.is_ready() else []
        if vcs:
            lines.append("🔊 В голосовых: " + ", ".join(f"«{v.channel.name}»" for v in vcs if v.channel))
        else:
            lines.append("🔇 Не в голосовых каналах")
        ml = mem_line()
        if ml:
            lines.append(ml)
        lines.append(self.host_line())
        lines.append(self.health_line())
        await inter.followup.send("\n".join(lines), ephemeral=True, view=host_view())

    # ---------- перезапуск ----------
    @app_commands.command(name="перезапуск", description="Перезапустить бота (руководство)")
    @app_commands.default_permissions(administrator=True)
    async def restart_cmd(self, inter: discord.Interaction):
        if not self._allowed(inter):
            return await self._deny(inter)
        await inter.response.send_message("♻️ Перезапускаюсь… вернусь через ~15 секунд.", ephemeral=True)
        await restart(self.bot)

    # ---------- обновление из GitHub ----------
    @app_commands.command(name="обновить", description="Подтянуть свежий код из GitHub и перезапуститься (руководство)")
    @app_commands.default_permissions(administrator=True)
    async def update_cmd(self, inter: discord.Interaction):
        await self.do_update(inter)

    async def do_update(self, inter: discord.Interaction):
        """/бот обновить и кнопка «Обновить бота» из уведомления (в т.ч. в ЛС владельцу бота)."""
        if not self._allowed(inter) and inter.user.id not in owner_ids(self.bot):
            return await self._deny(inter)
        await inter.response.defer(ephemeral=True)
        ok, text = await self.fetch_update()
        bad = "" if ok else (await asyncio.to_thread(launcher.load_state))["bad"]
        if bad and text == self.ban_text(bad):
            return await inter.followup.send(text, view=RetryBanned(self, inter.user.id, bad), ephemeral=True)
        await inter.followup.send(text, ephemeral=True)
        if ok:
            await self.restart_updated()

    @staticmethod
    def ban_text(sha):
        return (f"⛔ Код `{sha[:7]}` уже ставился и не запустился — я вернул прежний. Исправленный поставлю, как только он "
                "появится на GitHub.\nЕсли дело было не в коде (бота останавливали, кончилось место), этот можно попробовать "
                "ещё раз: `/бот обновить` в Discord спросит подтверждение.")

    async def retry_banned(self, inter, sha):
        """Владелец подтвердил: снять запрет с этого кода и поставить. Проверка на GitHub остаётся обязательной."""
        ok, text = await self.fetch_update(allow=sha)
        if ok:
            await asyncio.to_thread(launcher.lift_ban)
        await inter.followup.send(text, ephemeral=True)
        if ok:
            await self.restart_updated()

    async def zip_banned(self):
        """Без git: на GitHub всё ещё лежит код, который не запустился? → его коммит или пустая строка."""
        bad = (await asyncio.to_thread(launcher.load_state))["bad"]
        if not bad:
            return ""
        try:
            return bad if await asyncio.to_thread(launcher.zip_latest) == bad else ""
        except (OSError, ValueError) as e:
            log.warning("Не узнал последний коммит на GitHub: %s", e)
            return ""

    async def fetch_update(self, allow=""):
        """Есть ли что ставить (кнопка в Discord и на сайте). → (перезапускаться ли, что сказать человеку).
        allow — коммит, который не запустился, но владелец разрешил попробовать его ещё раз."""
        has_launcher = os.path.isfile(os.path.join(ROOT, "launcher.py"))
        has_git = os.path.isdir(os.path.join(ROOT, ".git")) and shutil.which("git")
        if not has_launcher and not has_git:
            return False, "❌ Нет ни `launcher.py`, ни git-репозитория — обновлять неоткуда."
        if not has_git:
            bad = await self.zip_banned()
            if bad and bad != allow:
                return False, self.ban_text(bad)
            return True, "⬇️ Подтягиваю код из GitHub и перезапускаюсь… вернусь через ~20 секунд."
        code, out = await _run(["git", "fetch", "-q", "origin", "main"])
        if code != 0:
            return False, f"❌ GitHub недоступен:\n```\n{out.strip()[-1500:] or '(пусто)'}\n```"
        _, out = await _run(["git", "log", "--format=%H %s", "--no-decorate", "HEAD..origin/main"])
        if not out.strip():
            return False, "✅ Уже последняя версия."
        commits = [ln.partition(" ") for ln in out.strip().splitlines()]  # новые сверху
        why = await self.not_ready(commits[0][0], allow)
        if why:
            return False, why
        changes = "\n".join(f"{h[:7]} {t}" for h, _, t in commits)
        if not has_launcher:  # старая схема без загрузчика — обновляем сами
            code, out = await _run(["git", "reset", "-q", "--hard", "origin/main"])
            if code != 0:
                return False, f"❌ Не смог обновиться:\n```\n{out[-1500:]}\n```"
        return True, f"⬇️ Новое в коде:\n```\n{changes[-1500:]}\n```\nОбновляюсь и перезапускаюсь…"

    async def not_ready(self, sha, allow=""):
        """Почему этот код сейчас ставить нельзя (launcher его всё равно не возьмёт) — чтобы не выключать бота зря."""
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            return ""
        if sha != allow and (await asyncio.to_thread(launcher.load_state))["bad"] == sha:
            return Maintenance.ban_text(sha)
        res = await asyncio.to_thread(launcher.check_state, sha)
        if res == "bad":
            return f"⛔ Код `{sha[:7]}` не прошёл проверку на GitHub — не ставлю, работаю на текущем."
        if res == "wait":
            return f"⏳ Код `{sha[:7]}` ещё проверяется на GitHub. Обычно это пара минут — нажми ещё раз чуть позже."
        return ""

    async def restart_updated(self):
        await restart(self.bot, via_launcher=True)

    # ---------- горячая перезагрузка модуля ----------
    @app_commands.command(name="модуль", description="Перезагрузить один модуль без полного рестарта (руководство)")
    @app_commands.describe(имя="например: assistant, persona, music, moderation")
    @app_commands.default_permissions(administrator=True)
    async def reload_cmd(self, inter: discord.Interaction, имя: str):
        if not self._allowed(inter):
            return await self._deny(inter)
        name = имя.strip().lower().replace("cogs.", "").replace(" ", "")
        ext = f"cogs.{name}"
        if ext not in config.EXTENSIONS:
            avail = ", ".join(e.split(".", 1)[1] for e in config.EXTENSIONS)
            return await inter.response.send_message(f"❌ Нет такого модуля. Доступны: {avail}", ephemeral=True)
        try:
            await self.bot.reload_extension(ext)
        except Exception as e:
            return await inter.response.send_message(f"❌ Не перезагрузился `{name}`: {str(e)[:300]}", ephemeral=True)
        await inter.response.send_message(f"🔁 Модуль `{name}` перезагружен.", ephemeral=True)


async def setup(bot):
    bot.add_dynamic_items(UpdateButton, HostButton)
    await bot.add_cog(Maintenance(bot))
