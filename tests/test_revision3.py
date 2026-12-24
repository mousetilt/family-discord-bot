import asyncio
import os
import sqlite3
import tempfile
import unittest
import zipfile

os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "test.db"))  # не трогать боевую базу

from core.family import NUMBER_GROUPS, NUMBERS  # noqa: E402


class NumberGroups(unittest.TestCase):
    def test_modal_fits(self):
        # окно Discord вмещает не больше 5 полей — иначе /настройки → Числа не откроется
        for g, (title, keys) in NUMBER_GROUPS.items():
            self.assertLessEqual(len(keys), 5, g)
            self.assertLessEqual(len(title), 45, g)

    def test_all_numbers_reachable(self):
        grouped = [k for _, ks in NUMBER_GROUPS.values() for k in ks]
        self.assertEqual(sorted(grouped), sorted(set(grouped)))
        self.assertEqual(set(grouped), set(NUMBERS))

    def test_modal_builds(self):
        from cogs.control import NumbersModal

        class Bot:
            def num(self, guild, k):
                return NUMBERS[k][1]

        async def build():
            for g in NUMBER_GROUPS:
                NumbersModal(Bot(), None, g)
        asyncio.run(build())


class Backup(unittest.TestCase):
    def test_no_secrets(self):
        from cogs.daily import make_backup
        path = os.path.join(tempfile.mkdtemp(), "t.db")
        c = sqlite3.connect(path)
        c.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
        c.execute("CREATE TABLE guild_settings (guild_id INTEGER, key TEXT, value TEXT)")
        c.executemany("INSERT INTO settings VALUES (?,?)", [("dev:gh_token", "x"), ("home_guild", "1")])
        c.executemany("INSERT INTO guild_settings VALUES (1,?,?)",
                      [("ai:gemini", "k"), ("ai:claude", "k"), ("ai:primary", "claude"), ("forum:pass", "p")])
        c.commit()
        c.close()
        buf = make_backup(path, home_gid=1)
        out = os.path.join(tempfile.mkdtemp(), "o.db")
        with zipfile.ZipFile(buf) as z, open(out, "wb") as f:
            f.write(z.read("family.db"))
        d = sqlite3.connect(out)
        self.assertEqual({r[0] for r in d.execute("SELECT key FROM settings")}, {"home_guild"})
        self.assertEqual({r[0] for r in d.execute("SELECT key FROM guild_settings")}, {"ai:primary"})
        d.close()


class PublicUrl(unittest.TestCase):
    def test_blocks_internal(self):
        from core.kb import check_public_url
        for u in ("http://127.0.0.1:8080/x", "http://localhost/", "http://10.0.0.5/", "http://169.254.169.254/",
                  "file:///etc/passwd", "ftp://example.com/"):
            with self.assertRaises(ValueError, msg=u):
                asyncio.run(check_public_url(u))


class Health(unittest.TestCase):
    """/семья проверка: находит проблемы и предлагает правильную кнопку."""

    def make(self, built=True, keys=None):
        import types
        from discord import Permissions
        from core.ai import AI
        from core.db import DB
        from core.kb import KnowledgeBase
        db = DB(":memory:")
        perms = types.SimpleNamespace(administrator=True)
        top = types.SimpleNamespace(position=99)
        guild = types.SimpleNamespace(guild_id=7, id=7, roles=[], channels=[],
                                      me=types.SimpleNamespace(guild_permissions=perms, top_role=top))
        if built:
            db.gset(7, "role:leader", 1)

        class Bot:
            intents = types.SimpleNamespace(members=True)

            def __init__(self):
                self.db = db
                self.kb = KnowledgeBase(db)

            def feature(self, g, k):
                return k in ("lawyer", "forum")

            def role(self, g, k):
                return types.SimpleNamespace(id=2, name=k, permissions=Permissions.none()) if k != "treasurer" else None

            def ch(self, g, k):
                return None if k == "news" else object()

            def is_home(self, g):
                return False

            def ai_for(self, g):
                return AI(db, keys=keys or {}, scope=7)
        return Bot(), guild

    def test_not_built(self):
        from core import health
        bot, g = self.make(built=False)
        items = health.check(bot, g)
        self.assertTrue(any(i.fix == "wizard" and i.level == health.BAD for i in items))

    def test_problems(self):
        from core import health
        bot, g = self.make()
        items = health.check(bot, g)
        fixes = {i.fix for i in items if i.level != health.OK}
        self.assertTrue({"ai", "build", "profile"} <= fixes, fixes)
        text = health.render(items)
        self.assertIn("форума", text)
        self.assertIn("База юриста", text)
        self.assertTrue(health.summary(items).startswith("❌"))

    def test_ai_ok(self):
        from core import health
        bot, g = self.make(keys={"groq": "q", "gemini": "g"})
        items = health.check(bot, g)
        self.assertFalse(any(i.fix == "ai" for i in items))


class HostBackups(unittest.TestCase):
    """Копии на хосте: ротация, проверка файла, восстановление с сохранением ключей."""

    def db(self, path, note):
        c = sqlite3.connect(path)
        c.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS guild_settings (guild_id INTEGER, key TEXT, value TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS applications (id INTEGER)")
        c.execute("INSERT INTO settings VALUES ('note', ?)", (note,))
        c.commit()
        return c

    def test_rotation_and_restore(self):
        from cogs.daily import check_copy, host_backup, host_backups, restore_into
        d = tempfile.mkdtemp()
        live_path = os.path.join(d, "live.db")
        live = self.db(live_path, "old")
        folder = os.path.join(d, "backups")
        for day in range(1, 10):
            host_backup(live_path, folder, f"family-2026-11-{day:02d}.db", keep=7)
        self.assertEqual(len(host_backups(folder)), 7)
        self.assertEqual(host_backups(folder)[0][1], "2026-11-09")
        # после копии база ушла вперёд, и появились ключи
        live.execute("UPDATE settings SET value='new' WHERE key='note'")
        live.execute("INSERT INTO guild_settings VALUES (1, 'ai:gemini', 'secret')")
        live.execute("INSERT INTO settings VALUES ('dev:gh_token', 'tok')")
        live.commit()
        restore_into(live, os.path.join(folder, "family-2026-11-09.db"))
        self.assertEqual(live.execute("SELECT value FROM settings WHERE key='note'").fetchone()[0], "old")
        self.assertEqual(live.execute("SELECT value FROM guild_settings WHERE key='ai:gemini'").fetchone()[0], "secret")
        self.assertEqual(live.execute("SELECT value FROM settings WHERE key='dev:gh_token'").fetchone()[0], "tok")
        live.close()
        junk = os.path.join(d, "junk.db")
        with open(junk, "wb") as f:
            f.write(b"not a database at all" * 50)
        with self.assertRaises(ValueError):
            check_copy(junk)


class CommandGroups(unittest.TestCase):
    """Служебные команды — в /бот и /помощник; после перезагрузки модуля не дублируются и привязаны к нему."""

    def test_groups(self):
        import logging
        from discord import app_commands
        from core import config
        from core.botcore import FamilyBot
        logging.disable(logging.CRITICAL)

        async def run():
            bot = FamilyBot(presences=False)
            for ext in config.EXTENSIONS:
                await bot.load_extension(ext)
            roots = [c.name for c in bot.tree.get_commands()]
            await bot.reload_extension("cogs.persona")
            roots2 = [c.name for c in bot.tree.get_commands()]
            grp = bot.tree.get_command("помощник")
            visits = grp.get_command("визиты")
            same = visits.binding is bot.get_cog("Persona")
            subs = {g: sorted(c.name for c in bot.tree.get_command(g).commands) for g in bot.COMMAND_GROUPS}
            qn = {c.qualified_name for c in bot.tree.walk_commands() if isinstance(c, app_commands.Command)}
            await bot.close()
            return roots, roots2, same, subs, qn

        roots, roots2, same, subs, qn = asyncio.run(run())
        logging.disable(logging.NOTSET)
        for g, (_, _, names) in __import__("core.botcore", fromlist=["FamilyBot"]).FamilyBot.COMMAND_GROUPS.items():
            self.assertEqual(subs[g], sorted(names))
            for n in names:
                self.assertNotIn(n, roots)
        self.assertEqual(sorted(roots), sorted(roots2))
        self.assertTrue(same)
        self.assertLessEqual(len(roots), 80)  # предел Discord — 100; держим запас под новые фичи
        from cogs.hub import ACTIONS
        for key, (_, _, cmd, _) in ACTIONS.items():
            if not cmd:
                continue
            self.assertIn(cmd, qn, f"кнопка панели {key} ведёт на несуществующую команду /{cmd}")


class MorningDigest(unittest.TestCase):
    """Утренняя сводка: сборы на сутки, новые дела форума."""

    def test_today_and_forum(self):
        import json
        import time
        import types
        from cogs import daily
        from cogs.forumwatch import SCHEMA as FSCHEMA
        from core.db import DB
        db = DB(":memory:")
        db.c.executescript(FSCHEMA)
        t = int(time.time())
        db.q("INSERT INTO events(message_id, guild_id, data, created_at) VALUES(1, 7, ?, '')",
             json.dumps({"what": "Стрела", "ts": t + 3600, "yes": [1, 2]}))
        db.q("INSERT INTO events(message_id, guild_id, data, created_at) VALUES(2, 7, ?, '')",
             json.dumps({"what": "Через неделю", "ts": t + 7 * 86400, "yes": []}))
        db.q("INSERT INTO forum_cases(guild_id, thread_id, title, url, role, status, created_ts) "
             "VALUES(7, 5, 'Иск к Ульянову', 'https://f/5', 'defendant', 'pending', ?)", t)

        class FW:
            def case_status(self, g, c):
                return c["status"]

        bot = types.SimpleNamespace(db=db, get_cog=lambda n: FW() if n == "ForumWatch" else None,
                                    feature=lambda g, k: True)
        d = daily.Daily.__new__(daily.Daily)
        d.bot = bot
        g = types.SimpleNamespace(id=7)
        today = d.today_events(g)
        self.assertEqual(len(today), 1)
        self.assertIn("Стрела", today[0])
        self.assertIn("идут: 2", today[0])
        lines = d.forum_lines(g, "2000-01-01T00:00:00+00:00")
        self.assertIn("Иск к Ульянову", lines[0])
        self.assertIn("**1**", lines[-1])


class CanDo(unittest.TestCase):
    """«Что я могу?»: рядовой видит свои разделы и речь, руководство — больше."""

    def test_abilities(self):
        import types
        from unittest import mock
        import discord
        from cogs import assistant, hub

        def member(roles):
            m = mock.MagicMock(spec=discord.Member)
            m.id, m.display_name, m.roles_keys = 5, "Петя", roles
            m.guild = types.SimpleNamespace(owner_id=1)
            m.guild_permissions = types.SimpleNamespace(administrator=False)
            return m

        class Bot:
            def has(self, m, keys):
                return bool(set(m.roles_keys) & set(keys))

            def get_cog(self, name):
                if name != "Assistant":
                    return None
                a = assistant.Assistant.__new__(assistant.Assistant)
                a.bot = self
                return a
        bot = Bot()
        rank = member(["member"])
        boss = member(["leader", "member"])
        s1, p1 = hub.abilities(bot, rank)
        s2, p2 = hub.abilities(bot, boss)
        self.assertLess(len(p1), len(p2))
        self.assertLess(len(s1), len(s2))
        self.assertIn("Что ты можешь, Петя", hub.abilities_text(bot, rank))
        self.assertLessEqual(len(hub.abilities_text(bot, boss)), 1900)


class GatheringsCalendar(unittest.TestCase):
    """Сборы: отметка с лимитом мест, список ближайших."""

    def test_mark_and_upcoming(self):
        import json
        import time
        import types
        from cogs import gatherings as gm
        from core.db import DB
        d = {"what": "Стрела", "yes": [1], "maybe": [2], "no": [], "limit": 2}
        self.assertIsNone(gm.mark(d, 2, "yes"))
        self.assertEqual((d["yes"], d["maybe"]), ([1, 2], []))
        self.assertIsNotNone(gm.mark(d, 3, "yes"))  # мест нет
        self.assertIsNone(gm.mark(d, 1, "no"))
        self.assertEqual((d["yes"], d["no"]), ([2], [1]))
        db = DB(":memory:")
        t = int(time.time())
        for mid, what, ts in ((1, "Скоро", t + 3600), (2, "Через месяц", t + 40 * 86400), (3, "Завтра", t + 86400)):
            db.q("INSERT INTO events(message_id, guild_id, data, created_at) VALUES(?, 7, ?, '')", mid,
                 json.dumps({"what": what, "ts": ts, "yes": [], "maybe": []}))
        g = gm.Gatherings.__new__(gm.Gatherings)
        g.bot = types.SimpleNamespace(db=db)
        rows = g.upcoming(types.SimpleNamespace(id=7), 7)
        self.assertEqual(len(rows), 2)
        self.assertIn("Скоро", rows[0])
        self.assertIn("Завтра", rows[1])


class Spawn(unittest.TestCase):
    """bot.spawn: упавшая фоновая задача попадает в журнал ошибок, ссылка не теряется."""

    def test_error_logged(self):
        import logging
        from core.botcore import FamilyBot

        async def boom():
            raise RuntimeError("упал")

        async def ok():
            return 1

        async def run():
            bot = FamilyBot.__new__(FamilyBot)
            t1, t2 = bot.spawn(boom()), bot.spawn(ok())
            self.assertEqual(len(bot._bg_tasks), 2)
            await asyncio.gather(t1, t2, return_exceptions=True)
            await asyncio.sleep(0)
            return bot

        with self.assertLogs("family-bot", level=logging.ERROR) as cm:
            bot = asyncio.run(run())
        self.assertTrue(any("boom" in m for m in cm.output))
        self.assertEqual(len(bot._bg_tasks), 0)


class Issue3and4(unittest.TestCase):
    """#3 обрыв сети — не баг; #4 кнопка экзамена не успела (10062) — ответ откатывается, человек жмёт снова."""

    def test_transient(self):
        import aiohttp
        from cogs.errorwatch import transient
        try:
            try:
                raise FileNotFoundError(2, "No such file")
            except FileNotFoundError as e:
                raise aiohttp.ClientConnectorError(None, OSError("x")) from e
        except Exception as e:  # noqa: BLE001
            info = (type(e), e, e.__traceback__)
        self.assertTrue(transient(info))
        self.assertFalse(transient((KeyError, KeyError("x"), None)))
        self.assertFalse(transient(None))

    def test_exam_rollback(self):
        import types
        from unittest import mock
        import discord
        from cogs import applications as am

        class Resp:
            async def edit_message(self, **kw):
                raise discord.NotFound(mock.MagicMock(status=404), {"code": 10062, "message": "Unknown interaction"})

        cog = am.Applications.__new__(am.Applications)
        cog.bot = mock.MagicMock()
        s = types.SimpleNamespace(user_id=5, expired=False, answers=[], idx=0, time_min=10, training=False,
                                  questions=[{"q": "a", "options": ["1", "2"], "topic": "t", "correct": 0}] * 3)
        cog.sessions = {(0, 5): s}  # тест идёт сейчас: закрытому ответы не засчитываются
        inter = types.SimpleNamespace(user=types.SimpleNamespace(id=5), guild=None, response=Resp())

        async def go():
            with mock.patch.object(am, "QuestionView", lambda *a: None),                     mock.patch.object(am.Applications, "question_embed", lambda *a: None):
                await cog.answer(inter, s, 1)
        asyncio.run(go())
        self.assertEqual((s.idx, s.answers), (0, []))


if __name__ == "__main__":
    unittest.main()
