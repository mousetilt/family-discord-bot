"""Сайт-панель: подпись сессии, доступ, сохранение модулей/чисел/текстов/профиля, CSRF, страницы рендерятся."""
import asyncio
import os
import time
import unittest
import urllib.parse
from unittest.mock import AsyncMock, MagicMock

from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("DISCORD_TOKEN", "test-token-for-web")

from cogs import web as w  # noqa: E402
from core import family as fam  # noqa: E402
from core import secret  # noqa: E402
from core.db import DB  # noqa: E402

OWNER, LEAD, STRANGER = 10, 11, 12


def make_bot():
    bot = MagicMock()
    bot.db = DB(":memory:")
    g = MagicMock()
    g.id, g.name, g.member_count, g.icon, g.owner_id = 5, "Тест <сервер>", 42, None, OWNER
    role = MagicMock()
    role.id, role.name, role.position, role.managed = 300, "Главный", 5, False
    role.is_default.return_value = False
    g.roles = [role]
    g.get_role.side_effect = lambda rid: role if rid == 300 else None
    g.get_channel.return_value = None
    def member(uid):
        if uid not in (OWNER, LEAD):
            return None
        m = MagicMock()
        m.id, m.display_name, m.voice = uid, f"Человек {uid}", None
        return m
    g.get_member.side_effect = member
    bot.home_guilds = [g]
    bot.guilds = [g]
    bot.home_id = 5
    bot.get_guild.side_effect = lambda gid: g if gid == 5 else None
    bot.has.side_effect = lambda m, keys: True  # у LEAD есть роль Главы (get_member вернул участника)
    bot.family.side_effect = lambda guild: fam.profile(bot.db, 5)
    bot.num.side_effect = lambda guild, k: fam.number(bot.db, 5, k)
    bot.family_members.return_value = []
    bot.rank_index.return_value = 11
    bot.ai_for.return_value.on = False
    bot.user.display_name = "Швейцар"
    bot.application_id = 777
    bot.spawn.side_effect = lambda coro, name=None: coro.close()
    bot.rules_text.return_value = "правила"
    bot.welcome_text.return_value = "о семье"
    bot.checklist.return_value = ["пункт"]
    bot.situational.return_value = [("Вопрос 1", "п"), ("Вопрос 2", "п")]
    return bot, g


def module_default(m):
    return f"{m}" not in fam.DEFAULT_OFF


class Sign(unittest.TestCase):
    def test_roundtrip_and_tamper(self):
        s = {"u": 1, "n": "a", "e": int(time.time()) + 60}
        v = w.sign(s)
        self.assertEqual(w.unsign(v)["u"], 1)
        self.assertIsNone(w.unsign(v[:-1] + ("0" if v[-1] != "0" else "1")))
        self.assertIsNone(w.unsign(w.sign({"u": 1, "e": int(time.time()) - 1})))  # просрочена
        self.assertIsNone(w.unsign("мусор"))


class Flexible(unittest.TestCase):
    """Роли с доп. значением, каналы по назначению, ключи ИИ с сайта."""

    def setUp(self):
        self.bot, self.g = make_bot()
        self.cog = w.Web(self.bot)

    def test_extra_roles(self):
        r2 = MagicMock()
        r2.id, r2.name, r2.managed = 301, "Капитан", False
        r2.is_default.return_value = False
        main = self.g.get_role(300)
        self.g.get_role.side_effect = lambda rid: {300: main, 301: r2}.get(rid)
        self.g.me = None  # бот не может править роли — только привязка
        out, err = asyncio.run(self.cog.save_roles(self.g, {"r:senior": "300", "rx:senior": ["301", "300", "999"]}))
        self.assertIsNone(err)
        self.assertEqual(self.bot.db.gget(5, "rolex:senior"), "301")  # основная и несуществующая — не в «ещё»
        from core.botcore import FamilyBot
        ids = FamilyBot.role_ids(self.bot, 5, ["senior"])
        self.assertEqual(ids, {300, 301})

    def test_family_color_and_footer(self):
        from core import config
        from core.botcore import FamilyBot
        self.g.me = None
        data = {f"p:{k}": "X" for k in fam.FIELDS}
        data.update({"fcolor": "#12ab34", "footer": "Семья X навсегда"})
        out, err = asyncio.run(self.cog.save_profile(self.g, data))
        self.assertEqual(self.bot.db.gget(5, "family:color"), "12ab34")
        fb = MagicMock()
        fb.db = self.bot.db
        fb.brand.side_effect = lambda guild, text: text
        fb.family_color = lambda guild: FamilyBot.family_color(fb, guild)
        self.g.icon = None
        e = FamilyBot.embed(fb, "Т", "о", config.COLOR, self.g)
        self.assertEqual(e.colour.value, 0x12ab34)
        self.assertEqual(e.footer.text, "Семья X навсегда")
        self.assertEqual(FamilyBot.embed(fb, "Т", "о", 0x00ff00, self.g).colour.value, 0x00ff00)  # особый цвет — свой

    def test_channels(self):
        import discord
        ch = MagicMock()
        ch.id, ch.name, ch.type = 900, "мой-чат", discord.ChannelType.text
        vc = MagicMock()
        vc.id, vc.name, vc.type = 901, "Войс", discord.ChannelType.voice
        self.g.get_channel.side_effect = lambda cid: {900: ch, 901: vc}.get(cid)
        out, err = asyncio.run(self.cog.save_channels(self.g, {"c:chat": "900"}))
        self.assertIsNone(err)
        self.assertEqual((self.bot.db.gget(5, "ch:chat"), self.bot.db.gget(5, "chmap:chat")), ("900", "1"))
        out, err = asyncio.run(self.cog.save_channels(self.g, {"c:lounge": "900"}))
        self.assertIn("голосовой", err)  # текстовый канал на место голосового — нельзя
        ch.edit = AsyncMock()
        asyncio.run(self.cog.save_channels(self.g, {"c:chat": "900", "cn:chat": "💬・болталка"}))
        ch.edit.assert_awaited_once()
        self.assertIn("💬", self.cog.t_channels(self.g, {"k": "s", "u": LEAD, "e": 9e9}) or "💬")

    def test_ai_keys(self):
        from core import ai as ai_mod
        orig = ai_mod.AI.probe
        try:
            secret.seal_all(self.bot.db)  # как у бота, проработавшего полчаса (П-1)
            ai_mod.AI.probe = AsyncMock(return_value=None)
            out, err = asyncio.run(self.cog.save_ai(self.g, {"primary": "gemini", "k:gemini": " AIza123 "}))
            self.assertIsNone(err)
            self.assertTrue(self.bot.db.gget(5, "ai:gemini").startswith("enc1:"))  # в базе — только шифр
            self.assertEqual(secret.read(self.bot.db, "ai:gemini", 5), "AIza123")
            self.assertEqual(self.bot.db.gget(5, "ai:primary"), "gemini")
            self.assertFalse(any("AIza" in x for x in out))  # ключ в отчёт (бот-команды) не попадает
            ai_mod.AI.probe = AsyncMock(return_value="401")
            out, err = asyncio.run(self.cog.save_ai(self.g, {"k:groq": "bad"}))
            self.assertIn("не подошёл", err)
            self.assertIsNone(self.bot.db.gget(5, "ai:groq"))
            out, err = asyncio.run(self.cog.save_ai(self.g, {"k:gemini": "-", "primary": ""}))
            self.assertIsNone(self.bot.db.gget(5, "ai:gemini"))
        finally:
            ai_mod.AI.probe = orig


class NewNumbers(unittest.TestCase):
    def test_hours_window(self):
        self.assertTrue(fam.in_hours(23, 8, 2))
        self.assertTrue(fam.in_hours(1, 8, 2))
        self.assertFalse(fam.in_hours(4, 8, 2))
        self.assertTrue(fam.in_hours(10, 9, 18))
        self.assertFalse(fam.in_hours(18, 9, 18))
        self.assertTrue(fam.in_hours(3, 5, 5))  # одинаковые — круглые сутки

    def test_groups_fit_modal(self):
        for _, keys in fam.NUMBER_GROUPS.values():
            self.assertLessEqual(len(keys), 5)  # окно Discord — максимум 5 полей
        self.assertIn("follow_sec", fam.NUMBER_GROUPS["persona"][1])

    def test_safe_num(self):
        bot = MagicMock()
        bot.num.side_effect = RuntimeError
        self.assertEqual(fam.safe_num(bot, None, "alone_min"), 20)


class Logic(unittest.TestCase):
    def setUp(self):
        self.bot, self.g = make_bot()
        self.cog = w.Web(self.bot)

    def test_access(self):
        self.assertTrue(self.cog.can_manage(self.g, OWNER))
        self.assertTrue(self.cog.can_manage(self.g, LEAD))
        self.assertFalse(self.cog.can_manage(self.g, STRANGER))

    def test_modules(self):
        data = {f"m:{m}": "1" for m in fam.MODULES}
        data.update({f"a:{m}:{a}": "1" for m, (_, acts) in fam.MODULES.items() for a in acts
                     if f"{m}:{a}" not in fam.DEFAULT_OFF})
        data.pop("m:jobs")
        data.pop("a:persona:tease")
        out, err = self.cog.save_modules(self.g, data)
        self.assertIsNone(err)
        self.assertFalse(fam.module_on(self.bot.db, 5, "jobs"))
        self.assertFalse(fam.action_on(self.bot.db, 5, "persona", "tease"))
        self.assertTrue(fam.module_on(self.bot.db, 5, "forum"))  # был выкл по умолчанию — включили
        self.assertEqual(len(out), 4)  # jobs, tease, forum, game
        self.assertEqual(self.cog.save_modules(self.g, data)[0], [])  # повтор — без изменений

    def test_jobs_family_only(self):
        """Сайт → «Модули»: выключили показ людей не из семьи — настройка в базе, таблица перерисована сразу."""
        jobs = MagicMock()
        self.bot.get_cog.side_effect = {"Jobs": jobs}.get
        data = {f"m:{m}": "1" for m in fam.MODULES if module_default(m)}
        data.update({f"a:{m}:{a}": "1" for m, (_, acts) in fam.MODULES.items() for a in acts
                     if fam.action_on(self.bot.db, 5, m, a)})
        self.assertIn('name="a:jobs:guests"', self.cog.t_modules(self.g, {"k": "s", "u": LEAD, "e": 9e9}))
        self.assertEqual(self.cog.save_modules(self.g, data)[0], [])
        jobs.refresh.assert_not_called()  # ничего не поменяли — лишний раз Discord не дёргаем
        data.pop("a:jobs:guests")
        out, err = self.cog.save_modules(self.g, data)
        self.assertIsNone(err)
        self.assertEqual(len(out), 1, out)
        self.assertFalse(fam.action_on(self.bot.db, 5, "jobs", "guests"))
        jobs.refresh.assert_called_once_with(self.g)
        page = self.cog.t_more(self.g, {"k": "s", "u": LEAD, "e": 9e9})
        self.assertIn("tab=modules#mod-jobs", page)  # из «Ещё» — ссылка к переключателю

    def test_modules_with_numbers(self):
        data = {f"m:{m}": "1" for m in fam.MODULES if module_default(m)}
        data.update({f"a:{m}:{a}": "1" for m, (_, acts) in fam.MODULES.items() for a in acts
                     if fam.action_on(self.bot.db, 5, m, a)})
        data["n:alone_min"] = "45"
        apps = MagicMock()
        self.bot.get_cog.side_effect = {"Applications": apps}.get
        out, err = self.cog.save_modules(self.g, data)
        self.assertIsNone(err)
        self.assertEqual(fam.number(self.bot.db, 5, "alone_min"), 45)
        self.assertEqual(len(out), 1)
        apps.refresh_apply.assert_called_once_with(self.g)  # С-176: там же числа экзамена, а они — на панели заявки
        self.assertEqual(self.cog.save_modules(self.g, data)[0], [])
        apps.refresh_apply.assert_called_once()  # ничего не поменяли — панель не трогаем

    def test_apply_picture_can_return_to_live(self):
        """Своя картинка или «без картинки» в заявке — не навсегда: к живой можно вернуться и не главной семье."""
        def card():
            return self.cog.images_block(self.g, {"k": "s", "u": LEAD, "e": 9e9}).split("Картинка в заявке")[1].split("</form>")[0]
        self.assertIn(">живая<", card())
        self.assertNotIn("<img", card())
        self.bot.db.gset(5, "img:apply", "none")
        self.assertIn(">без картинки<", card())
        self.assertIn("↩️ Живая", card())
        self.bot.feature.return_value = False  # живые картинки выключены — и предлагать нечего
        self.bot.db.gdel(5, "img:apply")
        self.assertIn(">без картинки<", card())
        self.assertNotIn("↩️", card())

    def test_tips_and_suggest(self):
        r = MagicMock()
        r.id, r.name = 300, "Главный"
        import cogs.families as fm
        orig = fm.suggestions
        try:
            fm.suggestions = lambda bot, g: {"leader": r}
            self.assertEqual(list(self.cog.role_suggestions(self.g)), ["leader"])
            self.bot.db.gset(5, "role:leader", 300)  # бот её и так использует — не предлагаем
            self.assertEqual(self.cog.role_suggestions(self.g), {})
        finally:
            fm.suggestions = orig
        self.bot.ai_for.return_value.on = False
        self.bot.ch.return_value = None
        tips = self.cog.tips(self.g, {"k": "s", "u": LEAD, "e": 9e9})
        self.assertIn("ИИ выключен", tips)
        self.assertIn("Правила семьи", tips)

    def test_more(self):
        self.bot.get_cog.return_value = None
        out, err = self.cog.save_more(self.g, {"jobs": "🚓 МВД\nБольница\nМВД", "nick": "Имя_Фамилия | ID",
                                               "dues": "50к", "dues_period": "month", "sal:leader": "1.5кк",
                                               "sal:member": "", "rec:accepted": "30к"})
        self.assertIsNone(err, out)
        db = self.bot.db
        self.assertEqual(db.gget(5, "jobs:list"), "🚓 МВД, Больница")
        self.assertEqual(db.gget(5, "nick:template"), "Имя_Фамилия | ID")
        self.assertEqual((db.gget(5, "dues:amount"), db.gget(5, "dues:period")), ("50000", "month"))
        self.assertEqual(db.gget(5, "salary:leader"), "1500000")
        self.assertEqual(db.gget(5, "recruit:rate:accepted"), "30000")
        self.assertIn("не понял", self.cog.save_more(self.g, {"dues": "много"})[1].lower())
        self.assertIn("Имя", self.cog.save_more(self.g, {"nick": "просто текст"})[1])
        self.assertIn("2 места", self.cog.save_more(self.g, {"jobs": "одно"})[1])
        self.assertIn("1,5", self.cog.t_more(self.g, {"k": "s", "u": LEAD, "e": 9e9}).replace("1.5", "1,5"))

    def test_numbers_clamp(self):
        out, err = self.cog.save_numbers(self.g, {"n:warn_limit": "999", "n:exam_time": "abc"})
        self.assertIn("не число", err)
        out, err = self.cog.save_numbers(self.g, {"n:warn_limit": "999"})
        self.assertEqual(fam.number(self.bot.db, 5, "warn_limit"), 10)

    def test_texts(self):
        out, err = self.cog.save_texts(self.g, {"t:rules": "Новые правила", "t:welcome": "о семье"})
        self.assertEqual(self.bot.db.gget(5, "text:rules"), "Новые правила")
        self.assertIsNone(self.bot.db.gget(5, "text:welcome"))  # не трогали — не сохраняем
        _, err = self.cog.save_texts(self.g, {"t:situational": "один вопрос"})
        self.assertIn("2 вопроса", err)

    def test_profile(self):
        data = {f"p:{k}": "X" for k in fam.FIELDS}
        out, err = asyncio.run(self.cog.save_profile(self.g, data))
        self.assertIsNone(err)
        self.assertEqual(self.bot.db.gget(5, "family:name"), "X")
        data["p:name"] = " "
        self.assertIn("обязательное", asyncio.run(self.cog.save_profile(self.g, data))[1])
        data["p:name"] = "X"
        data["names"] = "Барон, кеша, Барон, x"
        self.g.me = None
        out, err = asyncio.run(self.cog.save_profile(self.g, data))
        self.assertEqual(self.bot.db.gget(5, "bot:names"), "Барон, Кеша")
        from core import addressing
        names = addressing.names_of(self.bot.db.gget(5, "bot:names"))
        self.assertTrue(addressing.called("Барону привет", names))
        self.assertTrue(addressing.called("кеш, включи музыку", names) or addressing.called("кеша, включи", names))
        self.assertFalse(addressing.called("барабан стучит", names))
        self.assertEqual(addressing.strip_call("Барон, включи музыку", names), "включи музыку")

    def test_delta(self):
        self.assertIn("▲ 20%", w.Web.delta(120, 100))
        self.assertIn("▼ 50%", w.Web.delta(50, 100))
        self.assertIn("новое", w.Web.delta(5, 0))
        self.assertEqual(w.Web.delta(5, None), "")

    def test_log_text(self):
        t = self.cog.log_text(self.g, "🎙 <@10> `Человек 10` зашёл <script> `ушёл`")
        self.assertEqual(t.count("Человек 10"), 1)
        self.assertIn("&lt;script&gt;", t)
        self.assertIn("(ушёл)", t)

    def test_secret_url(self):
        os.environ.pop("DISCORD_CLIENT_SECRET", None)
        self.assertIsNone(self.cog.client_secret())
        from core import secret
        self.bot.db.set("web:secret", secret.encrypt("abc"))
        self.assertEqual(self.cog.client_secret(), "abc")
        self.assertEqual(self.cog.redirect_uri(), w.DEFAULT_URL + "/callback")


class Pages(unittest.TestCase):
    def run_app(self, fn):
        async def go():
            bot, g = make_bot()
            cog = w.Web(bot)
            app = cog.make_app()
            async with TestClient(TestServer(app)) as c:
                await fn(c, bot, cog)
        asyncio.run(go())

    def test_watch_owner_only(self):
        """Слежка за онлайном на сайте: только владелец бота и только свой список."""
        import types
        from core import presence as pr

        async def fn(c, bot, cog):
            pr.ensure(bot.db)
            people = [types.SimpleNamespace(id=uid, bot=False, display_name=f"Человек {uid}") for uid in (OWNER, LEAD, STRANGER)]
            bot.home_guilds[0].members = people
            bot.presences_on = True
            stub = types.SimpleNamespace(state=lambda u: ("online", "mobile", "Игра"), name=lambda u: f"Человек {u}",
                                         activity=lambda u, a, b: (3600, 5), refresh_ids=lambda: None,
                                         track_now=lambda u: pr.log(bot.db, u, "online", "mobile", "Игра"))
            bot.get_cog.side_effect = lambda n: stub if n == "OnlineWatch" else None
            sess = {"k": "s", "u": LEAD, "n": "Глава", "e": int(time.time()) + 600}
            c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
            r = await c.get("/admin/watch", allow_redirects=False)
            self.assertEqual(r.status, 302)  # не владелец бота
            r = await c.post("/admin/watch/add", data={"csrf": w.csrf_of(sess), "u": str(STRANGER)}, allow_redirects=False)
            self.assertFalse(pr.targets(bot.db, LEAD))
            cog.owner_ids = lambda: {LEAD}
            r = await c.get("/admin/watch")
            self.assertIn(f"Человек {STRANGER}", await r.text())  # в списке «добавить»
            r = await c.post("/admin/watch/add", data={"csrf": "плохой", "u": str(STRANGER)}, allow_redirects=False)
            self.assertIn("err=", r.headers["Location"])
            r = await c.post("/admin/watch/add", data={"csrf": w.csrf_of(sess), "u": "999"}, allow_redirects=False)
            self.assertIn("err=", r.headers["Location"])  # не с наших серверов
            r = await c.post("/admin/watch/add", data={"csrf": w.csrf_of(sess), "u": str(STRANGER)}, allow_redirects=False)
            self.assertEqual([x["user_id"] for x in pr.targets(bot.db, LEAD)], [STRANGER])
            pr.add(bot.db, OWNER, LEAD)  # чужой список — не виден
            r = await c.get("/admin/watch")
            t = await r.text()
            self.assertIn(f"/admin/watch?u={STRANGER}", t)
            self.assertNotIn(f"/admin/watch?u={LEAD}", t)
            for d in (1, 7, 30, 90):
                r = await c.get(f"/admin/watch?u={STRANGER}&d={d}")
                self.assertEqual(r.status, 200)
                self.assertIn("Когда обычно в сети", await r.text())
            await c.post("/admin/watch/events", data=[("csrf", w.csrf_of(sess)), ("u", str(STRANGER)),
                                                     ("k", "voice"), ("k", "delete")], allow_redirects=False)
            self.assertEqual(pr.notify_whom(bot.db, STRANGER, "voice"), [LEAD])
            r = await c.post("/admin/watch/events", data={"csrf": w.csrf_of(sess), "u": str(LEAD), "k": "voice"},
                             allow_redirects=False)
            self.assertEqual(pr.notify_whom(bot.db, LEAD, "voice"), [])  # не свой — нельзя
            await c.post("/admin/watch/remove", data={"csrf": w.csrf_of(sess), "u": str(STRANGER)}, allow_redirects=False)
            self.assertFalse(pr.targets(bot.db, LEAD))
            r = await c.get("/admin")
            self.assertIn("/admin/watch", await r.text())
        self.run_app(fn)

    def test_flow(self):
        async def fn(c, bot, cog):
            r = await c.get("/")
            self.assertIn("Войти через Discord", await r.text())
            sess = {"k": "s", "u": LEAD, "n": "Глава", "a": None, "e": int(time.time()) + 600}
            c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
            r = await c.get("/")
            t = await r.text()
            self.assertIn("/g/5", t)
            self.assertIn("Тест &lt;сервер&gt;", t)  # экранирование
            self.assertNotIn("/admin", t)  # не владелец бота
            for tab, _, _ in w.TABS:
                r = await c.get(f"/g/5?tab={tab}")
                self.assertEqual(r.status, 200, tab)
            r = await c.post("/g/5/numbers", data={"csrf": "плохой", "n:warn_limit": "5"}, allow_redirects=False)
            self.assertIn("err=", r.headers["Location"])
            r = await c.post("/g/5/numbers", data={"csrf": w.csrf_of(sess), "n:warn_limit": "5"},
                             allow_redirects=False)
            self.assertIn("saved=", r.headers["Location"])
            self.assertEqual(fam.number(bot.db, 5, "warn_limit"), 5)
            r = await c.get("/g/6", allow_redirects=False)  # чужой сервер
            self.assertEqual(r.status, 302)
            r = await c.get("/admin", allow_redirects=False)
            self.assertEqual(r.status, 302)
            r = await c.post("/g/5/roles", data={"csrf": w.csrf_of(sess), "r:deputy": "300"}, allow_redirects=False)
            self.assertEqual(bot.db.gget(5, "role:deputy"), "300")
            self.assertEqual(bot.db.gget(5, "rolemap:deputy"), "1")
            r = await c.get("/g/5/export")
            self.assertIn("settings", await r.text())
        self.run_app(fn)

    def test_magic_link(self):
        async def fn(c, bot, cog):
            m = MagicMock()
            m.id, m.display_name, m.display_avatar.url = LEAD, "Глава", "https://cdn/x.png"
            bot.db.set("web:url", "https://site")  # ссылки выпускаются для действующего адреса сайта
            link = w.magic_link("https://site", m)
            path = link.replace("https://site", "")
            r = await c.get(path, allow_redirects=False)
            self.assertEqual(r.status, 302)
            self.assertIn(w.COOKIE, r.cookies)
            sess = w.unsign(r.cookies[w.COOKIE].value)
            self.assertEqual((sess["k"], sess["u"]), ("s", LEAD))
            r = await c.get(path, allow_redirects=False)
            self.assertEqual(r.status, 400)  # одноразовая
            to = w.magic_link("https://site", m, "/me/5").replace("https://site", "")
            self.assertEqual((await c.get(to, allow_redirects=False)).headers["Location"], "/me/5")
            evil = w.magic_link("https://site", m, "//evil.example/x").replace("https://site", "")
            self.assertEqual((await c.get(evil, allow_redirects=False)).headers["Location"], "/")
            self.assertEqual(w.safe_path("/\\evil"), "/")
            # токен ссылки — не сессия: в куку его не подсунуть
            tok = path.split("t=", 1)[1]
            c.session.cookie_jar.clear()
            c.session.cookie_jar.update_cookies({w.COOKIE: tok})
            r = await c.get("/")
            self.assertIn("Войти через Discord", await r.text())
        self.run_app(fn)

    def test_stats_and_journal(self):
        async def fn(c, bot, cog):
            from core import stats
            now = int(time.time())
            stats.add_voice(bot.db, 5, OWNER, 100, now - 7200, now - 3600)
            stats.add_voice(bot.db, 5, LEAD, 100, now - 7000, now - 3000)
            stats.add_msg(bot.db, 5, OWNER, 50)
            bot.db.c.executescript("CREATE TABLE IF NOT EXISTS member_log(id INTEGER PRIMARY KEY, guild_id INTEGER, "
                                   "user_id INTEGER, actor_id INTEGER, kind TEXT, text TEXT, ts INTEGER)")
            bot.db.q("INSERT INTO member_log(guild_id, user_id, actor_id, kind, text, ts) VALUES(5,?,?,?,?,?)",
                     OWNER, LEAD, "voice", "🎙 <@10> `Влад` зашёл в <#100> <script>", now - 100)
            sess = {"k": "s", "u": LEAD, "n": "Глава", "e": int(time.time()) + 600}
            c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
            for url in ("/g/5?tab=stats&who=all", "/g/5?tab=stats&p=custom&from=2026-01-01&to=2026-12-31&who=all",
                        f"/g/5?tab=stats&u={OWNER}&p=month", "/g/5?tab=journal&k=voice", f"/g/5?tab=journal&who={OWNER}&q=зашёл"):
                r = await c.get(url)
                self.assertEqual(r.status, 200, url)
                t = await r.text()
                self.assertNotIn("<#100> <script>", t, url)  # текст журнала экранирован
                if "journal" in url:
                    self.assertIn("&lt;script&gt;", t, url)
            t = await (await c.get(f"/g/5?tab=stats&u={OWNER}&p=month")).text()
            self.assertIn("С кем был в войсе", t)
            r = await c.get("/g/5/stats.csv?p=week&who=all")
            body = (await r.read()).decode("utf-8-sig")
            self.assertIn("Войс (часы)", body)
            self.assertIn(str(OWNER), body)
        self.run_app(fn)

    def test_public_pages_and_support(self):
        async def fn(c, bot, cog):
            bot.tree.get_commands.return_value = []
            bot.latency = 0.05
            bot.guilds = []
            for url in ("/commands", "/faq", "/changelog", "/status", "/support", "/privacy", "/terms"):
                r = await c.get(url)
                self.assertEqual(r.status, 200, url)
            self.assertIn("Войди, чтобы написать", await (await c.get("/support")).text())
            sess = {"k": "s", "u": LEAD, "n": "Глава", "e": int(time.time()) + 600}
            c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
            bot.get_user.return_value.send = AsyncMock()
            r = await c.post("/support", data={"csrf": w.csrf_of(sess), "topic": "bug", "text": "Не работает казна"},
                             allow_redirects=False)
            self.assertIn("sent=1", r.headers["Location"])
            t = bot.db.one("SELECT * FROM web_tickets")
            self.assertEqual((t["user_id"], t["topic"]), (LEAD, "bug"))
            r = await c.post("/support", data={"csrf": w.csrf_of(sess), "text": "ещё раз"}, allow_redirects=False)
            self.assertIn("err=", r.headers["Location"])  # не чаще раза в 10 минут
            # ответ — только владелец бота
            r = await c.post(f"/admin/ticket/{t['id']}", data={"csrf": w.csrf_of(sess), "answer": "ок"},
                             allow_redirects=False)
            self.assertIsNone(bot.db.one("SELECT answer FROM web_tickets")["answer"])
            cog.owner_ids = lambda: {LEAD}
            bot.guilds = bot.home_guilds
            bot.home_guilds[0].voice_channels = []
            r = await c.get("/admin")
            self.assertEqual(r.status, 200)
            self.assertIn("Не работает казна", await r.text())  # обращение видно владельцу
            r = await c.post(f"/admin/ticket/{t['id']}", data={"csrf": w.csrf_of(sess), "answer": "Починили"},
                             allow_redirects=False)
            self.assertEqual(bot.db.one("SELECT answer FROM web_tickets")["answer"], "Починили")
        self.run_app(fn)

    def test_images(self):
        async def fn(c, bot, cog):
            import tempfile
            from pathlib import Path
            from core import uploads
            tmp = tempfile.TemporaryDirectory()
            old = uploads.DIR
            uploads.DIR = Path(tmp.name)
            try:
                sess = {"k": "s", "u": LEAD, "n": "Глава", "e": int(time.time()) + 600}
                c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
                ss = MagicMock()
                ss.repost_text = AsyncMock()
                bot.get_cog.return_value = ss
                self.assertEqual((await c.get("/g/5/img/rules")).status, 404)  # чужой семье — без стандартной
                bot.db.set("home_guild", 5)
                from aiohttp import FormData
                r = await c.get("/g/5/img/rules")
                self.assertEqual(r.status, 200)  # домашней — стандартная

                def pic(w, h):
                    import io as _io
                    from PIL import Image
                    buf = _io.BytesIO()
                    Image.new("RGB", (w, h), (200, 150, 80)).save(buf, "PNG")
                    return buf.getvalue()
                fd = FormData()
                fd.add_field("csrf", w.csrf_of(sess))
                fd.add_field("do", "upload")
                fd.add_field("mode", "thumb")
                fd.add_field("file", pic(60, 60), filename="x.png", content_type="image/png")
                r = await c.post("/g/5/img/rules", data=fd, allow_redirects=False)
                self.assertIn("err=", r.headers["Location"])  # слишком маленькая
                fd = FormData()
                fd.add_field("csrf", w.csrf_of(sess))
                fd.add_field("do", "upload")
                fd.add_field("mode", "thumb")
                fd.add_field("file", pic(1200, 300), filename="x.png", content_type="image/png")
                r = await c.post("/g/5/img/rules", data=fd, allow_redirects=False)
                self.assertIn("saved=", r.headers["Location"])
                self.assertIn("512", urllib.parse.unquote(r.headers["Location"]))  # подсказка про пропорции
                from aiohttp import FormData
                fd = FormData()
                fd.add_field("csrf", w.csrf_of(sess))
                fd.add_field("do", "upload")
                fd.add_field("mode", "thumb")
                fd.add_field("file", b"not an image", filename="x.png")
                r = await c.post("/g/5/img/rules", data=fd, allow_redirects=False)
                self.assertIn("err=", r.headers["Location"])
                png = pic(512, 512)
                fd = FormData()
                fd.add_field("csrf", w.csrf_of(sess))
                fd.add_field("do", "upload")
                fd.add_field("mode", "thumb")
                fd.add_field("file", png, filename="x.png", content_type="image/png")
                r = await c.post("/g/5/img/rules", data=fd, allow_redirects=False)
                self.assertIn("saved=", r.headers["Location"])
                self.assertEqual(bot.db.gget(5, "img:rules"), ".png")
                self.assertEqual(uploads.mode(bot.db, 5, "rules"), "thumb")
                self.assertEqual(await (await c.get("/g/5/img/rules")).read(), png)
                r = await c.post("/g/5/img/rules", data={"csrf": w.csrf_of(sess), "do": "none"}, allow_redirects=False)
                self.assertEqual(uploads.path(bot.db, 5, "rules"), "none")
                self.assertEqual((await c.get("/g/5/img/rules")).status, 404)
                page = await (await c.get("/g/5?tab=texts")).text()
                self.assertIn("Картинки", page)
                self.assertIn("1200×600", page)
                self.assertIn("Картинка в заявке", page)
            finally:
                uploads.DIR = old
                tmp.cleanup()
        self.run_app(fn)

    def test_send_and_schedule(self):
        async def fn(c, bot, cog):
            import discord
            bot.db.c.executescript("CREATE TABLE IF NOT EXISTS scheduled(id INTEGER PRIMARY KEY AUTOINCREMENT, "
                                   "guild_id INTEGER NOT NULL, author_id INTEGER, title TEXT, text TEXT, ping_all INTEGER "
                                   "DEFAULT 0, voice INTEGER DEFAULT 0, run_at INTEGER NOT NULL, status TEXT DEFAULT "
                                   "'wait', created INTEGER, image TEXT)")
            ch = MagicMock()
            ch.id, ch.name, ch.position = 700, "новости", 1
            ch.send = AsyncMock()
            self_g = bot.home_guilds[0]
            self_g.text_channels = [ch]
            self_g.get_channel.side_effect = lambda cid: ch if cid == 700 else None
            sess = {"k": "s", "u": LEAD, "n": "Глава", "e": int(time.time()) + 600}
            c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
            self.assertEqual((await c.get("/g/5?tab=post")).status, 200)
            r = await c.post("/g/5/send", data={"csrf": w.csrf_of(sess), "channel": "700", "title": "Сбор",
                                                 "text": "в 20:00", "color": "#ff0000", "ping": "everyone",
                                                 "image": "https://x/y.png", "when_kind": "now"}, allow_redirects=False)
            self.assertIn("saved=", r.headers["Location"])
            kw = ch.send.call_args.kwargs
            self.assertEqual(kw["content"], "@everyone")
            self.assertEqual(kw["embed"].colour, discord.Colour(0xff0000))
            self.assertEqual(kw["embed"].image.url, "https://x/y.png")
            r = await c.post("/g/5/send", data={"csrf": w.csrf_of(sess), "title": "Позже", "text": "т",
                                                 "when_kind": "later", "at": "2099-01-01T20:00"}, allow_redirects=False)
            self.assertIn("err=", r.headers["Location"])  # дальше 60 дней
            import datetime as dt
            at = (dt.datetime.utcnow() + dt.timedelta(days=1, hours=3)).strftime("%Y-%m-%dT%H:%M")
            r = await c.post("/g/5/send", data={"csrf": w.csrf_of(sess), "title": "Позже", "text": "т",
                                                 "when_kind": "later", "at": at}, allow_redirects=False)
            self.assertIn("saved=", r.headers["Location"])
            row = bot.db.one("SELECT * FROM scheduled")
            self.assertEqual((row["title"], row["status"]), ("Позже", "wait"))
            self.assertIn("Позже", await (await c.get("/g/5?tab=post")).text())
            await c.post(f"/g/5/unschedule/{row['id']}", data={"csrf": w.csrf_of(sess)}, allow_redirects=False)
            self.assertEqual(bot.db.one("SELECT status FROM scheduled")["status"], "cancel")
        self.run_app(fn)

    def test_send_image_file(self):
        async def fn(c, bot, cog):
            import tempfile
            import aiohttp
            from core import uploads
            bot.db.c.executescript("CREATE TABLE IF NOT EXISTS scheduled(id INTEGER PRIMARY KEY AUTOINCREMENT, "
                                   "guild_id INTEGER NOT NULL, author_id INTEGER, title TEXT, text TEXT, ping_all INTEGER "
                                   "DEFAULT 0, voice INTEGER DEFAULT 0, run_at INTEGER NOT NULL, status TEXT DEFAULT "
                                   "'wait', created INTEGER, image TEXT)")
            tmp = tempfile.TemporaryDirectory()
            old, uploads.DIR = uploads.DIR, __import__("pathlib").Path(tmp.name)
            try:
                ch = MagicMock()
                ch.id, ch.name, ch.position = 700, "новости", 1
                ch.send = AsyncMock()
                g = bot.home_guilds[0]
                g.text_channels = [ch]
                g.get_channel.side_effect = lambda cid: ch if cid == 700 else None
                sess = {"k": "s", "u": LEAD, "n": "Глава", "e": int(time.time()) + 600}
                c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
                self.assertIn('enctype="multipart/form-data"', await (await c.get("/g/5?tab=post")).text())
                png = bytes([0x89]) + b"PNG" + bytes([13, 10, 26, 10]) + b"0" * 100

                def form(**kw):
                    fd = aiohttp.FormData()
                    for k, v in {"csrf": w.csrf_of(sess), "channel": "700", "title": "Сбор", "text": "т",
                                 "when_kind": "now", **kw}.items():
                        fd.add_field(k, v)
                    return fd
                fd = form()
                fd.add_field("imagefile", png, filename="pic.png", content_type="image/png")
                r = await c.post("/g/5/send", data=fd, allow_redirects=False)
                self.assertIn("saved=", r.headers["Location"])
                kw = ch.send.call_args.kwargs
                self.assertEqual(kw["embed"].image.url, "attachment://image.png")
                self.assertEqual(kw["file"].filename, "image.png")
                fd = form()
                fd.add_field("imagefile", b"not an image", filename="x.txt", content_type="text/plain")
                r = await c.post("/g/5/send", data=fd, allow_redirects=False)
                self.assertIn("err=", r.headers["Location"])
                # запланированное — файл ждёт на хосте, при отмене удаляется
                import datetime as dt
                at = (dt.datetime.utcnow() + dt.timedelta(days=1, hours=3)).strftime("%Y-%m-%dT%H:%M")
                fd = form(when_kind="later", at=at)
                fd.add_field("imagefile", png, filename="pic.png", content_type="image/png")
                r = await c.post("/g/5/send", data=fd, allow_redirects=False)
                self.assertIn("saved=", r.headers["Location"])
                row = bot.db.one("SELECT * FROM scheduled")
                self.assertTrue(uploads.POST_RX.fullmatch(row["image"]))
                self.assertEqual(uploads.take_post(5, row["image"], keep=True)[1], png)
                await c.post(f"/g/5/unschedule/{row['id']}", data={"csrf": w.csrf_of(sess)}, allow_redirects=False)
                self.assertIsNone(uploads.take_post(5, row["image"]))
                self.assertIsNone(uploads.take_post(5, "../../etc.png"))
            finally:
                uploads.DIR = old
                tmp.cleanup()
        self.run_app(fn)

    def test_my_profile(self):
        async def fn(c, bot, cog):
            from core import stats
            now = int(time.time())
            stats.add_voice(bot.db, 5, OWNER, 100, now - 7200, now - 3600)
            stats.add_voice(bot.db, 5, LEAD, 100, now - 7000, now - 3000)
            bot.db.q("INSERT INTO fines(guild_id, user_id, actor_id, amount, reason, paid, ts) VALUES(5,?,?,?,?,0,?)",
                     OWNER, LEAD, 50000, "опоздал", now)
            sess = {"k": "s", "u": OWNER, "n": "Я", "e": now + 600}
            c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
            t = await (await c.get("/")).text()
            self.assertIn("/me/5", t)
            r = await c.get("/me/5?p=month")
            t = await r.text()
            self.assertEqual(r.status, 200)
            self.assertIn("Штрафы", t)
            self.assertIn("должен", t)
            self.assertIn("Человек 11", t)  # с кем сидел
            self.assertNotIn("tab=stats&u=", t)  # чужие профили отсюда не открыть
            sess = {"k": "s", "u": STRANGER, "n": "x", "e": now + 600}
            c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
            r = await c.get("/me/5", allow_redirects=False)
            self.assertEqual(r.status, 302)
        self.run_app(fn)

    def test_voice_replay(self):
        async def fn(c, bot, cog):
            from types import SimpleNamespace as NS
            from core import voicelog
            g = bot.home_guilds[0]
            vc = MagicMock()
            vc.id, vc.name, vc.position, vc.user_limit, vc.category = 100, "Гостиная </script>", 1, 0, None
            g.voice_channels = [vc]
            g.categories = []
            voicelog.ensure(bot.db)
            m = NS(id=OWNER, guild=NS(id=5))
            now = time.time()
            base = dict(self_mute=False, self_deaf=False, mute=False, deaf=False, self_stream=False, self_video=False)
            voicelog.record(bot.db, m, NS(channel=None, **base), NS(channel=vc, **base), ts=now - 600)
            voicelog.record(bot.db, m, NS(channel=vc, **base), NS(channel=vc, **dict(base, self_mute=True)), ts=now - 300)
            sess = {"k": "s", "u": LEAD, "n": "Глава", "e": int(now) + 600}
            c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
            r = await c.get("/g/5?tab=voice")
            t = await r.text()
            self.assertEqual(r.status, 200)
            self.assertIn('id="vdata"', t)
            self.assertNotIn("Гостиная </script>", t)  # имя канала не ломает страницу
            self.assertIn('"mute"', t)
            r = await c.get("/g/5?tab=voice&day=2026-12-01&from=20:00&to=21:00")
            self.assertEqual(r.status, 200)
            t = await (await c.get(f"/g/5?tab=voice&at={int(now - 300)}")).text()
            self.assertIn(f'"at": {float(int(now - 300))}', t)  # из журнала — сразу на нужный момент
            self.assertIn('"live": false', t)
            j = await (await c.get(f"/g/5/voice.json?x=1&since={now - 400}")).json()
            self.assertEqual([e[3] for e in j["events"]], ["mute"])
            self.assertIsInstance(j["events"][0][1], str)  # ID строкой — в JS большие числа округляются
            self.assertIn(str(OWNER), j["users"])
        self.run_app(fn)

    def test_public_family(self):
        async def fn(c, bot, cog):
            g = bot.home_guilds[0]
            g.voice_channels = []
            bot.welcome_text.side_effect = lambda guild: "Мы — <семья>"
            self.assertEqual((await c.get("/f/5", allow_redirects=False)).status, 404)  # выключена
            bot.db.gset(5, "site:public", "1")
            ch = MagicMock()
            ch.create_invite = AsyncMock(return_value=MagicMock(code="abc", url="https://discord.gg/abc"))
            bot.ch.side_effect = lambda guild, key: ch if key == "welcome" else None
            r = await c.get("/f/5")
            t = await r.text()
            self.assertEqual(r.status, 200)
            self.assertIn("https://discord.gg/abc", t)
            self.assertIn("Мы — &lt;семья&gt;", t)
            self.assertEqual(bot.db.gget(5, "site:invite"), "abc")
            await c.get("/f/5")
            ch.create_invite.assert_awaited_once()  # приглашение — один раз
            self.assertIn("/f/5", await (await c.get("/")).text())  # витрина на главной
        self.run_app(fn)

    def test_servers_to_add(self):
        async def fn(c, bot, cog):
            cog.uguilds[STRANGER] = {"t": time.time(), "list": w.manageable([
                {"id": "5", "name": "Семья", "icon": None, "owner": False, "permissions": "8"},
                {"id": "77", "name": "Мой <сервер>", "icon": "abc", "owner": True, "permissions": "0"},
                {"id": "88", "name": "Чужой", "icon": None, "owner": False, "permissions": "1024"}])}
            sess = {"k": "s", "u": STRANGER, "n": "x", "e": int(time.time()) + 600}
            c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
            t = await (await c.get("/")).text()
            self.assertIn("Мой &lt;сервер&gt;", t)
            self.assertIn("guild_id=77", t)  # кнопка «Добавить» сразу на этот сервер
            self.assertNotIn("Чужой", t)  # не админ — не предлагаем
            self.assertNotIn("/setup/5", t)  # семья уже подключена, STRANGER — не руководство: не предлагаем
            self.assertNotIn('href="/g/5"', t)
        self.run_app(fn)

    def test_invite_url(self):
        u = w.invite_url(777, 5)
        self.assertIn("client_id=777", u)
        self.assertIn("scope=bot+applications.commands", u)
        self.assertIn("disable_guild_select=true", u)

    def test_next_after_login(self):
        async def fn(c, bot, cog):
            r = await c.get("/g/5?tab=stats", allow_redirects=False)
            loc = r.headers["Location"]
            self.assertTrue(loc.startswith("/?next=/g/5"), loc)
            t = await (await c.get(loc)).text()
            self.assertIn('href="/login?next=/g/5%3Ftab%3Dstats"', t)
            t = await (await c.get("/?next=/g/5%3Ftab%3Dstats")).text()
            self.assertIn('href="/login?next=/g/5%3Ftab%3Dstats"', t)
            t = await (await c.get("/?next=//evil.example")).text()
            self.assertNotIn("evil", t)
        self.run_app(fn)

    def test_stranger(self):
        async def fn(c, bot, cog):
            sess = {"k": "s", "u": STRANGER, "n": "x", "e": int(time.time()) + 600}
            c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
            r = await c.get("/g/5", allow_redirects=False)
            self.assertEqual(r.status, 302)
        self.run_app(fn)


if __name__ == "__main__":
    unittest.main()
