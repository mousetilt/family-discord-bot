# -*- coding: utf-8 -*-
"""Исправления после ревью, участок w4a: обновление, откат и перезапуск бота, запуск на ПК."""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

import launcher
from tests import test_fix_w2b as w2b

GREEN, RED = w2b.GREEN, w2b.RED


@unittest.skipUnless(shutil.which("git"), "нет git")
class GitCase(w2b.LauncherCase):
    """Бот стоит на живом коммите v1; дальше тесты «пушат» на подставной GitHub."""

    def setUp(self):
        super().setUp()
        self.src = os.path.join(self.dir, "github")
        os.makedirs(self.src)
        self.g("init", "-q", "-b", "main")
        self.v1 = self.push("1")
        p = patch.object(launcher, "REPO", self.src)
        p.start()
        self.addCleanup(p.stop)
        launcher.sync_git()
        launcher.mark_alive()

    def g(self, *a, cwd=None):
        return w2b.LauncherGit.g(self, cwd or self.src, *a)

    def push(self, text, **files):
        for name, body in {"bot.py": text, **{k.replace("_", "."): v for k, v in files.items()}}.items():
            with open(os.path.join(self.src, name), "w", encoding="utf-8", newline="") as f:
                f.write(body)
        self.g("add", ".")
        self.g("commit", "-q", "-m", text)
        return self.g("rev-parse", "HEAD")

    def read(self, name="bot.py"):
        with open(os.path.join(self.root, name), encoding="utf-8") as f:
            return f.read()


class RedStaysRed(GitCase):
    """П-7: запуски сторожа не вытесняют упавшую «Проверку бота»."""

    def github(self, result, others):
        """Как отвечает GitHub: новые сверху, не больше 100 на странице, check_name отбирает по имени."""
        def api(path, accept=""):
            q = parse_qs(urlsplit(path).query)
            rows = [{"name": "watch", "status": "completed", "conclusion": "success"}] * others
            rows += [{"name": "check", "status": "completed", "conclusion": result}] if result else []
            rows = [r for r in rows if r["name"] in q.get("check_name", [r["name"]])]
            return json.dumps({"total_count": len(rows), "check_runs": rows[:int(q.get("per_page", ["30"])[0])]})
        return patch.object(launcher, "_api", api)

    def test_watch_runs_do_not_hide_check(self):
        self.push("2")
        with self.github("failure", 130):
            launcher.sync_git()
        self.assertEqual(self.read(), "1")
        self.assertIn("не пройдена", launcher.load_state()["skip"]["why"])
        with self.github("success", 130):
            self.clock = 0
            launcher.sync_git()
        self.assertEqual((self.read(), self.clock), ("2", 0))  # зелёный — без лишней минуты ожидания

    def test_known_red_stays_red_without_answer(self):
        v2 = self.push("2")
        self.api = [RED]
        launcher.sync_git()
        for answer in (w2b.runs(), OSError("GitHub молчит")):
            self.api = [answer]
            launcher.sync_git()
            self.assertEqual(self.read(), "1", answer)
        cog = w2b.importlib.import_module("cogs.maintenance").Maintenance
        self.assertIn("не прошёл", asyncio.run(cog.not_ready(AsyncMock(), v2)))
        self.api = [GREEN]  # проверку перезапустили, и она прошла
        launcher.sync_git()
        self.assertEqual(self.read(), "2")


class LostMemory(GitCase):
    """П-13: память загрузчика пропала, пока стоял плохой код, — после отката запрет на него остаётся."""

    def test_ban_survives_alive_mark(self):
        v2 = self.push("2")
        launcher.sync_git()
        os.remove(os.path.join(self.root, ".local", "launcher.json"))
        for _ in range(9):
            if self.read() == "1":
                break
            launcher.sync_git()
        self.assertEqual(launcher.load_state()["good"], self.v1)
        launcher.mark_alive()
        st = launcher.load_state()
        self.assertEqual((st["bad"], st["last"]["result"], st["last"]["told"]), (v2, "back", False))
        launcher.sync_git()
        self.assertEqual(self.read(), "1")


# Один процесс на хостинге: exec записывается (его выполнит Host.start), паузы не ждём, GitHub и pip — подставные.
DRIVER = """
import io, json, os, runpy, subprocess, sys, time, types, urllib.request
script, out, pip_rc = sys.argv[1:4]
root = os.path.dirname(script)
def execv(exe, argv):
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"next": argv[-1], "env": {k: v for k, v in os.environ.items() if k.startswith("SHVEICAR_")}}, f)
    sys.stdout.flush()
    os._exit(0)
real = subprocess.run
def run(cmd, **k):
    if "pip" not in cmd:
        return real(cmd, **k)
    print("PIP", flush=True)
    return types.SimpleNamespace(returncode=int(pip_rc) if "-U" in cmd else 0)
os.execv, time.sleep, subprocess.run = execv, lambda s: None, run
urllib.request.urlopen = lambda *a, **k: io.BytesIO(
    b'{"check_runs": [{"name": "check", "status": "completed", "conclusion": "success"}]}')
sys.path.insert(0, root)
sys.argv = [script]
if script.endswith("bot.py"):
    import launcher
    launcher.HOME = root  # хостинг узнаём по папке
runpy.run_path(script, run_name="__main__")
"""
# Загрузчик, который стоит на хостинге до первого обновления: берёт всё, что на main, памяти не ведёт.
OLD_LAUNCHER = """
import os, subprocess, sys
ROOT = os.path.dirname(os.path.abspath(__file__))
def git(*a):
    return subprocess.run(["git", *a], cwd=ROOT, check=True, capture_output=True, text=True).stdout.strip()
def main():
    git("fetch", "-q", "origin", "main")
    if git("rev-parse", "HEAD") != git("rev-parse", "origin/main"):
        git("reset", "-q", "--hard", "origin/main")
    os.execv(sys.executable, [sys.executable, "-u", os.path.join(ROOT, "bot.py")])
if __name__ == "__main__":
    main()
"""
OLD_BOT = "import os\nprint('OLD', flush=True)\nos._exit(0)\n"  # отметок не ставит, про launcher не знает
CONFIG = "import os\nTOKEN, ERR_LOG = 'x', os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'errors.log')\n"
LIBS = {"aiohttp.py": "class ClientError(Exception): pass\nclass ClientConnectionError(ClientError): pass\n",
        "discord.py": "class DiscordException(Exception): pass\nclass LoginFailure(DiscordException): pass\n"
                      "class PrivilegedIntentsRequired(DiscordException): pass\nclass GatewayNotFound(DiscordException): pass\n"
                      "class ConnectionClosed(DiscordException): pass\nclass HTTPException(DiscordException): status = 400\n"
                      "class DiscordServerError(HTTPException): pass\n"}


def fake_bot(name, body):
    """Содержимое core/botcore.py: называет себя и делает body там, где настоящий бот работает с Discord."""
    return (f"import os, launcher, discord\nclass FamilyBot:\n    def __init__(self, presences): pass\n"
            f"    def run(self, token, log_handler=None):\n        print({name!r}, flush=True)\n        {body}\n")


WORKS = "launcher.mark_alive(); os._exit(0)"
CRASH = "raise RuntimeError('не та база')"


@unittest.skipUnless(shutil.which("git"), "нет git")
class Host(unittest.TestCase):
    """Хостинг как есть: каждый старт исполняет launcher.py и bot.py С ДИСКА отдельными процессами."""

    def setUp(self):
        d = w2b.tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(d.cleanup)
        self.dir = os.path.realpath(d.name)
        self.src, self.root = os.path.join(self.dir, "github"), os.path.join(self.dir, "bot")
        self.driver, self.pip_rc, self.log = os.path.join(self.dir, "driver.py"), 0, ""
        os.makedirs(self.src)
        with open(self.driver, "w", encoding="utf-8") as f:
            f.write(DRIVER)
        self.g(self.src, "init", "-q", "-b", "main")

    def g(self, cwd, *a):
        return w2b.LauncherGit.g(self, cwd, *a)

    def push(self, **files):
        """Новый коммит на main. Без уточнений: настоящие launcher.py и bot.py из этой папки."""
        body = {"launcher.py": w2b.read("launcher.py"), "bot.py": w2b.read("bot.py"), "core/config.py": CONFIG,
                "core/__init__.py": "", "requirements.txt": "a==1\n", ".gitignore": ".local/\n__pycache__/\n*.log\n", **LIBS}
        body.update({{"launcher": "launcher.py", "bot": "bot.py", "core": "core/botcore.py", "req": "requirements.txt"}[k]: v
                     for k, v in files.items()})
        for name, text in body.items():
            p = os.path.join(self.src, *name.split("/"))
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8", newline="") as f:
                f.write(text)
        self.g(self.src, "add", "-A")
        self.g(self.src, "commit", "-q", "-m", "правка")
        return self.g(self.src, "rev-parse", "HEAD")

    def clone(self):
        self.g(self.dir, "clone", "-q", self.src, self.root)

    def start(self, script="launcher.py", env=None):
        """Нажали Start: идём по цепочке exec, пока процесс не закончится сам. → (код выхода, какой код работал)."""
        out, ran = os.path.join(self.dir, "next.json"), []
        script, extra, self.log = os.path.join(self.root, script), dict(env or {}), ""
        base = {k: v for k, v in os.environ.items() if not k.startswith("SHVEICAR_")}
        for _ in range(30):
            p = subprocess.run([sys.executable, "-W", "ignore", self.driver, script, out, str(self.pip_rc)], cwd=self.root,
                               env={**base, **extra, "PYTHONUTF8": "1"}, capture_output=True, encoding="utf-8", timeout=60)
            self.log += p.stdout + p.stderr
            ran += [x for x in p.stdout.split() if x in ("OLD", "GOOD", "BAD", "FIXED")]
            if not os.path.exists(out):
                return p.returncode, ran
            with open(out, encoding="utf-8") as f:
                d = json.load(f)
            os.remove(out)
            script, extra = d["next"], d["env"]
        self.fail("перезапускается по кругу:\n" + self.log[-1500:])

    def state(self):
        with open(os.path.join(self.root, ".local", "launcher.json"), encoding="utf-8") as f:
            return json.load(f)

    def head(self):
        return self.g(self.root, "rev-parse", "HEAD")

    def disk(self, name):
        with open(os.path.join(self.root, name), encoding="utf-8") as f:
            return f.read()


class FirstUpdate(Host):
    """П-10: первое обновление со старым загрузчиком. После отката на диске остаётся новый — плохой код не возвращается."""

    def test_no_alternation(self):
        old = self.push(launcher=OLD_LAUNCHER, bot=OLD_BOT)
        self.clone()
        self.assertEqual(self.start()[1], ["OLD"])
        bad = self.push(core=fake_bot("BAD", CRASH))
        self.assertEqual(self.start(), (0, ["BAD", "BAD", "OLD"]), self.log)  # одного нажатия Start хватает
        self.assertEqual(self.head(), old, self.log)
        for _ in range(2):
            self.assertEqual(self.start()[1], ["OLD"], self.log)
        self.assertEqual((self.disk("launcher.py"), self.disk("bot.py")), (w2b.read("launcher.py"), OLD_BOT))
        self.assertEqual((self.state()["good"], self.state()["bad"]), (old, bad))
        self.push(core=fake_bot("FIXED", WORKS))
        self.assertEqual(self.start()[1], ["FIXED"], self.log)
        self.assertEqual(self.state()["good"], self.g(self.src, "rev-parse", "HEAD"))


HEALTHY = "if os.path.exists('broken'): raise RuntimeError('не та база')\n        " + WORKS


class CrashChain(Host):
    """П-8: откат не ждёт третьего старта от хостинга — упавший бот сам зовёт загрузчик."""

    def live(self):
        """На хостинге стоит рабочий код с нынешним загрузчиком."""
        sha = self.push(core=fake_bot("GOOD", HEALTHY))
        self.clone()
        self.assertEqual(self.start(), (0, ["GOOD"]), self.log)
        return sha

    def test_one_start_is_enough(self):
        good = self.live()
        bad = self.push(core=fake_bot("BAD", CRASH))
        self.assertEqual(self.start(), (0, ["BAD", "BAD", "GOOD"]), self.log)
        st = self.state()
        self.assertEqual((st["good"], st["bad"], st["last"]["result"], self.head()), (good, bad, "back", good))
        self.assertIn("RuntimeError: не та база", st["last"]["why"])
        self.assertEqual(self.start(), (0, ["GOOD"]), self.log)

    def test_crash_on_import(self):
        self.live()
        self.push(core="raise ImportError('нет модуля')\n")
        self.assertEqual(self.start(), (0, ["GOOD"]), self.log)
        self.assertIn("ImportError: нет модуля", self.state()["last"]["why"])

    def test_nowhere_to_return(self):
        self.push(core=fake_bot("BAD", CRASH))
        self.clone()
        self.assertEqual(self.start(), (1, ["BAD", "BAD"]), self.log)
        self.assertEqual(self.start(), (1, ["BAD"]), self.log)  # нажали Start ещё раз — попробовал и остановился

    def test_live_code_is_not_replaced(self):
        """Рабочий код упал из-за базы: менять его не на что, по кругу не ходим; база починена — поднялся."""
        good = self.live()
        flag = os.path.join(self.root, "broken")
        open(flag, "w").close()
        self.assertEqual(self.start(), (1, ["GOOD", "GOOD"]), self.log)
        self.assertEqual((self.head(), self.state()["bad"]), (good, ""))
        os.remove(flag)
        self.assertEqual(self.start(), (0, ["GOOD"]), self.log)
        self.assertEqual(self.state()["crash"], {})

    def test_not_code(self):
        self.live()
        new = self.push(core=fake_bot("BAD", "raise ConnectionError('Discord лежит')"))
        for _ in range(2):
            self.assertEqual(self.start(), (1, ["BAD"]), self.log)
        self.assertEqual((self.head(), self.state()["n"], self.state()["crash"]), (new, 0, {}))

    def test_stopped_during_import(self):
        self.live()
        new = self.push(core="raise KeyboardInterrupt\n")
        self.start()
        self.assertEqual((self.head(), self.state()["n"], self.state()["crash"]), (new, 0, {}))

    def test_pc_is_run_by_run_pc(self):
        self.push(core=fake_bot("BAD", CRASH))
        self.clone()
        self.assertEqual(self.start("bot.py", {"SHVEICAR_PC": "1"}), (1, ["BAD"]), self.log)
        self.assertEqual(self.state()["crash"]["n"], 1)


class Relaunch(w2b.LauncherCase):
    def run_it(self, env):
        with patch.dict(os.environ, env), patch.object(launcher.os, "execv") as ex:
            for k in ("SHVEICAR_PC", launcher.TURN):
                if k not in env:
                    os.environ.pop(k, None)
            launcher.relaunch()
            return ex.called

    def test_only_where_launcher_rules(self):
        self.assertFalse(self.run_it({}))  # start.bat: папку разработчика загрузчик трогать не должен
        self.assertTrue(self.run_it({launcher.TURN: "0"}))
        self.assertFalse(self.run_it({launcher.TURN: "0", "SHVEICAR_PC": "1"}))
        self.assertFalse(self.run_it({launcher.TURN: "5"}))  # память не пишется, падений не посчитать — всё равно не круг
        with patch.object(launcher, "HOME", self.root):  # бота запустил прежний загрузчик
            self.assertTrue(self.run_it({}))


class NotProven(GitCase):
    """П-11: остановили руками или перезапустили контейнер — это не падение."""

    def test_two_kills_keep_code(self):
        self.push("2")
        for _ in range(5):
            launcher.sync_git()
            self.assertEqual(self.read(), "2")
        launcher.sync_git()  # пять стартов подряд ни разу не доработал — всё-таки возвращаем
        self.assertEqual(self.read(), "1")
        self.assertIn("ни разу не доработал", launcher.load_state()["last"]["why"])

    def test_crash_does_not_count_as_kill(self):
        self.push("2")
        launcher.sync_git()
        launcher.mark_crash("ValueError: x")
        st = launcher.load_state()
        self.assertEqual((st["n"], st["crash"]["n"]), (0, 1))
        launcher.mark_alive()
        self.assertEqual(launcher.load_state()["crash"], {})


class NotCode(w2b.LauncherCase):
    def test_what_is_not_code(self):
        import bot
        import errno
        import sqlite3
        for e, want in ((KeyboardInterrupt(), True), (TimeoutError(), True), (OSError(errno.ENOSPC, "нет места"), True),
                        (sqlite3.OperationalError("database or disk is full"), True),
                        (sqlite3.OperationalError("no such column: x"), False), (OSError(errno.ENOENT, "нет файла"), False),
                        (KeyError("x"), False)):
            self.assertEqual(bot.not_code(e), want, repr(e))

    def test_own_restart_is_forgiven(self):
        mt = w2b.importlib.import_module("cogs.maintenance")
        for env, via, n in (({"SHVEICAR_PC": "1"}, False, 0), ({"SHVEICAR_PC": ""}, True, 0), ({"SHVEICAR_PC": ""}, False, 1)):
            self.state_file(json.dumps({"tried": "c" * 40, "n": 1}))
            with patch.dict(os.environ, env), patch.object(mt.os, "execv"), patch.object(mt.os, "_exit", side_effect=SystemExit), \
                    patch.object(mt.logging, "shutdown"):
                try:
                    mt._restart_in_place(via_launcher=via)
                except SystemExit:
                    self.assertTrue(env["SHVEICAR_PC"])
            self.assertEqual(launcher.load_state()["n"], n, (env, via))


class Unban(GitCase):
    """П-11: повторное «/бот обновить» на запрещённый код спрашивает и снимает запрет."""

    def setUp(self):
        super().setUp()
        self.mt = w2b.importlib.import_module("cogs.maintenance")
        self.cog = self.mt.Maintenance.__new__(self.mt.Maintenance)
        self.v2 = self.push("2")
        self.state_file(json.dumps({"good": self.v1, "bad": self.v2}))
        run = self.mt._run
        for p in (patch.object(self.mt, "ROOT", self.root), patch.object(self.mt, "_run", lambda c: run(c, cwd=self.root)),
                  patch.object(self.cog, "restart_updated", AsyncMock(), create=True),
                  patch.object(self.cog, "home", lambda: None, create=True),
                  patch.object(self.cog, "_allowed", lambda i: True, create=True)):
            p.start()
            self.addCleanup(p.stop)
        self.inter = w2b.MagicMock()
        self.inter.user.id = 5
        self.inter.response.defer = self.inter.followup.send = self.inter.response.edit_message = AsyncMock()

    def ask(self):
        async def go():
            await self.cog.do_update(self.inter)
            return self.inter.followup.send.await_args.kwargs.get("view")
        return asyncio.run(go())

    def press(self, name):
        async def go():
            view = self.mt.RetryBanned(self.cog, 5, self.v2)
            await getattr(view, name).callback(self.inter)
        asyncio.run(go())

    def test_confirm(self):
        self.api = [RED]
        self.press("yes")
        self.assertEqual(launcher.load_state()["bad"], self.v2)  # не прошедший проверку не ставим и по просьбе
        self.api = [GREEN]
        view = self.ask()
        self.assertIsInstance(view, self.mt.RetryBanned)
        self.assertEqual(view.sha, self.v2)
        self.cog.restart_updated.assert_not_awaited()
        self.press("no")
        self.assertEqual(launcher.load_state()["bad"], self.v2)
        self.press("yes")
        self.cog.restart_updated.assert_awaited_once()
        self.assertEqual(launcher.load_state()["bad"], "")
        launcher.sync_git()
        self.assertEqual(self.read(), "2")

    def test_other_code_and_no_git(self):
        self.push("3")
        self.assertIsNone(self.ask())  # другой код ставим без вопросов
        self.cog.restart_updated.assert_awaited_once()
        shutil.copy(os.path.join(w2b.ROOT, "launcher.py"), self.root)
        with patch.object(self.mt.shutil, "which", return_value=None):
            with patch.object(launcher, "zip_latest", return_value=self.v2):
                self.assertIsInstance(self.ask(), self.mt.RetryBanned)
                self.assertTrue(asyncio.run(self.cog.fetch_update(allow=self.v2))[0])
            with patch.object(launcher, "zip_latest", return_value="f" * 40):
                self.assertTrue(asyncio.run(self.cog.fetch_update())[0])
            with patch.object(launcher, "zip_latest", side_effect=OSError("нет сети")), \
                    self.assertLogs("family-bot.maintenance", "WARNING"):
                self.assertTrue(asyncio.run(self.cog.fetch_update())[0])


class LibsNotInstalled(Host):
    """П-9: библиотеки не встали — на диске прежний код и прежний список, иначе хостинг бота больше не запустит."""

    def test_back_and_retry(self):
        old = self.push(core=fake_bot("GOOD", WORKS))
        self.clone()
        self.start()
        new, self.pip_rc = self.push(core=fake_bot("FIXED", WORKS), req="a==2\n"), 1
        self.assertEqual(self.start(), (0, ["GOOD"]), self.log)
        st = self.state()
        self.assertEqual((self.head(), self.disk("requirements.txt"), st["good"], st["bad"]), (old, "a==1\n", old, ""))
        self.assertEqual((st["skip"], st["libs"], st["pip"]),
                         ({"sha": new, "why": "библиотеки не поставились"}, {"sha": new, "told": False}, False))
        self.pip_rc = 0
        self.assertEqual(self.start(), (0, ["FIXED"]), self.log)
        st = self.state()
        self.assertEqual((st["good"], st["skip"], st["libs"]), (new, {}, {}))


class LibsRare(GitCase):
    def main(self, *pip):
        """Старт загрузчика; pip — чем кончаются установки библиотек по очереди."""
        with patch.object(launcher, "_pip", side_effect=pip) as m, patch.object(launcher.os, "execv") as ex, \
                patch.object(launcher.os, "chdir"), patch.dict(os.environ):
            launcher.main()
        ex.assert_called_once()
        self.assertEqual(m.call_count, len(pip))
        return launcher.load_state()

    def test_nowhere_to_return(self):
        """Первая установка: прежнего кода нет — работаем, но живым не считаем и pip повторяем, пока не получится."""
        self.push("2", requirements_txt="a==2")
        shutil.rmtree(os.path.join(self.root, ".git"), onexc=lambda f, p, e: (os.chmod(p, 0o700), f(p)))
        os.remove(os.path.join(self.root, ".local", "launcher.json"))
        self.assertTrue(self.main(False)["pip"])
        self.assertEqual(self.read(), "2")
        launcher.mark_alive()
        st = launcher.load_state()
        self.assertEqual((st["good"], st["n"]), ("", 0))
        self.assertFalse(self.main(True)["pip"])
        launcher.mark_alive()
        self.assertEqual(launcher.load_state()["good"], launcher.current())

    def test_previous_was_bad(self):
        """Исправление плохого кода не встало из-за библиотек — возвращаемся не на плохой, а на живой."""
        self.push("2")
        for _ in range(2):
            launcher.sync_git()
            launcher.mark_crash("ValueError: x")
        v3 = self.push("3", requirements_txt="a==3")
        st = self.main(False, False)
        self.assertEqual((self.read(), launcher.current(), st["libs"]["sha"], st["pip"]), ("1", self.v1, v3, True))
        launcher.mark_told("libs")
        self.assertTrue(self.main(False, True)["libs"]["told"])  # тот же коммит — второй раз владельцу не пишем
        launcher.mark_alive()
        self.assertEqual(launcher.load_state()["good"], self.v1)

    def test_rollback_disk_error(self):
        self.push("2", requirements_txt="a==2")
        with patch.object(launcher, "_go_back", side_effect=OSError("нет места")):
            self.assertTrue(self.main(False)["pip"])
        self.assertEqual(self.read(), "2")


class LibsTold(w2b.LauncherCase):
    """П-9: владелец узнаёт один раз, статус показывает причину, кнопка «Обновить бота» остаётся."""
    alive = w2b.BotMarks.alive

    def setUp(self):
        super().setUp()
        self.mt = w2b.importlib.import_module("cogs.maintenance")
        self.cog = self.mt.Maintenance.__new__(self.mt.Maintenance)
        self.home = w2b.SimpleNamespace(id=1, owner=w2b.SimpleNamespace(send=AsyncMock()))
        self.cog.bot = w2b.SimpleNamespace(is_closed=lambda: False, guilds=[self.home], is_home=lambda g: True, ch=lambda g, k: None,
                                           embed=lambda t, d, c, g: w2b.discord.Embed(title=t, description=d))

    def test_told_and_shown(self):
        sha = "b" * 40
        self.state_file(json.dumps({"zip": "a" * 40, "good": "a" * 40, "skip": {"sha": sha, "why": "библиотеки не поставились"},
                                    "libs": {"sha": sha, "told": False}}))
        self.assertIn("не поставлен: библиотеки не поставились", "\n".join(self.mt.update_lines()))
        self.alive()
        self.alive()
        self.home.owner.send.assert_awaited_once()
        self.assertIn("не установились библиотеки", self.home.owner.send.await_args.kwargs["embed"].description)
        self.state_file(json.dumps({"pip": True}))
        self.assertIn("повторю при перезапуске", "\n".join(self.mt.update_lines()))

    def test_update_button_stays(self):
        msg = w2b.MagicMock(edit=AsyncMock())
        store = {"update:msg": "7:8", "update:notified": "2099.01.01"}
        self.cog.bot = w2b.MagicMock()
        self.cog.bot.db.get, self.cog.bot.db.set = store.get, store.__setitem__
        self.cog.bot.get_channel.return_value.get_partial_message.return_value = msg
        asyncio.run(self.cog.close_update_notice("2026.12.23"))
        msg.edit.assert_not_awaited()
        self.assertEqual(store["update:msg"], "7:8")
        store["update:notified"] = self.mt.load_changelog()[1]["v"]  # встала эта или более новая
        asyncio.run(self.cog.close_update_notice("2026.12.23"))
        msg.edit.assert_awaited_once()


class StoppedOnPc(unittest.TestCase):
    """П-12: бота на ПК остановили руками — файл для переноса и напоминание есть всё равно."""

    def setUp(self):
        w2b.RunOnPc.setUp(self)
        self.exits = patch.object(launcher, "forgive_start")
        self.forgive = self.exits.start()
        self.addCleanup(self.exits.stop)

    make, log = w2b.RunOnPc.make, w2b.RunOnPc.log

    def main(self, alive=False, proc=None, **more):
        rp = w2b.run_pc
        ps = [patch.object(rp, "host_alive", return_value=alive), patch.object(rp, "has_token", return_value=True),
              patch.object(rp, "update"), patch.object(rp, "take_db", return_value=None),
              patch.object(rp.sys, "argv", ["run_pc.py"]), patch.object(rp.subprocess, "Popen", return_value=proc),
              *(patch.object(rp.time, k, v) for k, v in more.items())]
        with w2b.contextlib.ExitStack() as st:
            for p in ps:
                st.enter_context(p)
            return rp.main()

    def bot(self, *waits):
        """Подставной бот: чем кончаются ожидания по очереди."""
        p = w2b.MagicMock(returncode=None)
        p.poll.return_value = None
        p.wait.side_effect = waits
        return p

    def zips(self):
        d = os.path.join(self.dir, "backups")
        return [os.path.join(d, x) for x in os.listdir(d)] if os.path.isdir(d) else []

    def test_ctrl_c(self):
        self.make(self.db, -0.05)  # писал в базу после запуска
        proc = self.bot(KeyboardInterrupt(), 0)
        self.assertEqual(self.main(proc=proc), 0)
        proc.terminate.assert_not_called()  # закрылся сам, как и положено по Ctrl+C
        self.forgive.assert_not_called()
        self.assertEqual(len(self.zips()), 1)
        self.assertIn(self.zips()[0], self.log())
        self.assertEqual(self.main(alive=True), 1)  # хостинг уже работает — напоминаем про файл
        self.assertIn(self.zips()[0], self.said[-1])

    def test_does_not_close(self):
        self.make(self.db, 5)
        proc = self.bot(KeyboardInterrupt(), KeyboardInterrupt(), subprocess.TimeoutExpired("bot", 30), 0)
        self.assertEqual(self.main(proc=proc), 0)
        proc.terminate.assert_called_once()
        proc.kill.assert_called_once()
        self.forgive.assert_called_once()  # выключили сами — новый код ни при чём
        self.assertEqual(self.zips(), [])  # после запуска ничего не записано — переносить нечего
        self.main(alive=True)
        self.assertNotIn("family-pc-", self.said[-1])

    def test_ctrl_c_between_starts(self):
        self.make(self.db, -0.05)
        proc = w2b.MagicMock(returncode=1)
        proc.poll.return_value = 1
        self.assertEqual(self.main(proc=proc, sleep=w2b.MagicMock(side_effect=KeyboardInterrupt)), 0)
        self.assertEqual(len(self.zips()), 1)


if __name__ == "__main__":
    unittest.main()
