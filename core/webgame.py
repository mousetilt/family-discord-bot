# -*- coding: utf-8 -*-
"""Сайт: вкладка «🎮 Игра» — ключ официального API игры и данные по нему (core/gameapi, cogs/game.py).

Ключ вводит и удаляет ТОЛЬКО владелец сервера, и работает он только для этой семьи (условия API запрещают делиться ключом).
Полный ключ не показываем никому. Подмешивается в Web."""
import asyncio
import hmac
import time
import urllib.parse

from aiohttp import web

from . import gameapi as ga, pricechat
from .family import set_module
from core.webform import form as read_form

PROBE_SEC = 10  # столько страница ждёт проверки ключа, дольше — проверяем в фоне

class GamePages:
    def game_servers(self, g):
        p = ga.project(self.bot.db, g.id)
        return list(self.__dict__.setdefault("_gsrv", {}).get(p[0]) or ga.SERVERS.get(p[0], [])) if p else []

    async def game_load(self, proj):
        self.__dict__.setdefault("_gsrv", {})[proj] = await ga.servers(proj)

    def t_game(self, g, sess):
        from cogs.web import csrf_of, esc
        db = self.bot.db
        ga.ensure(db)
        proj = ga.project(db, g.id)
        head = ('<div class="card"><h2>🎮 Данные из игры</h2><p class="muted">Цены маркетплейса, рейтинг организаций, ПСН и '
                'зоны каптов по официальному API игры. Спроси Швейцара: «почём Sultan?», «какое у нас место в рейтинге?», «кто '
                'держит ПСН?», «какие есть организации?», «что подорожало?», «кто чаще забирал капты?». О смене владельцев точек бот сам пишет в канал «События игры».</p></div>')
        if not proj:
            return head + ('<div class="card"><p class="muted">У проекта вашей семьи такого API нет. Проект задаётся во вкладке '
                           f'<a href="/g/{g.id}?tab=profile">«Профиль семьи»</a>.</p></div>')
        csrf = f'<input type="hidden" name="csrf" value="{csrf_of(sess)}">'
        has, srv, servers = bool(db.gget(g.id, ga.KEY)), db.gget(g.id, "game:server") or "", self.game_servers(g)
        if not servers:
            self.bot.spawn(self.game_load(proj[0]), name="game-servers")
        bad = int(db.gget(g.id, "game:bad") or 0) >= 3
        key = ga.key_of(db, g.id) if has else None
        state = ("ключ больше не принимают" if bad or not key else "подключён") if has else "не подключён"
        masked = f" · {esc(key[:4])}…{esc(key[-3:])}" if key else ""
        out = [head, f'<div class="card"><div class="mod-h"><h2>🔑 Ключ API</h2><span class="pill '
                     f'{"ok" if has and key and not bad else ""}">{state}{masked}</span></div>']
        if sess["u"] != g.owner_id:
            out.append('<p class="muted">Ключ вводит только владелец сервера: он личный, и условия API запрещают передавать его '
                       'другим.</p></div>')
        else:
            want = srv or next((i for i, n in servers if ga.norm(n) == ga.norm(self.bot.family(g)["server"])), "")
            opts = "".join(f'<option value="{esc(i)}"{" selected" if i == want else ""}>{esc(n)}</option>' for i, n in servers) \
                or '<option value="">Список загружается, обнови страницу</option>'
            out.append(
                f'<ol class="small"><li>Открой <a href="{ga.CABINET}" target="_blank" rel="noopener">личный кабинет → API</a> и войди '
                'в свой игровой аккаунт.</li><li>Нажми «Получить ключ» и прими условия. Полный ключ показывают один раз.</li><li>'
                'Вставь его сюда и выбери игровой сервер семьи.</li></ol><p class="muted small">Ключ работает только для этого '
                'сервера Discord и хранится зашифрованным. Не присылай его в чат и не показывай на скриншотах.</p>'
                f'<form method="post" action="/g/{g.id}/game/key">{csrf}<label class="f">Игровой сервер</label><select name="server">'
                f'{opts}</select><label class="f">Ключ</label><input type="password" name="key" autocomplete="off" maxlength="300" '
                f'placeholder="{"Новый ключ · пусто — оставить прежний" if has else "Вставь ключ"}"><div class="btns"><button '
                f'class="btn" type="submit">Проверить и сохранить</button></div></form>')
            if has:
                out.append(f'<form method="post" action="/g/{g.id}/game/del">{csrf}<button class="btn ghost sm" type="submit">🗑 Удалить '
                           'ключ и загруженные данные</button></form>')
            out.append("</div>")
        out.append(self.price_where(g, sess, csrf))
        if not has:
            return "".join(out)
        out += [self.game_settings(g, csrf), self.game_state(g), self.game_prices(g), self.game_tables(g)]
        out.append(f'<p class="muted small">Данные получены с <a href="https://{proj[1]}" target="_blank" rel="noopener">{proj[1]}</a></p>')
        return "".join(out)

    def price_where(self, g, sess, csrf):
        from cogs.web import esc
        only, chans = pricechat.on(self.bot.db, g.id), pricechat.channels(self.bot, g)
        names = ", ".join("#" + esc(c.name) for c in chans)
        out = ('<div class="card"><h2>💬 Где Швейцар говорит о ценах</h2><p class="muted small">Про маркетплейс и рынок семьи. В других '
               'каналах он одной строкой скажет, куда идти. В личке отвечает всегда.</p>')
        link = f'<a href="/g/{g.id}?tab=channels">«Каналы»</a>'
        out += (f'<p class="small">Каналы рынка: <b>{names}</b>. Поменять: вкладка {link}.</p>' if chans else
                f'<p class="small">⚠️ Каналы рынка не назначены, поэтому отвечает везде. Назначь «Рынок» во вкладке {link}.</p>')
        if sess["u"] != g.owner_id:
            return out + f'<p>Сейчас: <b>{"только в каналах рынка" if only else "везде"}</b>. Меняет владелец сервера.</p></div>'
        return out + (f'<form method="post" action="/g/{g.id}/game/where">{csrf}<select name="where"><option value="all">Везде, где спросят'
                      f'</option><option value="trade"{" selected" if only else ""}>Только в каналах рынка</option></select>'
                      '<div class="btns"><button class="btn" type="submit">💾 Сохранить</button></div></form></div>')

    async def game_where(self, g, data):
        want = data.get("where") == "trade"
        if want == pricechat.on(self.bot.db, g.id):
            return None, None
        if want and not pricechat.channels(self.bot, g):
            return None, "Сначала назначь каналы рынка во вкладке «Каналы»"
        self.bot.db.gset(g.id, pricechat.KEY, "trade") if want else self.bot.db.gdel(g.id, pricechat.KEY)
        return "о ценах Швейцар говорит " + ("только в каналах рынка" if want else "везде"), None

    def game_settings(self, g, csrf):
        from cogs.web import esc
        db = self.bot.db
        fams, cur, auto = ga.families(db, g.id), str(db.gget(g.id, "game:family") or ""), None
        if not cur:
            auto = ga.our(db, g.id)
        opts = f'<option value="">Найти по названию{": " + esc(fams.get(auto, "")) if auto else " (пока не нашёл)"}</option>'
        if cur and int(cur) not in fams:
            fams[int(cur)] = f"семья №{cur}"
        opts += "".join(f'<option value="{i}"{" selected" if str(i) == cur else ""}>{esc(n)}</option>'
                        for i, n in sorted(fams.items(), key=lambda x: str(x[1]).lower()))
        ours = db.gget(g.id, "game:zones") == "ours"
        return (f'<div class="card"><h2>⚙️ Настройки</h2><form method="post" action="/g/{g.id}/game/set">{csrf}<label class="f">Наша семья '
                f'в игре</label><select name="family">{opts}</select><label class="f">О каких точках писать в канал</label><select '
                f'name="zones"><option value="all">Обо всех переменах</option><option value="ours"{" selected" if ours else ""}>Только '
                f'о наших</option></select><div class="btns"><button class="btn" type="submit">💾 Сохранить</button></div></form>'
                f'<p class="muted small">Разделы включаются во вкладке <a href="/g/{g.id}?tab=modules">«Модули»</a>, канал — во вкладке '
                f'<a href="/g/{g.id}?tab=channels">«Каналы»</a>.</p></div>')

    def game_state(self, g):
        from cogs.web import esc
        names = {"captures": "Капты", "multipurpose": "ПСН", "rating:week": "Рейтинг за неделю", "rating:season": "Рейтинг за сезон",
                 "rating:period": "Рейтинг за период", "arena": "Арена", "family-wars": "Войны семей",
                 "mansions": "Особняки", **{k: f"Цены: {v[3]}" for k, v in ga.MARKET.items()}}
        rows = {r["what"]: r for r in self.bot.db.all("SELECT * FROM game_sync WHERE guild_id=?", g.id)}
        out = []
        for k, n in names.items():
            r = rows.get(k)
            if not r:
                s = "⏳ ждёт очереди"
            else:
                mins = int((time.time() - r["ok_ts"]) // 60) if r["ok_ts"] else None
                ago = None if mins is None else f"{mins} мин назад" if mins < 120 else f"{mins // 60} ч назад"
                s = (f"⚠️ {esc(r['err'].lstrip('-'))}" + (f" · последние данные {ago}" if ago else "")) if r["err"] else f"✅ {ago}"
            out.append(f"<tr><td>{esc(n)}</td><td>{s}</td></tr>")
        return ('<div class="card"><h2>🔄 Загрузка</h2><p class="muted small">Лимит API — 5 запросов в минуту, поэтому первая загрузка '
                f'занимает 3–4 минуты. Войны и особняки есть в документации, но игра может их не отдавать.</p><div style="overflow-x:auto"><table>{"".join(out)}</table></div></div>')

    def game_prices(self, g):
        from cogs.web import esc
        q = str((getattr(self, "q", None) or {}).get("item") or "")[:80]
        rows = ga.find(self.bot.db, g.id, q, limit=25) if q else []
        m = lambda n: esc(ga.money(self.bot.db, g.id, n)) if n else "—"  # noqa: E731
        body = "".join(f'<tr><td>{esc(r["name"])}</td><td>{esc(ga.MARKET[r["kind"]][3])}</td><td>{m(r["avg"])}</td><td>{m(r["low"])}</td>'
                       f'<td>{m(r["high"])}</td><td>{r["sold"]}</td></tr>' for r in rows)
        table = ('<div style="overflow-x:auto"><table><tr><th>Товар</th><th>Вид</th><th>Средняя</th><th>От</th><th>До</th><th>Продано</th></tr>'
                 f'{body}</table></div>') if rows else ('<p class="muted">Ничего не нашлось среди проданного за неделю.</p>' if q else "")
        return (f'<div class="card"><h2>💵 Цены за 7 дней</h2><form method="get" action="/g/{g.id}"><input type="hidden" name="tab" '
                f'value="game"><input type="text" name="item" value="{esc(q)}" maxlength="80" placeholder="Машина, предмет, одежда…">'
                f'<div class="btns"><button class="btn" type="submit">🔎 Найти</button></div></form>{table}</div>')

    def game_tables(self, g):
        from cogs.web import esc
        db, fid = self.bot.db, ga.our(self.bot.db, g.id)
        rate = db.all("SELECT * FROM game_rating WHERE guild_id=? AND period='week' ORDER BY place LIMIT 15", g.id)
        b = lambda i, s: f"<b>👉 {s}</b>" if i == fid else s  # noqa: E731
        r = "".join(f'<tr><td>{x["place"]}</td><td>{b(x["family_id"], esc(x["name"]))}</td><td>{x["influence"] if x["influence"] is not None else "—"}'
                    f'</td></tr>' for x in rate)
        def cell(v):
            return esc("—" if v is None else f"{v:,}".replace(",", " ") if isinstance(v, int) else v)

        def tab(head, data):
            h = "".join(f"<th>{esc(x)}</th>" for x in head)
            d = "".join("<tr>" + "".join(f"<td>{cell(v)}</td>" for v in row) + "</tr>" for row in data)
            return f'<div style="overflow:auto;max-height:420px"><table><tr>{h}</tr>{d}</table></div>'
        cols, rows = ga.orgs_table(db, g.id)
        more = f'<div class="card"><h2>🏛 Организации сервера: {len(rows)}</h2>{tab(cols, rows)}</div>' if rows else ""
        for title, (_, t) in (("🛒 Маркетплейс: обороты за 7 дней", ga.market_text(db, g.id, "total")),
                              ("🔥 Чаще всего продают", ga.market_text(db, g.id, "top", top=25)),
                              ("🥊 Арена: последние матчи", ga.arena_text(db, g.id, 7))):
            if t:
                more += f'<div class="card"><h2>{title}</h2>{tab(t[0], t[1][:40])}</div>'
        out = more + (f'<div class="card"><h2>🏆 Рейтинг за неделю</h2><div style="overflow-x:auto"><table><tr><th>Место</th><th>Семья</th><th>Влияние</th>'
               f'</tr>{r}</table></div></div>') if r else more
        for kind, (_, icon, title) in ga.ZONES.items():
            held = db.all("SELECT family_id, family, COUNT(*) n FROM game_zones WHERE guild_id=? AND kind=? AND family_id IS NOT NULL "
                          "GROUP BY family_id ORDER BY n DESC LIMIT 15", g.id, kind)
            if held:
                t = "".join(f'<tr><td>{b(x["family_id"], esc(x["family"]))}</td><td>{x["n"]}</td></tr>' for x in held)
                out += (f'<div class="card"><h2>{icon} {title}: кто держит</h2><div style="overflow-x:auto"><table><tr><th>Семья</th><th>Точек</th>'
                        f'</tr>{t}</table></div></div>')
        return out

    async def h_game(self, request):
        from cogs.web import csrf_of
        sess = self.need(request)
        g = self.guild_for(request, sess)
        what, data = request.match_info.get("what"), await read_form(request)

        def back(kind, text):
            return web.HTTPFound(f"/g/{g.id}?tab=game&{kind}=" + urllib.parse.quote(text))
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise back("err", "Форма устарела — обнови страницу")
        if what in ("key", "del") and sess["u"] != g.owner_id:
            raise back("err", "Ключ вводит и удаляет только владелец сервера")
        if what == "where" and sess["u"] != g.owner_id:
            raise back("err", "Где говорить о ценах, решает только владелец сервера")
        fn = {"key": self.game_key, "del": self.game_del, "set": self.game_set, "where": self.game_where}.get(what)
        if not fn:
            raise back("err", "Неизвестное действие")
        text, err = await fn(g, data)
        if err:
            raise back("err", err)
        if text:
            self.bot.spawn(self.announce(g, sess, [f"Игра: {text}"]), name="web-announce")
        raise back("saved", text or "Ничего не поменялось")

    async def game_key(self, g, data):
        """Проверить ключ живым запросом и сохранить → (строка журнала, ошибка). Самого ключа в текстах нет."""
        db, proj = self.bot.db, ga.project(self.bot.db, g.id)
        if not proj:
            return None, "У проекта вашей семьи такого API нет"
        raw, srv = str(data.get("key") or "").strip(), str(data.get("server") or "")
        if srv not in {i for i, _ in self.game_servers(g)}:
            return None, "Выбери игровой сервер"
        key = ga.clean_key(raw) if raw else ga.key_of(db, g.id)
        if not key:
            return None, "Это не похоже на ключ: скопируй его целиком, без пробелов" if raw else "Вставь ключ"
        # у ключа пять запросов в минуту, и пока идёт загрузка, проверка ждёт очереди — страница с ней не ждёт
        probe = asyncio.create_task(self.game_probe(key, srv))
        done, _ = await asyncio.wait({probe}, timeout=PROBE_SEC)
        if not done:
            self.bot.spawn(self.game_key_later(g, raw, key, srv, probe), name="game-key")
            return "проверяю ключ: сейчас с ним идёт загрузка данных. Итог напишу в канал бот-команд через минуту-две", None
        sid, err = probe.result()
        return (None, err) if err else self.game_keep(g, raw, key, srv, sid)

    @staticmethod
    async def game_probe(key, srv):
        try:
            return await ga.probe(key, srv), None
        except ga.ApiError as e:
            return None, f"Не сохранил: {e}"

    async def game_key_later(self, g, raw, key, srv, probe):
        sid, err = await probe
        text, err = (None, err) if err else self.game_keep(g, raw, key, srv, sid)
        await self.bot.log(g, f"🎮 Игра: {text or err}", "botcmd")

    def game_keep(self, g, raw, key, srv, sid):
        """Ключ проверен — сохранить и начать загрузку → (строка журнала, ошибка)."""
        db = self.bot.db
        if raw:
            from . import secret
            try:
                db.gset(g.id, ga.KEY, secret.encrypt(key))
            except RuntimeError:
                return None, "На хосте нет ключа шифрования — сохранить нельзя"
        if srv != db.gget(g.id, "game:server"):  # другой игровой сервер — прежние цены и точки не наши
            ga.wipe(db, g.id)
            for k in ("game:family", "game:place"):
                db.gdel(g.id, k)
        db.gset(g.id, "game:server", srv)
        db.gset(g.id, "game:sid", sid)
        db.gset(g.id, "game:bad", 0)
        db.q("UPDATE game_sync SET try_ts=0 WHERE guild_id=?", g.id)
        set_module(db, g.id, "game", True)
        self.bot.spawn(self.game_start(g), name="game-start")
        name = dict(self.game_servers(g)).get(srv, srv)
        return f"ключ API проверен и сохранён, сервер {name}", None

    async def game_start(self, g):
        from cogs.server_setup import ensure_new_channels
        await ensure_new_channels(self.bot, g)
        cog = self.bot.get_cog("Game")
        if cog:
            await cog.sync(g)

    async def game_del(self, g, data):
        db = self.bot.db
        if not db.gget(g.id, ga.KEY):
            return None, None
        ga.wipe(db, g.id)
        for k in (ga.KEY, "game:sid", "game:server", "game:family", "game:place", "game:bad", "game:bad_ts"):
            db.gdel(g.id, k)
        set_module(db, g.id, "game", False)
        return "ключ API и загруженные данные удалены", None

    async def game_set(self, g, data):
        db, out = self.bot.db, []
        fam, cur = str(data.get("family") or ""), str(db.gget(g.id, "game:family") or "")
        if fam != cur:
            if fam and (not fam.isdecimal() or int(fam) not in ga.families(db, g.id)):
                return None, "Такой семьи в данных игры нет"
            db.gset(g.id, "game:family", fam) if fam else db.gdel(g.id, "game:family")
            out.append("наша семья — " + (ga.families(db, g.id)[int(fam)] if fam else "по названию"))
        z = "ours" if data.get("zones") == "ours" else "all"
        if z != (db.gget(g.id, "game:zones") or "all"):
            db.gset(g.id, "game:zones", z)
            out.append("в канал — " + ("только о наших точках" if z == "ours" else "обо всех точках"))
        return "; ".join(out) or None, None
