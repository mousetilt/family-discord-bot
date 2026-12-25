# -*- coding: utf-8 -*-
"""Разбор исправлений «сайт, деньги, кадры»: двойные выплаты и оплаты, письма разработчику, сроки новичков, «Набор»."""
import asyncio
import unittest
from unittest.mock import patch

from tests import test_audit_r4 as r4


class Salary(unittest.TestCase):
    setUp, go, rows = r4.Pay.setUp, r4.Pay.go, r4.Pay.rows

    def test_two_cards(self):
        """С-89: две карточки «Выполнить» построены до выплаты — деньги уходят один раз."""
        from cogs.assistant import Assistant
        ai = Assistant.__new__(Assistant)
        ai.bot = self.bot
        get = self.bot.get_cog
        with patch.object(self.bot, "get_cog", lambda n: self.tr if n == "Treasury" else get(n)), \
                patch.object(self.tr, "payroll", return_value=[(self.worker, 300)]), \
                patch.object(self.tr, "why_not", return_value=None):
            one, two = (ai.pin(self.g, [{"type": "salary_ranks"}])[0] for _ in range(2))
            self.assertIn("Выплачено", self.go(self.tr.speech(self.g, self.boss, one)))
            self.assertIn("уже провели", self.go(self.tr.speech(self.g, self.boss, two)))
        self.assertEqual(self.rows("out"), [300])


if __name__ == "__main__":
    unittest.main()
