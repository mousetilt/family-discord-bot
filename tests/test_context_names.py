import unittest
from unittest.mock import MagicMock

from cogs.context_menus import ContextMenus


class ContextNames(unittest.TestCase):
    def test_no_variation_selector(self):
        """Issue #7: Discord убирает U+FE0F из названий — с ним кнопка меню не находит команду."""
        names = [m.name for m in ContextMenus(MagicMock()).menus]
        self.assertTrue(names)
        self.assertFalse([n for n in names if "️" in n])
        self.assertIn("⚖ Выговор", names)
