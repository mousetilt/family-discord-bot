# -*- coding: utf-8 -*-
"""Данные живых панелей (core/boards): только своя семья, один сломанный показатель не роняет остальные."""
import datetime as dt
import io
import json
import os
import tempfile
import time
import unittest
from unittest.mock import MagicMock

os.environ.setdefault("DISCORD_TOKEN", "test-token")
os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "test.db"))  # не трогать боевую базу

import discord  # noqa: E402
from PIL import Image  # noqa: E402

from cogs import appeals, automation, garage, treasury  # noqa: E402
from core import boards, config, gameapi, panelart, quest, sitepost, stats  # noqa: E402
from core.db import DB  # noqa: E402

GID, OTHER = 5, 6
SUMMARY = (boards.member, boards.lead, boards.review, boards.staff, boards.moderation, boards.garage, boards.diplomacy, boards.game)


def iso(hours):
    """Столько часов назад (меньше нуля — вперёд)."""
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)).isoformat()


class World:
    """Семья с людьми, ролями и настоящими таблицами; рядом в той же базе — чужая."""

    def __init__(self, people=()):
        self.db = db = DB(":memory:")
        for ddl in (treasury.PENDING_SCHEMA, treasury.RECOUNT_SCHEMA, garage.SCHEMA, automation.SCHEMA, appeals.SCHEMA):
            db.c.executescript(ddl)
        for m in (sitepost, quest, gameapi, stats):
            m.ensure(db)
        self.off = set()  # выключенные тумблеры
        self.roles = {k: MagicMock(id=100 + i) for i, k in enumerate(config.ROLE_NAMES)}
        for k, r in self.roles.items():
            r.name = config.ROLE_NAMES[k]
        self.people = [self.person(1000 + i, name, *keys) for i, (name, *keys) in enumerate(people)]
        self.afk = MagicMock(id=71, members=[])
        self.g = MagicMock(spec=discord.Guild, id=GID, voice_channels=[self.afk], stage_channels=[], icon=None)
        self.g.name = "Драгуновы"
        self.g.get_member.side_effect = lambda uid: next((m for m in self.people if m.id == uid), None)
        self.bot = b = MagicMock(db=db, voice_sessions={})
        b.family_members.side_effect = lambda g: self.people
        b.role.side_effect = lambda g, k: self.roles.get(k)
        b.role_ids.side_effect = lambda g, keys: {self.roles[k].id for k in keys}
        b.ch.side_effect = lambda g, k: self.afk if k == "afk" else None
        b.feature.side_effect = lambda g, k: k not in self.off
        b.num.return_value = 3
        b.is_home.return_value = False
        b.family.return_value = {"name": "Драгуновы", "gen": "Драгуновых", "title": "", "server": "Арбатский"}
        b.ai_for.return_value = MagicMock(on=True, fail_since=None)
        self.treasury = treasury.Treasury.__new__(treasury.Treasury)
        self.treasury.bot = b
        self.security = MagicMock(raid_active=MagicMock(return_value=False))
        self.keeper = MagicMock(problems=MagicMock(return_value=[]))
        self.cogs = {"Treasury": self.treasury, "Security": self.security, "Maintenance": self.keeper}
        b.get_cog.side_effect = lambda n: self.cogs.get(n)

    def person(self, uid, name, *keys):
        m = MagicMock(spec=discord.Member, id=uid, bot=False, roles=[self.roles[k] for k in keys])
        m.display_name, m.name = name, f"user{uid}"
        return m

    def voice(self, members, cid=70):
        self.g.voice_channels.append(MagicMock(id=cid, members=list(members)))

    def add(self, table, **row):
        row = {"guild_id": GID, **row}
        self.db.q(f"INSERT INTO {table}({', '.join(row)}) VALUES({', '.join('?' * len(row))})", *row.values())

    def gather(self, mid, what, ts, gid=GID, **more):
        self.add("events", guild_id=gid, message_id=mid, data=json.dumps({"what": what, "ts": ts, **more}), created_at=iso(1))


def tiles(d):
    return {t[0]: t[1] for t in d["tiles"]}


def rows(d, title):
    return next(b["items"] for b in [*(d.get("blocks") or []), d.get("wide") or {}] if b.get("title") == title)


class Member(unittest.TestCase):
    def setUp(self):
        self.w = World([("Мария Драгунова [137700]", "member"), ("Мария Иванова", "newbie"), ("Пётр 🎩", "leader"), ("𝓝𝓲𝓴𝓪", "member")])

    def test_numbers(self):
        w, t = self.w, int(time.time())
        bot = w.person(1, "Бот")
        bot.bot = True
        w.voice([w.people[0], w.people[2], bot])
        w.afk.members = [w.people[1]]
        w.gather(1, "Прошёл", t - 60)
        w.gather(2, "Отменён", None, checked="cancelled")
        w.gather(3, "Чужой", t + 600, gid=OTHER)
        w.gather(4, "Позже", t + 86400)
        w.gather(5, "Капт на заводе", t + 3600)
        d = boards.member(w.bot, w.g)
        clock = dt.datetime.fromtimestamp(t + 3600, boards.TZ)
        self.assertEqual(tiles(d), {"В семье": "4", "Сейчас в войсе": "2", "Ближайший сбор": f"{clock:%H:%M}"})
        self.assertIn("Капт на заводе", d["tiles"][2][3])

    def test_no_gather(self):
        self.assertEqual(tiles(boards.member(self.w.bot, self.w.g))["Ближайший сбор"], "пока нет")

    def test_stars(self):
        w, t = self.w, int(time.time())
        for uid, hours, gid, ago in ((1000, 5, GID, 1), (1001, 9, GID, 1), (1002, 0.5, GID, 1), (1003, 0.1, GID, 1), (77, 40, GID, 1),
                                     (1002, 30, OTHER, 1), (1000, 90, GID, 20)):
            stats.add_voice(w.db, gid, uid, 70, t - ago * 86400 - hours * 3600, t - ago * 86400)
        got = rows(boards.member(w.bot, w.g), "Звёзды недели в войсе")
        # две Марии — фамилии остаются (ID в скобках — нет), Пётр сидел меньше часа, у Nika меньше десяти минут, 77 не в семье
        self.assertEqual([(n, m.id, s) for n, m, s in got],
                         [("Мария Иванова", 1001, "9 ч"), ("Мария Драгунова", 1000, "5 ч"), ("Пётр", 1002, "до часа")])

    def test_star_row_fits(self):
        w = World([(f"Боец{i}", "member") for i in range(30)])
        for m in w.people:
            stats.add_voice(w.db, GID, m.id, 70, time.time() - 90000, time.time() - 86400)
        self.assertEqual(len(rows(boards.member(w.bot, w.g), "Звёзды недели в войсе")), boards.STARS)

    def test_names(self):
        w = self.w
        self.assertEqual([boards.person(w.g, i) for i in (1000, 1002, 1003, 5)], ["Мария Драгунова", "Пётр", "Nika", "ушёл с сервера"])
        self.assertEqual(boards.person(w.g, 5, "Ivan_Petrov"), "Ivan_Petrov")
        self.assertEqual([boards.readable(n) for n in ("[Кадры] Андрей Легасов [137700]", "Иван | 55", "(босс)", "Ник_Фамилия")],
                         ["Андрей Легасов", "Иван", "(босс)", "Ник_Фамилия"])
        w.people[0].display_name = "🎩🎩"  # от ника ничего не осталось — логин
        self.assertEqual(boards.person(w.g, 1000), "user1000")
        self.assertEqual(boards.brief("Семён Семёнович Горбунков"), "Семён Семёнович")
        self.assertEqual(len(boards.brief("Константинопольский-Заречный")), 18)


class Lead(unittest.TestCase):
    def setUp(self):
        self.w = w = World([("Пётр", "leader")])
        t = int(time.time())
        for gid in (GID, GID, OTHER):
            w.add("applications", guild_id=gid, status="new", created_at=iso(1))
        w.add("applications", status="accepted", created_at=iso(1))
        w.add("appeals", user_id=1, kind="anon", anon=1, topic="Тайна Марии", text="секрет", message_id=9, created_at=iso(1))
        w.add("appeals", user_id=1, kind="question", anon=0, topic="Не дошло", text="…", created_at=iso(1))  # ни карточки, ни ветки
        w.add("treasury_pending", actor_id=1, kind="payout", ts=t)
        w.add("treasury_pending", actor_id=1, kind="payout", ts=t - treasury.PENDING_TTL - 60)
        for due, st in ((1, "active"), (-24, "active"), (1, "done")):
            w.add("mentorships", newbie_id=1, due_at=iso(due), status=st)
        quest.save_tasks(w.db, GID, [{"id": "meet", "kind": "task", "q": "Побывать на сборе", "need": True},
                                     {"id": "bank", "kind": "number", "q": "Счёт"}])
        quest.put(w.db, GID, 3, "meet", "выполнил", ok=0)
        quest.put(w.db, GID, 4, "meet", "выполнил", ok=1)
        quest.put(w.db, GID, 4, "bank", "5", ok=1)
        w.add("treasury_tx", amount=3_450_000, kind="in", ts=t)

    def data(self):
        return boards.lead(self.w.bot, self.w.g)

    def test_waiting(self):
        d = self.data()
        self.assertEqual([r[:2] for r in rows(d, "Что требует внимания")],
                         [("Заявки в семью", "2"), ("Обращения к руководству", "1"), ("Подтвердить в казне", "1"), ("Срок новичка вышел", "1"),
                          ("Задания новичков на зачёт", "1")])
        self.assertEqual(tiles(d), {"Ждут решения": "6", "В войсе": "0", "В казне": "3,45 млн", "Бот": "в порядке"})
        self.assertNotIn("Тайна", str(d))  # анонимные обращения — только числом
        self.assertEqual(boards.PENDING_SEC, treasury.PENDING_TTL)

    def test_modules_off(self):
        self.w.off = {"treasury", "hr:quest"}
        d = self.data()
        self.assertEqual([r[0] for r in rows(d, "Что требует внимания")], ["Заявки в семью", "Обращения к руководству", "Срок новичка вышел"])
        self.assertEqual(tiles(d)["В семье"], "1")
        self.assertNotIn("казн", str(d).lower())

    def test_soon(self):
        w, t = self.w, int(time.time())
        w.gather(1, "Капт", t + 7200)
        w.add("scheduled", title="", text="Итоги недели", run_at=t + 3600)
        w.add("scheduled", title="Уже вышло", text="", run_at=t - 60, status="done")
        w.add("scheduled", guild_id=OTHER, title="Чужое", text="", run_at=t + 60)
        self.assertEqual([r[0] for r in rows(self.data(), "Ближайшее")], ["Объявление: Итоги недели", "Сбор: Капт"])

    def test_bot_state(self):
        w = self.w
        w.keeper.problems.return_value = [("mem", "🧠 Память", 0, ""), ("ai", "🤖 ИИ", 0, "")]
        self.assertEqual(tiles(self.data())["Бот"], "в порядке")  # память хостинга и ИИ главной семьи чужих не касаются
        w.bot.ai_for.return_value.fail_since = time.time()
        self.assertEqual(tiles(self.data())["Бот"], "сбой: ИИ")
        w.bot.is_home.return_value = True
        self.assertEqual(tiles(self.data())["Бот"], "сбой: мало памяти")

    def test_one_broken(self):
        self.w.db.q("DROP TABLE appeals")
        self.w.treasury.balance = MagicMock(side_effect=RuntimeError("сбой"))
        with self.assertLogs("family-bot.boards", "ERROR") as logs:
            d = self.data()
        self.assertEqual(len(logs.records), 2)
        self.assertEqual(dict(r[:2] for r in rows(d, "Что требует внимания"))["Обращения к руководству"], "—")
        self.assertEqual((tiles(d)["В казне"], tiles(d)["Ждут решения"]), ("—", "5"))
        self.assertTrue(panelart.summary({"home": True}, d))


class Channels(unittest.TestCase):
    def setUp(self):
        self.w = World([("Глава", "leader", "member"), ("Старший", "senior"), ("Рекрутёр", "recruiter", "member"), ("Новичок", "newbie", "vacation")])

    def test_review(self):
        w = self.w
        for nick, st, h, gid in (("Взят", "taken", 5, GID), ("Старая", "new", 30, GID), ("Новая", "new", 0.1, GID), ("Зовут", "interview", 50, GID),
                                 ("Тест", "exam", 1, GID), ("Ждёт", "verify", 1, GID), ("Чужая", "new", 1, OTHER)):
            w.add("applications", guild_id=gid, nick=nick, status=st, created_at=iso(h))
        for st, h in (("accepted", 10), ("accepted", 24 * 40), ("denied", 10)):
            w.add("applications", status=st, created_at=iso(h), decided_at=iso(h))
        w.add("applications", status="exam_failed", created_at=iso(9))
        w.add("mentorships", newbie_id=1, status="active", due_at=iso(-9))
        d = boards.review(w.bot, w.g)
        self.assertEqual(tiles(d), {"Новые": "2", "Взяли": "1", "Собеседование": "1", "Заполняют": "2"})
        self.assertEqual([r[:2] for r in rows(d, "Ждут решения")], [("Старая", "новая · 1 день"), ("Новая", "новая · меньше часа"),
                                                                    ("Взят", "взяли · 5 ч"), ("Зовут", "собеседование · 2 дня")])
        self.assertEqual(rows(d, "Ждут решения")[0][2], panelart.RED)
        self.assertEqual([r[:2] for r in rows(d, "За 30 дней")], [("Приняли", 1), ("Отказали", 1), ("Не сдали тест", 1), ("Не закончили", 0)])
        self.assertIn(": 1", d["sub"])

    def test_staff(self):
        w = self.w
        w.add("warns", user_id=1001, reason="опоздал", created_at=iso(3))
        w.add("warns", user_id=1002, reason="старое", active=0, created_at=iso(90))
        w.add("warns", guild_id=OTHER, user_id=1001, reason="чужое", created_at=iso(1))
        w.add("applications", user_id=1003, status="accepted", created_at=iso(3), decided_at=iso(2))
        w.add("mentorships", newbie_id=1002, status="done", closed_at=iso(50))
        w.add("chronicle", kind="post", text="🎖 <@1002> назначен на должность: **📨 Рекрутер**.", user_id=1002, created_at=iso(1))
        d = boards.staff(w.bot, w.g)
        self.assertEqual(tiles(d), {"В семье": "4", "Новичков": "1", "В отпуске": "1", "С выговорами": "1"})
        self.assertEqual(rows(d, "По рангам"), [("Руководство", 1), ("Старший состав", 1), ("Член семьи", 1), ("Новичок", 1)])
        self.assertEqual([r[0] for r in rows(d, "Последние события")], ["Рекрутер: Рекрутёр", "Теперь в семье: Новичок", "Выговор: Старший, опоздал",
                                                                         "Срок пройден: Рекрутёр", "Выговор: Рекрутёр, старое"])

    def test_moderation(self):
        w = self.w
        for h, st, gid in ((1, "open", GID), (30, "ok", GID), (30, "open", GID), (24 * 9, "del", GID), (24 * 20, "ok", GID),
                           (1, "conflict", GID), (1, "open", OTHER)):
            w.add("flags", guild_id=gid, user_id=1001, category="Скам / фишинг", status=st, created_at=iso(h))
        d = boards.moderation(w.bot, w.g)
        self.assertEqual(tiles(d), {"За сутки": "1", "За неделю": "3", "Ждут разбора": "2", "Режим рейда": "выключен"})
        chart = next(b for b in d["blocks"] if b.get("kind") == "chart")["items"]
        self.assertEqual((len(chart), sum(n for _, n in chart)), (14, 4))
        self.assertEqual([r[:2] for r in rows(d, "Ждут разбора")], [("Старший: скам / фишинг", "1 день"), ("Старший: скам / фишинг", "1 ч")])
        w.security.raid_active.return_value = True
        w.db.gset(GID, "raid:until", int(time.time()) + 600)
        self.assertEqual(tiles(boards.moderation(w.bot, w.g))["Режим рейда"], "включён")

    def test_garage(self):
        w = self.w
        for model, plate, uid, st, gid in (("Elegy", "А123ВС", 1001, "ok", GID), ("Sultan", None, None, "ok", GID),
                                           ("Bison", "К1", 1000, "repair", GID), ("Старьё", None, None, "gone", GID),
                                           ("Чужая", None, None, "ok", OTHER)):
            w.add("vehicles", guild_id=gid, model=model, plate=plate, user_id=uid, status=st)
        w.add("vehicle_log", vehicle_id=1, details="№1 Elegy [А123ВС]: <@1000> → 🏠 общая", ts=int(time.time()))
        d = boards.garage(w.bot, w.g)
        self.assertEqual(tiles(d), {"Машин": "3", "В строю": "2", "В ремонте": "1", "Общих": "1"})
        self.assertEqual([r[:2] for r in rows(d, "Машины")], [("Bison · К1", "в ремонте"), ("Elegy · А123ВС", "Старший"), ("Sultan", "общая")])
        self.assertEqual(rows(d, "Последнее")[0][0], "Elegy: Глава » общая")

    def test_diplomacy(self):
        w = self.w
        for fam, st, gid in (("Петровы", "ally", GID), ("Ивановы", "war", GID), ("Смирновы", "pact", GID), ("Чужие", "war", OTHER)):
            w.add("relations", guild_id=gid, family=fam, status=st)
        for title, until, active in (("Союз", None, 1), ("Скоро", iso(-20), 1), ("Истёк", iso(5), 1), ("Расторгнут", None, 0)):
            w.add("treaties", family="Петровы", title=title, until=until, active=active)
        w.add("negotiations", channel_id=8, family="А")
        w.add("negotiations", channel_id=9, family="Б")  # канал удалили руками
        w.g.get_channel.side_effect = lambda cid: MagicMock() if cid == 8 else None
        d = boards.diplomacy(w.bot, w.g)
        self.assertEqual(tiles(d), {"Союзников": "2", "Войн": "1", "Договоров": "2", "Переговоров": "1"})
        self.assertEqual([r[:2] for r in rows(d, "Отношения")], [("Ивановы", "Война"), ("Петровы", "Союз"), ("Смирновы", "Пакт о ненападении")])
        self.assertEqual([(r[0], r[2]) for r in rows(d, "Договоры")], [("Петровы: Скоро", panelart.AMBER), ("Петровы: Союз", None)])

    def test_game(self):
        w = self.w
        w.db.gset(GID, "game:family", 70)
        for i in range(1, 9):
            w.add("game_rating", period="week", family_id=i * 10, place=i, prev=9 if i == 7 else i, name=f"Семья {i}", influence=1000 * (10 - i))
        for z, fid in ((1, 70), (2, 10), (3, None)):
            w.add("game_zones", kind="multipurpose", zone=z, family_id=fid, family="x")
        w.add("game_zone_log", kind="captures", zone=4, old_id=70, old="Драгуновы", new_id=10, new="Ивановы", ts=int(time.time()))
        d = boards.game(w.bot, w.g)
        self.assertEqual(tiles(d), {"Мы в рейтинге": "№7", "Влияние": "3 000", "ПСН": "1 из 3", "Зоны каптов": "—"})
        self.assertEqual([r[0] for r in rows(d, "Рейтинг за неделю")], [f"{i}. Семья {i}" for i in (1, 2, 3, 4, 7)])  # своя видна всегда
        self.assertEqual(rows(d, "Кто что забрал")[0][::2], ("Зона каптов №4: Драгуновы » Ивановы", panelart.RED))
        self.assertIn("Данные получены с", d["hint"])  # условие API игры

    def test_black(self):
        w = self.w
        for nick, static, uid, until, active, gid in (
                ("Vasya", "55", None, None, 1, GID), (None, "77", None, iso(-240), 1, GID), (None, None, 1001, None, 1, GID),
                ("Вышел срок", None, None, iso(1), 1, GID), ("Убран", None, None, None, 0, GID), ("Чужой", None, None, None, 1, OTHER)):
            w.add("blacklist", guild_id=gid, nick=nick, static_id=static, discord_id=uid, reason="слив 🎩", until=until, active=active,
                  created_at=iso(24 * 40 if static else 1))
        d = boards.black(w.bot, w.g)
        self.assertEqual({k: d[k] for k in ("total", "forever", "temp", "month")}, {"total": 3, "forever": 2, "temp": 1, "month": 1})
        self.assertEqual([(a, b) for a, b, _ in d["rows"]], [("Старший", "слив"), ("ID 77", "слив"), ("Vasya · ID 55", "слив")])
        self.assertTrue(d["rows"][1][2].startswith("до "))


class Drawn(unittest.TestCase):
    """Любые данные рисуются: пустая новая семья, большие числа, длинные имена, обе темы."""

    def check(self, w):
        for make in SUMMARY:
            for look in ({"home": True}, {"accent": "#4C7BD9"}):
                with self.subTest(make.__name__, home=bool(look.get("home"))):
                    d = make(w.bot, w.g)
                    if d.get("wide"):
                        d["wide"]["items"] = [(n, None, s) for n, _, s in d["wide"]["items"]]
                    im = Image.open(io.BytesIO(panelart.summary(look, d)))
                    self.assertEqual((im.format, im.width), ("JPEG", panelart.W))
        self.assertTrue(panelart.black({"home": True}, boards.black(w.bot, w.g)))

    def test_empty_family(self):
        self.check(World())

    def test_big_family(self):
        w, long = World([("Очень-Очень Длинное Имя Константинопольский 🎩", "leader")] * 60), "Константинопольские-Заречные " * 4
        t = int(time.time())
        for i in range(40):
            w.add("applications", nick=long, status="new", created_at=iso(i * 30))
            w.add("vehicles", model=long, plate="А000АА777", user_id=1000)
            w.add("relations", family=f"{i}{long}", status="pact")
            w.add("treaties", family=long, title=long, until=iso(-24 * i))
            w.add("blacklist", nick=long, static_id="1" * 12, reason=long * 3, created_at=iso(i))
            w.add("flags", user_id=1000, category=long, status="open", created_at=iso(i))
            w.add("warns", user_id=1000, reason=long, created_at=iso(i))
            w.gather(i + 1, long, t + 9000 + i)
        self.check(w)


if __name__ == "__main__":
    unittest.main()
