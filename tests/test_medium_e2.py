# -*- coding: utf-8 -*-
"""Средние и мелкие находки аудита, участок e2: наставники, кадры, журнал, модерация, казна, копии базы, ядро. Без сети."""
import asyncio
import datetime as dt
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from core import config
from core.botcore import FamilyBot, now, warn_note
from core.db import DB
from tests.discord_stand import GID, fail


def offline_bot(guild_id=0):
    with patch.object(config, "DB_PATH", ":memory:"), patch.object(config, "GUILD_ID", 0):
        bot = FamilyBot(presences=False)
    if guild_id:
        bot.db.set("home_guild", str(guild_id))
    return bot


class People:
    """Семья из подставных участников на настоящем боте: роли и старшинство считает сам бот."""

    def __init__(self, bot=None):
        self.bot = bot or offline_bot(GID)
        self.g = MagicMock(spec=discord.Guild, id=GID, owner_id=1, unavailable=False)
        self.g.name, self.g.icon, self.members, self.roles = "Семья", None, {}, {}
        self.g.get_member.side_effect = self.members.get
        self.g.get_role.side_effect = {}.get
        for i, key in enumerate(["leader", "deputy", "council", "hr_head", "recruiter", "mentor", "treasurer", "senior", "member", "newbie"]):
            r = MagicMock(spec=discord.Role, id=700 + i, managed=False, mention=f"<@&{700 + i}>")
            r.name, r.members = config.ROLE_NAMES.get(key, key), []
            self.roles[key] = r
            self.bot.db.gset(GID, f"role:{key}", r.id)
        self.g.roles = list(self.roles.values())
        self.g.get_role.side_effect = {r.id: r for r in self.g.roles}.get
        self.g.get_channel.return_value = None

    def add(self, uid, *keys, **kw):
        m = MagicMock(spec=discord.Member, id=uid, bot=False, mention=f"<@{uid}>", display_name=f"Имя{uid}", guild=self.g, voice=None,
                      roles=[self.roles[k] for k in keys], guild_permissions=discord.Permissions.none(),
                      joined_at=now() - dt.timedelta(days=100), **kw)
        m.send = AsyncMock()
        for k in keys:
            self.roles[k].members.append(m)
        self.members[uid] = m
        self.g.members = list(self.members.values())
        return m


def press(user, guild, message_id=50, client=None):
    """Нажатие или команда: ответы видны в .said."""
    i = MagicMock(user=user, guild=guild, client=client, message=MagicMock(id=message_id, content="Решите:", edit=AsyncMock()))
    i.said = []

    async def say(text=None, **kw):
        i.said.append(text or (kw.get("embed") and kw["embed"].description) or "")
    i.response = MagicMock(is_done=MagicMock(return_value=False), send_message=AsyncMock(side_effect=say), defer=AsyncMock(),
                           edit_message=AsyncMock(), send_modal=AsyncMock())
    i.followup = MagicMock(send=AsyncMock(side_effect=say))
    i.edit_original_response = AsyncMock()
    return i


class Core(unittest.TestCase):
    def test_unknown_home(self):
        """С-19: база пустая, GUILD_ID не задан, серверов два — главным не становится никто."""
        bot = offline_bot()
        a, b = MagicMock(spec=discord.Guild, id=1), MagicMock(spec=discord.Guild, id=2)
        with patch.object(FamilyBot, "guilds", [a, b]):
            self.assertEqual((bot.is_home(a), bot.is_family(b), bot.home_guilds, bot.plan(a)), (False, False, [], "free"))
            with self.assertLogs("family-bot", "ERROR") as log, patch("builtins.print"):
                bot.remember_home()
            self.assertIn("GUILD_ID", log.output[0])
            bot.families.add(2)
            self.assertEqual(bot.home_guilds, [b])
        bot.families.clear()
        with patch.object(FamilyBot, "guilds", [a]):  # первый и единственный сервер — главный, и это запоминается
            asyncio.run(bot.on_guild_join(a))
        with patch.object(FamilyBot, "guilds", [a, b]):
            self.assertEqual((bot.is_home(a), bot.is_home(b)), (True, False))

    def test_commands_failure_does_not_stop(self):
        """М-38: Discord ответил 500 на регистрацию команд — бот всё равно запускается."""
        bot = offline_bot()
        bot._connection.application_id = 1
        bot.spawn = lambda coro, name=None: (coro.close(), asyncio.sleep(0))[0] or asyncio.ensure_future(asyncio.sleep(0))
        with patch.object(config, "GUILD_ID", 5), patch.object(config, "EXTENSIONS", []), \
                patch.object(bot.tree, "sync", AsyncMock(side_effect=fail(500))), self.assertLogs("family-bot", "ERROR"):
            asyncio.run(bot.setup_hook())
        self.assertFalse(bot._synced)

    def panel(self, error=None, repost=False):
        p = People()
        old = MagicMock(id=10, delete=AsyncMock())
        ch = MagicMock(fetch_message=AsyncMock(return_value=old, side_effect=error), send=AsyncMock(return_value=MagicMock(id=11)))
        p.bot.ch = MagicMock(return_value=ch)
        p.bot.db.gset(GID, "panel:x", 10)
        with self.assertLogs("family-bot") if error and error.status != 404 else patch("builtins.print"):
            asyncio.run(p.bot.panel_once(p.g, "x", "x", repost, {"content": "т"}, version=2))
        return p.bot.db.gget(GID, "panel:x"), ch, old

    def test_panel_once(self):
        """С-180: прочитать старую панель не вышло — вторую не ставим и старую не забываем."""
        for status in (500, 403):
            now_id, ch, _ = self.panel(fail(status))
            self.assertEqual((now_id, ch.send.await_count), ("10", 0))
        self.assertEqual(self.panel(fail(404))[0], "11")
        now_id, ch, old = self.panel(repost=True)
        self.assertEqual((now_id, old.delete.await_count), ("11", 1))

    def test_tx(self):
        """С-88: блок tx — всё или ничего, отдельные записи снаружи работают как раньше."""
        db = DB(":memory:")
        with self.assertRaises(ValueError), db.tx():
            db.set("a", 1)
            with db.tx():
                db.set("b", 1)
            raise ValueError
        self.assertEqual((db.get("a"), db.get("b"), db._tx), (None, None, False))
        with db.tx():
            db.set("a", 2)
        db.c.rollback()
        self.assertEqual(db.get("a"), "2")


class Warns(unittest.TestCase):
    def setUp(self):
        self.p = People()
        self.bot, self.g = self.p.bot, self.p.g
        self.owner, self.boss, self.council = self.p.add(1, "leader"), self.p.add(2, "deputy"), self.p.add(3, "council")
        self.hr, self.m = self.p.add(4, "hr_head"), self.p.add(5, "member")

    def warn(self, uid):
        return self.bot.db.q("INSERT INTO warns(guild_id,user_id,moderator_id,reason,created_at) VALUES(?,?,1,'мат',?)", GID, uid,
                             now().isoformat()).lastrowid

    def active(self, uid):
        return self.bot.db.one("SELECT COUNT(*) n FROM warns WHERE user_id=? AND active=1", uid)["n"]

    def staff(self):
        from cogs.staff import Staff
        cog = Staff.__new__(Staff)
        cog.bot, cog.limit_done = self.bot, set()
        self.bot.log = AsyncMock()
        return cog

    def test_channel_closed(self):
        """С-170, С-130: канал выговоров закрыт — выговор есть, ЛС ушло, выдавшему сказано про канал."""
        ch = MagicMock(send=AsyncMock(side_effect=fail(403)), mention="#выговоры")
        self.bot.ch = MagicMock(return_value=ch)
        with self.assertLogs("family-bot", "WARNING"):
            n = asyncio.run(self.bot.give_warn(self.g, self.m, self.boss, "мат"))
        self.assertEqual(n, 1)
        self.assertIn("#выговоры", warn_note(n))
        self.m.send.assert_awaited_once()

    def test_unwarn_rights(self):
        """С-40: себе и старшему выговор не снять — ни номером, ни окном."""
        from core import warnlist
        cog = self.staff()
        for by, uid, ok in ((self.council, 3, False), (self.council, 2, False), (self.council, 5, True), (self.owner, 1, True)):
            wid = self.warn(uid)
            asyncio.run(cog.unwarn.callback(cog, press(by, self.g), wid))
            self.assertEqual(self.active(uid), 0 if ok else 1)
            self.assertEqual(asyncio.run(warnlist.remove(self.bot, self.g, [self.warn(uid)], by)), int(ok))

    def test_rank_for_stranger(self):
        """С-41: гостя сразу выше новичка ставят только Глава и заместитель."""
        guest = self.p.add(9)
        self.assertIn("не в семье", self.bot.rank_deny(self.hr, guest, "senior"))
        self.assertIn("не в семье", self.bot.rank_deny(self.council, guest, "member"))
        self.assertEqual(self.bot.rank_deny(self.boss, guest, "senior") + self.bot.rank_deny(self.hr, guest, "newbie") +
                         self.bot.rank_deny(self.hr, self.m, "senior"), "")
        cog, self.bot.set_rank = self.staff(), AsyncMock()
        i = press(self.hr, self.g)
        asyncio.run(cog.rank.callback(cog, i, guest, MagicMock(value="senior")))
        self.bot.set_rank.assert_not_awaited()

    def test_limit_twice(self):
        """С-84: два нажатия «Снять один выговор» снимают один."""
        cog = self.staff()
        for _ in range(3):
            self.warn(5)
        a, b = press(self.boss, self.g), press(self.council, self.g)

        async def both():
            await asyncio.gather(cog.limit_decide(a, "unwarn", 5), cog.limit_decide(b, "unwarn", 5))
        asyncio.run(both())
        self.assertEqual(self.active(5), 2)
        self.assertIn("уже решили", "".join(b.said))


class Mentors(unittest.TestCase):
    def setUp(self):
        from cogs.mentorship import Mentorship
        self.p = People()
        self.bot, self.g = self.p.bot, self.p.g
        self.boss, self.rec, self.tutor = self.p.add(2, "leader"), self.p.add(3, "recruiter"), self.p.add(4, "mentor", "member")
        self.nb = self.p.add(7, "newbie")
        cog = self.cog = Mentorship.__new__(Mentorship)
        cog.bot, cog._assigning, cog.last_why, cog.auto_failed = self.bot, set(), {}, {}
        self.bot.log, self.bot.emit = AsyncMock(), MagicMock()
        self.bot.feature = MagicMock(side_effect=lambda g, k: k == "hr:auto")
        self.thread = MagicMock(id=60, archived=False, add_user=AsyncMock(), send=AsyncMock(return_value=MagicMock(id=61)), edit=AsyncMock(),
                                delete=AsyncMock(), jump_url="ссылка", fetch_message=AsyncMock(side_effect=fail(404)))
        self.thread.get_partial_message.return_value.edit = AsyncMock()
        self.g.get_thread.side_effect = {60: self.thread}.get

    def term(self, uid=7, days=8, due=-1, **kw):
        row = {"guild_id": GID, "newbie_id": uid, "mentor_id": 0, "checklist": "[]", "started_at": (now() - dt.timedelta(days=days)).isoformat(),
               "due_at": (now() + dt.timedelta(days=due)).isoformat(), **kw}
        self.bot.db.q("INSERT INTO activity(guild_id,user_id,last_seen) VALUES(?,?,?) ON CONFLICT DO NOTHING", GID, uid, now().isoformat())
        return self.bot.db.q(f"INSERT INTO mentorships({','.join(row)}) VALUES({','.join('?' * len(row))})", *row.values()).lastrowid

    def row(self, rid):
        return self.bot.db.one("SELECT * FROM mentorships WHERE id=?", rid)

    def warn(self, uid, **kw):
        self.bot.db.q("INSERT INTO warns(guild_id,user_id,created_at,active,closed) VALUES(?,?,?,?,?)", GID, uid, now().isoformat(),
                      kw.get("active", 1), kw.get("closed"))

    def test_bulk_warned(self):
        """С-35: новичок с выговором за срок в массовый перевод не попадает; рекрутёр срок не сократит, Глава — может."""
        from cogs.mentorship import clamp_days
        self.p.add(8, "newbie"), self.p.add(9, "newbie")
        self.term(7), self.term(8), self.term(9, days=2, due=5)
        self.warn(8)
        pool = self.cog.newbie_pool(self.g, actor=self.boss)
        self.assertEqual([[m.id for m in x] for x in (pool.ready, pool.warned, pool.fresh)], [[7], [8], [9]])
        self.assertEqual([m.id for m in self.cog.newbie_pool(self.g, actor=self.rec, min_days=1).ready], [7])
        # С-239: ноль — это «сейчас», а не «срок не назвали»
        self.assertEqual((clamp_days(0), clamp_days(""), clamp_days(False)), (0, None, None))
        self.assertEqual(self.cog.bulk_ids(self.g, self.boss, True, 0), [7, 9])

    def test_bulk_only_shown(self):
        """С-239: переводим ровно тех, кого показали."""
        self.p.add(8, "newbie")
        self.term(7), self.term(8)
        self.bot.set_rank = AsyncMock()
        text = asyncio.run(self.cog.promote_newbies(self.g, self.boss, only=[7]))
        self.assertEqual([c.args[0].id for c in self.bot.set_rank.await_args_list], [7])
        self.assertIn("(1)", text)

    def test_two_decisions(self):
        """С-157: «Не прошёл» и «Перевести» одновременно — выполнится одно; двойное «Продлить» — +3 дня, а не +6."""
        rid = self.term(asked=1)

        async def slow(*a, **k):
            await asyncio.sleep(0)
        self.bot.expel, self.bot.set_rank = AsyncMock(side_effect=slow), AsyncMock(side_effect=slow)
        a, b = press(self.boss, self.g), press(self.boss, self.g)

        async def both():
            await asyncio.gather(self.cog.decide(a, rid, "fail"), self.cog.decide(b, rid, "promote"))
        asyncio.run(both())
        self.assertEqual((self.bot.expel.await_count, self.bot.set_rank.await_count, self.row(rid)["status"]), (1, 0, "failed"))
        rid = self.term(asked=1)
        for _ in range(2):
            asyncio.run(self.cog.decide(press(self.boss, self.g), rid, "extend"))
        self.assertLess(dt.datetime.fromisoformat(self.row(rid)["due_at"]), now() + dt.timedelta(days=3, minutes=1))
        self.assertEqual(self.row(rid)["reminded"], 1)  # М-87: «половина срока позади» после продления не пишем

    def test_failed_decision_returns(self):
        rid = self.term(asked=1)
        self.bot.expel = AsyncMock(side_effect=fail(403))
        i = press(self.boss, self.g)
        asyncio.run(self.cog.decide(i, rid, "fail"))
        self.assertEqual(self.row(rid)["status"], "active")
        self.assertIn("не вышло", i.said[-1])

    def test_auto_after_exam(self):
        """С-154: решение спросили, потом мешавшее ушло — автоперевод срабатывает; не ушло — спрашиваем снова через 3 дня."""
        rid = self.term(asked=1, asked_ts=int(time.time()) - 3600)
        self.cog.term_over = AsyncMock()
        exam = self.cog.exam_ok = MagicMock(return_value=False)

        def loop():
            asyncio.run(self.cog.still_waiting(self.g, self.row(rid)))
            return self.cog.term_over.await_count
        self.assertEqual(loop(), 0)
        exam.return_value = True
        self.assertEqual(loop(), 1)
        exam.return_value = False
        self.bot.db.q("UPDATE mentorships SET asked_ts=? WHERE id=?", int(time.time()) - 4 * 86400, rid)
        self.assertEqual(loop(), 2)

    def test_removed_warn_forgiven(self):
        """М-25: снятый руководством выговор автопереводу не мешает, сгоревший — мешает."""
        rid = self.term()
        self.warn(7, active=0, closed="removed")
        self.assertEqual(self.cog.stats(self.row(rid))[2], 0)
        self.warn(7, active=0, closed="expired")
        self.assertEqual(self.cog.stats(self.row(rid))[2], 1)

    def test_not_left(self):
        """М-42: список людей ещё пуст после переподключения — срок не закрываем; ушёл только по ответу Discord."""
        rid = self.term()
        self.p.members.clear()
        self.g.fetch_member = AsyncMock(side_effect=fail(500))
        asyncio.run(self.cog.term_over(self.g, self.row(rid)))
        self.assertEqual(self.row(rid)["status"], "active")
        self.g.fetch_member = AsyncMock(side_effect=fail(404))
        asyncio.run(self.cog.term_over(self.g, self.row(rid)))
        self.assertEqual(self.row(rid)["status"], "left")

    def channel(self, sees):
        ch = MagicMock(spec=discord.TextChannel, create_thread=AsyncMock(return_value=self.thread))
        ch.name = "канал"
        ch.permissions_for.side_effect = lambda who: MagicMock(view_channel=who.id in sees, create_private_threads=True)
        return ch

    def test_thread_where_newbie_sees(self):
        """С-188: ветку не заводим там, где новичок её не увидит; не пустили новичка — ветка лишняя."""
        self.g.me = MagicMock(id=99)
        log, chat = self.channel({4, 99}), self.channel({4, 7, 99})
        self.bot.ch = MagicMock(side_effect=lambda g, k: {"mentoring": log, "hrlog": log, "chat": chat}.get(k))
        row = asyncio.run(self.cog.assign(self.g, self.nb))
        log.create_thread.assert_not_awaited()
        self.assertEqual((row["thread_id"], row["mentor_id"]), (60, 4))
        self.bot.db.q("DELETE FROM mentorships")
        self.bot.ch = MagicMock(side_effect=lambda g, k: {"chat": chat}.get(k))
        self.thread.add_user.side_effect = fail(403)
        row = asyncio.run(self.cog.assign(self.g, self.nb))
        self.assertIsNone(row["thread_id"])
        self.thread.delete.assert_awaited()
        self.assertIn("не пустил", self.cog.why_not(self.g, self.nb))

    def test_mentor_left_thread_stays(self):
        """С-240, С-187: ветка есть, наставника нет — назначаем; отвечаем после defer, наставник узнаёт в ЛС."""
        rid = self.term(thread_id=60, message_id=61)
        i = press(self.boss, self.g)
        asyncio.run(self.cog.assign_cmd.callback(self.cog, i, self.nb, None))
        i.response.defer.assert_awaited_once()
        self.assertEqual((self.row(rid)["mentor_id"], self.row(rid)["thread_id"]), (4, 60))
        self.tutor.send.assert_awaited()
        self.thread.get_partial_message.return_value.edit.assert_awaited()

    def test_one_answer_for_all(self):
        """С-153: пять вопросов подряд — один ответ на все, и он переживает перезапуск."""
        rid = self.term(due=5, thread_id=60, mentor_id=4)
        self.bot.feature = MagicMock(return_value=True)
        ch = self.thread
        ch.__class__ = discord.Thread
        asked = [MagicMock(id=100 + n, content=f"а как сделать дело {n}?", author=self.nb, guild=self.g, channel=ch) for n in range(5)]
        for m in asked:
            asyncio.run(self.cog.on_message(m))
        self.assertEqual(self.row(rid)["ask_msg"], 100)

        async def history(**kw):
            for m in asked:
                yield m
        ch.history = MagicMock(side_effect=history)
        self.bot.get_guild = MagicMock(return_value=self.g)
        self.cog.ai_answer = AsyncMock()
        run = self.cog.ask_loop.coro
        asyncio.run(run(self.cog))
        self.cog.ai_answer.assert_not_awaited()  # 10 минут не прошли
        self.bot.db.q("UPDATE mentorships SET ask_at=?", int(time.time()) - 5)
        for _ in range(2):
            asyncio.run(run(self.cog))
        self.cog.ai_answer.assert_awaited_once()
        self.assertIn("дело 0", self.cog.ai_answer.await_args.args[2])
        self.assertIn("дело 4", self.cog.ai_answer.await_args.args[2])
        asyncio.run(self.cog.on_message(asked[0]))
        asyncio.run(self.cog.on_message(MagicMock(id=200, content="отвечаю", author=self.tutor, guild=self.g, channel=ch)))
        self.assertEqual(self.row(rid)["ask_at"], 0)

    def test_rating(self):
        """М-86: сроки без наставника в рейтинг не попадают."""
        self.term(), self.term(uid=8, mentor_id=4, status="done")
        i = press(self.boss, self.g)
        asyncio.run(self.cog.rating_cmd.callback(self.cog, i))
        self.assertNotIn("<@0>", i.said[0])
        self.assertIn("<@4>", i.said[0])


if __name__ == "__main__":
    unittest.main()
