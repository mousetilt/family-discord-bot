# -*- coding: utf-8 -*-
"""Переход между войсами (Music.go): ждём живую связь, не поднялась — заходим заново. Шум повторов — не ошибка."""
import importlib
import logging
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch


class Go(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.mod = importlib.import_module("cogs.music")
        self.m = self.mod.Music.__new__(self.mod.Music)
        self.g = types.SimpleNamespace(id=5)
        self.ch = MagicMock(id=20, connect=AsyncMock(return_value="новая"))
        self.vc = MagicMock(move_to=AsyncMock(side_effect=self.move), disconnect=AsyncMock(side_effect=self.gone))
        self.vc.channel = types.SimpleNamespace(id=10)
        self.alive = [True]
        self.vc.is_connected.side_effect = lambda: self.alive.pop(0) if len(self.alive) > 1 else self.alive[0]
        self.now = self.vc
        self.m.vc = lambda g: self.now
        for k, v in (("GO_SETTLE", 0), ("GO_WAIT", 1)):
            p = patch.object(self.mod, k, v)
            p.start()
            self.addCleanup(p.stop)

    async def move(self, ch):
        self.vc.channel = ch

    async def gone(self, force=False):
        self.now = None

    async def test_first_join(self):
        self.now = None
        self.assertEqual(await self.m.go(self.g, self.ch), "новая")

    async def test_already_here(self):
        self.vc.channel = self.ch
        self.assertIs(await self.m.go(self.g, self.ch), self.vc)
        self.vc.move_to.assert_not_awaited()

    async def test_waits_for_reconnect(self):
        self.alive = [False, False, True]
        self.assertIs(await self.m.go(self.g, self.ch), self.vc)
        self.vc.move_to.assert_awaited_once()
        self.ch.connect.assert_not_awaited()

    async def test_dead_connection_is_replaced(self):
        self.alive = [False]
        with patch.object(self.mod, "GO_WAIT", 0.3):
            self.assertEqual(await self.m.go(self.g, self.ch), "новая")
        self.vc.disconnect.assert_awaited_once_with(force=True)


class Noise(unittest.TestCase):
    def test_retries_are_not_errors(self):
        import discord
        ew = importlib.import_module("cogs.errorwatch")
        c = ew.ErrorCollector()

        def rec(text, exc=None):
            c.emit(logging.LogRecord("x", logging.ERROR, "f", 1, text, (), (type(exc), exc, None) if exc else None))
        rec("Failed to connect to voice... Retrying...")
        rec("кнопка", discord.NotFound(MagicMock(status=404, reason="x"), {"code": 10062, "message": "x"}))
        self.assertFalse(c.queue)
        rec("кнопка", discord.NotFound(MagicMock(status=404, reason="x"), {"code": 10008, "message": "x"}))
        self.assertEqual(len(c.queue), 1)


if __name__ == "__main__":
    unittest.main()
