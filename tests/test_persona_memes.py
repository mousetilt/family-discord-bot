"""Характер Швейцара: жёсткий стиль и мемы остаются в промптах, запреты на травлю не потеряны."""
import unittest

from cogs import assistant


class Prompt(unittest.TestCase):
    def test_memes_and_limits(self):
        from unittest.mock import MagicMock
        from core import character
        db = MagicMock()
        db.gget.return_value = None  # стандартный характер (семья свой не задала)
        for text in (character.apply(assistant.SYSTEM_LITE, db, 1), character.apply(assistant.SYSTEM, db, 1)):
            self.assertIn("МЕМЫ", text)
            self.assertIn("без смягчений", text)
            self.assertIn("национальность", text)


if __name__ == "__main__":
    unittest.main()
