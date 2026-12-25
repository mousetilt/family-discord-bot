# -*- coding: utf-8 -*-
"""Исправления аудита, участок w2b: обновление и откат кода, закреплённые библиотеки, запуск на ПК, настройки в .env."""
import asyncio
import contextlib
import datetime as dt
import glob
import importlib.util
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
import urllib.error
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")

import aiohttp  # noqa: E402
import discord  # noqa: E402
from dotenv import dotenv_values  # noqa: E402

import bot as bot_main  # noqa: E402
import launcher  # noqa: E402
from tools import run_pc  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def runs(*items):
    """Ответ GitHub check-runs: (имя, статус, итог)."""
    return json.dumps({"total_count": len(items), "check_runs": [
        {"name": n, "status": s, "conclusion": c} for n, s, c in items]})


GREEN = runs(("check", "completed", "success"))
RED = runs(("check", "completed", "failure"))
BUSY = runs(("check", "in_progress", None))


class LauncherCase(unittest.TestCase):
    """Общее: папка бота во временном каталоге, часы и ответы GitHub — подставные."""

    def setUp(self):
        d = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(d.cleanup)
        self.dir = d.name
        self.root = os.path.join(d.name, "bot")
        os.makedirs(self.root)
        self.api, self.asked, self.clock, self.said = [GREEN], [], 0.0, []

        def sleep(sec):
            self.clock += sec

        def fake_api(path, accept=""):
            self.asked.append(path)
            r = self.api.pop(0) if len(self.api) > 1 else self.api[0]
            if isinstance(r, Exception):
                raise r
            return r
        for p in (patch.object(launcher, "ROOT", self.root), patch.object(launcher, "_api", fake_api),
                  patch.object(launcher, "log", self.said.append),
                  patch.object(launcher, "time", SimpleNamespace(sleep=sleep, monotonic=lambda: self.clock, time=time.time))):
            p.start()
            self.addCleanup(p.stop)

    def state_file(self, text):
        os.makedirs(os.path.join(self.root, ".local"), exist_ok=True)
        with open(os.path.join(self.root, ".local", "launcher.json"), "w", encoding="utf-8") as f:
            f.write(text)


@unittest.skipUnless(shutil.which("git"), "нет git")
class LauncherGit(LauncherCase):
    """В-49: плохой коммит не ставится, а не поднявшийся — откатывается."""

    def setUp(self):
        super().setUp()
        self.src = os.path.join(self.dir, "github")
        os.makedirs(self.src)
        self.g(self.src, "init", "-q", "-b", "main")
        self.v1 = self.push("1")
        p = patch.object(launcher, "REPO", self.src)
        p.start()
        self.addCleanup(p.stop)
        launcher.sync_git()
        launcher.mark_alive()
        self.asked.clear()

    def crash(self):
        """Старт, после которого бот упал из-за кода."""
        launcher.sync_git()
        launcher.mark_crash("ValueError: x")

    def g(self, cwd, *a):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
                               "-c", "core.autocrlf=false", *a],
                              cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    def push(self, text):
        with open(os.path.join(self.src, "bot.py"), "w", encoding="utf-8") as f:
            f.write(text)
        self.g(self.src, "add", ".")
        self.g(self.src, "commit", "-q", "-m", text)
        return self.g(self.src, "rev-parse", "HEAD")

    def code(self):
        with open(os.path.join(self.root, "bot.py"), encoding="utf-8") as f:
            return f.read()

    def test_green_installed_and_remembered(self):
        v2 = self.push("2")
        launcher.sync_git()
        self.assertEqual((self.code(), launcher.current()), ("2", v2))
        self.assertIn(v2, self.asked[0])
        self.assertEqual(launcher.load_state()["good"], self.v1)  # живым станет, когда бот сам отметится
        launcher.mark_alive()
        st = launcher.load_state()
        self.assertEqual((st["good"], st["last"]["result"], st["last"]["sha"], st["n"]), (v2, "ok", v2, 0))

    def test_red_not_installed(self):
        self.push("2")
        self.api = [RED]
        launcher.sync_git()
        self.assertEqual(self.code(), "1")
        self.assertIn("не пройдена", launcher.load_state()["skip"]["why"])
        self.api = [GREEN]  # проверку перезапустили, и она прошла
        launcher.sync_git()
        self.assertEqual((self.code(), launcher.load_state()["skip"]), ("2", {}))

    def panel(self):
        """Панель хостинга сама поставила свежий код с GitHub — раньше нашего загрузчика."""
        self.g(self.root, "fetch", "-q", "origin", "main")
        self.g(self.root, "reset", "-q", "--hard", "origin/main")

    def test_panel_installed_it_first(self):
        self.push("2")
        self.panel()
        self.api = [RED]
        launcher.sync_git()
        self.assertEqual((self.code(), launcher.current()), ("1", self.v1))  # проверку не прошёл — вернули живой
        self.assertEqual((launcher.load_state()["last"]["result"], launcher.load_state()["bad"]), ("back", ""))
        self.api = [GREEN]  # проверку перезапустили, она прошла — код не под запретом
        self.panel()
        launcher.sync_git()
        self.assertEqual(self.code(), "2")
        launcher.mark_alive()
        self.asked.clear()
        self.panel()
        launcher.sync_git()  # живой код лишний раз не проверяем
        self.assertEqual((self.code(), self.asked), ("2", []))

    def test_panel_installed_it_and_github_is_silent(self):
        self.push("2")
        self.panel()
        self.api = [urllib.error.URLError("нет сети")]
        launcher.sync_git()
        self.assertEqual(self.code(), "2")

    def test_other_checks_do_not_matter(self):
        self.push("2")
        self.api = [runs(("implement", "completed", "failure"), ("check", "completed", "success"))]
        launcher.sync_git()
        self.assertEqual(self.code(), "2")

    def test_waits_for_check(self):
        self.push("2")
        self.api = [runs(), BUSY, urllib.error.URLError("обрыв"), BUSY, GREEN]
        launcher.sync_git()
        self.assertEqual((self.code(), len(self.asked), self.clock), ("2", 5, 60))

    def test_wait_is_limited(self):
        self.push("2")
        self.api = [BUSY]
        launcher.sync_git()
        self.assertEqual(self.code(), "1")
        self.assertLessEqual(self.clock, 240)
        self.assertIn("не закончилась", launcher.load_state()["skip"]["why"])

    def test_api_down_installs_as_before(self):
        for n, answer in enumerate((urllib.error.URLError("нет сети"), "<html>", "[]"), 2):
            self.push(str(n))
            self.api = [answer]
            self.said.clear()
            launcher.sync_git()
            self.assertEqual((self.code(), self.clock), (str(n), 0))
            self.assertTrue(any("не узнал результат" in x for x in self.said))

    def test_no_check_at_all(self):
        self.push("2")
        self.api = [runs()]
        launcher.sync_git()
        self.assertEqual(self.code(), "2")
        self.assertLessEqual(self.clock, 60)

    def test_two_crashes_roll_back(self):
        v2 = self.push("2")
        self.crash()  # поставили, запуск 1
        self.crash()  # запуск 2
        self.assertEqual(self.code(), "2")
        launcher.sync_git()
        self.assertEqual(self.code(), "1")
        st = launcher.load_state()
        self.assertEqual((st["bad"], st["last"]["result"], st["last"]["sha"], st["last"]["to"]), (v2, "back", v2, self.v1))
        for _ in range(4):  # плохой больше не берём, сколько ни перезапускайся
            launcher.sync_git()
            launcher.mark_alive()
            self.assertEqual(self.code(), "1")
        self.assertEqual(launcher.load_state()["last"]["result"], "back")
        v3 = self.push("3")  # появился другой — берём
        launcher.sync_git()
        launcher.mark_alive()
        self.assertEqual((self.code(), launcher.load_state()["good"], launcher.load_state()["bad"]), ("3", v3, ""))

    def test_roll_back_without_network(self):
        self.push("2")
        self.crash()
        self.crash()
        self.g(self.root, "remote", "set-url", "origin", os.path.join(self.dir, "нет-такого"))
        launcher.sync_git()
        self.assertEqual(self.code(), "1")

    def test_crashed_code_replaced_by_fix(self):
        self.push("2")
        self.crash()
        self.crash()
        self.push("3")
        launcher.sync_git()
        self.assertEqual(self.code(), "3")

    def test_not_code_failures_do_not_count(self):
        self.push("2")
        for _ in range(5):  # Discord лежит: бот не поднимается, но код ни при чём
            launcher.sync_git()
            launcher.forgive_start()
        self.assertEqual(self.code(), "2")

    def test_first_update_without_memory(self):
        """Прежний загрузчик живой коммит не запоминал — возвращаемся на тот, что стоял до обновления."""
        self.push("2")
        launcher.git("fetch", "-q", "origin", "main")
        launcher.git("reset", "-q", "--hard", "origin/main")
        shutil.rmtree(os.path.join(self.root, ".local"))
        self.crash()
        self.crash()
        self.assertEqual(self.code(), "2")
        launcher.sync_git()
        self.assertEqual(self.code(), "1")

    def test_broken_memory(self):
        for bad in ("{", "[1]", "null", '{"good": 5, "n": "много", "last": [], "tried": null}'):
            self.state_file(bad)
            launcher.sync_git()
            self.assertEqual((self.code(), launcher.load_state()["n"]), ("1", 1))
        self.push("2")
        self.state_file("\x00")
        launcher.sync_git()
        self.assertEqual(self.code(), "2")

    def test_unwritable_memory_does_not_stop(self):
        self.push("2")
        with patch.object(launcher.os, "replace", side_effect=PermissionError("нельзя")):
            launcher.sync_git()
        self.assertEqual(self.code(), "2")

    def test_main_always_starts_bot(self):
        with patch.object(launcher, "current", side_effect=RuntimeError("неожиданное")), \
                patch.object(launcher.os, "execv") as ex, patch.object(launcher.os, "chdir"):
            launcher.main()
        self.assertTrue(ex.call_args[0][1][-1].endswith("bot.py"))


class LauncherZip(LauncherCase):
    """В-49: хостинг без git — то же самое через архив."""

    def setUp(self):
        super().setUp()
        self.head, self.urls = "a" * 40, []

        def api(path, accept=""):
            if "check-runs" not in path:
                if self.head is None:
                    raise urllib.error.URLError("нет сети")
                return self.head
            return GREEN

        def urlopen(url, timeout=0):
            self.urls.append(url)
            b = io.BytesIO()
            with zipfile.ZipFile(b, "w") as z:
                z.writestr("repo/bot.py", url.rsplit("/", 1)[1][:1])
            return contextlib.closing(io.BytesIO(b.getvalue()))
        for p in (patch.object(launcher, "_api", api), patch.object(launcher.urllib.request, "urlopen", urlopen),
                  patch.object(launcher.shutil, "which", return_value=None)):
            p.start()
            self.addCleanup(p.stop)

    def code(self):
        with open(os.path.join(self.root, "bot.py"), encoding="utf-8") as f:
            return f.read()

    def test_install_and_roll_back(self):
        launcher.sync_zip()
        launcher.mark_alive()
        self.head = "b" * 40
        launcher.sync_zip()
        launcher.mark_crash("ValueError: x")
        launcher.sync_zip()
        launcher.mark_crash("ValueError: x")
        self.assertEqual((self.code(), len(self.urls)), ("b", 2))
        launcher.sync_zip()
        self.assertEqual(self.code(), "a")
        self.head = None  # GitHub не говорит, какой коммит последний, — вслепую не ставим
        launcher.sync_zip()
        self.assertEqual(self.code(), "a")

    def test_api_down(self):
        self.head = None
        launcher.sync_zip()
        self.assertEqual(self.code(), "m")
        self.assertTrue(self.urls[0].endswith("/zip/refs/heads/main"))


class BotMarks(LauncherCase):
    """В-49: отметка «живой», письмо владельцу, строки «Статуса», отказ ставить плохое."""

    def setUp(self):
        super().setUp()
        import importlib
        self.mt = importlib.import_module("cogs.maintenance")
        self.cog = self.mt.Maintenance.__new__(self.mt.Maintenance)
        self.home = SimpleNamespace(id=1, owner=SimpleNamespace(send=AsyncMock()))
        self.db = {}
        self.cog.bot = SimpleNamespace(
            is_closed=lambda: False, guilds=[self.home], is_home=lambda g: True, ch=lambda g, k: self.chan,
            embed=lambda t, d, c, g: discord.Embed(title=t, description=d), db=self.db)
        self.chan = SimpleNamespace(send=AsyncMock())

    def alive(self):
        async def no_wait(_):
            pass
        with patch.object(self.mt.asyncio, "sleep", no_wait):
            asyncio.run(self.cog.still_alive())

    def test_marks_after_minute(self):
        self.state_file(json.dumps({"zip": "c" * 40, "tried": "c" * 40, "n": 2}))
        self.cog.bot.is_closed = lambda: True
        self.alive()
        self.assertEqual(launcher.load_state()["good"], "")  # за минуту успел упасть
        self.cog.bot.is_closed = lambda: False
        self.alive()
        self.assertEqual(launcher.load_state()["good"], "c" * 40)
        self.home.owner.send.assert_not_awaited()

    def test_owner_told_once(self):
        self.state_file(json.dumps({"zip": "a" * 40, "good": "a" * 40, "bad": "b" * 40, "last": {
            "result": "back", "sha": "b" * 40, "to": "a" * 40, "ts": 1, "told": False}}))
        self.home.owner.send.side_effect = discord.Forbidden(MagicMock(status=403, reason=""), "ЛС закрыты")
        self.chan.send.side_effect = discord.Forbidden(MagicMock(status=403, reason=""), "нет прав")
        with self.assertLogs("family-bot.maintenance", "WARNING"):
            self.alive()
        self.home.owner.send.side_effect = None
        self.alive()  # в прошлый раз не дошло — пробуем снова
        self.alive()
        self.assertEqual(self.home.owner.send.await_count, 2)
        text = self.home.owner.send.await_args.kwargs["embed"].description
        self.assertIn("Обновление не поднялось, вернул версию", text)
        self.assertIn("aaaaaaa", text)

    def test_ready_starts_the_mark(self):
        names = []

        def spawn(coro, name=None):
            names.append(name)
            coro.close()
        self.cog.bot = SimpleNamespace(spawn=spawn, home_guilds=[], db=MagicMock())
        self.cog._announced = False
        asyncio.run(self.cog.on_ready())
        self.assertIn("still-alive", names)

    def test_status_lines(self):
        self.assertIn("ещё не отмечено", self.mt.update_lines()[0])
        self.state_file(json.dumps({"last": {"result": "ok", "sha": "c" * 40, "ts": 5},
                                    "skip": {"sha": "d" * 40, "why": "проверка кода на GitHub не пройдена"}}))
        text = "\n".join(self.mt.update_lines())
        for part in ("поднялось", "ccccccc", "<t:5:R>", "ddddddd", "не пройдена"):
            self.assertIn(part, text)
        self.state_file(json.dumps({"last": {"result": "back", "sha": "b" * 40, "to": "a" * 40}}))
        self.assertIn("возвращено", self.mt.update_lines()[0])
        self.assertIn("<t:7:R>, 2.0 МБ", self.mt.backup_line(json.dumps({"ts": 7, "size": 2 * 1048576})))
        for bad in (None, "", "{", "[]", '{"ts": null, "size": 1}'):
            self.assertIn("ещё не отправлялась", self.mt.backup_line(bad))

    def test_status_command(self):
        """/бот статус целиком: версия, коммит, итог обновления и копия базы."""
        self.state_file(json.dumps({"last": {"result": "ok", "sha": "c" * 40, "ts": 5}}))
        self.db.update({"backup:last": json.dumps({"ts": 9, "size": 1048576})})
        self.cog._voice_down = self.cog._mem_high = None
        b = self.cog.bot
        b.ai_for, b.user, b.latency = (lambda g: SimpleNamespace(on=False)), SimpleNamespace(display_name="Швейцар"), 0.1
        b.get_cog = lambda n: None
        inter = MagicMock(user=SimpleNamespace(id=5), guild=SimpleNamespace(owner_id=5))
        inter.response.defer, inter.followup.send = AsyncMock(), AsyncMock()

        async def go():
            with patch.object(self.mt, "_run", AsyncMock(return_value=(0, "abc1234 · Правка"))), \
                    patch.object(self.mt.os.path, "isdir", return_value=True), \
                    patch.object(self.mt.shutil, "which", return_value="git"), \
                    patch.object(self.mt.aicost, "status", return_value=["💵 Claude: сегодня"]):
                await self.cog.status_cmd.callback(self.cog, inter)
        asyncio.run(go())
        text = inter.followup.send.await_args.args[0]
        for part in ("Версия: **", "abc1234", "💵 Claude: сегодня", "Последнее обновление: поднялось", "Копия базы: ушла владельцу <t:9:R>, 1.0 МБ"):
            self.assertIn(part, text)

    def test_bot_not_stopped_for_bad_code(self):
        sha = "e" * 40
        out = [(0, ""), (0, f"{sha} Новое\n{'f' * 40} Старое")]
        self.state_file("{}")

        def fetch():
            with patch.object(self.mt, "_run", AsyncMock(side_effect=out)), \
                    patch.object(self.mt.os.path, "isdir", return_value=True), \
                    patch.object(self.mt.shutil, "which", return_value="git"):
                return asyncio.run(self.cog.fetch_update())
        for api, ok, word in ((GREEN, True, "eeeeeee Новое\nfffffff Старое"), (RED, False, "не прошёл"),
                              (BUSY, False, "ещё проверяется"), (runs(), True, "Новое"),
                              (urllib.error.URLError("нет"), True, "Новое")):
            self.api = [api]
            got, text = fetch()
            self.assertEqual(got, ok, text)
            self.assertIn(word, text)
        self.api = [GREEN]
        self.state_file(json.dumps({"bad": sha}))
        got, text = fetch()
        self.assertFalse(got)
        self.assertIn("не запустился", text)

    def test_what_is_not_code(self):
        resp = MagicMock(status=429, reason="")
        for e, want in ((aiohttp.ClientConnectionError(), True), (discord.HTTPException(resp, "лимит"), True),
                        (discord.DiscordServerError(MagicMock(status=503, reason=""), ""), True),
                        (discord.HTTPException(MagicMock(status=400, reason=""), "команды"), False),
                        (ImportError("x"), False)):
            self.assertEqual(bot_main.not_code(e), want, repr(e))

    def test_no_token_is_not_a_crash(self):
        self.state_file(json.dumps({"zip": "c" * 40, "tried": "c" * 40, "n": 1}))
        with patch.object(bot_main.config, "TOKEN", ""), patch.object(bot_main, "RotatingFileHandler", side_effect=OSError("x")), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            bot_main.main()
        self.assertEqual(launcher.load_state()["n"], 0)

    def test_check_name_matches_workflow(self):
        with open(os.path.join(ROOT, ".github", "workflows", "check.yml"), encoding="utf-8") as f:
            self.assertRegex(f.read(), rf"(?m)^jobs:\n  {launcher.CHECK_NAME}:\n    runs-on")


def read(*path):
    with open(os.path.join(ROOT, *path), encoding="utf-8") as f:
        return f.read()


class Requirements(LauncherCase):
    """В-2: библиотеки закреплены, сбой их установки не мешает боту запуститься."""

    def test_all_pinned(self):
        lines = [x.strip() for x in read("requirements.txt").splitlines() if x.strip() and not x.startswith("#")]
        self.assertGreaterEqual(len(lines), 14)
        for ln in lines:
            self.assertRegex(ln, r"^[\w.\-]+(\[\w+\])?==\d+(\.\w+)+$")
        self.assertIn("Как обновить библиотеки", read("README.md"))

    def start(self, **pip):
        def new_code():
            with open(os.path.join(self.root, "requirements.txt"), "w", encoding="utf-8") as f:
                f.write("a==1.0")
        with patch.object(launcher, "sync_git", new_code), patch.object(launcher, "sync_zip", new_code), \
                patch.object(launcher.subprocess, "run", **pip) as run, patch.object(launcher.os, "chdir"), \
                patch.object(launcher.os, "execv") as ex:
            launcher.main()
        self.assertIn("requirements.txt", run.call_args.args[0])
        ex.assert_called_once()

    def test_pip_failure_does_not_stop(self):
        self.start(side_effect=subprocess.TimeoutExpired("pip", 900))
        os.remove(os.path.join(self.root, "requirements.txt"))
        self.start(return_value=MagicMock(returncode=1))
        self.assertTrue(any("pip закончил с ошибкой" in x for x in self.said))


class RunOnPc(unittest.TestCase):
    """В-24: старая база — только по ключу; ожил хостинг — видно, какой файл перенести."""

    def setUp(self):
        d = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(d.cleanup)
        self.dir, self.said = d.name, []
        self.downloads = os.path.join(d.name, "dl")
        os.makedirs(self.downloads)
        self.db = os.path.join(d.name, "family.db")
        for p in (patch.object(run_pc, "DB", self.db), patch.object(run_pc, "LOG", os.path.join(d.name, "run_pc.log")),
                  patch.object(run_pc, "say", self.said.append)):
            p.start()
            self.addCleanup(p.stop)

    def make(self, path, hours_ago, mark="база"):
        c = sqlite3.connect(path)
        c.execute("CREATE TABLE settings(key TEXT PRIMARY KEY, value)")
        c.execute("CREATE TABLE guild_settings(guild_id, key, value)")
        c.executemany("INSERT INTO settings VALUES(?,?)", [("home_guild", "1"), ("mark", mark), ("dev:gh_token", "СЕКРЕТ")])
        c.executemany("INSERT INTO guild_settings VALUES(1,?,1)", [(str(i),) for i in range(20)])
        if hours_ago is not None:
            c.execute("INSERT INTO guild_settings VALUES(1,'voice:alive',?)", (str(int(time.time() - hours_ago * 3600)),))
        c.commit()
        c.close()

    def copy(self, hours_ago, name=None):
        p = os.path.join(self.dir, "x.db")
        self.make(p, hours_ago, "копия")
        day = dt.date.today() - dt.timedelta(hours=hours_ago)
        with zipfile.ZipFile(os.path.join(self.downloads, name or f"family-{day}.zip"), "w") as z:
            z.write(p, "family.db")
        os.remove(p)

    def mark(self):
        c = sqlite3.connect(self.db)
        try:
            return c.execute("SELECT value FROM settings WHERE key='mark'").fetchone()[0]
        finally:
            c.close()

    def test_old_base_needs_key(self):
        self.make(self.db, 24 * 40)  # файл создан сейчас, но писали в него 40 дней назад
        why = run_pc.take_db(self.downloads)
        day = dt.datetime.now() - dt.timedelta(days=40)
        for part in (f"{day:%d.%m.%Y}", "40 дн", "--old-base", "Загрузки"):
            self.assertIn(part, why)
        self.assertIsNone(run_pc.take_db(self.downloads, old_ok=True))
        self.assertIn("старой базе", self.said[-1])

    def test_fresh_base_ok(self):
        self.make(self.db, 5)
        self.copy(20)  # копия старше того, что уже записано на ПК, — не трогаем свою
        self.assertIsNone(run_pc.take_db(self.downloads))
        self.assertEqual(self.mark(), "база")

    def test_newer_copy_replaces_and_keeps_previous(self):
        self.make(self.db, 24 * 40)
        with open(self.db + "-wal", "wb"):
            pass
        self.copy(3)
        self.assertIsNone(run_pc.take_db(self.downloads))
        self.assertEqual(self.mark(), "копия")
        self.assertEqual(len([f for f in os.listdir(self.dir) if f.startswith("family-old-") and f.endswith(".db")]), 1)
        self.assertFalse(os.path.exists(self.db + "-wal"))  # журнал чужой базы испортил бы новую
        self.assertFalse(os.path.exists(self.db + ".tmp"))

    def test_old_copy(self):
        self.copy(24 * 5)
        self.assertIn("копия старая", run_pc.take_db(self.downloads))
        self.assertFalse(os.path.exists(self.db))
        self.assertIsNone(run_pc.take_db(self.downloads, old_ok=True))

    def test_broken_copy(self):
        with open(os.path.join(self.downloads, f"family-{dt.date.today()}.zip"), "w") as f:
            f.write("не архив")
        self.assertIn("не читается", run_pc.take_db(self.downloads))
        self.make(self.db, 1)
        self.assertIsNone(run_pc.take_db(self.downloads))

    def start(self, alive):
        """main() с подставным ботом: alive — ответы хостинга по очереди."""
        proc = MagicMock(returncode=None)
        proc.poll.return_value = None
        proc.wait.side_effect = lambda t=None: (_ for _ in ()).throw(subprocess.TimeoutExpired("bot", t)) if t == 60 else 0
        with patch.object(run_pc, "host_alive", side_effect=alive), patch.object(run_pc, "has_token", return_value=True), \
                patch.object(run_pc, "update"), patch.object(run_pc, "take_db", return_value=None), \
                patch.object(run_pc.sys, "argv", ["run_pc.py"]), patch.object(run_pc.subprocess, "Popen", return_value=proc):
            self.assertEqual(run_pc.main(), 0)
        return proc

    def log(self):
        with open(run_pc.LOG, encoding="utf-8") as f:
            return f.read()

    def test_host_back_shows_what_to_move(self):
        self.make(self.db, -0.05)  # бот на ПК писал после запуска
        self.start([False, False, True, True]).terminate.assert_called_once()
        folder = os.path.join(self.dir, "backups")
        name = next(f for f in os.listdir(folder) if f.startswith("family-pc-"))
        text = self.log()
        for part in ("НОВЕЕ", os.path.join(folder, name), "/бот копия"):
            self.assertIn(part, text)
        with zipfile.ZipFile(os.path.join(folder, name)) as z:
            data = z.read("family.db")
        self.assertIn("база".encode(), data)
        self.assertNotIn("СЕКРЕТ".encode(), data)  # файл пойдёт через Discord — ключей в нём быть не должно

    def test_host_back_nothing_written(self):
        self.make(self.db, 5)
        self.start([False, False, True, True])
        self.assertNotIn("НОВЕЕ", self.log())
        self.assertFalse(os.path.exists(os.path.join(self.dir, "backups")))


class EnvExample(unittest.TestCase):
    """М-1: .env.example знает все настройки бота, а его значения ничего не меняют."""

    def names(self):
        return dotenv_values(os.path.join(ROOT, ".env.example"))

    def test_same_as_code(self):
        used = set()
        for path in [os.path.join(ROOT, "bot.py"), os.path.join(ROOT, "launcher.py"), *glob.glob(os.path.join(ROOT, "core", "*.py")),
                     *glob.glob(os.path.join(ROOT, "cogs", "*.py"))]:
            src = read(path)
            used |= set(re.findall(r"""(?:getenv|environ\.get|environ|_int|_snowflake)[(\[]\s*["']([A-Z][A-Z0-9_]+)["']""", src))
            for group in re.findall(r"for k in \(([^)]*)\):\n\s+v = \(os\.getenv\(k\)", src):  # порт сайта: два имени подряд
                used |= set(re.findall(r'"([A-Z_]+)"', group))
        self.assertGreater(len(used), 30)
        self.assertIn("WEB_PORT", used)
        self.assertEqual(used - {"SERVER_PORT"}, set(self.names()))  # SERVER_PORT хостинг ставит сам
        self.assertIn("SERVER_PORT", read(".env.example"))

    def config(self, env):
        spec = importlib.util.spec_from_file_location("config_probe", os.path.join(ROOT, "core", "config.py"))
        mod = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, env, clear=True), patch("dotenv.load_dotenv"):
            spec.loader.exec_module(mod)
        return {k: v for k, v in vars(mod).items() if k.isupper()}

    def test_values_are_defaults(self):
        """start.bat копирует этот файл в .env целиком — пустая строка не должна сломать путь к базе или адрес."""
        got, base = self.config(self.names()), self.config({})
        self.assertEqual({k for k in base if got[k] != base[k]}, {"AI_MOD_INTERVAL"})

    def test_readme(self):
        text = read("README.md")
        for part in ("/бот сайт", "launcher.py", "/бот обновить", "Откат", "восстановить_из", "python -m unittest discover -s tests",
                     ".env.example", "tools/run_pc.py"):
            self.assertIn(part, text)


class PaidHosting(unittest.TestCase):
    """М-2: хостинг платный — ни сайт, ни напоминания не называют его бесплатным."""

    def test_no_free_hosting(self):
        for path in (("core", "webpub.py"), ("cogs", "maintenance.py"), ("README.md",)):
            text = re.sub(r"[\s\"']+", " ", read(*path)).lower()  # строки в коде бывают разорваны переносом
            self.assertNotRegex(text, r"бесплатн\w* (хостинг|тариф|план)|хостинг\w* 24/7 бесплатно", path)


if __name__ == "__main__":
    unittest.main()
