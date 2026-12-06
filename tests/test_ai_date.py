import datetime as dt
import unittest

from core import ai


class Date(unittest.TestCase):
    def test_with_date(self):
        at = dt.datetime(2026, 12, 6, 15, 42)
        s, p = ai.with_date("Ты Швейцар.", "привет", at)
        self.assertIn("воскресенье, 6 декабря 2026 года", s)
        self.assertIn("сейчас 2026 год", s)
        self.assertTrue(s.startswith("Ты Швейцар."))  # дата — в конце: кэш system у Claude не ломается
        self.assertTrue(p.startswith("[Сейчас 15:42 МСК, 06.12.2026]\n"))
        self.assertTrue(p.endswith("привет"))
        s2, p2 = ai.with_date(s, p, at)  # повторно не дописываем
        self.assertEqual((s2, p2), (s, p))


if __name__ == "__main__":
    unittest.main()
