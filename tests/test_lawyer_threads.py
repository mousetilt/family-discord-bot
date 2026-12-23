"""Юрист: ответ в ветке на вопрос, продолжение разговора в ветке, промпт, фоновое обновление базы с продолжением."""
import asyncio
import datetime as dt
import unittest
from unittest.mock import AsyncMock, MagicMock

import discord

from cogs import lawyer as lw
from core.db import DB


class Prompt(unittest.TestCase):
    def test_rules_in_prompt(self):
        p = lw.BASE_PROMPT
        for word in ("Реальные законы РФ здесь НЕ действуют", "ООС", "IC", "Иерархия", "ТОЧНО", "выдумывай"):
            self.assertIn(word, p)
        self.assertIn("📌 **Коротко**", lw.MODES["q"][1])

    def test_thread_name(self):
        self.assertEqual(lw.thread_name("<@123> что будет за DM?"), "⚖️ что будет за DM?")
        long = lw.thread_name("слово " * 40)
        self.assertLessEqual(len(long), 100)
        self.assertTrue(long.endswith("…"))
        self.assertEqual(lw.thread_name(""), "⚖️ Вопрос юристу")

    def test_reason(self):
        self.assertIn("больше нет", lw.refresh_reason(ValueError("Сайт ответил кодом 404")))
        self.assertIn("не ответил", lw.refresh_reason(asyncio.TimeoutError()))


def make_cog():
    bot = MagicMock()
    bot.user.id, bot.user.mention = 999, "<@999>"
    cog = lw.Lawyer.__new__(lw.Lawyer)
    cog.bot, cog.cool, cog.refreshing = bot, {}, set()
    return cog, bot


class Threads(unittest.TestCase):
    def test_question_in_channel_goes_to_thread(self):
        cog, bot = make_cog()
        law = MagicMock()
        law.id = 50
        bot.ch.return_value = law
        bot.feature.return_value = True
        bot.get_cog.return_value = None
        bot.ai_for.return_value.vision = False
        msg = MagicMock()
        msg.author.bot = False
        msg.author.id = 7
        msg.content = "что будет за ДМ в зелёной зоне?"
        msg.attachments = []
        msg.mention_everyone = False
        msg.channel = MagicMock(spec=discord.TextChannel)
        msg.channel.id = 50
        thread = MagicMock()
        thread.send = AsyncMock()
        thread.typing = MagicMock(return_value=AsyncMock())
        msg.create_thread = AsyncMock(return_value=thread)
        msg.reply = AsyncMock()
        cog.safe_full = AsyncMock(return_value={"text": "ответ", "sources": [], "ai": True, "mode": "q",
                                                "questions": []})
        cog.send_answer = AsyncMock()
        asyncio.run(cog.on_message(msg))
        self.assertEqual(msg.create_thread.call_args.kwargs["name"], "⚖️ что будет за ДМ в зелёной зоне?")
        send = cog.send_answer.call_args.args[0]
        asyncio.run(send(content="x"))
        thread.send.assert_awaited()  # ответ — в ветку, а не reply в канал
        msg.reply.assert_not_awaited()

    def test_history(self):
        cog, bot = make_cog()
        start = MagicMock()
        start.content, start.author.display_name = "можно ли стрелять в полицейского?", "Петя"
        thread = MagicMock()
        thread.starter_message = start
        me = MagicMock()
        me.author.id = 999
        me.embeds = [discord.Embed(description="📌 Коротко: нельзя, ст. 5 УК")]
        user = MagicMock()
        user.author.id, user.author.display_name, user.content = 7, "Петя", "а если он первый начал?"

        async def hist(**kw):
            for m in (user, me):  # Discord отдаёт от новых к старым
                yield m
        thread.history = hist
        text = asyncio.run(cog.thread_history(thread, MagicMock(), MagicMock()))
        self.assertTrue(text.startswith("Вопрос (Петя): можно ли стрелять"))
        self.assertLess(text.index("Юрист (ты): 📌"), text.index("Петя: а если"))
        self.assertEqual(cog.first_question(text), "можно ли стрелять в полицейского?")


class Refresh(unittest.TestCase):
    def test_resume_skips_fresh(self):
        cog, bot = make_cog()
        bot.db = DB(":memory:")
        bot.kb.gids = lambda gid: (0, gid)
        bot.has.return_value = True
        now = discord.utils.utcnow()
        for i, ts in enumerate([now, now - dt.timedelta(hours=30), None], 1):
            bot.db.q("INSERT INTO kb_docs(guild_id, title, url, category, content, updated_at) VALUES(5,?,?,'law','x',?)",
                     f"док {i}", f"https://forum.example/threads/{i}/", ts.isoformat() if ts else None)
        inter = MagicMock()
        inter.guild.id = 5
        inter.response.send_message = AsyncMock()
        cog.refresh_run = MagicMock()
        asyncio.run(cog.kb_refresh.callback(cog, inter, False))
        todo = cog.refresh_run.call_args.args[2]
        self.assertEqual([r["title"] for r in todo], ["док 2", "док 3"])  # свежий пропущен
        self.assertIn("2 из 3", inter.response.send_message.call_args.args[0])
        cog.refreshing.clear()
        asyncio.run(cog.kb_refresh.callback(cog, inter, True))
        self.assertEqual(len(cog.refresh_run.call_args.args[2]), 3)  # «всё заново»


if __name__ == "__main__":
    unittest.main()
