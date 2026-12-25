# -*- coding: utf-8 -*-
"""Оформление панелей: каждая семья меняет своё, просмотр, свои картинки, заказ дизайна, API и перенос."""
import asyncio
import io
import json
import os
import pathlib
import tempfile
import time
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token-for-web")

import aiohttp
import discord
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from cogs import hub
from cogs import web as w
from core import design, design_demo, designai, livepanel, panelart, portable, privacy, uploads, webapi, webdesign
from core.db import DB
from tests.test_web import LEAD, OWNER, STRANGER, make_bot
from tools import design as tool


def pic(color=(20, 90, 160), size=(300, 200), kind="PNG", mode="RGB"):
    b = io.BytesIO()
    Image.new(mode, size, color).save(b, kind)
    return b.getvalue()


async def until(what):
    """Дождаться фоновой задачи: сколько она рисует, зависит от машины."""
    for _ in range(200):
        if got := what():
            return got
        await asyncio.sleep(0.05)
    raise AssertionError("не дождались")


class Base(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        p = patch.object(uploads, "DIR", pathlib.Path(d.name))
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(webdesign.appemoji, "want_set")  # сами наборы — tests/test_appemoji, здесь только просьба о них
        self.want_set = p.start()
        self.addCleanup(p.stop)
        for box in (uploads._pics, webdesign._seen, livepanel._paint, livepanel._seen, livepanel._reg):
            box.clear()
        self.bot, self.g = make_bot()
        self.home = False
        self.bot.is_home.side_effect = lambda g: self.home
        self.db = self.bot.db
        self.bot.get_user.side_effect = lambda uid: None
        people = {uid: MagicMock(id=uid, voice=None, send=AsyncMock()) for uid in (OWNER, LEAD)}
        self.g.get_member.side_effect = people.get

    def run_as(self, fn, uid=LEAD):
        async def go():
            tasks = []
            self.bot.spawn.side_effect = lambda c, name=None: tasks.append(asyncio.get_running_loop().create_task(c))
            self.cog = w.Web(self.bot)
            self.cog.announce = AsyncMock()
            self.cog.owner_ids = lambda: {OWNER}
            async with TestClient(TestServer(self.cog.make_app())) as c:
                sess = {"k": "s", "u": uid, "n": "Глава", "e": int(time.time()) + 600}
                c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
                self.csrf = w.csrf_of(sess)

                async def post(url, js=False, **data):
                    r = await c.post(url, data={"csrf": self.csrf, **data}, allow_redirects=False, headers={"X-Design": "1"} if js else {})
                    return r
                await fn(c, post)
                for _ in range(3):
                    await asyncio.gather(*tasks)
        asyncio.run(go())

    def fields(self, panel=None, **more):
        """То, что прислал бы браузер: вся форма."""
        t = {**webdesign.flat(self.home, "#d9b25f", design.saved(self.db, 5, home=self.home), design.saved(self.db, 5, panel, self.home) if panel else None), **more}
        icons = t.pop("icons")
        return {**{k: str(v) for k, v in t.items()}, **({"icons": "1"} if icons else {}), "p": panel or ""}


class Look(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = MagicMock()
        self.bot.db = DB(":memory:")
        self.bot.family.return_value = {"name": "Петровы"}
        self.g, self.data = MagicMock(id=5, icon=None), {**design_demo.PANELS["ch_review"][2], "updated": 1798088400}
        livepanel._seen.clear()

    async def test_home_is_the_same_picture(self):
        """Главный сервер без своей темы — точка в точку как до оформления."""
        self.bot.is_home.return_value = True
        for key in ("ch_review", "ch_treasury_log", "roster"):
            _, draw, data, _ = design_demo.PANELS[key]
            data = {**data, "updated": 1798088400}
            self.assertEqual(draw(await livepanel.look(self.bot, self.g, key), data), draw({"home": True, "name": "Петровы"}, data), key)

    async def test_layers_and_family_color(self):
        self.bot.is_home.return_value = False
        self.bot.db.gset(5, "family:color", "#4C7BD9")
        self.assertEqual((await livepanel.look(self.bot, self.g))["design"]["accent"], "#4c7bd9")  # цвет семьи доходит до картинки
        design.save(self.bot.db, 5, {"bg": "#112233"})
        design.save(self.bot.db, 5, {"bg": "#445566", "title": "Свои люди"}, "ch_review")
        one, all_, other = [(await livepanel.look(self.bot, g, p))["design"] for g, p in ((self.g, "ch_review"), (self.g, "jobs"), (MagicMock(id=6, icon=None), "ch_review"))]
        self.assertEqual((one["bg"], one["title"], all_["bg"], all_.get("title")), ("#445566", "Свои люди", "#112233", None))
        self.assertNotEqual(other["bg"], "#112233")  # чужая семья — своя тема

    async def test_name_panels_keep_their_title(self):
        """В шапке личной комнаты — её название: чужой заголовок туда не встанет, даже если попал в базу."""
        design.save(self.bot.db, 5, {"title": "Не то"}, "room")
        self.assertNotIn("title", (await livepanel.look(self.bot, self.g, "room"))["design"])

    async def test_same_sees_the_style(self):
        """Сменили стиль — та же панель с теми же цифрами рисуется заново; сменили у другой панели — нет."""
        self.bot.is_home.return_value = False
        self.bot.ch.return_value.permissions_for.return_value.attach_files = True
        embed = MagicMock()
        embed.return_value.to_dict.return_value = {}

        async def build():
            return await livepanel.build(self.bot, self.g, "roster", "roster", panelart.summary, {"title": "Состав"}, embed, None, True)
        self.assertIsNotNone(await build())
        self.assertIsNone(await build())
        design.save(self.bot.db, 5, {"bg": "#101010"}, "jobs")
        self.assertIsNone(await build())
        design.save(self.bot.db, 5, {"bg": "#101010"}, "roster")
        self.assertIsNotNone(await build())
        design.save(self.bot.db, 5, {"font": "cormorant"})
        self.assertIsNotNone(await build())
        design.save(self.bot.db, 5, {"font": "cormorant", "own": {"crown": "ic-0123456789abcdef.png"}})
        self.assertIsNotNone(await build())  # заменили один значок — панель уже другая
        with patch.object(uploads, "read_design", lambda gid, name: b"x" if name and name.startswith("ic-") else None):
            self.assertEqual((await livepanel.look(self.bot, self.g, "roster"))["own"], {"crown": b"x"})

    async def test_every_cog_passes_its_panel(self):
        """Ни одна панель не рисуется без ключа: иначе её своё оформление не подействует."""
        import re
        for f in pathlib.Path("cogs").glob("*.py"):
            s = f.read_text(encoding="utf-8")
            for m in re.finditer(r"livepanel\.picture\(", s):
                depth, i = 1, m.end()
                while depth:
                    depth += {"(": 1, ")": -1}.get(s[i], 0)
                    i += 1
                self.assertRegex(s[m.end():i - 1], r'(, "\w+"|, key)$', f.name)
            self.assertNotRegex(s, r"livepanel\.look\(self\.bot, guild\)", f.name)
            for m in re.finditer(r"livepanel\.same\(", s):
                self.assertRegex(s[m.end():m.end() + 260], r"style|self\.mark", f.name)
        self.assertLessEqual(set(hub.BOARDS), set(design_demo.PANELS))

    async def test_receipt_has_no_board_title(self):
        from cogs.treasury import Treasury
        design.save(self.bot.db, 5, {"title": "Общак", "bg": "#123456"}, "ch_treasury_log")
        tr, seen = Treasury.__new__(Treasury), {}
        tr.bot = self.bot

        def receipt(look, d):
            seen["чек"] = look["design"]
            return b"x"

        def treasury(look, d):
            seen["табло"] = look["design"]
            return b"x"
        with patch.object(panelart, "receipt", receipt), patch.object(livepanel, "newsart", MagicMock(family_look=lambda b, g: ("Семья", (1, 2, 3)))):
            await tr.draw(self.g, panelart.receipt, {})
            await tr.draw(self.g, treasury, {})
        self.assertEqual((seen["чек"].get("title"), seen["чек"]["bg"], seen["табло"]["title"]), (None, "#123456", "Общак"))

    async def test_repaint_runs_once_more_not_twice(self):
        livepanel._paint.clear()
        livepanel._reg.clear()
        fn, tasks = AsyncMock(), []
        livepanel.register("a", fn)
        self.bot.spawn = lambda c, name=None: tasks.append(asyncio.create_task(c))
        with patch.object(livepanel.asyncio, "sleep", AsyncMock()):
            for _ in range(4):
                livepanel.repaint(self.bot, self.g)
            await asyncio.gather(*tasks)
        self.assertEqual((len(tasks), fn.await_count, livepanel._paint), (1, 1, {}))
        livepanel._reg.clear()


class Pictures(Base):
    def test_store(self):
        name, err = uploads.save_design(5, "bg", pic(size=(4000, 1000)))
        self.assertIsNone(err)
        with Image.open(io.BytesIO(uploads.read_design(5, name))) as im:
            self.assertEqual((im.format, im.width), ("JPEG", 1600))
        self.assertIsNone(uploads.read_design(6, name))  # чужой семье не видна
        for bad in ("../../bot.py", "bg-1.jpg", name + "/..", None, "bg-0000000000000000.jpg"):
            self.assertIsNone(uploads.read_design(5, bad))
        self.assertIsNotNone(uploads.save_design(5, "em", b"<html>")[1])
        self.assertIsNotNone(uploads.save_design(5, "em", b"\x89PNG\r\n\x1a\nmusor")[1])
        self.assertIsNotNone(uploads.save_design(5, "em", pic(size=(20, 20)))[1])
        clear, _ = uploads.save_design(5, "em", pic((0, 0, 0, 0), (100, 100), mode="RGBA"))
        self.assertTrue(clear)

    def test_icon_file(self):
        """Свой значок: PNG, прозрачность цела, поля вокруг рисунка срезаны, не больше 256 точек."""
        im = Image.new("RGBA", (900, 900), (0, 0, 0, 0))
        im.paste((250, 10, 10, 255), (300, 300, 600, 500))
        b = io.BytesIO()
        im.save(b, "PNG")
        name, err = uploads.save_design(5, "ic", b.getvalue())
        self.assertIsNone(err)
        self.assertRegex(name, r"^ic-[0-9a-f]{16}\.png$")
        with Image.open(io.BytesIO(uploads.read_design(5, name))) as got:
            self.assertEqual((got.format, got.mode, got.width), ("PNG", "RGBA", 256))
            self.assertLess(abs(got.width / got.height - 1.5), 0.05)
        self.assertEqual((uploads.list_design(5, "ic"), uploads.has_design(5, name), uploads.has_design(6, name)), ([name], True, False))
        self.assertIn("пустая", uploads.save_design(5, "ic", pic((0, 0, 0, 0), (100, 100), mode="RGBA"))[1])
        solid, _ = uploads.save_design(5, "ic", pic(size=(40, 40)))  # для значка хватит и маленькой
        with Image.open(io.BytesIO(uploads.read_design(5, solid))) as got:
            self.assertEqual(got.mode, "RGB")
        webdesign.ensure(self.db)
        design.save(self.db, 5, {"own": {"help": name}})
        design.save(self.db, 5, {})
        os.utime(uploads.folder(5) / "design" / name, (1000, 1000))
        os.utime(uploads.folder(5) / "design" / solid, (1000, 1000))
        with patch.object(uploads, "DESIGN_KEEP", 0):
            uploads.tidy_design(5, webdesign.used(self.db, 5))
        self.assertEqual(uploads.list_design(5, "ic"), [name])  # стоит в истории — «Вернуть прошлый» её ещё покажет

    def test_own_icon_on_the_board(self):
        """Прозрачный значок — без плитки, снимок — по форме плитки темы."""
        im = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
        im.paste((0, 255, 0, 255), (80, 0, 120, 200))
        b = io.BytesIO()
        im.save(b, "PNG")
        cut, photo = (uploads.read_design(5, uploads.save_design(5, "ic", x)[0]) for x in (b.getvalue(), pic((0, 255, 0), (200, 200))))
        theme = design.full(False, None, {"tile": "circle", "ornament": "none", "frame": "none"})

        def at(own, x, y):
            with Image.open(io.BytesIO(design_demo.render(theme, "ch_review", own=own))) as im:
                return im.convert("RGB").getpixel((x, y))
        green = [at({"apps": x}, 90, 84)[1] > 200 and at({"apps": x}, 90, 84)[0] < 60 for x in (cut, photo)]
        self.assertEqual(green, [True, True])
        self.assertLess(at({"apps": cut}, 60, 84)[1], 90)  # слева от рисунка — фон панели, а не плитка
        self.assertGreater(at({"apps": photo}, 60, 84)[1], 200)
        self.assertLess(at({"apps": photo}, 50, 45)[1], 90)  # угол снимка срезан кругом
        self.assertEqual(at({"apps": b"musor"}, 90, 84), at(None, 90, 84))  # битый файл — обычный значок
        self.assertEqual(design.clean({"own": {"apps": "ic-0123456789abcdef.png", "нет": "ic-0123456789abcdef.png", "help": "../x.png", "ok": 5}}),
                         {"own": {"apps": "ic-0123456789abcdef.png"}})
        self.assertEqual(design.clean({"own": {"apps": "ic-0123456789abcdef.png"}}, True), {})  # только в общей теме
        self.assertEqual(len(design.clean({"own": dict.fromkeys(design.ICONS, "ic-0123456789abcdef.png")})["own"]), design.OWN_MAX)

    def test_icons_are_one_step(self):
        """Десять значков подряд — один шаг отмены: прежнее оформление из истории не вытесняется."""
        for bg in ("#101010", "#202020"):
            design.save(self.db, 5, {"bg": bg})
        names = list(design.ICONS)
        for i in range(1, 12):
            design.save(self.db, 5, {**design.saved(self.db, 5), "own": dict.fromkeys(names[:i], "ic-0123456789abcdef.png")})
        self.assertTrue(design.undo(self.db, 5))
        self.assertEqual(design.saved(self.db, 5), {"bg": "#202020"})
        self.assertTrue(design.undo(self.db, 5))
        self.assertEqual(design.saved(self.db, 5), {"bg": "#101010"})
        icon = {"own": {"help": "ic-0123456789abcdef.png"}}
        design.save(self.db, 5, {"bg": "#101010", **icon})
        design.save(self.db, 5, {"bg": "#303030", **icon})  # сменили цвет — это уже отдельный шаг
        design.undo(self.db, 5)
        self.assertEqual(design.saved(self.db, 5), {"bg": "#101010", **icon})
        design.save(self.db, 5, {"bg": "#101010"})  # значки убрали все разом — их ещё можно вернуть
        design.undo(self.db, 5)
        self.assertEqual(design.saved(self.db, 5), {"bg": "#101010", **icon})

    def test_import_keeps_own_pictures(self):
        """Файл настроек меняет вид, но не стирает свои фон, герб и значки; загрузка отменяется одним нажатием."""
        from core import portable
        mine = {"bg": "#101010", "crest": "own", "image": "bg-1.png", "emblem": "em-1.png", "own": {"apps": "ic-0123456789abcdef.png"}}
        design.save(self.db, 5, mine)
        design.save(self.db, 5, {"bg": "#111111", "image": "bg-2.png"}, "jobs")
        data = {"design:base": json.dumps({"bg": "#202020", "crest": "server"}), "design:panel:jobs": json.dumps({"bg": "#212121"}),
                "design:panel:roster": json.dumps({"bg": "#222222"}), "set:warn_limit": "4"}
        n = portable.apply(self.db, discord.Object(5), data)
        self.assertEqual((n, n.look), (4, True))
        self.assertEqual(design.saved(self.db, 5), {**mine, "bg": "#202020"})
        self.assertEqual(design.saved(self.db, 5, "jobs"), {"bg": "#212121", "image": "bg-2.png"})
        steps = len(design.history(self.db, 5))
        portable.apply(self.db, 5, data)  # тот же файл ещё раз ничего не меняет
        self.assertEqual(len(design.history(self.db, 5)), steps)
        design.undo(self.db, 5)
        self.assertEqual((design.saved(self.db, 5), design.saved(self.db, 5, "jobs"), design.saved(self.db, 5, "roster")),
                         (mine, {"bg": "#111111", "image": "bg-2.png"}, {}))
        self.assertFalse(portable.apply(self.db, 5, {"set:warn_limit": "5"}).look)

    def test_tidy_keeps_what_is_used(self):
        names = [uploads.save_design(5, "bg", pic())[0] for _ in range(4)]
        for i, n in enumerate(names):
            os.utime(uploads.folder(5) / "design" / n, (1000 + i,) * 2)
        webdesign.ensure(self.db)
        design.save(self.db, 5, {"image": names[0]})
        design.save(self.db, 5, {})  # осталась только в истории
        with patch.object(uploads, "DESIGN_KEEP", 1):
            uploads.tidy_design(5, webdesign.used(self.db, 5))
        self.assertEqual(set(uploads.list_design(5, "bg")), {names[0], names[3]})


    def test_disk_is_not_flooded(self):
        """Глава чужой семьи грузил картинки без счёта: 60 штук — 120 МБ, а диск хостинга один на всех."""
        raw, d = pic(), uploads.folder(5) / "design"
        got = [uploads.save_design(5, k, raw) for k in ("bg", "em", "msg") * 11]
        self.assertEqual(sum(bool(n) for n, _ in got), uploads.DESIGN_HOUR)
        self.assertIn("за час", got[-1][1])
        self.assertIsNotNone(uploads.save_design(6, "bg", raw)[0])  # другой семье это не мешает
        for p in d.glob("*.jpg"):
            os.utime(p, (time.time() - 4000,) * 2)
        self.assertIsNotNone(uploads.save_design(5, "bg", raw)[0])
        with patch.object(uploads, "DESIGN_ALL", uploads.DESIGN_HOUR + 1):
            self.assertIn("закрой старые", uploads.save_design(5, "bg", raw)[1])

    def test_closed_talk_lets_pictures_go(self):
        webdesign.ensure(self.db)
        names = [uploads.save_design(5, "msg", pic())[0] for _ in range(3)]
        old = int(time.time()) - webdesign.TALK_DAYS * 86400 - 60
        for n, status, upd in ((names[0], "done", old), (names[1], "done", old + 3600), (names[2], "draft", old)):
            rid = self.db.q("INSERT INTO design_req(guild_id, user_id, status, ts, upd) VALUES(5,1,?,1,?)", status, upd).lastrowid
            self.db.q("INSERT INTO design_msg(req_id, guild_id, who, text, files, ts) VALUES(?,5,'family','',?,1)", rid, json.dumps([n]))
        self.assertEqual(webdesign.used(self.db, 5), {names[1], names[2]})


class Tab(Base):
    def test_page_apply_undo_reset(self):
        async def fn(c, post):
            t = await (await c.get("/g/5?tab=design")).text()
            for word in ("Готовые стили", "Нуар", "Заказать дизайн", 'id="dzv"', "Применить"):
                self.assertIn(word, t)
            self.assertNotIn("Хохлома", t)  # роспись главного сервера другим не предлагаем
            r = await post("/g/5/design", do="apply", **self.fields(bg="#102030", ornament="hex"))
            self.assertIn("saved=", r.headers["Location"])
            self.assertEqual(design.saved(self.db, 5), {"bg": "#102030", "ornament": "hex"})  # только отличия: цвет семьи продолжит действовать
            r = await post("/g/5/design", do="apply", **self.fields("ch_review", title="Свои <b>люди</b>", frame="corners"))
            self.assertEqual(design.saved(self.db, 5, "ch_review"), {"title": "Свои <b>люди</b>", "frame": "corners"})
            t = await (await c.get("/g/5?tab=design&p=ch_review")).text()
            self.assertIn("Свои &lt;b&gt;люди", t)
            self.assertNotIn("Свои <b>", t)
            self.assertEqual(self.db.gget(5, "design:base") and design.load(self.db, 5, "ch_review")["bg"], "#102030")
            await post("/g/5/design", do="reset", p="")
            self.assertEqual((design.saved(self.db, 5), design.saved(self.db, 5, "ch_review")), ({}, {}))
            await post("/g/5/design", do="undo", p="")
            self.assertEqual((design.saved(self.db, 5)["bg"], design.saved(self.db, 5, "ch_review")["frame"]), ("#102030", "corners"))
            await post("/g/5/design", do="reset", p="ch_review")
            self.assertEqual((design.saved(self.db, 5)["bg"], design.saved(self.db, 5, "ch_review")), ("#102030", {}))
            fn.panel.assert_awaited()  # панели в Discord перерисованы
            self.assertEqual({c.args for c in self.want_set.call_args_list}, {(self.bot, self.g)})  # и значки на кнопках — в том же стиле
            self.assertEqual(self.want_set.call_count, 5)  # на каждое применение, сброс и отмену
            self.assertTrue(self.cog.announce.await_args.args[2][0].startswith("Оформление панелей"))
        fn.panel = AsyncMock()
        with patch.object(livepanel.asyncio, "sleep", AsyncMock()):
            livepanel.register("roster", fn.panel)
            self.run_as(fn)

    def test_preset_without_scripts(self):
        async def fn(c, post):
            name, _ = uploads.save_design(5, "em", pic())
            design.save(self.db, 5, {"emblem": name, "crest": "own"})
            await post("/g/5/design", do="preset:neon", p="")
            t = design.saved(self.db, 5)
            self.assertEqual((t["ornament"], t["accent"], t["emblem"], t["crest"]), ("hex", "#ff3ea5", name, "own"))  # герб стилем не сбросили
            await post("/g/5/design", do="preset:", p="")
            self.assertEqual(set(design.saved(self.db, 5)), {"emblem", "crest"})
            r = await post("/g/5/design", do="preset:../x", p="")
            self.assertIn("err=", r.headers["Location"])
        self.run_as(fn)

    def test_foreign_and_garbage(self):
        async def fn(c, post):
            await post("/g/5/design", do="apply", **self.fields(ornament="flora", bg="red;}", image="bg-0123456789abcdef.jpg", emblem="../../.env", radius="999"))
            t = design.saved(self.db, 5)
            self.assertEqual(t, {"radius": 32})
            r = await c.post("/g/5/design", data={"csrf": "x", "do": "reset"}, allow_redirects=False)
            self.assertIn("err=", r.headers["Location"])
            r = await c.post("/g/5/design/preview", data={"csrf": "x"}, headers={"X-Design": "1"}, allow_redirects=False)
            self.assertNotEqual(r.content_type, "image/jpeg")
            for url in ("/g/5/design/file/..%2f..%2fbot.py", "/g/5/design/style/nope", "/g/5/design/draft/99", "/g/5/design/draft/9999999999999999999999999"):
                self.assertEqual((await c.get(url)).status, 404, url)
            self.assertEqual((await post("/g/6/design", do="reset")).headers["Location"], "/?no=family")  # чужой сервер
        self.run_as(fn)

        async def stranger(c, post):
            for r in (await post("/g/5/design", do="apply", bg="#000000"), await post("/g/5/design/preview"), await post("/g/5/design/say", text="а"),
                      await c.get("/g/5/design/see", allow_redirects=False), await c.get("/admin/design", allow_redirects=False)):
                self.assertIn((r.status, r.headers["Location"]), ((302, "/"), (302, "/?no=family")))
        self.run_as(stranger, STRANGER)
        self.assertEqual(design.saved(self.db, 5), {"radius": 32})

    def test_home_has_flora(self):
        self.home = True

        async def fn(c, post):
            self.assertIn("Хохлома", await (await c.get("/g/5?tab=design")).text())
            r = await post("/g/5/design", do="apply", **self.fields())
            self.assertIn("%D0%9D%D0%B8%D1%87%D0%B5%D0%B3%D0%BE", r.headers["Location"])  # ничего не меняли — ничего и не записали
            self.assertIsNone(self.db.gget(5, "design:base"))
            self.assertEqual((await c.get("/g/5/design/style/std")).status, 200)
        self.run_as(fn)

    def test_preview(self):
        async def fn(c, post):
            f = {**self.fields(bg="#ffffff", bg2="#ffffff", ornament="none"), "show": "jobs"}
            r = await post("/g/5/design/preview", True, **f)
            self.assertEqual((r.status, r.content_type), (200, "image/jpeg"))
            im = Image.open(io.BytesIO(await r.read()))
            self.assertGreater(min(im.convert("RGB").getpixel((5, 5))), 240)  # это действительно присланная тема
            self.assertEqual((await post("/g/5/design/preview", True, **f)).status, 429)
            await asyncio.sleep(webdesign.GAP)
            self.assertEqual((await post("/g/5/design/preview", True, **f)).status, 200)
            self.assertIsNone(self.db.gget(5, "design:base"))  # просмотр ничего не сохраняет
            for url in ("/g/5/design/see?p=quest", "/g/5/design/style/noir", "/g/5/design/style/std"):
                r = await c.get(url)
                self.assertEqual((r.status, r.content_type), (200, "image/jpeg"))
        self.run_as(fn)

    def test_own_background(self):
        async def fn(c, post):
            r = await post("/g/5/design", True, do="up:image", file=b"<script>")
            self.assertIn("не картинка", (await r.json())["err"])
            d = aiohttp.FormData()
            for k, v in (("csrf", self.csrf), ("do", "up:image")):
                d.add_field(k, v)
            d.add_field("file", pic((250, 0, 0)), filename="a.png")
            name = (await (await c.post("/g/5/design", data=d, headers={"X-Design": "1"})).json())["name"]
            self.assertEqual((await c.get(f"/g/5/design/file/{name}")).content_type, "image/jpeg")
            self.assertIn(name, await (await c.get("/g/5?tab=design")).text())
            await post("/g/5/design", do="apply", **self.fields(image=name, dark="0", blur="0", ornament="none"))
            look = await livepanel.look(self.bot, self.g, "jobs")
            self.assertEqual(look["image"], uploads.read_design(5, name))
            im = Image.open(io.BytesIO(panelart.jobs(look, {"places": []}))).convert("RGB")
            self.assertGreater(im.getpixel((4, 4))[0], 200)
        self.run_as(fn)

    def test_draw_uses_picture_limits(self):
        pics = MagicMock()
        pics.take.side_effect = ["Картинки семьи на сегодня кончились", None, None]
        pics.creds.return_value = (None, False)
        self.bot.get_cog.side_effect = lambda n: pics if n == "Pictures" else None
        mod = webdesign.imagine

        async def fn(c, post):
            self.assertIn("кончились", (await (await post("/g/5/design", True, do="gen:image", wish="ночь")).json())["err"])
            job = (await (await post("/g/5/design", True, do="gen:image", wish="ночь")).json())["job"]
            await until(lambda: self.cog.dz_jobs[5].get("name"))
            j = await (await c.get(f"/g/5/design/job?j={job}")).json()
            self.assertTrue(uploads.read_design(5, j["name"]))
            pics.free.assert_called_with(self.g, pics.take.call_args.args[1], back=False)
            mod.draw.side_effect = mod.ImageError("Сервис не отвечает")
            job = (await (await post("/g/5/design", True, do="gen:emblem", wish="лев")).json())["job"]
            await until(lambda: self.cog.dz_jobs[5].get("err") and pics.free.call_args.kwargs["back"])
            self.assertEqual((await (await c.get(f"/g/5/design/job?j={job}")).json())["err"], "Сервис не отвечает")
            self.assertTrue(pics.free.call_args.kwargs["back"])  # не вышло — место в лимите вернули
        with patch.object(mod, "compose", AsyncMock(return_value={"prompt": "night", "shape": "wide", "title": "Ночь"})), \
                patch.object(mod, "draw", AsyncMock(return_value=(pic(), "x"))):
            self.run_as(fn)

    def test_avatar_block_is_shown(self):
        async def fn(c, post):
            self.cog.avatar_block = lambda g, sess: "<div>Аватар Швейцара здесь</div>"
            self.assertIn("Аватар Швейцара здесь", await (await c.get("/g/5?tab=design")).text())
        self.run_as(fn)


def variant(name="Мороз", **theme):
    return {"name": name, "why": "холодно и строго", "theme": {"bg": "#0a1a3a", "bg2": "#050b18", "accent": "#4fc3f7", "box": "#0b1c45", "ornament": "stars", **theme}}


class Ideas(Base):
    def setUp(self):
        super().setUp()
        self.ai = MagicMock(on=True, ask_json=AsyncMock(return_value={"variants": [variant(), variant("Лава", bg="#3a0a0a", accent="#ff5522")]}))
        self.bot.ai_for.side_effect = lambda g: self.ai

    async def ask(self, c, post, wish="зима"):
        """→ чем кончилось: ответ на отправку, если отказали сразу, иначе итог из /job."""
        j = await (await post("/g/5/design", True, do="ideas", wish=wish)).json()
        if j.get("err"):
            return j
        await until(lambda: not self.cog.dz_thinking(self.g))
        return await (await c.get(f"/g/5/design/job?j={j['job']}")).json()

    def test_answer_is_checked(self):
        """Чужое, нечитаемое и пустое из ответа ИИ до семьи не доходит."""
        got = designai.parse({"variants": [
            variant("<b>Мороз</b>" * 9, text="#0a1a3a", ornament="flora", image="bg-0123456789abcdef.jpg", crest="own", title="Взлом", radius=900, own={"help": "ic-0123456789abcdef.png"}),
            variant(), {"name": "Мало цветов", "theme": {"bg": "#111111", "accent": "#222222", "box": "red"}}, "мусор", {"theme": 5}, variant("Лава", bg="#3a0a0a")]}, "#d9b25f")
        self.assertEqual(len(got), 2)  # второй — копия первого, у третьего два цвета
        self.assertEqual({tuple(x["theme"]) for x in got}, {design.LOOK})  # ни картинок, ни герба, ни заголовка, ни значков
        t = got[0]["theme"]
        self.assertEqual((t["ornament"], t["radius"], len(got[0]["name"]) <= designai.NAME_MAX), ("diag", 32, True))
        self.assertGreater(design.contrast(design.rgb(t["text"]), design.rgb(t["box"])), 6)  # тёмное на тёмном подправили
        self.assertEqual(designai.parse([variant(ornament="flora")], home=True)[0]["theme"]["ornament"], "flora")
        for bad in (None, "x", {"variants": None}, [], {"variants": [variant(bg="x", bg2=None, box=5)]}):
            self.assertEqual(designai.parse(bad), [])

    def test_prompt_follows_the_theme(self):
        """Добавили в тему цвет или выбор — описание для ИИ обязано про них знать."""
        self.assertEqual(set(designai.HINTS), set(design.COLORS))
        self.assertEqual({*designai.HINTS, *designai.CHOOSE, *designai.RANGES}, set(design.LOOK))
        s = designai.system()
        for word in (*design.COLORS, *(v for k in designai.CHOOSE for v in design.CHOICES[k] if v != design.HOME_ONLY)):
            self.assertIn(f'"{word}"', s)
        self.assertNotIn(design.HOME_ONLY, s)
        self.assertIn(design.HOME_ONLY, designai.system(True))

    def test_ask_show_apply(self):
        async def fn(c, post):
            own, _ = uploads.save_design(5, "bg", pic())
            icon, _ = uploads.save_design(5, "ic", pic())
            design.save(self.db, 5, {"image": own, "own": {"help": icon}})
            hist = self.db.gget(5, design.HIST)
            j = await self.ask(c, post, "зима <script>")
            self.assertEqual(len(j["styles"]), 2)
            key = next(iter(j["styles"]))
            self.assertEqual(self.ai.ask_json.await_args.kwargs.get("smart"), True)
            for html in (j["html"], await (await c.get("/g/5?tab=design")).text()):  # и сразу, и после обновления страницы
                self.assertIn("Мороз", html)
                self.assertIn(f'data-style="{key}"', html)
                self.assertNotIn("зима <script>", html)
            self.assertEqual(self.db.gget(5, design.HIST), hist)  # пока не применили, в историю ничего не попало
            r = await c.get(f"/g/5/design/idea/{key[5:]}")
            self.assertEqual((r.status, r.content_type), (200, "image/jpeg"))
            for bad in ("0-0", key[5:-1] + "9", "x"):
                self.assertEqual((await c.get(f"/g/5/design/idea/{bad}")).status, 404)
            r = await post("/g/5/design", do=key, p="")  # без скриптов — применяется сразу
            self.assertIn("saved=", r.headers["Location"])
            t = design.saved(self.db, 5)
            self.assertEqual((t["bg"], t["ornament"], t["image"], t["own"]), ("#0a1a3a", "stars", own, {"help": icon}))  # своё сохранилось
            await post("/g/5/design", do="undo")
            self.assertEqual(design.saved(self.db, 5), {"image": own, "own": {"help": icon}})
            self.assertTrue(designai.load(self.db, 5)["list"])  # отмена оформления варианты не трогает
            self.assertIn("err=", (await post("/g/5/design", do="idea:1-0", p="")).headers["Location"])  # карточка со старой страницы
            await post("/g/5/design", do=key, p="jobs")
            self.assertEqual((design.saved(self.db, 5, "jobs")["bg"], design.saved(self.db, 5).get("bg")), ("#0a1a3a", None))  # только этой панели
            self.assertNotIn(designai.KEY, portable.export(self.db, 5)["settings"])
            self.assertNotIn("зима", json.dumps(portable.export(self.db, 5), ensure_ascii=False))
        self.run_as(fn)

    def test_limits_and_failures(self):
        async def fn(c, post):
            self.assertIn("Опиши", (await self.ask(c, post, " "))["err"])
            self.ai.ask_json.return_value = {"variants": [{"name": "x", "theme": {}}]}
            self.assertIn("непонятно", (await self.ask(c, post))["err"])
            self.ai.ask_json.side_effect = webdesign.AIUnavailable("лимит на сегодня")
            self.assertIn("лимит на сегодня", (await self.ask(c, post))["err"])
            self.assertEqual(designai.left(self.db, 5), designai.DAY_MAX)  # неудачи в счёт не идут
            gate = asyncio.Event()

            async def slow(*a, **k):
                await gate.wait()
                return {"variants": [variant()]}
            self.ai.ask_json.side_effect = slow
            first = await (await post("/g/5/design", True, do="ideas", wish="раз")).json()
            self.assertIn("дождись", (await (await post("/g/5/design", True, do="ideas", wish="два")).json())["err"])
            self.assertEqual(await (await c.get(f"/g/5/design/job?j={first['job']}")).json(), {})
            self.assertIn(first["job"], await (await c.get("/g/5?tab=design")).text())  # обновили страницу — ждём дальше
            gate.set()
            await until(lambda: not self.cog.dz_thinking(self.g))
            for _ in range(designai.DAY_MAX - 1):
                self.assertIn("styles", await self.ask(c, post))
            self.assertIn("На сегодня хватит", (await self.ask(c, post))["err"])
            self.assertEqual(designai.left(self.db, 6), designai.DAY_MAX)  # у другой семьи — свой счёт
            self.assertIn("перезапускался", (await (await c.get("/g/5/design/job?j=i1")).json())["err"])
            self.ai.on = False
            self.assertIn("ключ", (await self.ask(c, post))["err"])
            t = await (await c.get("/g/5?tab=design")).text()
            self.assertIn("?tab=ai", t.split("Готовые стили")[0])
            self.assertNotIn('value="ideas"', t)
        self.run_as(fn)


class Icons(Base):
    def put(self, c, name, raw=None, js=True, file="i.png"):
        d = aiohttp.FormData()
        for k, v in (("csrf", self.csrf), ("do", "icon"), ("ic", name)):
            d.add_field(k, v)
        d.add_field("f_icon", pic() if raw is None else raw, filename=file)
        return c.post("/g/5/design", data=d, headers={"X-Design": "1"} if js else {}, allow_redirects=False)

    def test_replace_and_return(self):
        async def fn(c, post):
            design.save(self.db, 5, {"bg": "#102030"})
            self.want_set.reset_mock()
            j = await (await self.put(c, "treasury")).json()
            self.assertIn("Казна", j["saved"])
            file = design.saved(self.db, 5)["own"]["treasury"]
            self.assertIn(file, j["html"])
            self.want_set.assert_called_with(self.bot, self.g)  # кнопки — тоже
            r = await c.get(f"/g/5/design/file/{file}")
            self.assertEqual((r.status, r.content_type), (200, "image/png"))
            r = await self.put(c, "lock", js=False)  # без скриптов
            self.assertIn("saved=", r.headers["Location"])
            t = await (await c.get("/g/5?tab=design")).text()
            for word in ("Свои значки", "noicon:treasury", "noicon:lock", file):
                self.assertIn(word, t)
            await post("/g/5/design", do="apply", **self.fields(bg="#445566"))  # «Применить» значки не сбрасывает
            self.assertEqual((design.saved(self.db, 5)["bg"], set(design.saved(self.db, 5)["own"])), ("#445566", {"treasury", "lock"}))
            look = await livepanel.look(self.bot, self.g, "jobs")
            self.assertEqual(look["own"]["treasury"], uploads.read_design(5, file))
            await post("/g/5/design", True, do="noicon:treasury")
            self.assertEqual(set(design.saved(self.db, 5)["own"]), {"lock"})
            await post("/g/5/design", do="undo")
            self.assertEqual(design.saved(self.db, 5)["own"]["treasury"], file)
            self.assertNotIn("noicon:", await (await c.get("/g/5?tab=design&p=jobs")).text())  # у отдельной панели своих значков нет
        self.run_as(fn)

    def test_refusals(self):
        async def fn(c, post):
            for name, raw, why in (("нет", None, "Такого значка нет"), ("help", b"<script>", "не картинка"), ("help", b"", "Выбери")):
                self.assertIn(why, (await (await self.put(c, name, raw)).json())["err"])
            self.assertEqual(design.saved(self.db, 5), {})
            await self.put(c, "help")
            await self.put(c, "home")
            with patch.object(design, "OWN_MAX", 2):
                self.assertIn("уже 2", (await (await self.put(c, "lock")).json())["err"])
                self.assertIn("saved", await (await self.put(c, "help")).json())  # заменить уже заменённый можно
            alien, _ = uploads.save_design(6, "ic", pic())
            self.assertEqual(self.cog.dz_mine(self.g, {"own": {"help": alien}})["own"], {})  # чужой файл в заготовке
        self.run_as(fn)

    def test_draft_keeps_icons(self):
        """Семья применила заготовку дизайнера — свои значки остались."""
        async def fn(c, post):
            await self.put(c, "help")
            own = design.saved(self.db, 5)["own"]
            self.db.q("INSERT INTO design_req(guild_id, user_id, status, ts, upd) VALUES(5,?,'draft',1,1)", LEAD)
            self.db.q("INSERT INTO design_msg(req_id, guild_id, who, text, theme, ts) VALUES(1,5,'studio','x',?,1)", json.dumps({"theme": {"bg": "#111111"}, "panels": []}))
            self.assertEqual((await c.get("/g/5/design/draft/1")).status, 200)
            await post("/g/5/design/take", m=1)
            self.assertEqual(design.saved(self.db, 5), {"bg": "#111111", "own": own})
        self.run_as(fn)


class Orders(Base):
    def ask(self, c, text="Хотим волка", n=0, **more):
        d = aiohttp.FormData()
        for k, v in {"csrf": self.csrf, "text": text, **more}.items():
            d.add_field(k, str(v))
        for i in range(n):
            d.add_field("files", pic(), filename=f"{i}.png")
        return c.post("/g/5/design/say", data=d, allow_redirects=False)

    def test_talk_draft_take(self):
        boss, man = MagicMock(send=AsyncMock()), MagicMock(id=LEAD, send=AsyncMock())
        self.bot.get_user.side_effect = lambda uid: boss if uid == OWNER else None

        async def fn(c, post):
            self.g.get_member.side_effect = lambda uid: man if uid == LEAD else None
            r = await self.ask(c, "Хотим <волка>", 2)
            self.assertIn("saved=", r.headers["Location"])
            req = dict(self.db.one("SELECT * FROM design_req"))
            self.assertEqual((req["guild_id"], req["user_id"], req["status"]), (5, LEAD, "new"))
            await until(lambda: boss.send.await_args)
            self.assertIn(f"/admin/design?r={req['id']}", boss.send.await_args.args[0])
            self.assertIn("&lt;волка&gt;", await (await c.get("/g/5?tab=design")).text())
            # ответ с заготовкой: чужое в теме отброшено, семье — ЛС с картинкой
            _, err = await self.cog.dz_reply(req, OWNER, "Готово", {"bg": "#203040", "ornament": "flora", "x": 1}, ["ch_review", "jobs"], [(pic(), "image")])
            self.assertIsNone(err)
            await until(lambda: man.send.await_args)
            self.assertIn("tab=design#r", man.send.await_args.args[0])
            self.assertTrue(man.send.await_args.kwargs["file"])
            m = self.db.one("SELECT * FROM design_msg WHERE who='studio'")
            self.assertEqual(set(json.loads(m["theme"])["theme"]), {"bg", "image"})
            t = await (await c.get("/g/5?tab=design")).text()
            self.assertIn(f"design/draft/{m['id']}?p=ch_review", t)
            self.assertEqual((await c.get(f"/g/5/design/draft/{m['id']}?p=jobs")).content_type, "image/jpeg")
            await self.ask(c, "Темнее", r=req["id"])
            self.assertEqual(self.db.one("SELECT status FROM design_req")["status"], "fix")
            await post("/g/5/design/take", m=m["id"])
            self.assertEqual((design.saved(self.db, 5), design.saved(self.db, 5, "ch_review")["bg"], design.saved(self.db, 5, "jobs")["bg"]), ({}, "#203040", "#203040"))
            self.assertEqual(self.db.one("SELECT status FROM design_req")["status"], "done")
            await post("/g/5/design", do="undo")  # одним нажатием — обе панели
            self.assertEqual((design.saved(self.db, 5, "ch_review"), design.saved(self.db, 5, "jobs")), ({}, {}))
        with patch.object(livepanel.asyncio, "sleep", side_effect=asyncio.sleep):
            self.run_as(fn)

    def test_limits(self):
        async def fn(c, post):
            async def why(*a, **k):
                h = (await self.ask(c, *a, **k)).headers["Location"]
                return "err=" in h
            self.assertTrue(await why(""))
            self.assertTrue(await why("много", 6))
            self.assertTrue(await why("чужой", r=77))
            self.assertEqual([await why("раз") for _ in range(4)], [False, False, False, True])  # три открытых
            self.assertTrue(await why("в чужой запрос", r="9" * 30))
            await post("/g/5/design/close", r=1)
            self.assertFalse(await why("теперь можно"))
            self.assertTrue(await why("снова открыть первый", r=1))
            self.assertEqual([await why("пишу", r=2) for _ in range(7)], [False] * 6 + [True])  # десять в день
        self.run_as(fn)

    def test_other_family_cannot_take(self):
        async def fn(c, post):
            self.db.q("INSERT INTO design_req(guild_id, user_id, status, ts, upd) VALUES(6,1,'draft',1,1)")
            self.db.q("INSERT INTO design_msg(req_id, guild_id, who, text, theme, ts) VALUES(1,6,'studio','x',?,1)", json.dumps({"theme": {"bg": "#111111"}, "panels": []}))
            await post("/g/5/design/take", m=1)
            await post("/g/5/design/close", r=1)
            self.assertEqual((design.saved(self.db, 5), self.db.one("SELECT status FROM design_req")["status"]), ({}, "draft"))
            self.assertEqual((await c.get("/g/5/design/draft/1")).status, 404)
        self.run_as(fn)

    def test_admin(self):
        async def fn(c, post):
            self.db.q("INSERT INTO design_req(guild_id, user_id, status, ts, upd) VALUES(5,?,'new',1,1)", LEAD)
            self.db.q("INSERT INTO design_msg(req_id, guild_id, who, text, files, ts) VALUES(1,5,'family','<i>синий</i>','[]',1)")
            t = await (await c.get("/admin/design?r=1")).text()
            self.assertIn("&lt;i&gt;синий", t)
            self.assertIn("/admin/design", await (await c.get("/admin")).text())
            r = await post("/admin/design/1", do="send", text="Вот", preset="noir", theme="не json")
            self.assertIn("err=", r.headers["Location"])
            r = await post("/admin/design/1", do="send", text="Вот", preset="noir", theme='{"bg": "#010203"}')
            self.assertIn("saved=", r.headers["Location"])
            d = json.loads(self.db.one("SELECT theme FROM design_msg WHERE who='studio'")["theme"])
            self.assertEqual((d["theme"]["bg"], d["theme"]["font"], d["panels"]), ("#010203", "cormorant", []))
            self.assertEqual((await c.get("/admin/design/1/draft/2?p=roster")).content_type, "image/jpeg")
            r = await c.post("/admin/design/1", data={"csrf": "x", "do": "done"}, allow_redirects=False)
            self.assertEqual(self.db.one("SELECT status FROM design_req")["status"], "draft")
        self.run_as(fn, OWNER)


class Api(Base):
    def test_api(self):
        self.db.set(webapi.HASH, webapi.token_hash("shv_test"))
        self.db.set(webapi.USER, OWNER)

        async def fn(c, post):
            head = {"Authorization": "Bearer shv_test"}
            name, _ = uploads.save_design(5, "msg", pic())
            alien, _ = uploads.save_design(5, "bg", pic())
            self.db.q("INSERT INTO design_req(guild_id, user_id, status, ts, upd) VALUES(5,?,'new',1,1)", LEAD)
            self.db.q("INSERT INTO design_msg(req_id, guild_id, who, text, files, ts) VALUES(1,5,'family','синий',?,1)", json.dumps([name]))
            with patch.object(webapi, "FAIL_PAUSE", 0):
                self.assertEqual((await c.get("/api/v1/design")).status, 401)
            self.assertEqual((await (await c.get("/api/v1/design", headers=head)).json())["requests"][0]["text"], "синий")
            d = await (await c.get("/api/v1/design/1", headers=head)).json()
            self.assertEqual((d["request"]["messages"][0]["files"], d["request"]["accent"]), ([name], "#d9b25f"))
            self.assertIn("ch_review", d["panels"])
            self.assertEqual((await c.get(f"/api/v1/design/1/file/{name}", headers=head)).content_type, "image/jpeg")
            self.assertEqual((await c.get(f"/api/v1/design/1/file/{alien}", headers=head)).status, 404)  # не из этого запроса
            for bad in ({}, {"theme": "x"}, {"theme": {"a": 1}}, {"text": "a", "panels": ["нет"]}, {"text": "a", "images": ["?"]}, {"text": "a", "images": 5}):
                self.assertEqual((await c.post("/api/v1/design/1/reply", json=bad, headers=head)).status, 400, bad)
            with tempfile.TemporaryDirectory() as tmp:
                p = pathlib.Path(tmp)
                (p / "bg.png").write_bytes(pic())
                (p / "theme.json").write_text(json.dumps({"bg": "#102030", "image": "bg.png", "лишнее": 1}), encoding="utf-8")
                a = types.SimpleNamespace(text="Готово", theme=str(p / "theme.json"), panels="jobs", image=[str(p / "bg.png")])
                self.assertEqual(json.loads(json.dumps(tool.reply(a)))["images"][0]["as"], "image")
                r = await c.post("/api/v1/design/1/reply", json=tool.reply(a), headers=head)
                self.assertEqual(r.status, 200, await r.text())
                res = tool.preview(types.SimpleNamespace(theme=a.theme, out=str(p / "out"), panels="jobs", accent="#4C7BD9", home=False))
                self.assertEqual((len(res["saved"]), res["ignored"]), (1, ["лишнее"]))
            m = (await r.json())["request"]["messages"][-1]
            self.assertEqual((m["draft"]["panels"], m["draft"]["theme"]["bg"], len(m["files"])), (["jobs"], "#102030", 1))
            self.assertTrue(uploads.read_design(5, m["draft"]["theme"]["image"]))
            self.assertEqual(self.db.one("SELECT status FROM design_req")["status"], "draft")
        self.run_as(fn)


class Moves(Base):
    def test_portable(self):
        name, _ = uploads.save_design(5, "bg", pic())
        design.save(self.db, 5, {"bg": "#101112", "image": name, "ornament": "flora"}, home=True)
        design.save(self.db, 5, {"title": "Общак"}, "ch_treasury_log")
        design.save(self.db, 5, {"image": name}, "jobs")
        design.save(self.db, 5, {**design.saved(self.db, 5, home=True), "own": {"help": "ic-0123456789abcdef.png"}}, home=True)
        out = portable.export(self.db, 5)["settings"]
        self.assertNotIn(name, json.dumps(out))
        self.assertNotIn("ic-0123", json.dumps(out))
        self.assertNotIn("design:hist", out)
        self.assertNotIn("design:panel:jobs", out)
        n = portable.apply(self.db, 6, {**out, "design:panel:нет": '{"bg": "#000000"}', "design:base": json.dumps({"bg": "#101112", "image": name, "ornament": "flora"})})
        self.assertEqual((int(n), len(n.bad)), (2, 1))
        self.assertEqual((design.saved(self.db, 6, home=True), design.saved(self.db, 6, "ch_treasury_log")["title"]), ({"bg": "#101112"}, "Общак"))

    def test_erase(self):
        webdesign.ensure(self.db)
        self.db.q("INSERT INTO design_req(guild_id, user_id, status, ts, upd) VALUES(5,7,'new',1,1)")
        self.db.q("INSERT INTO design_msg(req_id, guild_id, user_id, who, text, ts) VALUES(1,5,7,'family','x',1)")
        self.assertEqual(privacy.erase(self.db, 7), 2)
        self.assertIn("Заказ дизайна", privacy.PRIVACY)


if __name__ == "__main__":
    unittest.main()
