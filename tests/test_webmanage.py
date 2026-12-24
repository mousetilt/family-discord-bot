"""Сайт: управление человеком (ранг, должности, роли, отпуск, работа, выговоры) и экзамен вживую."""
import asyncio
import datetime as dt
import time
import unittest
import urllib.parse
from unittest.mock import AsyncMock, MagicMock

from aiohttp.test_utils import TestClient, TestServer

from tests.test_web import LEAD, make_bot
from cogs import web as w

TGT = 13


def setup_bot():
    bot, g = make_bot()
    roles = {}
    for i, k in enumerate(("newbie", "member", "senior", "recruiter", "hr_head", "treasurer")):
        r = MagicMock()
        r.id, r.name, r.position, r.managed = 400 + i, k, 2, False
        r.is_default.return_value = False
        roles[k] = r
    extra = MagicMock()
    extra.id, extra.name, extra.position, extra.managed = 500, "Музыкант", 1, False
    extra.is_default.return_value = False
    g.roles = list(roles.values()) + [extra]
    g.me.top_role.position = 10
    people = {}
    for uid in (LEAD, TGT):
        m = MagicMock()
        m.id, m.display_name, m.bot, m.voice, m.mention = uid, f"Человек {uid}", False, None, f"<@{uid}>"
        m.top_role.position = 9
        m.roles = [roles["member"]] if uid == TGT else []
        m.add_roles = AsyncMock(side_effect=lambda *rs, reason=None, m=m: m.roles.extend(rs))
        m.remove_roles = AsyncMock(side_effect=lambda *rs, reason=None, m=m: [m.roles.remove(r) for r in rs])
        people[uid] = m
    g.get_member.side_effect = lambda uid: people.get(uid)
    bot.role.side_effect = lambda guild, k: roles.get(k)
    bot.key_roles.side_effect = lambda m, keys: [r for k in keys if (r := roles.get(k)) in m.roles]

    async def set_post(m, k, added, reason=None):
        await (m.add_roles if added else m.remove_roles)(roles[k], reason=reason)
    bot.set_post = AsyncMock(side_effect=set_post)
    bot.outranks.return_value = True
    bot.can_post.return_value = (True, "")
    bot.can_unwarn.return_value, bot.rank_deny.return_value = (True, ""), ""
    bot.set_rank = AsyncMock()
    bot.give_warn = AsyncMock(return_value=1)
    bot.log = AsyncMock()
    bot.emit = MagicMock()
    staff = MagicMock()
    staff.start_vacation = AsyncMock(return_value="🌙 Человек 13 в отпуске бессрочно (до возвращения).")
    staff.end_vacation = AsyncMock(return_value="👋 С возвращением!")
    staff.may_vacation.return_value = True
    jobs = MagicMock()
    jobs.refresh = AsyncMock()
    apps = MagicMock()
    s = MagicMock()
    s.questions = [{"q": "Что такое ДМ?", "options": ["убийство", "танец"], "correct": 0},
                   {"q": "Можно ли читерить?", "options": ["нет", "да"], "correct": 0}]
    s.answers, s.idx, s.time_min, s.training, s.app_id = [1], 1, 10, False, 7
    s.started = dt.datetime.now(dt.timezone.utc)
    s.need.return_value = 2
    apps.sessions = {(5, TGT): s}
    bot.get_cog.side_effect = lambda n: {"Staff": staff, "Jobs": jobs, "Applications": apps}.get(n)
    return bot, g, people, roles, staff, jobs


class Manage(unittest.TestCase):
    def run_app(self, fn):
        async def go():
            bot, g, people, roles, staff, jobs = setup_bot()
            cog = w.Web(bot)
            cog.announce = AsyncMock()
            async with TestClient(TestServer(cog.make_app())) as c:
                sess = {"k": "s", "u": LEAD, "n": "Глава", "e": int(time.time()) + 600}
                c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
                await fn(c, w.csrf_of(sess), bot, people, roles, staff, jobs)
        asyncio.run(go())

    def test_actions(self):
        async def fn(c, csrf, bot, people, roles, staff, jobs):
            page = await (await c.get(f"/g/5?tab=stats&u={TGT}")).text()
            self.assertIn("🛠 Управление", page)
            self.assertIn("Музыкант", page)

            async def post(**data):
                r = await c.post(f"/g/5/manage/{TGT}", data={"csrf": csrf, **data}, allow_redirects=False)
                return urllib.parse.unquote(r.headers["Location"])
            self.assertIn("saved=", await post(do="rank", rank="senior"))
            bot.set_rank.assert_awaited_once()
            self.assertIn("err=", await post(do="rank", rank="king"))
            loc = await post(do="posts", posts_sent="1", post="recruiter")
            self.assertIn("Рекрутер", loc)
            self.assertIn(roles["recruiter"], people[TGT].roles)
            await post(do="roles", roles_sent="1", role="500")
            self.assertEqual({r.name for r in people[TGT].roles}, {"Музыкант"})  # лишние галочки сняты
            self.assertIn("saved=", await post(do="vac", until="бессрочно", reason="армия"))
            self.assertEqual(staff.start_vacation.call_args[0][4], "бессрочно")
            self.assertIs(staff.start_vacation.call_args[1]["by"], people[LEAD])
            self.assertIn("saved=", await post(do="job", job="🚓 МВД", jpost="сержант"))
            jobs.set_job.assert_called_once()
            self.assertIn("err=", await post(do="warn", reason=""))
            self.assertIn("saved=", await post(do="warn", reason="опоздал"))
            bot.give_warn.assert_awaited_once()
            wid = bot.db.q("INSERT INTO warns(guild_id, user_id, moderator_id, reason, created_at) "
                           "VALUES(5,?,?,?,?)", TGT, LEAD, "тест", "2026-12-06").lastrowid
            self.assertIn("saved=", await post(do="unwarn", wid=str(wid)))
            self.assertEqual(bot.db.one("SELECT active FROM warns WHERE id=?", wid)["active"], 0)
            self.assertIn("err=", await post(csrf="плохой", do="rank", rank="member"))
            # нет прав на выговор
            bot.has.side_effect = lambda m, keys: "hr_head" not in keys  # сайт открыт, а выговор — нельзя
            self.assertIn("Нет прав", await post(do="warn", reason="опоздал"))
        self.run_app(fn)

    def test_exam_live(self):
        async def fn(c, csrf, bot, people, roles, staff, jobs):
            self.assertIn("Экзамен — прямо сейчас", await (await c.get("/g/5?tab=exam")).text())
            data = await (await c.get("/g/5/exam.json")).json()
            self.assertEqual(len(data), 1)
            s = data[0]
            self.assertEqual((s["name"], s["total"], s["right"], s["wrong"]), ("Человек 13", 2, 0, 1))
            self.assertEqual(s["qs"][0]["state"], "bad")
            self.assertEqual(s["qs"][0]["right"], "убийство")
            self.assertEqual(s["qs"][1]["state"], "now")
        self.run_app(fn)


if __name__ == "__main__":
    unittest.main()


class VoiceView(unittest.TestCase):
    def test_senior_sees_voice_only(self):
        async def go():
            bot, g = make_bot()
            bot.has.side_effect = lambda m, keys: "senior" in keys  # старший состав: не Глава и не зам
            cog = w.Web(bot)
            async with TestClient(TestServer(cog.make_app())) as c:
                sess = {"k": "s", "u": LEAD, "n": "Старший", "e": int(time.time()) + 600}
                c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
                r = await c.get("/g/5?tab=voice", allow_redirects=False)
                self.assertEqual(r.status, 302)  # панель управления — нельзя
                r = await c.get("/voice/5")
                t = await r.text()
                self.assertEqual(r.status, 200)
                self.assertIn("Запись войса", t)
                self.assertIn('/voice/5/voice.json', t)
                self.assertIn('action="/voice/5"', t)
                r = await c.get("/voice/5/voice.json")
                self.assertEqual(r.status, 200)
                self.assertIn("events", await r.json())
                bot.has.side_effect = lambda m, keys: False  # рядовой
                r = await c.get("/voice/5", allow_redirects=False)
                self.assertEqual(r.status, 302)
        asyncio.run(go())


class ExamSkip(unittest.TestCase):
    def test_skip_exam_logic(self):
        from cogs.applications import Applications
        from core.db import DB
        ap = Applications.__new__(Applications)
        ap.bot = MagicMock()
        ap.bot.db = DB(":memory:")
        ap.bot.has.return_value = True
        ap.bot.in_family.return_value = False
        ap.bot.log = AsyncMock()
        ap.sessions = {}
        g = MagicMock(id=5)
        guest = MagicMock(id=TGT, mention="<@13>")
        guest.send = AsyncMock()
        g.get_member.return_value = guest
        by = MagicMock(id=LEAD, mention="<@11>")
        # ещё не подавал — разрешение заранее
        self.assertIn("Когда он подаст", asyncio.run(ap.skip_exam(g, TGT, by)))
        self.assertEqual(ap.bot.db.gget(5, f"exam:skip:{TGT}"), str(LEAD))
        # не сдал — заявка снова на шаге 3, ЛС с кнопкой
        aid = ap.bot.db.q("INSERT INTO applications(guild_id, user_id, status, exam_score, exam_total, created_at) "
                          "VALUES(5,?, 'exam_failed', 3, 10, '2026-12-10')", TGT).lastrowid
        self.assertIn(f"№{aid}", asyncio.run(ap.skip_exam(g, TGT, by)))
        row = ap.bot.db.one("SELECT * FROM applications WHERE id=?", aid)
        self.assertEqual((row["status"], row["exam_skipped"], row["exam_skip_by"]), ("exam", 1, LEAD))
        guest.send.assert_awaited()
        from cogs.applications import step3_pending
        self.assertTrue(step3_pending(row, True))
        # идёт тест — сессия помечена и закрыта
        s = MagicMock(training=False, app_id=aid)
        ap.sessions[(5, TGT)] = s
        asyncio.run(ap.skip_exam(g, TGT, by))
        self.assertTrue(s.skipped)
        self.assertNotIn((5, TGT), ap.sessions)
        # рекрутёр (HR, но не EXAM_SKIP) — нельзя
        from core import config
        self.assertNotIn("recruiter", config.EXAM_SKIP)
        for k in ("senior", "hr_head", "council"):
            self.assertIn(k, config.EXAM_SKIP)
        ap.bot.has.side_effect = lambda m, keys: list(keys) == list(config.HR)
        self.assertIn("⛔", asyncio.run(ap.skip_exam(g, TGT, by)))
        ap.bot.has.side_effect = None
        ap.bot.has.return_value = False
        self.assertIn("⛔", asyncio.run(ap.skip_exam(g, TGT, by)))

    def test_exam_page_for_recruiter(self):
        async def go():
            bot, g, people, roles, staff, jobs = setup_bot()
            from core import config
            bot.has.side_effect = lambda m, keys: list(keys) == list(config.HR)  # только рекрутер
            bot.in_family.return_value = False
            g.members = [people[TGT]]
            apps = bot.get_cog("Applications")
            apps.skip_exam = AsyncMock(return_value="✅ Тест пропущен")
            aid = bot.db.q("INSERT INTO exam_attempts(guild_id, user_id, score, total, passed, training, created_at, "
                           "details) VALUES(5,?,1,2,0,0,'2026-12-10T10:00', ?)", TGT,
                           '[{"q":"Что такое ДМ?","options":["убийство","танец"],"correct":0,"picked":1}]').lastrowid
            cog = w.Web(bot)
            cog.announce = AsyncMock()
            async with TestClient(TestServer(cog.make_app())) as c:
                sess = {"k": "s", "u": LEAD, "n": "Рекрутер", "e": int(time.time()) + 600}
                c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
                self.assertEqual((await c.get("/g/5?tab=exam", allow_redirects=False)).status, 302)
                t = await (await c.get("/exam/5")).text()
                self.assertIn("Экзамен — прямо сейчас", t)
                self.assertNotIn("Разрешить без теста", t)  # рекрутёр только смотрит
                self.assertNotIn("/exam/5/skip", t)
                self.assertIn(f"/exam/5/a/{aid}", t)
                d = await (await c.get(f"/exam/5/a/{aid}")).text()
                self.assertIn("Ответил: <b>танец</b>", d)
                self.assertIn("Верно: <b>убийство</b>", d)
                self.assertEqual(len((await (await c.get("/exam/5/exam.json")).json())), 1)
                r = await c.post("/exam/5/skip", data={"csrf": w.csrf_of(sess), "uid": str(TGT), "back": "/exam/5"},
                                 allow_redirects=False)
                self.assertIn("saved=", r.headers["Location"])
                apps.skip_exam.assert_awaited_once()  # на сервере права проверяет сам skip_exam
                # старший состав видит кнопки
                bot.has.side_effect = lambda m, keys: True
                t2 = await (await c.get("/exam/5")).text()
                self.assertIn("Разрешить без теста", t2)
                self.assertIn("/exam/5/skip", t2)
                # JS страницы — без синтаксических ошибок
                import re
                import shutil
                import subprocess
                import tempfile
                js = re.findall(r"<script>(.*?)</script>", t, re.S)[-1]
                if shutil.which("node"):
                    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
                        f.write(js)
                    self.assertEqual(subprocess.run(["node", "--check", f.name]).returncode, 0)
        asyncio.run(go())


class Step3FromDM(unittest.TestCase):
    def test_button_and_submit_in_dm(self):
        from cogs.applications import Applications, Step3Button
        from core.db import DB
        bot = MagicMock()
        bot.db = DB(":memory:")
        g = MagicMock(id=5)
        bot.get_guild.side_effect = lambda gid: g if gid == 5 else None
        bot.situational.return_value = [("Почему мы?", "п"), ("Твой онлайн?", "п")]
        bot.num.return_value = 2
        aid = bot.db.q("INSERT INTO applications(guild_id, user_id, status, exam_skipped, created_at) "
                       "VALUES(5, ?, 'exam', 1, '2026-12-10')", TGT).lastrowid
        inter = MagicMock(guild=None, client=bot)
        inter.user.id, inter.user.created_at = TGT, None
        inter.response.send_modal = AsyncMock()
        asyncio.run(Step3Button(aid).callback(inter))  # раньше: TypeError «не могу определить сервер из NoneType»
        inter.response.send_modal.assert_awaited_once()
        bot.situational.assert_called_with(g)
        ap = Applications.__new__(Applications)
        ap.bot = bot
        ap.refresh_panel = MagicMock()
        review = MagicMock()
        review.send = AsyncMock(return_value=MagicMock(id=999))
        bot.ch.return_value = review
        bot.ai_for.return_value.on = False
        inter.response.send_message = AsyncMock()
        asyncio.run(ap.submit(inter, aid, [{"q": "Почему мы?", "a": "потому что"}], g))
        self.assertEqual(bot.db.one("SELECT status FROM applications WHERE id=?", aid)["status"], "new")
        review.send.assert_awaited_once()
