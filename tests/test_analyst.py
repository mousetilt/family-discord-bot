# -*- coding: utf-8 -*-
"""Аналитик (core/analyst): доступы, изоляция, честность чисел, ход разговора с ИИ; таблицы и графики (core/plots);
правка готовых фото (core/imagine, cogs/pictures)."""
import asyncio
import io
import json
import os
import sqlite3
import time
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")

from core import analyst, config, imagine, plots, uploads  # noqa: E402
from core.db import DB  # noqa: E402

NOW = int(time.time())
DAY = 86400


def role(name):
    return types.SimpleNamespace(name=name, id=hash(name))


REC, LEAD_R, MEM = role("📨 Рекрутер"), role("👑 Глава"), role("👥 Член семьи")


def person(uid, name, *roles):
    return types.SimpleNamespace(id=uid, display_name=name, bot=False, roles=list(roles), voice=None, joined_at=None)


def family(asker="boss"):
    """Семья 5: Глава, рекрутёры Ваня (работает) и Петя (нет); рядом чужая семья 6."""
    from cogs.recruit import SCHEMA as REC_SCHEMA
    from core import stats
    db = DB(":memory:")
    db.c.executescript(REC_SCHEMA)
    stats.ensure(db)
    boss, vanya, petya, plain = (person(1, "Никита", LEAD_R, MEM), person(2, "Ваня", REC, MEM),
                                 person(3, "Петя", REC, MEM), person(4, "Коля", MEM))
    everyone = [boss, vanya, petya, plain]
    chans = {10: types.SimpleNamespace(id=10, name="общий", permissions_for=lambda m: MagicMock(view_channel=True)),
             11: types.SimpleNamespace(id=11, name="тайный-совет",
                                       permissions_for=lambda m: MagicMock(view_channel=m.id == 1))}
    g = types.SimpleNamespace(id=5, members=everyone, get_member=lambda u: next((m for m in everyone if m.id == u), None),
                              get_channel=chans.get)
    bot = MagicMock(db=db)
    bot.feature.return_value = True
    bot.brand.side_effect = lambda _g, t: t
    bot.role.side_effect = lambda _g, k: {"recruiter": REC, "leader": LEAD_R}.get(k)
    bot.in_family.return_value = True
    bot.rank_name.side_effect = lambda m: m.roles[0].name
    bot.family_members.side_effect = lambda _g: everyone
    bot.get_cog.return_value = None
    # права: Глава — всё, Ваня — кадры (и «руководящий состав» помощника), Коля — рядовой
    bot.has.side_effect = lambda m, keys: m.id == 1 or (m.id == 2 and "recruiter" in keys)
    for i in range(3):
        db.q("INSERT INTO hr_actions(guild_id, app_id, reviewer_id, outcome, ts) VALUES(5,?,2,'accepted',?)", i, NOW - DAY)
    db.q("INSERT INTO hr_actions(guild_id, app_id, reviewer_id, outcome, ts) VALUES(6,1,99,'accepted',?)", NOW)
    for uid, ch, h in ((2, 10, 2), (3, 10, 9), (4, 11, 1)):
        stats.add_voice(db, 5, uid, ch, NOW - DAY, NOW - DAY + h * 3600)
    db.touch(5, 3, voice=9 * 3600, msgs=40)
    db.q("INSERT INTO warns(guild_id, user_id, moderator_id, reason, created_at) VALUES(5,3,1,'опоздал','2026-12-01T10:00:00+00:00')")
    db.q("INSERT INTO treasury_tx(guild_id, user_id, actor_id, amount, kind, reason, ts) VALUES(5,2,1,50000,'in','взнос',?)", NOW)
    db.gset(5, "ai:gemini", "SECRET-KEY")
    return bot, g, {"boss": boss, "rec": vanya, "plain": plain}[asker]


def q(space, sql):
    return space.run(space.prepare(sql))[1]


class Access(unittest.TestCase):
    def test_boss_joins_tables(self):
        bot, g, me = family()
        s = analyst.Space(bot, g, me)
        rows = q(s, "SELECT p.person, COUNT(r.date) n FROM people p LEFT JOIN recruiting r ON r.recruiter=p.person "
                    "WHERE lower(p.posts) LIKE '%рекрутер%' GROUP BY p.person ORDER BY n")
        self.assertEqual(rows, [("Петя", 0), ("Ваня", 3)])  # и тот, у кого записей нет; чужой семьи нет
        self.assertEqual(q(s, "SELECT amount, kind FROM treasury"), [(50000, "приход")])
        self.assertEqual(q(s, "SELECT channel FROM voice WHERE person='Коля'"), [("тайный-совет",)])

    def test_plain_member_sees_only_own(self):
        bot, g, me = family("plain")
        s = analyst.Space(bot, g, me)
        for closed in ("treasury", "warns_x", "applications", "journal", "recruiting", "blacklist"):
            self.assertNotIn(closed, s.allowed)
        with self.assertRaisesRegex(ValueError, "недоступна"):
            s.prepare("SELECT * FROM treasury")
        self.assertEqual(q(s, "SELECT * FROM warns"), [])  # чужой выговор не виден
        self.assertEqual(q(s, "SELECT DISTINCT person FROM voice"), [("Коля",)])
        self.assertEqual(q(s, "SELECT channel FROM voice"), [("закрытый канал",)])
        cols, _ = s.run(s.prepare("SELECT * FROM people"))
        self.assertNotIn("static", cols)
        self.assertNotIn("active_warns", cols)
        self.assertNotIn("active_warns", s.schema())

    def test_role_based_tables(self):
        bot, g, me = family("rec")
        self.assertIn("recruiting", analyst.Space(bot, g, me).allowed)
        self.assertNotIn("journal", analyst.Space(bot, g, me).allowed)
        bot.feature.side_effect = lambda _g, k: k != "treasury"
        self.assertNotIn("treasury", analyst.Space(bot, g, family()[2]).allowed)

    def test_no_secrets_and_no_writes(self):
        bot, g, me = family()
        s = analyst.Space(bot, g, me)
        q(s, "SELECT COUNT(*) FROM people")
        for bad in ("DELETE FROM people", "DROP TABLE people", "ATTACH 'x.db' AS x", "PRAGMA table_info(people)",
                    "UPDATE people SET person=1", ""):
            with self.assertRaises(ValueError, msg=bad):
                s.prepare(bad)
        for bad in ("SELECT value FROM guild_settings", "SELECT * FROM sqlite_master", "SELECT load_extension('x')",
                    "SELECT randomblob(100)", "SELECT * FROM pragma_table_info('people')",
                    "WITH a AS (SELECT 1) DELETE FROM people", "SELECT 1; SELECT 2"):
            with self.assertRaises((sqlite3.Error, sqlite3.Warning), msg=bad):
                s.run(s.prepare(bad))
        self.assertEqual(q(s, "SELECT COUNT(*) FROM people"), [(4,)])
        self.assertEqual(bot.db.one("SELECT COUNT(*) n FROM warns")["n"], 1)

    def test_endless_query_is_stopped(self):
        bot, g, me = family()
        s = analyst.Space(bot, g, me)
        with patch.object(analyst, "SQL_SEC", 0.2):
            t = time.monotonic()
            with self.assertRaises(sqlite3.Error):
                s.run(s.prepare("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c) SELECT COUNT(*) FROM c"))
            self.assertLess(time.monotonic() - t, 3)

    def test_every_table_loads(self):
        """Колонки из описания есть у загрузчика, загрузчики не падают на пустой и на настоящей базе."""
        bot, g, me = family()
        s = analyst.Space(bot, g, me)
        self.assertEqual(set(s.allowed), set(analyst.TABLES))
        for t, spec in analyst.TABLES.items():
            q(s, f"SELECT * FROM {t}")
            for row in list(getattr(s, f"l_{t}")())[:1]:
                self.assertEqual(set(row), set(spec[1]), t)

    def test_every_loader_matches_real_schema(self):
        """Настоящие таблицы модулей: вставляем по строке и проверяем, что загрузчик её отдаёт."""
        bot, g, me = family()
        db = bot.db
        from cogs import choices, forumwatch, garage, jobs, journal
        from core import company, quest
        quest.ensure(db)
        company.ensure(db)
        fill_game(db)
        for mod in (choices, forumwatch, garage, jobs, journal):
            db.c.executescript(next(getattr(mod, n) for n in ("SCHEMA",) if hasattr(mod, n)))
        for sql in (
            "INSERT INTO vehicles(guild_id, user_id, model, plate) VALUES(5,2,'BMW','А001АА')",
            "INSERT INTO member_jobs VALUES(5,2,'МВД','капитан',1)",
            "INSERT INTO member_log(guild_id, user_id, actor_id, kind, text, ts) VALUES(5,2,1,'roles','снял <@3>',1765000000)",
            "INSERT INTO forum_cases(guild_id, thread_id, member_id, title) VALUES(5,1,2,'Иск')",
            "INSERT INTO choice_posts(id, guild_id, title, options) VALUES(1,5,'Куда',' [\"МВД\",\"ФСБ\"]')",
            "INSERT INTO choice_votes VALUES(1,5,2,1,1765000000)",
            "INSERT INTO fines(guild_id, user_id, amount, ts) VALUES(5,2,100,1765000000)",
            "INSERT INTO applications(guild_id, user_id, nick, status, created_at) VALUES(5,77,'Ник','accepted','2026-12-01')",
            "INSERT INTO exam_attempts(guild_id, user_id, score, total, passed) VALUES(5,2,9,10,1)",
            "INSERT INTO mentorships(guild_id, newbie_id, mentor_id) VALUES(5,3,2)",
            "INSERT INTO quest_answers(guild_id, user_id, task, value, ts) VALUES(5,2,'bank','777',1765000000)",
            "INSERT INTO market(guild_id, user_id, kind, title) VALUES(5,2,'sell','Дом')",
            "INSERT INTO relations(guild_id, family, status) VALUES(5,'Легасовы','союз')",
            "INSERT INTO treaties(guild_id, family, title) VALUES(5,'Легасовы','Мир')",
            "INSERT INTO blacklist(guild_id, nick) VALUES(5,'Злодей')",
            "INSERT INTO chronicle(guild_id, kind, text) VALUES(5,'x','было')",
            "INSERT INTO streams(guild_id, user_id, title) VALUES(5,2,'Стрим')",
            "INSERT INTO msg_day VALUES(5,2,'2026-12-01',10,7)",
            "INSERT INTO company_done(id, guild_id, contract, ts, by_id) VALUES(1,5,'fish',1765000000,2)",
            "INSERT INTO company_who VALUES(1,5,2,1765000000)",
        ):
            db.q(sql)
        db.q("INSERT INTO events VALUES(900,5,?,'2026-12-01T10:00:00+00:00')", json.dumps(
            {"what": "Сбор", "where": "База", "author": 1, "yes": [2, 3], "maybe": [], "no": [4], "came": [2], "checked": True}))
        s = analyst.Space(bot, g, me)
        for t in analyst.TABLES:
            cols, rows = s.run(s.prepare(f"SELECT * FROM {t}"))
            self.assertTrue(rows, t)
            self.assertEqual(cols, list(analyst.TABLES[t][1]), t)
        self.assertEqual(q(s, "SELECT choice FROM choices"), [("ФСБ",)])
        self.assertEqual(q(s, "SELECT text FROM journal"), [("снял Петя",)])
        self.assertEqual(q(s, "SELECT person FROM event_people WHERE came=0 AND answer='иду'"), [("Петя",)])
        self.assertEqual(q(s, "SELECT person FROM applications"), [("Ник (ушёл)",)])


def fill_game(db, gid=5):
    """Данные из игры — так, как их пишет настоящий сбор (core/gameapi)."""
    from core import gameapi as ga
    ga.ensure(db)
    # данные игры хранятся 90 дней от сегодня: дату считаем от текущей, иначе тесты однажды упадут сами
    iso = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 10 * 86400)) + "T17:%02d:00.000Z"
    ga.save_market(db, gid, "vehicles", {"vehicleStatistics": [{"model": "sultan", "modelName": "Sultan", "soldCount": 5, "averagePrice": 250}]})
    for p in ga.PERIODS:
        ga.save_rating(db, gid, p, {"organizations": [{"rank": 1, "familyId": 7, "name": "Ульяновы", "tag": "УЛН", "influence": "900"},
                                                      {"rank": 2, "familyId": 8, "name": "Соседи", "influence": "500"}]})
    for owner in (8, 7):
        ga.save_zones(db, gid, "captures", {"zones": [{"zoneId": 3, "familyId": owner, "familyName": "Ульяновы" if owner == 7 else "Соседи",
                                                       "controlStartTime": 1765000000000}]})
    ga.save_arena(db, gid, {"matches": [{"id": 1, "creatorLogin": "gamer", "gamemode": "deathmatch", "bank": 50000, "bankTax": 5000,
                                         "status": "finished", "createDate": iso % 0, "startDate": iso % 5, "endDate": iso % 35}]})
    ga.save_wars(db, gid, {"captures": [{"id": 9, "attackersId": 7, "attackersName": "Ульяновы", "defendersId": 8, "defendersName": "Соседи",
                                         "winner": 7, "selectedMapName": "Стройка", "startAt": iso % 0, "endAt": iso % 45, "uniqueAttackers": 12,
                                         "uniqueDefenders": 9, "players": {"7": [{"id": 1, "name": "gamer", "familyId": 7,
                                                                                  "familyName": "Ульяновы", "damage": 4200, "kills": 3}]}}]})


class GameData(unittest.TestCase):
    def test_questions_about_the_server(self):
        bot, g, me = family()
        fill_game(bot.db)
        fill_game(bot.db, 6)
        s = analyst.Space(bot, g, me)
        self.assertEqual(q(s, "SELECT org, ours, zones FROM game_orgs ORDER BY season_place"), [("Ульяновы", 1, 1), ("Соседи", 0, 0)])
        self.assertEqual(q(s, "SELECT to_org, COUNT(*) FROM game_point_changes GROUP BY to_org"), [("Ульяновы", 1)])
        self.assertEqual(q(s, "SELECT winner, minutes FROM game_wars"), [("Ульяновы", 45)])
        self.assertIn("majestic-rp.ru", analyst.basis(s, {"game_orgs"}))
        self.assertNotIn("majestic-rp.ru", analyst.basis(s, {"people"}))

    def test_module_off(self):
        bot, g, me = family()
        bot.feature.side_effect = lambda _g, k: not k.startswith("game")
        self.assertFalse([t for t in analyst.Space(bot, g, me).allowed if t.startswith("game_")])


class Honest(unittest.TestCase):
    RES = [(["а", "б"], [("Ваня", 12.48), ("2026-11-28 14:05", 1200), ("x", 7)])]

    def ok(self, text, **kw):
        self.assertEqual(analyst.ungrounded(text, self.RES, **kw), [], text)

    def test_allowed(self):
        for t in ("12.48", "12,5 часа", "около 12 часов", "1 200 сообщений", "28.11 в 14:05", "28 ноября 2026", "всего 3 человека",
                  "ни 1 заявки, 0 часов"):
            self.ok(t)
        self.ok("за 45 дней", question="что за 45 дней?")

    def test_invented(self):
        self.assertEqual(analyst.ungrounded("У Вани 15 часов и 37%", self.RES), ["15", "37"])
        self.assertTrue(analyst.ungrounded("12.9", self.RES))
        self.assertTrue(analyst.ungrounded("всего 13", self.RES))


class Talk(unittest.TestCase):
    SQL = ('SELECT p.person AS "Рекрутёр", COUNT(r.date) AS "Заявок" FROM people p LEFT JOIN recruiting r ON '
           "r.recruiter=p.person WHERE p.posts LIKE '%Рекрутер%' GROUP BY 1 ORDER BY 2 DESC")

    def ask(self, *replies, **kw):
        bot, g, me = family()
        self.ai = MagicMock(on=True, ask_json=AsyncMock(side_effect=list(replies)))
        bot.ai_for.return_value = self.ai
        with patch.object(analyst, "_chat", AsyncMock(return_value="Петя писал 5 дней назад, что уехал")):
            return asyncio.run(analyst.ask(bot, g, me, "кто неактивный рекрутёр?", **kw))

    def test_query_then_answer_with_table(self):
        r = self.ask({"sql": [self.SQL]}, {"answer": "Петя — 0 заявок, а Ваня сделал 3.", "table": 1,
                                          "chart": {"q": 1, "type": "bar", "title": "Заявки"}})
        self.assertIn("Петя — 0 заявок", r["text"])
        self.assertIn("Основано на данных бота", r["text"])
        self.assertEqual(r["table"], (["Рекрутёр", "Заявок"], [("Ваня", 3), ("Петя", 0)]))
        second = self.ai.ask_json.await_args_list[1].args[1]
        self.assertIn("Ваня | 3", second)
        self.assertNotIn("SECRET-KEY", str(self.ai.ask_json.await_args_list))
        self.assertEqual([n for n, _ in plots.files(r)], ["chart.png", "table.png"])

    def test_bad_sql_is_fixed(self):
        r = self.ask({"sql": "SELECT нет FROM people"}, {"sql": [self.SQL]}, {"answer": "У Вани 3."})
        self.assertIn("У Вани 3.", r["text"])
        self.assertIn("ОШИБКА", self.ai.ask_json.await_args_list[1].args[1])

    def test_invented_number_gets_one_retry(self):
        r = self.ask({"sql": [self.SQL]}, {"answer": "У Вани 88 заявок."}, {"answer": "У Вани 3 заявки."})
        self.assertIn("3 заявки", r["text"])
        self.assertIsNone(self.ask({"sql": [self.SQL]}, {"answer": "88"}, {"answer": "Точно 88"}))

    def test_chat_facts(self):
        r = self.ask({"chat": {"question": "где Петя", "names": ["Петя"]}}, {"answer": "Уехал 5 дней назад."})
        self.assertIn("истории чата", r["text"])

    def test_gives_up_softly(self):
        self.assertIsNone(self.ask({"skip": True}))
        self.assertIsNone(self.ask(RuntimeError("лимит")))
        self.assertIsNone(self.ask(*[{"sql": ["SELECT 1"]}] * 5))

    def test_everyone_ping_blocked(self):
        self.assertIsNone(self.ask({"answer": "@everyone гляньте"}, {"answer": "@everyone"}))


class Plots(unittest.TestCase):
    def test_render(self):
        rows = [(f"Имя {i} 🔥", i, None if i == 3 else i * 1.5) for i in range(40)]
        pic = plots.table(["Имя", "Число", "Ещё"], rows)
        self.assertEqual(uploads.sniff(pic), ".png")
        self.assertTrue(plots.bars("", ["Имя", "Число"], rows))
        self.assertTrue(plots.lines("", ["Д", "a", "b"], [("2026-12-01", 0, None), ("2026-12-02", 0, 5), ("x", 0, None)]))
        self.assertIsNone(plots.bars("", ["Имя", "Текст"], [("a", "b"), ("c", "d")]))
        self.assertIsNone(plots.lines("", ["Д", "n"], [("a", 1)]))
        names = [n for n, _ in plots.files({"table": (["Имя", "Число", "Ещё"], rows), "chart": None})]
        self.assertEqual(names, ["table.png", "table.csv"])

    def test_text(self):
        self.assertEqual(plots.clean(1200000), "1 200 000")
        self.assertEqual(plots.clean(12.50), "12.5")
        self.assertEqual(plots.clean("Петя 🔥 𝓧"), "Петя X")
        self.assertEqual(plots.clean("137700"), "137700")  # статик — не число
        self.assertEqual(plots.clean(float("inf")), "—")
        self.assertIn("'=cmd", plots.to_csv(["a"], [("=cmd()",)]).decode("utf-8-sig"))
        for top in (0, 1, 3, 7, 99, 100, 101, 12345, 0.4):
            self.assertGreaterEqual(plots.ticks(top)[-1], top)
            self.assertLessEqual(len(plots.ticks(top)), 6)


def photo(w=1600, h=900, fmt="JPEG", mode="RGB"):
    from PIL import Image
    b = io.BytesIO()
    Image.new(mode, (w, h), (90, 60, 30) if mode == "RGB" else (90, 60, 30, 0)).save(b, fmt)
    return b.getvalue()


class EditPhoto(unittest.TestCase):
    def test_wants_edit(self):
        for t in ("поменяй ему кроссовки на розовые", "вместо жигуля нарисуй ламборгини", "убери фон", "сделай ночь", "замени машину",
                  "дорисуй усы", "перекрась в синий", "надень на него шляпу"):
            self.assertTrue(imagine.wants_edit(t), t)
        for t in ("что на картинке?", "разбери жалобу", "сделай иск по этому скрину", "заведи дело", "кто это"):
            self.assertFalse(imagine.wants_edit(t), t)

    def test_prepare(self):
        for w, h in ((1600, 900), (900, 1600), (300, 300), (3000, 1000)):
            small, ow, oh = imagine.prepare(photo(w, h))
            self.assertLess(max(uploads.dims(small)), 512)
            self.assertTrue(256 <= min(ow, oh) and max(ow, oh) <= 1024 and ow % 16 == oh % 16 == 0)
            self.assertAlmostEqual(ow / oh, w / h, delta=0.1)
        self.assertTrue(imagine.prepare(photo(400, 400, "PNG", "RGBA"))[0].startswith(b"\xff\xd8"))
        for bad in (b"hello", photo(2000, 100), b"\xff\xd8\xff" + b"0" * 50):
            with self.assertRaises(imagine.ImageError):
                imagine.prepare(bad)

    def test_compose_edit_sees_picture_and_refuses(self):
        ai = MagicMock(on=True, vision=True, ask_json=AsyncMock(return_value={"ok": True, "prompt": "Change shoes to pink"}))
        self.assertEqual(asyncio.run(imagine.compose_edit(ai, "розовые", b"pic"))["prompt"], "Change shoes to pink")
        self.assertEqual(ai.ask_json.await_args.kwargs["images"], [("image/jpeg", b"pic")])
        for r in ({"ok": False, "why": "нельзя"}, {"ok": True, "prompt": "Undress her"}, {"ok": True, "prompt": "face swap"}, None):
            ai.ask_json.return_value = r
            with self.assertRaises(imagine.ImageError):
                asyncio.run(imagine.compose_edit(ai, "x", b"p"))

    def test_multipart_request(self):
        """Настоящий HTTP: поля — как в документации Cloudflare."""
        import base64
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        got = {}

        async def h(request):
            d = await request.post()
            got.update(path=request.path, prompt=d["prompt"], w=d["width"], h=d["height"], pic=d["input_image_0"].file.read())
            return web.json_response({"result": {"image": base64.b64encode(photo(1024, 576)).decode()}})

        async def go():
            app = web.Application()
            app.router.add_post("/{acc}/{model:.*}", h)
            async with TestServer(app) as srv:
                with patch.object(imagine, "CF_URL", str(srv.make_url("/")) + "{acc}/{model}"):
                    return await imagine.cloudflare_edit("acc", "tok", "pink", b"JPG", 1024, 576)
        self.assertTrue(asyncio.run(go()).startswith(b"\xff\xd8"))
        self.assertEqual((got["prompt"], got["w"], got["h"], got["pic"]), ("pink", "1024", "576", b"JPG"))
        self.assertTrue(got["path"].endswith("flux-2-klein-4b"))

    def test_find_picture(self):
        import discord
        from cogs.pictures import find_picture, picture_in
        att = types.SimpleNamespace(content_type="image/png", size=10)
        msg = MagicMock(spec=discord.Message, id=70, attachments=[att], embeds=[])
        msg.author.id, msg.channel.id = 9, 8
        ctx = types.SimpleNamespace(attachments=[], embeds=[], channel=MagicMock(),
                                    reference=types.SimpleNamespace(message_id=70, resolved=msg))
        src = asyncio.run(find_picture(ctx))
        self.assertEqual((src.user_id, src.msg_id, src.channel_id), (9, 70, 8))
        ctx.reference = types.SimpleNamespace(message_id=70, resolved=None, cached_message=None)
        ctx.channel.fetch_message = AsyncMock(return_value=msg)
        self.assertIsNotNone(asyncio.run(find_picture(ctx)))
        ctx.reference = None
        self.assertIsNone(asyncio.run(find_picture(ctx)))

        def emb(url):
            e = discord.Embed()
            e.set_image(url=url)
            return types.SimpleNamespace(attachments=[], embeds=[e])
        self.assertIsNotNone(picture_in(emb("https://cdn.discordapp.com/attachments/1/2/p.jpg?ex=1")))
        for bad in ("http://127.0.0.1/x.png", "https://evil.com/cdn.discordapp.com/x.png"):
            self.assertIsNone(picture_in(emb(bad)))

    def cog(self):
        from cogs.pictures import Pictures
        import discord
        bot = MagicMock(home_id=5, db=DB(":memory:"))
        bot.num.side_effect = lambda g, k: 10
        bot.feature.return_value = True
        bot.has.side_effect = lambda m, keys: list(keys) == list(config.FAMILY_PLUS)
        bot.embed.side_effect = lambda t, d, c, g: discord.Embed(title=t, color=c)
        bot.ai_for.return_value = MagicMock(on=True, vision=True, ask_json=AsyncMock(
            return_value={"ok": True, "prompt": "Pink sneakers", "title": "Розовые кроссовки"}))
        self.jobs = []
        bot.spawn.side_effect = self.jobs.append
        g = MagicMock(id=5)
        me = MagicMock(id=11, guild=g, display_name="Ваня")
        ctx = types.SimpleNamespace(
            attachments=[types.SimpleNamespace(content_type="image/jpeg", size=10, read=AsyncMock(return_value=photo()))],
            embeds=[], reference=None, id=70, author=types.SimpleNamespace(id=9), channel=MagicMock(id=8))
        ctx.channel.send = AsyncMock(return_value=MagicMock(edit=AsyncMock()))
        return Pictures(bot), bot, ctx, me

    def test_edit_flow(self):
        cog, bot, ctx, me = self.cog()
        self.assertIn("Cloudflare", asyncio.run(cog.start_edit(ctx, me, "розовые")))  # без ключа — понятная подсказка
        bot.db.gset(5, imagine.KEY, imagine.pack("a" * 32, "t" * 30))
        self.assertIn("🎨", asyncio.run(cog.start_edit(ctx, me, "кроссовки розовые")))
        with patch.object(imagine, "cloudflare_edit", AsyncMock(return_value=photo(1024, 576))) as ed:
            asyncio.run(self.jobs[0])
            self.assertEqual(ed.await_args.args[2], "Pink sneakers")
            row = bot.db.one("SELECT * FROM pictures")
            self.assertEqual((row["src_msg"], row["src_channel"], row["src_user"]), (70, 8, 9))
            kw = ctx.channel.send.return_value.edit.await_args.kwargs
            self.assertIn("Изменено ИИ", kw["embed"].footer.text)
            # «Ещё вариант» — снова из исходного фото, без повторного разбора просьбы
            src = MagicMock()
            src.read = AsyncMock(return_value=photo())
            src.user_id, src.msg_id, src.channel_id = 9, 70, 8
            cog.source_of = AsyncMock(return_value=src)
            n = bot.ai_for.return_value.ask_json.await_count
            asyncio.run(cog.paint(ctx.channel, me, base=row))
            self.assertEqual(ed.await_count, 2)
            self.assertEqual(bot.ai_for.return_value.ask_json.await_count, n)

    def test_no_picture(self):
        cog, _, ctx, me = self.cog()
        ctx.attachments = []
        self.assertIn("Ответь на сообщение с фото", asyncio.run(cog.start_edit(ctx, me, "розовые")))

    def test_photo_author_may_remove(self):
        cog, bot, ctx, me = self.cog()
        row = {"id": 1, "guild_id": 5, "user_id": 11, "src_user": 9}
        for uid, ok in ((9, True), (11, True), (50, False)):
            inter = MagicMock()
            inter.user.id = uid
            inter.response.send_message, inter.response.defer = AsyncMock(), AsyncMock()
            inter.followup.send, inter.message.delete = AsyncMock(), AsyncMock()
            bot.get_guild.return_value.get_member.return_value = MagicMock(id=uid)
            asyncio.run(cog.remove(inter, row))
            self.assertEqual(inter.message.delete.await_count, int(ok), uid)

    def test_old_table_upgraded(self):
        from cogs.pictures import Pictures, SCHEMA
        bot = MagicMock(db=DB(":memory:"))
        bot.db.c.executescript(SCHEMA)
        Pictures(bot)
        Pictures(bot)
        self.assertIn("src_user", {r["name"] for r in bot.db.all("PRAGMA table_info(pictures)")})


class Wiring(unittest.TestCase):
    def test_actions(self):
        from cogs import assistant as a
        for t in ("data", "image_edit"):
            self.assertTrue(t in a.PERMS and t in a.LABEL and t in a.SAFE, t)
            self.assertIn(f"- {t}:", a.SYSTEM_LITE)
            self.assertIn(f"- {t}:", a.SYSTEM)
        self.assertIn("data", a.ASK)
        self.assertNotIn("data", a.FOR_ALL)  # друзьям семьи данные не показываем
        self.assertLessEqual(a.BY_DATA, a.ASK)

    def go(self, plan, res):
        from cogs.assistant import Assistant
        bot = MagicMock(db=DB(":memory:"))
        bot.feature.return_value = True
        bot.has.return_value = True
        cog, send = Assistant(bot), AsyncMock()
        cog.run = AsyncMock(return_value=["​справка"])
        ctx = MagicMock(voice=False)
        ctx.guild.id = 5
        with patch.object(analyst, "ask", AsyncMock(return_value=res)), \
                patch("core.alive.answer", AsyncMock(return_value=None)):
            asyncio.run(cog.proceed(ctx, "кто неактивный рекрутёр?", send, plan, ""))
        return cog, send

    def test_ready_report_goes_through_analyst(self):
        res = {"text": "Петя.\n-# Основано", "table": (["Имя", "Ч"], [("Петя", 0), ("Ваня", 3)]), "chart": None}
        cog, send = self.go([{"type": "recruit_stats"}], res)
        cog.run.assert_not_awaited()
        self.assertTrue(send.await_args.kwargs["content"].startswith("Петя."))
        self.assertEqual(send.await_args.kwargs["files"][0].filename, "table.png")

    def test_fallbacks(self):
        cog, send = self.go([{"type": "recruit_stats"}], None)
        cog.run.assert_awaited()
        self.assertIn("справка", send.await_args.kwargs["content"])
        cog, send = self.go([{"type": "data", "question": "x"}], None)
        cog.run.assert_not_awaited()
        self.assertIn("Не смог собрать", send.await_args.kwargs["content"])


if __name__ == "__main__":
    unittest.main()
