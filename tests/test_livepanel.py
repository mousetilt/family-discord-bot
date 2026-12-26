"""Живые картинки панелей: рисуются на любых данных, не правят сообщение зря, склеивают частые изменения."""
import asyncio
import io
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock

os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "test.db"))

from PIL import Image

from core import livepanel, panelart

HOME, OTHER = {"home": True}, {"home": False, "accent": "#4C7BD9", "crest": b"broken"}
LONG = "Очень-Очень Длинное Имя Константинопольский-Заречный 🎩 <@123>"
P = [(LONG, b"", "31 ч"), ("Пётр", None, None)] * 9
DATA = {
    panelart.room: {"name": LONG, "owner": LONG, "people": P, "limit": 5, "locked": True, "hidden": True, "private": True, "bitrate": 96},
    panelart.music: {"state": "pause", "title": LONG * 4, "artist": LONG * 3, "cover": b"broken", "who": LONG, "where": LONG, "ears": 90, "duration": 36000, "started": None,
                     "volume": 150, "loop": "очередь", "auto": True, "next": [(LONG * 3, 36000)] * 25, "total": 25},
    panelart.notify: {"items": [("Мероприятия", 18, "gift")] * 5, "total": 0},
    panelart.boosts: {"count": 99, "level": 3, "goal": None, "goals": [(2, "1 уровень"), (3, "тег"), (7, "2 уровень"), (14, "3 уровень")], "people": P},
    panelart.black: {"total": 90, "forever": 80, "temp": 10, "month": 0, "rows": [(LONG, LONG * 3, "навсегда")] * 9},
    panelart.quest: {"done": 0, "total": 0, "vacation": 2, "left": [LONG] * 60, "fresh": [(LONG, "24.12 07:02")] * 9},
    panelart.person: {"name": LONG, "rank": "Новичок", "fields": [(LONG, LONG * 4, "long"), (LONG, None, "number"), (LONG, "1" * 60, "number")] * 5},
    panelart.who: {"yes": [LONG] * 80, "no": [(LONG, 4)] * 50, "vacation": [LONG] * 9},
    panelart.jobs: {"places": [(LONG, [LONG] * 9), ("Ферма", [])] * 8, "left": [LONG] * 40, "total": 72},
    panelart.company: {"cls": "B−", "xp": 999999, "need": 1000000, "next": LONG, "left": 10 ** 6, "today": 999, "week": 10 ** 5, "share": 75,
                       "contracts": [(LONG, LONG, "01:55", None)] * 11, "top": [(LONG, 10 ** 5)] * 9, "prices": [(LONG, LONG, LONG, LONG, LONG, False)] * 7},
    panelart.apply: {"steps": [("apps", LONG, LONG)] * 5, "members": 44, "month": 0, "closed": True},
    panelart.treasury: {"balance": -3450000000, "points": [("24.12", -5), ("25.12", 9)], "recent": [("out", 5, LONG, LONG, "24.12")] * 9, "debtors": None},
    panelart.receipt: {"kind": "recount", "amount": 10 ** 12, "who": LONG, "reason": LONG * 3, "extra": LONG * 3, "actor": LONG, "balance": -10 ** 12,
                       "when": 1798088400},
    panelart.summary: {"title": LONG, "icon": "нет такого", "tiles": [(LONG, LONG, None, LONG)] * 4, "wide": {"kind": "people", "title": LONG, "items": P},
                       "blocks": [{"kind": k, "title": LONG, "items": i} for k, i in (("rows", [(LONG, LONG)] * 30), ("bars", [(LONG, 0)] * 6),
                                                                                       ("chart", [("1", 3), ("2", 9)]), ("names", [LONG] * 30))]},
}


class Pictures(unittest.TestCase):
    def test_any_data(self):
        """Пустые, огромные и битые данные; обе темы — своя семья и чужая."""
        for draw, data in DATA.items():
            for look in (HOME, OTHER):
                with self.subTest(draw.__name__, home=look["home"]):
                    jpg = draw(look, {**data, "updated": 1798088400})
                    im = Image.open(io.BytesIO(jpg))
                    self.assertEqual((im.format, im.width), ("JPEG", panelart.W))
                    self.assertLess(len(jpg), 900 * 1024)

    def test_empty(self):
        self.assertTrue(panelart.summary(HOME, {"title": "Пусто", "blocks": [{"title": "Список"}, {"kind": "chart", "title": "График"}]}))
        self.assertTrue(panelart.jobs(HOME, {"places": []}))
        self.assertTrue(panelart.apply(HOME, {"steps": [("apps", "Анкета", "5 вопросов")], "members": 0, "month": 0}))
        self.assertTrue(panelart.notify(HOME, {"items": [], "total": 0}))

    def test_jobs_height(self):
        """Выше 760 точек Discord уменьшает картинку — и мелкий текст не прочесть."""
        def high(places, left=()):
            return Image.open(io.BytesIO(panelart.jobs(OTHER, {"places": places, "left": left}))).height
        few = [("МВД", ["Андрей", "Пётр"]), ("Больница", []), ("Армия", ["Мария"])]
        self.assertLess(high(few), 420)
        self.assertLess(high(few), high(few, ["Олег"] * 5))  # есть место — показываем и тех, кто не отметился
        for n, people in ((9, 60), (12, 9), (20, 3)):
            self.assertLessEqual(high([(f"Место {i}", ["Имя Фамилия"] * people if i % 2 else []) for i in range(n)], ["Кто-то"] * 90), 760)

    def test_names_are_whole(self):
        f = panelart.medium(21)
        self.assertEqual(panelart.wrap_names(["Андрей", "Пётр"], f, 400), ["Андрей, Пётр"])
        lines = panelart.wrap_names(["Андрей"] * 50, f, 300, 2)
        self.assertEqual((len(lines), lines[1].endswith("и ещё 45")), (2, True))
        self.assertTrue(all(f.getlength(s) <= 300 for s in lines))
        self.assertLessEqual(f.getlength(panelart.wrap_names([LONG], f, 200)[0]), 200)
        self.assertEqual((panelart.under_face("Анна-Мария"), panelart.under_face("Константин")), ("Анна", "Константин"))

    def test_every_panel_is_listed(self):
        """Новая панель без проверки на «плохих» данных не пройдёт."""
        ours = {f for n, f in vars(panelart).items() if callable(f) and getattr(f, "__module__", "") == panelart.__name__
                and not n.startswith("_") and getattr(f, "__code__", None) and f.__code__.co_varnames[:2] == ("look", "d")}
        self.assertEqual(ours, set(DATA))


class Live(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for box in (livepanel._reg, livepanel._wait, livepanel._seen, livepanel._ava):
            box.clear()
        self.bot = MagicMock()
        self.bot.db.gget.return_value = None
        self.bot.family.return_value = {"name": "Ульяновы"}
        self.bot.spawn = lambda c, name=None: asyncio.get_running_loop().create_task(c)
        self.g = MagicMock(id=7, icon=None)

    async def test_picture_and_attach(self):
        jpg = await livepanel.picture(self.bot, self.g, panelart.jobs, {"places": []})
        self.assertEqual(jpg[:2], b"\xff\xd8")
        self.assertEqual(livepanel.attach({}, jpg)["file"].filename, "panel.jpg")
        self.assertEqual(len(livepanel.attach({}, jpg, edit=True)["attachments"]), 1)
        self.assertEqual(livepanel.attach({}, None, edit=True), {"attachments": []})
        self.assertEqual(livepanel.attach({}, None), {})

    async def test_off_or_broken_keeps_text(self):
        self.bot.feature.return_value = False
        self.assertIsNone(await livepanel.picture(self.bot, self.g, panelart.jobs, {"places": []}))
        self.bot.feature.return_value = True
        with self.assertLogs("family-bot.livepanel", "ERROR"):
            self.assertIsNone(await livepanel.picture(self.bot, self.g, panelart.jobs, {}))

    async def test_same_data_is_not_redrawn(self):
        self.assertFalse(livepanel.same(self.g, "quest", {"n": 1, "a": b"x", "updated": 1}))
        self.assertTrue(livepanel.same(self.g, "quest", {"n": 1, "a": b"x", "updated": 2}))
        self.assertFalse(livepanel.same(self.g, "quest", {"n": 2, "a": b"x"}))
        self.assertFalse(livepanel.same(MagicMock(id=8), "quest", {"n": 2, "a": b"x"}))  # другая семья — своя память
        livepanel.forget(self.g, "quest")
        self.assertFalse(livepanel.same(self.g, "quest", {"n": 2, "a": b"x"}))

    async def test_touch_glues_changes(self):
        fn = AsyncMock()
        livepanel.register("quest", fn)
        for _ in range(5):
            livepanel.touch(self.bot, self.g, "quest", "нет такой", delay=0.01)
        await asyncio.sleep(0.05)
        fn.assert_awaited_once_with(self.g)
        livepanel.touch(self.bot, self.g, "quest", delay=0)
        await asyncio.sleep(0.02)
        self.assertEqual(fn.await_count, 2)

    async def test_one_broken_panel_does_not_stop_others(self):
        good = AsyncMock()
        livepanel.register("a", AsyncMock(side_effect=RuntimeError("нет канала")))
        livepanel.register("b", good)
        with self.assertLogs("family-bot.livepanel", "ERROR"):
            await livepanel.refresh_all(self.bot, self.g, pause=0)
        good.assert_awaited_once()

    async def test_avatars_are_remembered(self):
        m = MagicMock(id=5)
        m.display_avatar.key = "k"
        m.display_avatar.replace.return_value.read = AsyncMock(return_value=b"webp")
        self.assertEqual(await livepanel.avatars([m, m]), {5: b"webp"})
        self.assertEqual(await livepanel.avatars([m]), {5: b"webp"})
        self.assertEqual(m.display_avatar.replace.return_value.read.await_count, 1)
        bad = MagicMock(id=6)
        bad.display_avatar.replace.return_value.read = AsyncMock(side_effect=OSError("сеть"))
        self.assertEqual(await livepanel.avatars([bad]), {6: None})


if __name__ == "__main__":
    unittest.main()
