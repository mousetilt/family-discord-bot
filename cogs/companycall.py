# -*- coding: utf-8 -*-
"""Контракты компании снова можно брать: роль «📋 Контракты» и оповещение в общем чате.

Роль — подписка без прав (ключ `n_contracts`, кнопка в канале «🎭・уведомления»). Бот создаёт её один раз и выдаёт всей семье:
тем, кто в ней сейчас, и каждому новому. Кто снял роль сам, второй раз её не получит (company_role), ушёл из семьи — роль снимаем.
Перерыв у контракта кончился — одно сообщение в общий чат. Чего ждём, лежит в базе (company_wait): перезапуск ничего не теряет и
не повторяет. Когда контракт свободен, решает только core/company.ready_at. Ночью зовём так же, как днём (решение владельца: есть ночники).
Действие `company:call`."""
import asyncio
import logging
import time

import discord
from discord.ext import commands, tasks

from core import company as co
from core import config, layout, livepanel
from core.botcore import RoleError, guarded, role_why
from core.treasuryart import money

log = logging.getLogger("family-bot.companycall")

KEY, FEATURE = "n_contracts", "company:call"
NAME = config.ROLE_NAMES[KEY]
TOGETHER = 600     # ещё один контракт освободится в ближайшие 10 минут — скажем о них вместе
GAP = 300          # не чаще одного сообщения в 5 минут
LATE = 3 * 3600    # кончилось раньше (бот лежал) — уже не новость
PAUSE = 1.0        # между людьми, когда раздаём роль
RETRY = 1800       # Discord отказал — пробуем снова через полчаса

SCHEMA = """
CREATE TABLE IF NOT EXISTS company_wait(guild_id INTEGER NOT NULL, contract TEXT NOT NULL, done_id INTEGER NOT NULL,
    ready INTEGER NOT NULL, PRIMARY KEY(guild_id, contract));
CREATE TABLE IF NOT EXISTS company_role(guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, role_id INTEGER NOT NULL,
    PRIMARY KEY(guild_id, user_id));
"""  # company_role.role_id — какую роль человек носил, когда мы смотрели в последний раз; 0 — снял сам


def now():
    return int(time.time())


# ---------- чего ждём ----------
def follow(db, gid, at):
    """Сверить ожидания со счётом компании → [(контракт, номер сдачи, когда освободился)], о которых пора сказать."""
    due, have = [], co.opened(db, gid)
    with db.tx():
        rows = {r["contract"]: r for r in db.all("SELECT * FROM company_wait WHERE guild_id=?", gid)}
        for key in set(rows) - set(have):
            db.q("DELETE FROM company_wait WHERE guild_id=? AND contract=?", gid, key)
        for key in have:
            row, r = rows.get(key), co.last(db, gid, key)
            num, ready = r["id"] if r else 0, co.ready_at(db, gid, key, at)
            if not ready:
                if row is None:
                    continue  # перерыва не было или о нём уже сказали
                if num == row["done_id"]:
                    ready = min(at, row["ready"])  # кончился — или руководство выставило «можно брать сейчас»
                elif num > row["done_id"]:
                    ready = min(at, r["ts"] + co.REST)  # сдали ещё раз, и тот перерыв тоже прошёл
                if num < row["done_id"] or at - ready >= LATE:  # сдачу отменили — или новость устарела
                    db.q("DELETE FROM company_wait WHERE guild_id=? AND contract=?", gid, key)
                    continue
                if co.work(db, gid, key, at):
                    continue  # его уже взяли — звать не на что; снимут с работы — позовём
                due.append((key, num, ready))
            if row is None or (row["done_id"], row["ready"]) != (num, ready):
                db.q("INSERT OR REPLACE INTO company_wait(guild_id, contract, done_id, ready) VALUES(?,?,?,?)", gid, key, num, ready)
    return due


def call_text(keys, role, place, free=()):
    """Само сообщение. place — канал компании (None — его нет), free — что свободно ещё (прошлое сообщение мы удаляем)."""
    rows = [f"{c.icon} {c.name}: {c.goal}, участникам {money(co.pay(c.key))} ₽" for c in (co.CONTRACTS[k] for k in keys)]
    return "\n".join([*([role.mention] if role else []), "📋 **Контракты снова можно брать:**", *rows,
                      *([f"Ещё свободны: {', '.join(f'{co.CONTRACTS[k].icon} {co.CONTRACTS[k].name}' for k in free)}"] if free else []),
                      *([f"Взяли — отметьте в {place.mention}, сдали — нажмите ту же кнопку"] if place else [])])


class CompanyCall(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        bot.db.c.executescript(SCHEMA)
        self.locks = {}    # сервер → замок: один проход за раз
        self.since = {}    # сервер → когда заметили первый освободившийся контракт (отсюда ждём остальные)
        self.later = {}    # (сервер, что) → когда пробовать снова (time.monotonic)
        self.giving = set()  # где как раз раздаём роль
        self.closed = False
        self.loop.start()

    def cog_unload(self):
        self.closed = True
        self.loop.cancel()

    def on(self, guild):
        return self.bot.is_family(guild) and self.bot.feature(guild, FEATURE)

    @tasks.loop(minutes=1)
    @guarded
    async def loop(self):
        for g in list(self.bot.home_guilds):
            try:
                await self.tick(g)
            except Exception:  # noqa: BLE001 — одна семья не должна мешать остальным
                log.exception("Оповещения о контрактах «%s»: сбой", g.name)

    @loop.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()
        await asyncio.sleep(75)  # после панели компании: модуль главному серверу включает она

    async def appear(self, guild):
        """Модуль или действие переключили — не ждём минуту."""
        await self.tick(guild)
        livepanel.touch(self.bot, guild, "selfroles", delay=2)  # кнопка роли появилась или ушла

    async def tick(self, guild):
        if guild.unavailable:
            return
        async with self.locks.setdefault(guild.id, asyncio.Lock()):
            if not self.on(guild):  # включат снова — о старом не напоминаем
                self.since.pop(guild.id, None)
                self.bot.db.q("DELETE FROM company_wait WHERE guild_id=?", guild.id)
                return
            role = await self.ensure_role(guild)
            await self.announce(guild, role)
        if role and guild.id not in self.giving and self.may(guild, "give") and any(self.plan(guild, role)):
            self.giving.add(guild.id)
            self.bot.spawn(self.hand_out(guild, role), name="contracts-role")

    # ---------- причины, по которым не выходит ----------
    async def problem(self, guild, what, why):
        """Сказать руководству, что мешает, — один раз, пока причина та же (переживает перезапуск)."""
        key = f"company:call_why:{what}"
        if self.bot.db.gget(guild, key) == why:
            return
        self.bot.db.gset(guild, key, why)
        log.warning("Оповещения о контрактах «%s»: %s", guild.name, why)
        await self.bot.log(guild, f"📋 Оповещения о контрактах: {why}")

    def solved(self, guild, what):
        if self.bot.db.gget(guild, f"company:call_why:{what}"):
            self.bot.db.gdel(guild, f"company:call_why:{what}")

    def may(self, guild, what):
        return time.monotonic() >= self.later.get((guild.id, what), float("-inf"))

    def rest(self, guild, what, sec=RETRY):
        self.later[(guild.id, what)] = time.monotonic() + sec

    # ---------- роль ----------
    async def ensure_role(self, guild):
        """Роль семьи; нет — создать один раз. Удалили руками или отметили «не нужна» — не навязываем."""
        db, role = self.bot.db, self.bot.role(guild, KEY)
        if role:
            if str(db.gget(guild, f"role:{KEY}") or "") != str(role.id):
                layout.bind_role(db, guild, KEY, role.id, own=False)  # нашли по названию — помним по номеру: могут переименовать
            if not db.gget(guild, f"auto:role:{KEY}"):
                db.gset(guild, f"auto:role:{KEY}", 1)
            return role
        setup = self.bot.get_cog("ServerSetup")
        if db.gget(guild, f"auto:role:{KEY}") or layout.role_off(db, guild, KEY) or layout.bind_only(db, guild) \
                or not db.gget(guild, "role:leader") or (setup and guild.id in setup.building) or not self.may(guild, "create"):
            return None
        try:
            # без цвета и прав, упоминать может каждый — как у остальных ролей-уведомлений; встаёт в самый низ списка, к ним же
            role = await guild.create_role(name=NAME, permissions=discord.Permissions.none(), mentionable=True,
                                           reason="Оповещения о контрактах компании")
        except livepanel.NET as e:
            self.rest(guild, "create")
            why = "на сервере предел ролей" if getattr(e, "code", 0) == 30005 else \
                "нет права «Управлять ролями»" if isinstance(e, discord.Forbidden) else "Discord ответил ошибкой"
            await self.problem(guild, "create", f"роль «{NAME}» создать не вышло: {why}. Поправьте, и я создам её сам.")
            return None
        layout.bind_role(db, guild, KEY, role.id, own=False)
        db.gset(guild, f"auto:role:{KEY}", 1)
        self.solved(guild, "create")
        log.info("«%s»: создана роль %s", guild.name, NAME)
        await self.bot.log(guild, f"📋 Создал роль {role.mention} и раздаю её семье: по ней зову в общий чат, когда контракт снова "
                                  "можно брать. Не нужна — каждый снимает её кнопкой в канале уведомлений.")
        livepanel.touch(self.bot, guild, "selfroles", delay=2)  # на панели уведомлений появится её кнопка
        return role

    def plan(self, guild, role):
        """Сверить, кто носит роль → (кому выдать, у кого снять)."""
        db, family = self.bot.db, {m.id: m for m in self.bot.family_members(guild)}
        if not family:
            return [], []  # семью не видно (роли как раз перенастраивают) — ничего не снимаем
        seen = {r["user_id"]: r["role_id"] for r in db.all("SELECT user_id, role_id FROM company_role WHERE guild_id=?", guild.id)}
        give, take = [], []
        with db.tx():
            for uid, m in family.items():
                old = seen.get(uid)
                if role in m.roles:
                    if old != role.id:
                        self.remember(guild, uid, role.id)
                elif old == role.id:
                    self.remember(guild, uid, 0)  # была и нет: снял сам — больше не выдаём
                elif old != 0:
                    give.append(m)  # новый в семье — или у семьи теперь другая роль
            for uid in set(seen) - set(family):
                m = guild.get_member(uid)
                if m is not None and role in m.roles:
                    take.append(m)
                elif seen[uid]:  # ушёл вместе с ролью: вернётся — получит снова. Кто снял её сам — помним
                    self.forget(guild, uid)
        return give, take

    def remember(self, guild, uid, rid):
        self.bot.db.q("INSERT OR REPLACE INTO company_role(guild_id, user_id, role_id) VALUES(?,?,?)", guild.id, uid, rid)

    def forget(self, guild, uid):
        self.bot.db.q("DELETE FROM company_role WHERE guild_id=? AND user_id=?", guild.id, uid)

    async def hand_out(self, guild, role):
        """Выдать и снять роль по одному, с паузами. Прервали — следующий проход продолжит с того же места (company_role)."""
        done = 0
        try:
            if not self.bot.auto_role(guild, role):
                raise RoleError(f"роль «{role.name}» даёт власть над сервером или семьёй — сам я такую не раздаю. Привяжите обычную")
            self.bot.role_check(guild, [role])
            give, take = self.plan(guild, role)
            for uid, add in [(m.id, True) for m in give] + [(m.id, False) for m in take]:
                m = guild.get_member(uid)
                if self.closed or not self.on(guild) or guild.get_role(role.id) is None:
                    return
                if m is None or self.bot.in_family(m) is not add or (role in m.roles) is add:
                    continue  # пока раздавали, всё поменялось — разберёт следующий проход
                try:
                    if add:
                        await m.add_roles(role, reason="Оповещения о контрактах компании")
                        self.remember(guild, uid, role.id)
                    else:
                        await m.remove_roles(role, reason="Больше не в семье")
                        self.forget(guild, uid)
                except discord.NotFound:
                    continue  # ушёл с сервера
                done += 1
                await asyncio.sleep(PAUSE)
            self.solved(guild, "give")
        except (RoleError, *livepanel.NET) as e:
            self.rest(guild, "give")
            if isinstance(e, (RoleError, discord.Forbidden)):
                await self.problem(guild, "give", f"роль «{role.name}» не выдать: {role_why(e)}.")
            else:  # сбой связи: продолжим сами, руководству делать нечего
                log.warning("Роль контрактов «%s»: %s", guild.name, str(e)[:150])
        finally:
            self.giving.discard(guild.id)
            if done:
                log.info("«%s»: роль контрактов — изменений %s", guild.name, done)
                livepanel.touch(self.bot, guild, "selfroles", delay=5)

    # ---------- сообщение ----------
    async def announce(self, guild, role):
        db, at = self.bot.db, now()
        due = follow(db, guild.id, at)
        if not due:
            self.since.pop(guild.id, None)
            return
        first = self.since.setdefault(guild.id, at)
        if db.one("SELECT 1 FROM company_wait WHERE guild_id=? AND ready>? AND ready<=?", guild.id, at, first + TOGETHER):
            return  # вот-вот освободится ещё один — скажем вместе
        if 0 <= at - int(db.gget(guild, "company:call_ts") or 0) < GAP or not self.may(guild, "send"):
            return
        chat = self.bot.ch(guild, "chat")
        if chat is None:
            return await self.problem(guild, "chat", "не знаю, какой канал — общий чат. Назначьте его: сайт → «Каналы».")
        can = chat.permissions_for(guild.me)
        if not (can.view_channel and can.send_messages):
            return await self.problem(guild, "chat", f"нет права писать в {chat.mention}. Дайте его боту в настройках канала.")
        if role and not (role.mentionable or can.mention_everyone):
            await self.problem(guild, "ping", f"не могу позвать {role.mention}: разрешите упоминать её всем в настройках роли. Пишу без звонка.")
        elif role:
            self.solved(guild, "ping")
        order = list(co.CONTRACTS)
        keys = {k for k, *_ in due}
        free = [k for k in co.opened(db, guild.id) if k not in keys and not co.ready_at(db, guild.id, k, at) and not co.work(db, guild.id, k, at)]
        text = call_text(sorted(keys, key=order.index), role, self.bot.ch(guild, "company"), free)
        try:
            msg = await chat.send(text, allowed_mentions=discord.AllowedMentions(everyone=False, users=False, roles=[role] if role else False))
        except livepanel.NET as e:
            self.rest(guild, "send", GAP)
            if isinstance(e, discord.Forbidden):
                await self.problem(guild, "chat", f"Discord не дал написать в {chat.mention}. Проверьте права бота в этом канале.")
            else:
                log.warning("Оповещение о контрактах «%s» не ушло: %s", guild.name, str(e)[:150])
            return
        self.since.pop(guild.id, None)
        old = str(db.gget(guild, "company:call_msg") or "").split(",")
        with db.tx():
            for key, num, ready in due:
                db.q("DELETE FROM company_wait WHERE guild_id=? AND contract=? AND done_id=? AND ready=?", guild.id, key, num, ready)
            db.gset(guild, "company:call_ts", at)
            db.gset(guild, "company:call_msg", ",".join([f"{chat.id}:{msg.id}", *filter(None, old)]))
        self.solved(guild, "chat")
        left = [x for x in old if x and not await self.erase(guild, x)]
        db.gset(guild, "company:call_msg", ",".join([f"{chat.id}:{msg.id}", *left[:5]]))

    async def erase(self, guild, where):
        """Убрать прошлое сообщение: в чате висит только последнее. → False — не вышло из-за сбоя, уберём в следующий раз."""
        cid, _, mid = where.partition(":")
        c = guild.get_channel(int(cid))
        if c is None:
            return True
        try:
            await c.get_partial_message(int(mid)).delete()
        except (discord.NotFound, discord.Forbidden):
            pass
        except livepanel.NET as e:
            log.info("Прошлое оповещение «%s» не удалено: %s", guild.name, str(e)[:120])
            return False
        return True


async def setup(bot):
    await bot.add_cog(CompanyCall(bot))
