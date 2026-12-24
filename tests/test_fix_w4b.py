# -*- coding: utf-8 -*-
"""Исправления по ревью, четвёртая волна (участок w4b): ключи в базе, задачи GitHub, запланированное с сайта.
Без сети и Discord."""
import asyncio
import io
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")
os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "test.db"))  # не трогать боевую базу

import discord  # noqa: E402

import launcher  # noqa: E402
from core import config, secret, uploads  # noqa: E402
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


class CipherKeyChanged(OldBase):
    """П-3: сменилось окружение, которым зашифрованы ключи."""

    def sealed(self):
        """База, где всё зашифровано при прежнем окружении (только токен)."""
        with patch.dict(os.environ, DISCORD_TOKEN="токен-1", FORUM_SECRET=""):
            bot = self.start()
            secret.seal_all(bot.db)
            bot.db.gset(GID, "forum:pass", secret.encrypt("пароль"))
            bot.db.c.close()

    def test_forum_secret_added(self):
        """Заполнили FORUM_SECRET, токен прежний: всё читается, а потом и без него."""
        self.sealed()
        with patch.dict(os.environ, DISCORD_TOKEN="токен-1", FORUM_SECRET="строка"):
            bot = self.start()
            self.assertEqual(bot.ai_for(GID).keys["groq"], AI_KEY)
            self.assertFalse(secret.lost(bot.db, "ai:groq", GID))
        with patch.dict(os.environ, DISCORD_TOKEN="токен-2", FORUM_SECRET="строка"):  # уже перешифровано под FORUM_SECRET
            self.assertEqual(secret.read(bot.db, "ai:groq", GID), AI_KEY)
            self.assertEqual(secret.read(bot.db, "dev:gh_token"), GH_KEY)
            self.assertEqual(secret.read(bot.db, "forum:pass", GID), "пароль")

    def tell(self, bot, **env):
        """Старт бота: кому и что он сказал → (владельцу бота, семье)."""
        from core import keycare
        dm, chan = AsyncMock(), AsyncMock()
        family = W2.server(icon=None)
        home = MagicMock(id=1, guild=None, guild_id=1, icon=None, owner=MagicMock(send=dm))
        bot.wait_until_ready = AsyncMock()
        bot.ch = lambda g, k: MagicMock(send=chan) if g is family and k == "botcmd" else None
        with patch.object(FamilyBot, "guilds", [home, family]), patch.object(FamilyBot, "home_guilds", [home, family]):
            asyncio.run(keycare.tell_lost(bot))
        return [[c.kwargs["embed"].description for c in m.await_args_list] for m in (dm, chan)]

    def test_token_changed(self):
        """Токен перевыпустили: ключи потеряны — журнал, одно ЛС владельцу бота, одно сообщение семье."""
        self.sealed()
        with patch.dict(os.environ, DISCORD_TOKEN="токен-2", FORUM_SECRET=""):
            bot = self.start()
            with self.assertLogs("family-bot.secret", "WARNING") as journal:
                dm, chan = self.tell(bot)
            self.assertEqual((len(dm), len(chan)), (1, 1))
            self.assertIn("GitHub", dm[0])
            self.assertIn("/ии ключ", chan[0])
            self.assertIn("/форум вход", chan[0])
            self.assertNotIn("GitHub", chan[0])  # чужой семье это знать незачем
            for text in (*dm, *chan, *journal.output):
                self.assertNotIn(secret.PREFIX, text)
            self.assertEqual(self.tell(bot), [[], []])  # следующий старт — молча
            # ввели заново, а потом токен сменили ещё раз — это новая потеря
            secret.write(bot.db, "ai:groq", AI_KEY, GID)
            self.assertEqual(self.tell(bot), [[], []])
        with patch.dict(os.environ, DISCORD_TOKEN="токен-3", FORUM_SECRET=""):
            dm, chan = self.tell(bot)
            self.assertEqual((len(dm), len(chan)), (1, 1))

    def test_not_delivered_is_repeated(self):
        """ЛС закрыты — скажем при следующем старте."""
        self.sealed()
        with patch.dict(os.environ, DISCORD_TOKEN="токен-2", FORUM_SECRET=""):
            bot = self.start()
            from core import keycare
            no = discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "closed")
            home = MagicMock(id=1, guild=None, guild_id=1, icon=None, owner=MagicMock(send=AsyncMock(side_effect=no)))
            bot.wait_until_ready, bot.ch = AsyncMock(), lambda g, k: None
            with patch.object(FamilyBot, "guilds", [home]), patch.object(FamilyBot, "home_guilds", [home]):
                asyncio.run(keycare.tell_lost(bot))
            dm, chan = self.tell(bot)
            self.assertEqual((len(dm), len(chan)), (1, 1))

    def test_nothing_lost(self):
        self.assertEqual(self.tell(self.start()), [[], []])


class RestoreKeepsKeys(OldBase):
    """П-4: восстановление из копии на хосте не портит рабочие ключи."""

    def restore(self, bot, change):
        """Копия на хосте → change(база) → восстановление из этой копии."""
        from cogs import daily
        copy = daily.host_backup(self.path, os.path.join(os.path.dirname(self.path), "backups"))
        with patch.dict(os.environ, DISCORD_TOKEN="токен-2", FORUM_SECRET=""):
            change(bot.db)
            daily.restore_into(bot.db.c, copy)
            return {k: secret.read(bot.db, k, GID) for k in ("ai:groq", "forum:pass", "forum:cookies", "forum:login")}

    def old(self):
        with patch.dict(os.environ, DISCORD_TOKEN="токен-1", FORUM_SECRET=""):
            bot = self.start()
            secret.seal_all(bot.db)
            for key, value in (("forum:pass", "старый"), ("forum:cookies", "куки старого")):
                bot.db.gset(GID, key, secret.encrypt(value))
            bot.db.gset(GID, "forum:login", "Старый")
        return bot

    def test_entered_again_after_token_change(self):
        bot = self.old()

        def change(db):
            secret.write(db, "ai:groq", AI_KEY + "2", GID)
            secret.write(db, "dev:gh_token", GH_KEY + "2")
            db.gset(GID, "forum:pass", secret.encrypt("новый"))
            db.gset(GID, "forum:login", "Новый")
            db.gdel(GID, "forum:cookies")
        got = self.restore(bot, change)
        # вход на форум — целиком нынешний: чужие логин и сессия к новому паролю не подойдут
        self.assertEqual(got, {"ai:groq": AI_KEY + "2", "forum:pass": "новый", "forum:cookies": None,
                               "forum:login": "Новый"})
        with patch.dict(os.environ, DISCORD_TOKEN="токен-2", FORUM_SECRET=""):
            self.assertEqual(secret.read(bot.db, "dev:gh_token"), GH_KEY + "2")

    def test_readable_copy_beats_unreadable(self):
        """Токен сменили, ключ заново не вводили, а в копии он ещё открытый — берём из копии."""
        bot = self.start()

        def change(db):
            with patch.dict(os.environ, DISCORD_TOKEN="токен-1"):
                secret.seal_all(db)
            self.assertIsNone(secret.read(db, "ai:groq", GID))
        self.assertEqual(self.restore(bot, change)["ai:groq"], AI_KEY)


class PictureOnTime(unittest.TestCase):
    """П-6: запланированное с картинкой."""
    setUp, form, channel = W2.SiteSchedule.setUp, W2.SiteSchedule.form, staticmethod(W2.SiteSchedule.channel)
    PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 100

    def fire(self):
        """Час настал только что."""
        from cogs.automation import SCHEMA
        self.bot.db.q("UPDATE scheduled SET run_at=? WHERE status='wait'", int(time.time()) - 1)
        self.bot.db.c.executescript(SCHEMA)
        asyncio.run(self.au.sched_loop.coro(self.au))

    def files(self):
        return [p for p in self.dir.rglob("*") if p.is_file()]

    def run(self, result=None):
        with tempfile.TemporaryDirectory() as d, patch.object(uploads, "DIR", pathlib.Path(d)):
            self.dir = pathlib.Path(d)
            return super().run(result)

    def upload(self, **kw):
        return self.form(imagefile=MagicMock(file=io.BytesIO(self.PNG)), **kw)

    def test_no_right_to_attach(self):
        """О нехватке права «Прикреплять файлы» — сразу, а не в назначенный час."""
        rights = discord.Permissions.all()
        rights.attach_files = False
        self.other.permissions_for.return_value = rights
        said = self.upload()
        self.assertIn("err=", said)
        self.assertIn("«Прикреплять файлы»", said)
        with patch("core.newsart.cover", AsyncMock(return_value=self.PNG)) as cover:
            self.assertIn("«Прикреплять файлы»", self.form(image="", cover="plain"))
        cover.assert_not_awaited()  # обложку зря не рисуем
        self.assertEqual(self.files(), [])
        self.assertIn("Запланировано", self.form())  # картинка по ссылке этого права не требует
        self.assertIn("Запланировано", self.form(image=""))

    def test_kept_until_sent(self):
        """Discord отказал — картинка цела; вышло — файл убран."""
        self.bot.db.q("DELETE FROM scheduled")
        self.assertIn("Запланировано", self.upload())
        no = discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Missing Permissions")
        self.other.send.side_effect = no
        with self.assertLogs("family-bot.auto", "ERROR"):
            self.fire()
        self.assertEqual(self.bot.db.one("SELECT status FROM scheduled")["status"], "fail")
        self.assertEqual([p.read_bytes() for p in self.files()], [self.PNG])
        self.other.send.side_effect = None
        self.bot.db.q("UPDATE scheduled SET status='wait'")
        self.fire()
        self.assertEqual(self.other.send.await_args.kwargs["file"].fp.read(), self.PNG)
        self.assertEqual(self.files(), [])

    def test_old_failures_do_not_pile_up(self):
        """Картинки не вышедших объявлений лежат месяц, потом место освобождается."""
        self.bot.db.q("DELETE FROM scheduled")
        self.upload()
        self.other.send.side_effect = discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "нет")
        with self.assertLogs("family-bot.auto", "ERROR"):
            self.fire()
            first = self.files()
            self.bot.db.q("UPDATE scheduled SET run_at=run_at-31*86400")
            self.upload()
            self.fire()
        self.assertEqual((len(first), len(self.files())), (1, 1))
        self.assertNotEqual(self.files(), first)


if __name__ == "__main__":
    unittest.main()
