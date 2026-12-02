"""«Запись войса»: события входа/выхода/мута, снимки, состояние в момент времени, данные для проигрывателя."""
import unittest
from types import SimpleNamespace as NS

from core import voicelog as vl
from core.db import DB


def st(ch=None, **kw):
    base = dict(self_mute=False, self_deaf=False, mute=False, deaf=False, self_stream=False, self_video=False)
    base.update(kw)
    return NS(channel=ch, **base)


class VoiceLog(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")
        vl.ensure(self.db)
        self.g = NS(id=5)
        self.a, self.b = NS(id=100), NS(id=200)
        self.m = NS(id=1, guild=self.g)

    def test_events_and_state(self):
        vl.record(self.db, self.m, st(), st(self.a, self_mute=True), ts=1000)
        vl.record(self.db, self.m, st(self.a, self_mute=True), st(self.a), ts=1010)          # размутился
        vl.record(self.db, self.m, st(self.a), st(self.a, self_deaf=True, self_mute=True), ts=1020)
        vl.record(self.db, self.m, st(self.a, self_deaf=True, self_mute=True), st(self.b, self_deaf=True,
                                                                                  self_mute=True), ts=1030)
        kinds = [r["kind"] for r in self.db.all("SELECT kind FROM voice_ev ORDER BY id")]
        self.assertEqual(kinds, ["join", "unmute", "mute", "deaf", "leave", "join"])
        self.assertEqual(vl.state_at(self.db, 5, 1005), {1: [100, vl.MUTE]})
        self.assertEqual(vl.state_at(self.db, 5, 1015), {1: [100, 0]})
        self.assertEqual(vl.state_at(self.db, 5, 1035), {1: [200, vl.MUTE | vl.DEAF]})
        vl.record(self.db, self.m, st(self.b), st(), ts=1040)
        self.assertEqual(vl.state_at(self.db, 5, 1045), {})

    def test_snapshot_start(self):
        vc = NS(id=100, members=[NS(id=7, voice=st(self.a, self_video=True))])
        g = NS(id=5, voice_channels=[vc])
        vl.snapshot(self.db, g, ts=5000)
        self.assertEqual(vl.state_at(self.db, 5, 5100), {7: [100, vl.VIDEO]})
        rp = vl.replay(self.db, 5, 5050, 6000)
        self.assertEqual(rp["init"], {"7": [100, vl.VIDEO]})
        self.assertEqual(rp["events"], [])  # снимки в ленту событий не попадают

    def test_replay_window(self):
        vl.record(self.db, self.m, st(), st(self.a), ts=100)
        vl.record(self.db, self.m, st(self.a), st(self.a, self_stream=True), ts=200)
        rp = vl.replay(self.db, 5, 150, 300)
        self.assertEqual(rp["init"], {"1": [100, 0]})
        self.assertEqual([e[3] for e in rp["events"]], ["stream"])


if __name__ == "__main__":
    unittest.main()
