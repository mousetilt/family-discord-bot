# -*- coding: utf-8 -*-
"""Исправления по ревью, четвёртая волна (участок w4b): ключи в базе, задачи GitHub, запланированное с сайта.
Без сети и Discord."""
import asyncio
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")
os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "test.db"))  # не трогать боевую базу

import launcher  # noqa: E402
from core import config, secret  # noqa: E402
from core.botcore import FamilyBot  # noqa: E402
from core.db import DB  # noqa: E402
from tests import test_fix_w2a as W2  # noqa: E402

GID = 5
AI_KEY, GH_KEY = "gsk_" + "a1B2" * 12, "github_pat_" + "Zz9" * 20
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def as_old_version(db):
    """Что увидит версия 457609d после отката: она берёт ключи из базы без расшифровки."""
    return db.gget(GID, "ai:groq"), db.get("dev:gh_token")


class OldBase(unittest.TestCase):
    """База прежней версии на диске: ключи открыты."""

    def setUp(self):
        d = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(d.cleanup)
        self.path = os.path.join(d.name, "family.db")
        db = DB(self.path)
        db.gset(GID, "ai:groq", AI_KEY)
        db.set("dev:gh_token", GH_KEY)
        db.set("home_guild", "1")
        db.c.close()

    def start(self):
        with patch.object(config, "DB_PATH", self.path), patch.object(config, "GUILD_ID", 0):
            bot = FamilyBot()
        self.addCleanup(bot.db.c.close)
        return bot


class SealAfterAlive(OldBase):
    """П-1: ключи шифруются, только когда автооткат уже не случится."""

    def later(self, bot, good="abc", closed=False):
        """Прошло время после готовности: launcher помнит живым коммит good, сейчас стоит abc."""
        from core import keycare
        bot.wait_until_ready, bot.is_closed = AsyncMock(), MagicMock(return_value=closed)
        nap = AsyncMock()
        with patch.object(launcher, "current", return_value="abc"), patch("asyncio.sleep", nap), \
                patch.object(launcher, "load_state", return_value={"good": good}):
            asyncio.run(keycare.seal_later(bot))
        return nap.await_args.args[0]

    def test_rollback_reads_keys(self):
        bot = self.start()
        self.assertEqual(as_old_version(bot.db), (AI_KEY, GH_KEY))
        self.assertEqual(bot.ai_for(GID).keys["groq"], AI_KEY)
        secret.write(bot.db, "ai:gemini", "AIzaNEW", GID)  # введён в первые полчаса — прошлая версия его тоже прочтёт
        self.assertEqual(bot.db.gget(GID, "ai:gemini"), "AIzaNEW")
        self.assertEqual(secret.read(bot.db, "ai:gemini", GID), "AIzaNEW")

    def test_sealed_half_an_hour_after_mark(self):
        from cogs.maintenance import ALIVE_SEC
        bot = self.start()
        self.assertGreaterEqual(self.later(bot), ALIVE_SEC + 30 * 60)
        self.assertTrue(all(v.startswith(secret.PREFIX) for v in as_old_version(bot.db)))
        self.assertEqual(bot.ai_for(GID).keys["groq"], AI_KEY)
        secret.write(bot.db, "ai:gemini", "AIzaNEW", GID)
        self.assertTrue(bot.db.gget(GID, "ai:gemini").startswith(secret.PREFIX))

    def test_not_alive_not_sealed(self):
        for kw in ({"good": "прежний"}, {"closed": True}):
            with self.subTest(kw):
                bot = self.start()
                self.later(bot, **kw)
                self.assertEqual(as_old_version(bot.db), (AI_KEY, GH_KEY))

    def test_started_by_bot_once(self):
        bot = self.start()
        names = []

        def spawn(coro, name=None):
            coro.close()
            names.append(name)
            return asyncio.get_running_loop().create_task(asyncio.sleep(0))
        bot.spawn = spawn
        bot._connection.application_id = 1
        with patch.object(config, "EXTENSIONS", []), patch.object(config, "GUILD_ID", 0):
            asyncio.run(bot.setup_hook())
        self.assertEqual(names.count("seal-keys"), 1)

    def test_unseal_for_manual_rollback(self):
        """Команда из core/secret.py: ключи снова открыты, следующий введённый — тоже."""
        bot = self.start()
        secret.seal_all(bot.db)
        with open(secret.__file__, encoding="utf-8") as f:
            cmd = next(x for x in f if "python3 -c" in x).split('python3 -c "', 1)[1].rsplit('"', 1)[0]
        p = subprocess.run([sys.executable, "-c", cmd], cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                           env=dict(os.environ, DB_PATH=self.path, PYTHONUTF8="1"), timeout=50)
        self.assertEqual((p.returncode, p.stdout.split()[-1:]), (0, ["2"]), p.stderr)
        self.assertEqual(as_old_version(bot.db), (AI_KEY, GH_KEY))
        secret.write(bot.db, "ai:gemini", "AIzaNEW", GID)
        self.assertEqual(bot.db.gget(GID, "ai:gemini"), "AIzaNEW")


class Issues(unittest.IsolatedAsyncioTestCase):
    """Задачи GitHub об ошибках. Маленький GitHub в памяти и сама ошибка — из test_fix_w2a."""
    asyncSetUp, make, boom = W2.ErrorIssues.asyncSetUp, W2.ErrorIssues.make, W2.ErrorIssues.boom
    later, close = W2.ErrorIssues.later, W2.ErrorIssues.close
    read_only = False

    async def gh(self, method, path, token, payload=None):
        if self.read_only and method != "GET":  # токен без Issues: write в публичном репозитории
            self.calls.append((method, path))
            return 403, {}
        return await W2.ErrorIssues.gh(self, method, path, token, payload)

    def told(self):
        return [c.args[0] for c in self.dev.send.await_args_list if c.args]

    async def closed_and_back(self):
        """Задачу закрыли, ошибка повторилась на новой версии, а токен умеет только читать."""
        await self.boom()
        self.later()
        self.close(5, 3600)
        self.ver, self.read_only = "2", True
        self.calls.clear()

    async def test_read_only_token_tells_once(self):
        """П-2: чтение разрешено, запись нет — одно ЛС, а не каждые 10 минут; GitHub спрашиваем раз в час."""
        await self.closed_and_back()
        for _ in range(6):
            await self.boom()
        self.assertEqual(len(self.told()), 1)
        self.assertEqual([m for m, _ in self.calls], ["GET", "PATCH"])
        for _ in range(3):  # прошли часы
            self.cog.gh_denied -= 3601
            await self.cog.report()
        self.assertEqual((len(self.told()), len(self.calls)), (1, 8))

    async def test_read_only_token_new_errors(self):
        """П-2: рядом сверяется другая задача — её удачное чтение не снимает отметку об отказе."""
        await self.closed_and_back()
        self.db.q("INSERT INTO bot_errors(sig, title, sample, first_ts, last_ts, reported, gh, checked, version, pub) "
                  "VALUES('new', 'Новая', '', 1, 1, 0, 1, 0, '2', 'Новая')")
        for _ in range(3):
            self.cog.gh_denied = 0
            await self.boom()
        self.assertEqual(len(self.told()), 1)

    async def test_reopened_when_access_is_back(self):
        """П-2: отказ повтор ошибки не теряет — дали права, задача открылась, даже если больше она не повторялась."""
        await self.closed_and_back()
        await self.boom()
        self.assertEqual(self.issues[5]["state"], "closed")
        self.read_only = False
        self.cog.gh_denied -= 3601
        await self.cog.report()
        self.assertEqual(self.issues[5]["state"], "open")
        self.assertFalse(self.db.get("dev:gh_fail"))

    async def test_new_token_at_once(self):
        """П-2: разработчик ввёл новый токен — час не ждём."""
        await self.closed_and_back()
        await self.boom()
        self.read_only = False
        self.db.set("dev:gh_fail", "")  # это делает окно /разработчик github
        await self.cog.report()
        self.assertEqual(self.issues[5]["state"], "open")

    async def test_closed_by_fix_not_installed_yet(self):
        """П-5: на версии 2 задача была открыта; её закрыло исправление (версия 3), а бот ещё на второй."""
        await self.boom()
        self.later()
        self.ver = "2"  # посторонняя версия, ошибка в ней осталась
        await self.boom()
        self.assertEqual(self.issues[5]["state"], "open")
        self.later()
        self.close(5, 300)
        await self.boom()
        self.assertEqual(self.issues[5]["state"], "closed")
        self.later()
        self.close(5, 3600)
        self.ver = "3"  # поставили исправление, а ошибка всё равно есть
        await self.boom()
        self.assertEqual(self.issues[5]["state"], "open")


if __name__ == "__main__":
    unittest.main()
