# -*- coding: utf-8 -*-
"""Данные из игры по официальному API (core/gameapi): цены, рейтинг, ПСН и капты. Модуль «game», по умолчанию выключен —
включается сам, когда владелец сервера вводит СВОЙ ключ на сайте (вкладка «Игра», core/webgame.py).

Цикл (5 мин): точки — раз в 10 мин, рейтинг — раз в час, цены — раз в 12 ч; люди читают только базу.
Канал «🎮・события-игры» (досоздаётся сам): кто забрал точку, место семьи в рейтинге. Речь: game_price · game_market · game_rating · game_orgs · game_zones ·
game_changes · game_wars · game_arena; любой другой вопрос по этим данным — аналитик (core/analyst, таблицы game_*)."""
import asyncio
import io
import logging
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core import config, gameapi as ga, livepanel, plots
from core.botcore import guarded, safe_dm
from core.parse import parse_amount

log = logging.getLogger("family-bot.game")
EVERY = {"captures": 600, "multipurpose": 600, "arena": 900, "family-wars": 1800, "mansions": 1800, "rating:week": 3600, "rating:season": 3600, "rating:period": 3600,
         **{k: 12 * 3600 for k in ga.MARKET}}
RETRY = 15 * 60          # после ошибки — не раньше
# пометка «-» в начале: пробуем в обычный срок раздела, а не через RETRY
REFUSED = "-сюда этот ключ не пускают"
EMPTY = "-API ответил, но список пуст"
FIRST = ("captures", "rating:week", "vehicles")  # по одному из каждой части: если отказали все — плох сам ключ
BAD_MAX, BAD_WAIT = 3, 6 * 3600  # столько отказов ключа подряд → говорим владельцу и пробуем раз в 6 ч
PLACE_GAP = 6 * 3600     # о месте в рейтинге — не чаще
PERIOD_CHOICES = [app_commands.Choice(name=v, value=k) for k, v in ga.PERIODS.items()]
VIEW_CHOICES = [app_commands.Choice(name=v[:1].upper() + v[1:], value=k) for k, v in ga.VIEWS.items()]
KIND_CHOICES = [app_commands.Choice(name=v[3], value=k) for k, v in ga.MARKET.items()]



def amount(v):
    """Граница цены из речи: 500000, «500к», «1.5кк» → число или None."""
    if v in (None, ""):
        return None
    try:
        return int(v) if isinstance(v, (int, float)) else parse_amount(str(v))
    except (TypeError, ValueError):
        return None


class Game(commands.Cog):
    group = app_commands.Group(name="игра", description="Данные из игры: цены, рейтинг семей, ПСН и капты", guild_only=True)

    def __init__(self, bot):
        self.bot = bot
        self.busy, self.fresh, self.empty = set(), set(), set()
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
                hub = self.bot.get_cog("Hub")
                if hub and g.id not in self.fresh:  # после обновления бота — новые кнопки на уже стоящей панели канала
                    self.fresh.add(g.id)
                    self.bot.spawn(hub.refresh_channel(g, "game"), name="game-panel")

    @loop.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()

    def due(self, g):
        t, have = int(time.time()), {r["what"]: r for r in self.bot.db.all("SELECT * FROM game_sync WHERE guild_id=?", g.id)}
        out = []
        for what, gap in EVERY.items():
            part = ("prices" if what in ga.MARKET else "rating" if what.startswith("rating") else
                    "arena" if what == "arena" else "zones")
            if not self.bot.feature(g, f"game:{part}"):
                continue
            r = have.get(what)
            if r is None or (t - r["try_ts"] >= (RETRY if r["err"] and r["err"][0] != "-" else gap - 60)):
                out.append(what)
        # закрытые разделы — в конец: сначала те, что скорее ответят
        return sorted(out, key=lambda w: (have[w]["err"] == REFUSED if w in have else False, w not in FIRST))

    def mark(self, g, what, err):
        """Записать попытку. Прошлые данные раздела (ok_ts) при ошибке остаются."""
        t = int(time.time())
        self.bot.db.q("INSERT INTO game_sync(guild_id, what, ok_ts, try_ts, err) VALUES(?,?,?,?,?) ON CONFLICT(guild_id, what) "
                      "DO UPDATE SET ok_ts=CASE WHEN excluded.err IS NULL THEN excluded.ok_ts ELSE ok_ts END, "
                      "try_ts=excluded.try_ts, err=excluded.err", g.id, what, 0 if err else t, t, err)

    def alive(self, g, but):
        """Раздел, который в прошлый раз с этим ключом отвечал, — на нём проверяем, жив ли ключ."""
        r = self.bot.db.one("SELECT what FROM game_sync WHERE guild_id=? AND err IS NULL AND ok_ts>0 AND what<>? ORDER BY ok_ts DESC "
                            "LIMIT 1", g.id, but)
        return r["what"] if r and r["what"] in EVERY else None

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
            todo, answered, probing = self.due(g), False, False
            while todo:
                what = todo.pop(0)
                if db.gget(g.id, ga.KEY) != raw or db.gget(g.id, "game:sid") != sid or not self.on(g):
                    return  # пока ждали очереди, ключ, сервер или модуль поменяли
                err = None
                try:
                    body = await self.fetch(key, sid, what)
                    if db.gget(g.id, ga.KEY) != raw or db.gget(g.id, "game:sid") != sid:
                        return
                    if not answered and int(db.gget(g.id, "game:bad") or 0):  # ключ снова принимают — проверим и закрытые разделы
                        db.q("UPDATE game_sync SET try_ts=0 WHERE guild_id=? AND err=?", g.id, REFUSED)
                    answered = True
                    db.gset(g.id, "game:bad", 0)
                    if not await self.apply(g, what, body) and what not in ga.OPTIONAL:
                        err = EMPTY
                        self.tell_empty(g, what, body)
                except ga.KeyRefused:  # разделы независимы: закрыт один — остальные грузим дальше
                    err = REFUSED
                except ga.ApiError as e:  # раздела у проекта может не быть — пометка «-»: пробуем в обычный срок, не через 15 мин
                    err = ("-" if isinstance(e, ga.NotFound) else "") + str(e)
                    log.info("Игра «%s», %s: %s", g.name, what, err)
                probe = self.alive(g, what) if err == REFUSED and not answered and not probing else None
                self.mark(g, what, err)
                if err == REFUSED and not answered and (probing or what not in ga.OPTIONAL):
                    if not probe:  # не пускают нигде — дело в ключе, остальное не дёргаем
                        return await self.refused(g)
                    probing = True  # этот раздел недавно отвечал: ответит и сейчас — ключ жив
                    todo = [probe, *(w for w in todo if w != probe)]
                if not err and what not in ga.MARKET:  # рейтинг и точки — на живой панели канала
                    livepanel.touch(self.bot, g, "ch_game")
            if answered:
                await self.tell_shut(g)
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
        """Записать ответ раздела. → сколько записей в нём нашлось (0 — API ответил, но данных нет)."""
        db = self.bot.db
        if what in ga.MARKET:
            return ga.save_market(db, g.id, what, body)
        if what.startswith("rating:"):
            n = ga.save_rating(db, g.id, what.split(":")[1], body)
            if what == "rating:week":
                await self.place(g)
            return n
        if what == "arena":
            return ga.save_arena(db, g.id, body)
        if what == "family-wars":
            return ga.save_wars(db, g.id, body)
        changes = ga.save_zones(db, g.id, what, body)
        if changes:
            await self.tell_zones(g, what, changes)
        return len(body.get(ga.ZONES[what][0]) or [])

    def tell_empty(self, g, what, body):
        """Что именно прислал API, когда данных не нашлось, — в журнал, один раз за запуск."""
        if (g.id, what) not in self.empty:
            self.empty.add((g.id, what))
            log.warning("Игра «%s», %s: данных в ответе нет. Поля ответа: %s", g.name, what,
                        ", ".join(f"{k}[{len(v)}]" if isinstance(v, (list, dict)) else str(k) for k, v in list(body.items())[:10]) or "—")

    async def tell_shut(self, g):
        """Ключ работает, но в какие-то разделы не пускает: владельцу — один раз о каждом."""
        db = self.bot.db
        shut = {r["what"] for r in db.all("SELECT what FROM game_sync WHERE guild_id=? AND err=?", g.id, REFUSED)} - ga.OPTIONAL
        told = {x for x in str(db.gget(g.id, "game:shut") or "").split(",") if x}
        if shut != told:
            db.gset(g.id, "game:shut", ",".join(sorted(shut)))
        if shut - told and g.owner:
            names = ", ".join(sorted(ga.title(w) for w in shut - told))
            await safe_dm(g.owner, f"🎮 Сервер «{g.name}»: ключ API игры работает, но в эти разделы его не пускают: {names}. Остальное "
                                   f"обновляется. Доступ к разделам выдаёт администрация проекта ({ga.CABINET}); откроют — подхвачу сам.")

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
        titles = {r["zone"]: r["title"] for r in db.all("SELECT zone, title FROM game_zones WHERE guild_id=? AND kind=?", g.id, kind)}
        lines = ga.change_lines(kind, changes, ga.our(db, g.id), db.gget(g.id, "game:zones") == "ours", titles)
        await self.post(g, {"captures": "⚔️ Капты", "mansions": "🏛 Особняки"}.get(kind, "🏢 ПСН"), lines)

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
        """Справка для речи и команд → (текст, [картинки и файлы])."""
        text, pic = self.facts(g, t, a)
        return text, self.files(**pic)

    async def answer_later(self, g, t, a):
        """То же, но таблицу и график рисуем в потоке: бот в это время отвечает остальным."""
        text, pic = self.facts(g, t, a)
        return text, await asyncio.to_thread(self.files, **pic) if any(pic.values()) else []

    def facts(self, g, t, a):
        """→ (текст, данные для картинок: table · chart)."""
        why = self.off(g)
        if why:
            return why, {}
        db, part = self.bot.db, {"game_price": "prices", "game_market": "prices", "game_rating": "rating", "game_orgs": "rating",
                                 "game_arena": "arena"}.get(t, "zones")
        if not self.bot.feature(g, f"game:{part}"):
            return "Этот раздел данных из игры выключен (сайт → «Модули»).", {}
        if t == "game_price":
            q = str(a.get("query") or "").strip()[:80]
            if not q:
                return "Цену чего посмотреть?", {}
            text, chart = ga.price_text(db, g.id, q, a.get("kind"))
            return text, {"chart": chart}
        name = str(a.get("name") or "").strip()[:80] or None
        try:
            days = int(a.get("days") or 7)
        except (TypeError, ValueError):
            days = 7
        if t == "game_market":
            text, table = ga.market_text(db, g.id, str(a.get("view") or "top"), a.get("kind"), amount(a.get("min")), amount(a.get("max")))
            return text, {"table": table}
        if t == "game_orgs":
            if name:
                text, chart = ga.org_text(db, g.id, name)
                return text, {"chart": chart}
            text, table = ga.orgs_text(db, g.id)
            return text, {"table": table}
        if t == "game_arena":
            text, table = ga.arena_text(db, g.id, days)
            return text, {"table": table}
        if t == "game_wars":
            return ga.wars_text(db, g.id, days, name), {}
        if t == "game_changes":
            return ga.changes_text(db, g.id, days, a.get("kind"), name), {}
        if t == "game_rating":
            return ga.rating_text(db, g.id, str(a.get("period") or "week"), 20), {}
        return ga.zones_text(db, g.id, a.get("kind")), {}

    @staticmethod
    def files(table=None, chart=None):
        """Таблица картинкой (длинная — ещё и файлом) и график. Не нарисовалось — ответ уйдёт словами."""
        try:
            res = {"table": table if table and len(table[1]) > 5 else None, "chart": ("line", *chart) if chart else None}
            return [discord.File(io.BytesIO(b), n) for n, b in plots.files(res)]
        except Exception:  # noqa: BLE001
            log.exception("Игра: картинка не нарисована")
            return []

    async def reply(self, inter, t, a):
        if not self.bot.has(inter.user, config.FAMILY_PLUS):
            return await inter.response.send_message("⛔ Только для семьи.", ephemeral=True)
        await inter.response.defer(ephemeral=True)
        text, pic = await self.answer_later(inter.guild, t, a)
        await inter.followup.send(text[:1990], ephemeral=True, **({"files": pic} if pic else {}))

    @group.command(name="цена", description="Почём это продают на маркетплейсе: средняя, от и до, динамика")
    @app_commands.describe(что="Название, как в игре: Sultan, чёрная куртка…", вид="Где искать")
    @app_commands.choices(вид=KIND_CHOICES)
    async def price_cmd(self, inter: discord.Interaction, что: app_commands.Range[str, 2, 80], вид: str = None):
        await self.reply(inter, "game_price", {"query": что, "kind": вид})

    @group.command(name="рейтинг", description="Рейтинг организаций и место нашей семьи")
    @app_commands.choices(период=PERIOD_CHOICES)
    async def rating_cmd(self, inter: discord.Interaction, период: str = "week"):
        await self.reply(inter, "game_rating", {"period": период})

    @group.command(name="маркет", description="Весь маркетплейс: что продают, дорогое, дешёвое, что подорожало, обороты")
    @app_commands.describe(показать="Что показать", вид="Раздел", от="Цена от: 100к", до="Цена до: 1.5кк")
    @app_commands.choices(показать=VIEW_CHOICES, вид=KIND_CHOICES)
    async def market_cmd(self, inter: discord.Interaction, показать: str = "top", вид: str = None, от: str = None, до: str = None):
        await self.reply(inter, "game_market", {"view": показать, "kind": вид, "min": от, "max": до})

    @group.command(name="организации", description="Все организации сервера или карточка одной")
    @app_commands.describe(название="Пусто — весь список")
    async def orgs_cmd(self, inter: discord.Interaction, название: str = None):
        await self.reply(inter, "game_orgs", {"name": название})

    @group.command(name="арена", description="Матчи арены: режимы, банки, кто чаще создаёт")
    @app_commands.describe(дней="За сколько дней")
    async def arena_cmd(self, inter: discord.Interaction, дней: app_commands.Range[int, 1, 90] = 7):
        await self.reply(inter, "game_arena", {"days": дней})

    @group.command(name="история", description="Кто какие точки забирал и терял")
    @app_commands.describe(дней="За сколько дней", организация="Только про одну семью")
    async def changes_cmd(self, inter: discord.Interaction, дней: app_commands.Range[int, 1, 180] = 7, организация: str = None):
        await self.reply(inter, "game_changes", {"days": дней, "name": организация})

    @group.command(name="точки", description="Кто держит ПСН и зоны каптов")
    async def zones_cmd(self, inter: discord.Interaction):
        await self.reply(inter, "game_zones", {})


async def setup(bot):
    await bot.add_cog(Game(bot))
