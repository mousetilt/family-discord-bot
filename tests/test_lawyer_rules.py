# -*- coding: utf-8 -*-
"""Замечание владельца (24.12): «переводы с правительства в ГИБДД есть?» — по правилам проекта нет, а юрист ответил только по закону.
Причины: правила проекта в ответ не попадали, а в базе лежали две редакции почти каждого закона."""
import asyncio
import types
import unittest
from unittest.mock import AsyncMock, MagicMock

from cogs import lawyer as lw
from core import kb, legal
from core.db import DB

F = "https://forum.russia.online/threads/"
Q = "переводы с правительства в ГИБДД есть?"
FILL = "Статья о порядке работы ведомства, графике, отчётах и взаимодействии подразделений между собой. "
RULE = "3.7 Трансфер состава. | WARN / Выговор / Снятие."


def base():
    db = DB(":memory:")
    db.gset(5, "family:project", "ro")
    k = kb.KnowledgeBase(db)
    k.add(0, "Правила для лидеров фракций", None, "ooc", "3. Лидерам запрещено\n\n3.6 Оскорбления на форуме. | Выговор.\n\n" + RULE + "\n\n3.8 Расформировывать состав.", 0)
    k.add(5, "Трудовой Кодекс РО", F + "2109/", "laws", "СТАРАЯ РЕДАКЦИЯ. Статья 1. Перевод запрещён всем.\n\n" + (FILL * 12 + "\n\n") * 8, 0)
    k.add(5, "Трудовой Кодекс РО", F + "trudovoi-kodeks-ro.39496/", "laws",
          "НОВАЯ РЕДАКЦИЯ. Статья 44. Перевод в другую государственную организацию допускается с одобрения руководства.\n\n" + (FILL * 12 + "\n\n") * 8, 0)
    k.add(5, 'Закон "О полиции"', F + "777/", "laws", "Статья 9. Полиция и ГИБДД. " + (FILL * 12 + "\n\n") * 6, 0)
    return db, k


class Editions(unittest.TestCase):
    def test_same_law(self):
        for a, b in (('Закон "О государственных документах"', 'Федеральный Закон "О государственных документах"'),
                     ('Федеральный закон о "Федеральной Службе Охраны РО"', 'Федеральный Закон "О Федеральной Службе Охраны РО"'),
                     ("Федеральный Конституционный Закон “О судебной системе РО”", 'Федеральный Конституционный Закон "О Судебной Системе РО"')):
            self.assertEqual(kb.law_key(a), kb.law_key(b))
        self.assertNotEqual(kb.law_key("Уголовный Кодекс РО"), kb.law_key("Уголовно-Процессуальный Кодекс РО"))
        self.assertNotEqual(kb.law_key('ФЗ "О Федеральной Службе Охраны"'), kb.law_key('ФЗ "О Федеральной Службе Безопасности"'))

    def test_only_new_edition_answers(self):
        _, k = base()
        self.assertEqual(len([d for d in k.docs(5) if "Трудовой" in d["title"]]), 2)  # из базы ничего не пропало
        self.assertEqual([d["url"] for d in k.docs(5, actual=True) if "Трудовой" in d["title"]], [F + "trudovoi-kodeks-ro.39496/"])
        text, _, _ = k.context(5, "перевод трудовой кодекс")
        self.assertIn("НОВАЯ РЕДАКЦИЯ", text)
        self.assertNotIn("СТАРАЯ РЕДАКЦИЯ", text)

    def test_uploaded_by_hand_stays(self):
        docs = [{"id": 1, "title": "Трудовой Кодекс РО", "url": None, "category": "laws"},
                {"id": 2, "title": "Трудовой Кодекс РО", "url": F + "2109/", "category": "laws"},
                {"id": 3, "title": "Трудовой Кодекс РО", "url": F + "2109/", "category": "forms"}]
        self.assertEqual(kb.outdated(docs), set())
        blank = [{"id": i, "title": t, "url": F + f"{i}/", "category": "laws"} for i, t in enumerate(("Конституционный закон РО", "Федеральный закон РО"), 1)]
        self.assertEqual(kb.outdated(blank), set())  # без названия сравнивать нечего


class RulesFirst(unittest.TestCase):
    def ask(self, question=Q, own=""):
        db, k = base()
        if own:
            db.gset(5, "text:lawyer", own)
        bot = MagicMock(db=db, kb=k)
        ai = MagicMock(on=True, vision=False, is_claude=False, ask=AsyncMock(return_value="Нет."), ask_json=AsyncMock(return_value={"queries": []}), embed=AsyncMock(return_value=None))
        bot.ai_for.return_value, bot.get_cog.return_value, bot.brand.side_effect = ai, None, lambda g, t: t
        cog = lw.Lawyer.__new__(lw.Lawyer)
        cog.bot = bot
        k.semantic = AsyncMock(return_value=None)
        asyncio.run(cog.answer_full(5, question))
        return ai.ask.await_args.args[0]

    def test_rule_is_first(self):
        system = self.ask()
        docs = system[system.index("ДОКУМЕНТЫ:"):]
        self.assertIn("3.7 Трансфер состава", docs)
        self.assertLess(docs.index("3.7 Трансфер состава"), docs.index("НОВАЯ РЕДАКЦИЯ"))
        self.assertNotIn("СТАРАЯ РЕДАКЦИЯ", docs)
        self.assertEqual(docs.count("3.7 Трансфер состава"), 1)  # один и тот же кусок дважды не даём
        self.assertIn("ВЫШЕ ЗАКОНОВ", system)
        self.assertIn("перевод из одной организации", system)

    def test_topic(self):
        for q in (Q, "можно ли перевестись из МВД в ФСБ?", "перейти из больницы в правительство", "есть трансфер между фракциями?"):
            self.assertTrue(legal.topic_hints(q), q)
        for q in ("как сделать перевод денег другу", "переход дороги на красный", "сколько стоит трансфер машины",
                  "Не пропустил пешехода на переходе, ГИБДД выписал штраф, законно?", "перешёл на красный, полиция оштрафовала",
                  "пришёл перевод денег от лидера фракции, это взятка?", "перевёл 500к судье, что будет", "перевел взятку сотруднику ДПС",
                  "дело перейдёт в суд, если не оплачу?"):
            self.assertFalse(legal.topic_hints(q), q)

    def test_correction_reaches_lawyer(self):
        self.assertIn("главнее твоих выводов):\nПоправка", self.ask(own="Поправка (вопрос «x»): переводов нет"))


class Correct(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = DB(":memory:")
        self.bot = MagicMock(db=self.db, has=lambda m, roles: m.id == 1)
        self.bot.get_cog.return_value = types.SimpleNamespace(bot=self.bot)

    def press(self, uid):
        i = MagicMock(client=self.bot, user=MagicMock(id=uid), guild=types.SimpleNamespace(id=5, guild_id=5))
        i.response.send_message, i.response.send_modal = AsyncMock(), AsyncMock()
        i.message.embeds = [MagicMock(title=f"⚖️ Вопрос: {Q}")]
        return i

    async def test_boss_teaches(self):
        i = self.press(1)
        await lw.FixButton().callback(i)
        modal = i.response.send_modal.await_args.args[0]
        self.assertEqual(modal.question, Q)
        modal.text = types.SimpleNamespace(value="По правилам переводов\nнет")
        await modal.on_submit(i)
        self.assertEqual(self.db.gget(5, "text:lawyer"), f"Поправка (вопрос «{Q}»): По правилам переводов нет")
        self.db.gset(5, "text:lawyer", "Отвечай кратко. " * 240)
        await modal.on_submit(i)
        self.assertIn("заполнена", i.response.send_message.await_args.args[0])
        self.assertNotIn("Поправка", self.db.gget(5, "text:lawyer"))  # чужую инструкцию не обрезаем

    async def test_member_cannot(self):
        i = self.press(2)
        await lw.FixButton().callback(i)
        i.response.send_modal.assert_not_awaited()
        self.assertIn("руководство", i.response.send_message.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
