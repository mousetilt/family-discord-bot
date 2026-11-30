"""Характер Швейцара: жёсткий стиль и мемы остаются в промптах, запреты на травлю не потеряны."""
import unittest

from cogs import assistant


class Prompt(unittest.TestCase):
    def test_memes_and_limits(self):
        for text in (assistant.SYSTEM_LITE, assistant.SYSTEM):
            self.assertIn("МЕМЫ", text)
            self.assertIn("без смягчений", text)
            self.assertIn("национальность", text)


if __name__ == "__main__":
    unittest.main()
