# -*- coding: utf-8 -*-
"""Данные из игры по официальному API (core/gameapi): цены, рейтинг, ПСН и капты. Модуль «game», по умолчанию выключен —
включается сам, когда владелец сервера вводит СВОЙ ключ на сайте (вкладка «Игра», core/webgame.py).

Цикл (5 мин): точки — раз в 10 мин, рейтинг — раз в час, цены — раз в 12 ч; люди читают только базу.
Канал «🎮・события-игры» (досоздаётся сам): кто забрал точку, место семьи в рейтинге. Речь: game_price · game_rating · game_zones."""
import io
import logging
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core import config, gameapi as ga, plots
from core.botcore import guarded, safe_dm

log = logging.getLogger("family-bot.game")
EVERY = {"captures": 600, "multipurpose": 600, "rating:week": 3600, "rating:season": 3600, "rating:period": 3600,
         **{k: 12 * 3600 for k in ga.MARKET}}
RETRY = 15 * 60          # после ошибки — не раньше
BAD_MAX, BAD_WAIT = 3, 6 * 3600  # столько отказов ключа подряд → говорим владельцу и пробуем раз в 6 ч
PLACE_GAP = 6 * 3600     # о месте в рейтинге — не чаще
PERIOD_CHOICES = [app_commands.Choice(name=v, value=k) for k, v in ga.PERIODS.items()]
KIND_CHOICES = [app_commands.Choice(name=v[3], value=k) for k, v in ga.MARKET.items()]


class Game(commands.Cog):
    group = app_commands.Group(name="игра", description="Данные из игры: цены, рейтинг семей, ПСН и капты", guild_only=True)

    def __init__(self, bot):
        self.bot = bot
        self.busy = set()
        ga.ensure(bot.db)
        self.loop.start()

    def cog_unload(self):
        self.loop.cancel()

    def on(self, g):
        return self.bot.feature(g, "game") and ga.project(self.bot.db, g.id) is not None

    def ready(self, g):
        return self.on(g) and bool(self.bot.db.gget(g.id, ga.KEY)) and bool(self.bot.db.gget(g.id, "game:sid"))

    # ---------- сбор ----------
    @tasks.loop(minutes=5)
    @guarded
    async def loop(self):
        for g in list(self.bot.home_guilds):
            if self.ready(g) and g.id not in self.busy:
                self.bot.spawn(self.sync(g), name=f"game-{g.id}")

    @loop.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()

    def due(self, g):
        t, have = int(time.time()), {r["what"]: r for r in self.bot.db.all("SELECT * FROM game_sync WHERE guild_id=?", g.id)}
        out = []
        for what, gap in EVERY.items():
            part = "prices" if what in ga.MARKET else "rating" if what.startswith("rating") else "zones"
            if not self.bot.feature(g, f"game:{part}"):
                continue
            r = have.get(what)
            if r is None or (t - r["try_ts"] >= (RETRY if r["err"] and r["err"][0] != "-" else gap - 60)):
                out.append(what)
        return out

    def blocked(self, g):
        """Ключ не принимают уже несколько раз подряд — дёргаем API редко."""
        db = self.bot.db
        return (int(db.gget(g.id, "game:bad") or 0) >= BAD_MAX
                and time.time() - int(db.gget(g.id, "game:bad_ts") or 0) < BAD_WAIT)

    async def sync(self, g):
        """Загрузить всё, чему пришёл срок. Лимит API держит ga.gate, поэтому первый раз идёт 2–3 минуты."""
        db = self.bot.db
        if g.id in self.busy or self.blocked(g):
            return
        self.busy.add(g.id)
        try:
            raw, key, sid = db.gget(g.id, ga.KEY), ga.key_of(db, g.id), db.gget(g.id, "game:sid")
            if not key or not sid:
                return await self.refused(g) if raw else None  # сменился ключ шифрования хоста — введут заново
            for what in self.due(g):
                if db.gget(g.id, ga.KEY) != raw or db.gget(g.id, "game:sid") != sid or not self.on(g):
                    return  # пока ждали очереди, ключ, сервер или модуль поменяли
                err = None
                try:
                    body = await self.fetch(key, sid, what)
                    if db.gget(g.id, ga.KEY) != raw or db.gget(g.id, "game:sid") != sid:
                        return
                    await self.apply(g, what, body)
                    db.gset(g.id, "game:bad", 0)
                except ga.KeyRefused:
                    return await self.refused(g)
                except ga.ApiError as e:  # раздела у проекта может не быть — пометка «-»: пробуем в обычный срок, не через 15 мин
                    err = ("-" if isinstance(e, ga.NotFound) else "") + str(e)
                    log.info("Игра «%s», %s: %s", g.name, what, err)
                t = int(time.time())
                db.q("INSERT INTO game_sync(guild_id, what, ok_ts, try_ts, err) VALUES(?,?,?,?,?) ON CONFLICT(guild_id, what) "
                     "DO UPDATE SET ok_ts=CASE WHEN excluded.err IS NULL THEN excluded.ok_ts ELSE ok_ts END, "
                     "try_ts=excluded.try_ts, err=excluded.err", g.id, what, 0 if err else t, t, err)
        finally:
            self.busy.discard(g.id)

    @staticmethod
    async def fetch(key, sid, what):
        if what in ga.MARKET:
            return await ga.call(key, f"marketplace/{what}/{sid}")
        if what.startswith("rating:"):
            return await ga.call(key, f"rating-organizations/{sid}", period=what.split(":")[1])
        return await ga.call(key, f"{what}/{sid}")

    async def apply(self, g, what, body):
        db = self.bot.db
        if what in ga.MARKET:
            ga.save_market(db, g.id, what, body)
        elif what.startswith("rating:"):
            ga.save_rating(db, g.id, what.split(":")[1], body)
            if what == "rating:week":
                await self.place(g)
        else:
            changes = ga.save_zones(db, g.id, what, body)
            if changes:
                await self.tell_zones(g, what, changes)

    async def refused(self, g):
        db = self.bot.db
        n = int(db.gget(g.id, "game:bad") or 0) + 1
        db.gset(g.id, "game:bad", n)
        db.gset(g.id, "game:bad_ts", int(time.time()))
        if n == BAD_MAX and g.owner:
            await safe_dm(g.owner, f"🎮 Сервер «{g.name}»: ключ API игры больше не принимают. Данные из игры не обновляются. "
                                   f"Выпусти новый в личном кабинете ({ga.CABINET}) и вставь на сайте бота → «Игра».")

    # ---------- канал ----------
    async def post(self, g, title, lines, ts=None):
        c = self.bot.ch(g, "game")
        if not c or not lines:
            return
        while lines:
            part = []
            while lines and sum(len(x) + 1 for x in part) + len(lines[0]) < 3500:
                part.append(lines.pop(0))
            text = "\n".join(part) + "\n" + ga.source(self.bot.db, g.id, ts)
            try:
                await c.send(embed=self.bot.embed(title, text, config.COLOR, g), allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException as e:
                return log.warning("Игра «%s»: не отправил в канал — %s", g.name, str(e)[:120])

    async def tell_zones(self, g, kind, changes):
        db = self.bot.db
        lines = ga.change_lines(kind, changes, ga.our(db, g.id), db.gget(g.id, "game:zones") == "ours")
        await self.post(g, "⚔️ Капты" if kind == "captures" else "🏢 ПСН", lines)

    async def place(self, g):
        """Место семьи в недельном рейтинге поменялось — в канал, не чаще раза в 6 часов."""
        db, fid = self.bot.db, ga.our(self.bot.db, g.id)
        r = db.one("SELECT place FROM game_rating WHERE guild_id=? AND period='week' AND family_id=?", g.id, fid) if fid else None
        if not r:
            return
        seen = str(db.gget(g.id, "game:place") or "").split(":")  # семья:место:когда
        if len(seen) == 3 and seen[0] == str(fid):
            if int(seen[1]) == r["place"] or time.time() - int(seen[2]) < PLACE_GAP:
                return
            up = r["place"] < int(seen[1])
            await self.post(g, "🏆 Рейтинг организаций", [f"{'🔺 Поднялись' if up else '🔻 Опустились'}: были №{seen[1]}, теперь "
                                                         f"**№{r['place']}** за неделю."])
        db.gset(g.id, "game:place", f"{fid}:{r['place']}:{int(time.time())}")

    # ---------- ответы ----------
    def off(self, g):
        """Почему данных нет (или None)."""
        db = self.bot.db
        if ga.project(db, g.id) is None:
            return "У проекта вашей семьи нет открытого API — данных из игры не будет."
        if not db.gget(g.id, ga.KEY):
            return "🎮 Данные из игры не подключены. Владелец сервера может вставить свой ключ API на сайте → «Игра»."
        if not self.bot.feature(g, "game"):
            return "🎮 Данные из игры выключены (сайт → «Модули»)."
        return None

    def digest_line(self, g):
        if not self.ready(g) or not self.bot.feature(g, "game:rating"):
            return None
        s = ga.place_line(self.bot.db, g.id)
        return f"🏆 В рейтинге организаций: {s} (данные с majestic-rp.ru)" if s else None

    def answer(self, g, t, a):
        """Справка для речи и команд → (текст, файл-график или None)."""
        why = self.off(g)
        if why:
            return why, None
        db, part = self.bot.db, {"game_price": "prices", "game_rating": "rating"}.get(t, "zones")
        if not self.bot.feature(g, f"game:{part}"):
            return "Этот раздел данных из игры выключен (сайт → «Модули»).", None
        if t == "game_price":
            q = str(a.get("query") or "").strip()[:80]
            if not q:
                return "Цену чего посмотреть?", None
            text, chart = ga.price_text(db, g.id, q, a.get("kind"))
            pic = plots.chart("line", *chart) if chart else None
            return text, discord.File(io.BytesIO(pic), "price.png") if pic else None
        if t == "game_rating":
            return ga.rating_text(db, g.id, str(a.get("period") or "week")), None
        return ga.zones_text(db, g.id, a.get("kind")), None

    async def reply(self, inter, t, a):
        if not self.bot.has(inter.user, config.FAMILY_PLUS):
            return await inter.response.send_message("⛔ Только для семьи.", ephemeral=True)
        await inter.response.defer(ephemeral=True)
        text, pic = self.answer(inter.guild, t, a)
        await inter.followup.send(text[:1990], ephemeral=True, **({"file": pic} if pic else {}))

    @group.command(name="цена", description="Почём это продают на маркетплейсе: средняя, от и до, динамика")
    @app_commands.describe(что="Название, как в игре: Sultan, чёрная куртка…", вид="Где искать")
    @app_commands.choices(вид=KIND_CHOICES)
    async def price_cmd(self, inter: discord.Interaction, что: app_commands.Range[str, 2, 80], вид: str = None):
        await self.reply(inter, "game_price", {"query": что, "kind": вид})

    @group.command(name="рейтинг", description="Рейтинг организаций и место нашей семьи")
    @app_commands.choices(период=PERIOD_CHOICES)
    async def rating_cmd(self, inter: discord.Interaction, период: str = "week"):
        await self.reply(inter, "game_rating", {"period": период})

    @group.command(name="точки", description="Кто держит ПСН и зоны каптов")
    async def zones_cmd(self, inter: discord.Interaction):
        await self.reply(inter, "game_zones", {})


async def setup(bot):
    await bot.add_cog(Game(bot))
