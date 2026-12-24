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


if __name__ == "__main__":
    unittest.main()
