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
    return types.SimpleNamespace(returncode=int(pip_rc))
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
        for _ in range(8):
            if self.start()[1][-1:] == ["OLD"]:
                break
        self.assertEqual(self.head(), old, self.log)
        for _ in range(3):
            self.assertEqual(self.start()[1], ["OLD"], self.log)
        self.assertEqual((self.disk("launcher.py"), self.disk("bot.py")), (w2b.read("launcher.py"), OLD_BOT))
        self.assertEqual((self.state()["good"], self.state()["bad"]), (old, bad))
        self.push(core=fake_bot("FIXED", WORKS))
        self.assertEqual(self.start()[1], ["FIXED"], self.log)
        self.assertEqual(self.state()["good"], self.g(self.src, "rev-parse", "HEAD"))


if __name__ == "__main__":
    unittest.main()
