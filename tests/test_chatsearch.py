import asyncio
import datetime as dt
import json
import unittest
from unittest.mock import AsyncMock, MagicMock

from core import chatsearch


class FakeMsg:
    def __init__(self, author, text, when, ch):
        self.author, self.content, self.created_at, self.channel = author, text, when, ch
        self.id = id(self)
        self.embeds, self.attachments = [], []
        self.jump_url = f"https://discord.com/channels/1/{ch.id}/{int(when.timestamp())}"


class FakeChannel:
    def __init__(self, cid, name, msgs):
        self.id, self.name, self.msgs, self.last_message_id = cid, name, msgs, cid

    def permissions_for(self, who):
        return MagicMock(read_message_history=True)

    def history(self, **kw):
        after, before = kw.get("after"), kw.get("before")
        items = [m for m in self.msgs if (after is None or m.created_at > after) and
                 (before is None or m.created_at < before)]

        async def gen():
            for m in sorted(items, key=lambda x: x.created_at, reverse=True):
                yield m
        return gen()


class Search(unittest.TestCase):
    def setUp(self):
        now = dt.datetime.now(dt.timezone.utc)
        self.vova, self.petya = MagicMock(id=1, bot=False, display_name="Вова"), MagicMock(id=2, bot=False,
                                                                                            display_name="Петя")
        self.ch = FakeChannel(10, "чат", [])
        self.ch.msgs = [FakeMsg(self.vova, "Всё, ребят, я улетел в армию, всем пока", now - dt.timedelta(days=55),
                                self.ch),
                        FakeMsg(self.petya, "кто на сбор?", now - dt.timedelta(days=2), self.ch),
                        FakeMsg(self.vova, "привет", now - dt.timedelta(days=60), self.ch)]
        self.g = MagicMock(id=5, text_channels=[self.ch])

    def test_stems(self):
        self.assertEqual(chatsearch.stems(["улетел", "уехал", "армия", "я"]), ["улетел", "уехал", "армия"])
        self.assertIn("отпуск", chatsearch.stems(["отпуском"]))
        self.assertTrue(chatsearch.matches("Я УЛЕТЕЛ!", chatsearch.stems(["улетел"])))

    def test_collect_by_words_and_person(self):
        found, info = asyncio.run(chatsearch.collect(self.g, MagicMock(), None, ["улетел"], 365))
        self.assertEqual([m["author"] for m in found], ["Вова"])
        self.assertFalse(info["cut"])
        self.assertEqual(info["scanned"], 3)
        found, _i = asyncio.run(chatsearch.collect(self.g, MagicMock(), self.vova, [], 365))
        self.assertEqual(len(found), 2)  # все сообщения Вовы, по порядку
        self.assertLess(found[0]["ts"], found[1]["ts"])
        found, _i = asyncio.run(chatsearch.collect(self.g, MagicMock(), self.vova, [], 7))
        self.assertEqual(found, [])  # за неделю Вова молчал
        # про отъезд написал другой — найдём по словам и имени
        self.ch.msgs.append(FakeMsg(self.petya, "Вова уехал в армию", dt.datetime.now(dt.timezone.utc)
                                    - dt.timedelta(days=50), self.ch))
        self.ch.msgs.pop(0)
        found, _i = asyncio.run(chatsearch.collect(self.g, MagicMock(), self.vova, ["уехал"], 365))
        self.assertIn("Вова уехал в армию", [m["text"] for m in found])
        found, _i = asyncio.run(chatsearch.collect(self.g, MagicMock(), None, ["уехал"], 365, names=["Вова"]))
        self.assertEqual([m["author"] for m in found], ["Петя"])

    def test_answer(self):
        found, info = asyncio.run(chatsearch.collect(self.g, MagicMock(), self.vova, [], 365))
        msgs = chatsearch.pick(found, chatsearch.stems(["улетел"]))
        ai = MagicMock()
        ai.ask = AsyncMock(return_value=json.dumps({"answer": "Вова улетел 55 дней назад", "refs": [2, 99, "x"]}))
        text = asyncio.run(chatsearch.answer(ai, "когда Вова улетел", msgs, info))
        self.assertIn("55 дней", text)
        self.assertIn("Прочитал 3 сообщений (с ", text)
        self.assertIn(msgs[1]["url"], text)
        self.assertIn("СООБЩЕНИЯ", ai.ask.call_args[0][1])
        text = asyncio.run(chatsearch.answer(ai, "когда", [], {"scanned": 100, "cut": True}, "Вова"))
        self.assertIn("Ничего подходящего от Вова", text)
        self.assertIn("не всю историю", text)
        ai.ask = AsyncMock(side_effect=RuntimeError("лимит"))
        self.assertIn("Нашёл вот что", asyncio.run(chatsearch.answer(ai, "когда", msgs, info)))

    def test_wired(self):
        from cogs import assistant
        self.assertIn("chat_find", assistant.ASK)
        self.assertIn("chat_find", assistant.FOR_ALL)
        self.assertIn("chat_find", assistant.LABEL)
        self.assertIn("chat_find:", assistant.SYSTEM_LITE + assistant.SYSTEM)


if __name__ == "__main__":
    unittest.main()


class Period(unittest.TestCase):
    def test_parse_period(self):
        from core.parse import parse_period, FOREVER_DAYS
        b = dt.datetime(2026, 12, 6, 12, tzinfo=dt.timezone.utc)
        day = lambda t: parse_period(t, b).strftime("%Y-%m-%d")  # noqa: E731
        self.assertEqual(day("7"), "2026-12-13")
        self.assertEqual(day(30), "2027-01-05")
        self.assertEqual(day("2 недели"), "2026-12-20")
        self.assertEqual(day("3 месяца"), "2027-03-06")
        self.assertEqual(day("полгода"), "2027-06-06")
        self.assertEqual(day("до 15.03"), "2027-03-15")
        self.assertEqual(day("до 15.03.2028"), "2028-03-15")
        self.assertEqual((parse_period("ухожу в армию", b) - b).days, FOREVER_DAYS)
        self.assertIsNone(parse_period("абв", b))
        self.assertIsNone(parse_period("01.01.2020", b))
