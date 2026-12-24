# -*- coding: utf-8 -*-
"""Сайт: слежка за онлайном — `/admin/watch`, ТОЛЬКО владелец бота (`owner_ids`), и каждый видит лишь СВОЙ список
(watcher = вошедший). То же, что `/бот онлайн` (cogs/onlinewatch.py, данные — core/presence.py): список людей со
статусом, добавить, отчёт по человеку (дни, часы, устройства, игры, войс/сообщения, последние смены статуса), что
присылать в ЛС, убрать. Добавить можно только тех, кто на серверах семей, где вошедший есть сам."""
import datetime as dt
import hmac
import time
import urllib.parse

from aiohttp import web

from core import presence as pr
from core.parse import as_id
from core.webpub import esc
from core.webform import form as read_form

CSS = """.wl td{vertical-align:middle;word-break:normal;overflow-wrap:normal}.wl td:first-child{min-width:84px}.hrs{display:grid;grid-template-columns:repeat(24,1fr);gap:2px}
.hrs div{height:26px;border-radius:3px;background:var(--gold);}.hrs div.z{background:var(--panel2)}
.hrx{display:grid;grid-template-columns:repeat(24,1fr);font-size:10px;color:var(--muted);text-align:center}
.kinds{display:flex;flex-wrap:wrap;gap:8px 16px}.kinds label{display:flex;gap:6px;align-items:center}"""
PERIODS = (1, 7, 30, 90)


class WatchPages:
    """Подмешивается в cogs.web.Web."""

    def watch_cog(self):
        return self.bot.get_cog("OnlineWatch")

    def watch_back(self, msg="", err=False, uid=None, days=None):
        q = {}
        if uid:
            q["u"] = uid
        if days:
            q["d"] = days
        if msg:
            q["err" if err else "saved"] = msg
        raise web.HTTPFound("/admin/watch" + ("?" + urllib.parse.urlencode(q) if q else ""))

    def watch_people(self, watcher):
        """Кого можно добавить: участники серверов семей, где следящий есть сам. {uid: (имя, сервер)}."""
        out = {}
        for g in self.bot.home_guilds:
            if not g.get_member(watcher):
                continue
            for m in g.members:
                if not m.bot and m.id != watcher and m.id not in out:
                    out[m.id] = (m.display_name, g.name)
        return out

    async def h_watch(self, request):
        from cogs.web import csrf_of, page
        sess = self.need(request)
        me = sess["u"]
        if me not in self.owner_ids():
            raise web.HTTPFound("/")
        cog = self.watch_cog()
        if not cog:
            return self.html(page("Слежка", "<h1>👁 Слежка</h1><p>Модуль слежки не загружен.</p>", sess,
                                  self.bot_name(), self.invite()))
        db, q = self.bot.db, request.query
        csrf = f'<input type="hidden" name="csrf" value="{csrf_of(sess)}">'
        flash = ""
        if q.get("saved"):
            flash = f'<div class="flash">✅ {esc(q["saved"])}</div>'
        elif q.get("err"):
            flash = f'<div class="flash err">❌ {esc(q["err"])}</div>'
        warn = ("" if self.bot.presences_on else '<div class="flash err">⚠️ У бота выключен Presence Intent — статусы не '
                'видны. Developer Portal → Bot → Presence Intent.</div>')
        rows = pr.targets(db, me)
        uid = as_id(q.get("u"))
        if uid and uid in {r["user_id"] for r in rows}:
            try:
                days = max(1, min(90, int(q.get("d", 7))))
            except ValueError:
                days = 7
            body = self.watch_person(cog, me, uid, days, csrf, next(r for r in rows if r["user_id"] == uid))
        else:
            body = self.watch_list(cog, me, rows, csrf)
        body = (f'<style>{CSS}</style><h1>👁 Слежка за онлайном</h1><p class="muted">Видишь только ты — владелец бота. '
                f'То же, что <code>/бот онлайн</code> в Discord.</p>{flash}{warn}{body}')
        return self.html(page("Слежка", body, sess, self.bot_name(), self.invite()))

    def watch_list(self, cog, me, rows, csrf):
        now = int(time.time())
        trs = []
        for r in rows:
            u = r["user_id"]
            st = cog.state(u)
            if st[0] in pr.ON:
                extra = " · ".join(x for x in (pr.DEVICE.get(st[1], ""), f"🎮 {st[2]}" if st[2] else "") if x)
            else:
                seen = pr.report(self.bot.db, u, now - 90 * 86400, now)["last_on"]
                extra = f"был {pr.when(seen, now)}" if seen else "ещё не видел в сети"
            week = pr.report(self.bot.db, u, now - 7 * 86400, now)["online"]
            marks = "".join(pr.KINDS[k][0] for k in pr.events_of(r)) or '<span class="muted">—</span>'
            trs.append(f'<tr><td><a href="/admin/watch?u={u}"><b>{esc(cog.name(u))}</b></a></td>'
                       f'<td>{esc(pr.STATUS.get(st[0], st[0]))}<div class="muted small">{esc(extra)}</div></td>'
                       f'<td class="kind">{pr.dur(week)}</td><td>{marks}</td></tr>')
        table = (f'<div class="card"><table class="wl"><tr><th>Кто</th><th>Сейчас</th><th>7 дн.</th>'
                 f'<th>ЛС</th></tr>{"".join(trs)}</table></div>' if trs else
                 '<div class="card muted">Пока ни за кем не следишь — добавь людей ниже.</div>')
        have = {r["user_id"] for r in rows}
        people = sorted(((u, n, g) for u, (n, g) in self.watch_people(me).items() if u not in have),
                        key=lambda x: x[1].lower())
        opts = "".join(f'<option value="{u}">{esc(n)} · {esc(g)}</option>' for u, n, g in people)
        add = (f'<div class="card" style="margin-top:16px"><h2>➕ Добавить</h2><form method="post" '
               f'action="/admin/watch/add" class="filters">{csrf}<div><select name="u" required><option value="">'
               f'Выбери человека…</option>{opts}</select></div><button class="btn" type="submit">Следить</button>'
               f'</form><p class="muted small">Только люди с серверов семей, где ты есть сам. Не больше 25 человек. '
               f'История копится с момента добавления, хранится 90 дней.</p></div>'
               if len(rows) < 25 else '<div class="card muted">Список полон — 25 человек.</div>')
        return table + add + '<a class="btn ghost" href="/admin" style="margin-top:16px">↩️ В раздел «Бот»</a>'

    def watch_person(self, cog, me, uid, days, csrf, row):
        db, now = self.bot.db, int(time.time())
        frm = now - days * 86400
        rep = pr.report(db, uid, frm, now)
        st = cog.state(uid)
        voice, msgs = cog.activity(uid, frm, now)
        cur = pr.STATUS.get(st[0], st[0])
        if st[0] in pr.ON:
            cur += "".join(x for x in (f" · {pr.DEVICE.get(st[1], '')}" if st[1] else "",
                                       f" · 🎮 {st[2]}" if st[2] else ""))
        else:
            cur += f" · был {pr.when(rep['last_on'], now)}" if rep["last_on"] else ""
        tabs = "".join(f'<a class="btn {"" if d == days else "ghost "}sm" href="/admin/watch?u={uid}&d={d}">{d} дн.</a>'
                       for d in PERIODS)
        cards = [("В сети", pr.dur(rep["online"])), ("Заходов", rep["sessions"]),
                 ("В среднем в день", pr.dur(rep["online"] / max(1, days))), ("Дольше всего подряд", pr.dur(rep["longest"])),
                 ("Войс семьи", pr.dur(voice)), ("Сообщений", msgs)]
        stt = "".join(f'<div class="card"><div class="muted small">{esc(k)}</div><div class="stat{" s" if len(str(v)) > 9 else ""}">'
                      f'{esc(v)}</div></div>' for k, v in cards)
        dl = list(rep["days"].items())[-60:]
        mx = max((v for _, v in dl), default=0) or 1
        bars = "".join(f'<div class="{"" if v else "z"}" style="height:{max(2, int(100 * v / mx))}%" '
                       f'title="{dt.date.fromisoformat(k):%d.%m}: {pr.dur(v)}"></div>' for k, v in dl)
        hm = max(rep["hours"]) or 1
        hrs = "".join(f'<div class="{"" if v else "z"}" style="opacity:{0.25 + 0.75 * v / hm if v else 1:.2f}" '
                      f'title="{h:02d}:00–{h + 1:02d}:00 · {pr.dur(v)}"></div>' for h, v in enumerate(rep["hours"]))
        hx = "".join(f"<span>{h if h % 3 == 0 else ''}</span>" for h in range(24))
        dev = ", ".join(f"{pr.DEVICE.get(k, k)} — {pr.dur(v)}" for k, v in sorted(rep["devices"].items(), key=lambda x: -x[1])) or "—"
        games = ", ".join(f"{esc(k)} — {pr.dur(v)}" for k, v in sorted(rep["games"].items(), key=lambda x: -x[1])[:8]) or "—"
        unk = (f'<p class="muted small">❔ {pr.dur(rep["unknown"])} бот был выключен — это время не считано.</p>'
               if rep["unknown"] else "")
        log = db.all("SELECT * FROM presence_log WHERE user_id=? ORDER BY ts DESC, id DESC LIMIT 40", uid)
        lr = "".join(f'<tr><td class="kind">{dt.datetime.fromtimestamp(r["ts"], pr.MSK):%d.%m %H:%M}</td><td>'
                     f'{esc(pr.STATUS.get(r["status"], r["status"]))}</td><td class="muted small">'
                     f'{esc(pr.DEVICE.get(r["device"] or "", ""))}{" · 🎮 " + esc(r["game"]) if r["game"] else ""}</td></tr>'
                     for r in log) or '<tr><td colspan=3 class="muted">Пока пусто</td></tr>'
        kinds = set(pr.events_of(row))
        checks = "".join(f'<label><input type="checkbox" name="k" value="{k}"{" checked" if k in kinds else ""}> '
                         f'{em} {esc(label)}</label>' for k, (em, label) in pr.KINDS.items())
        return (f'<h2 class="section">{esc(cog.name(uid))}</h2><p>Сейчас: <b>{esc(cur)}</b></p>'
                f'<div class="btns">{tabs}</div><div class="stats" style="margin-top:12px">{stt}</div>{unk}'
                f'<div class="card" style="margin-top:16px"><h2>В сети по дням</h2><div class="bars">{bars}</div>'
                f'<div class="barx"><span>{dl[0][0] if dl else ""}</span><span>{dl[-1][0] if dl else ""}</span></div></div>'
                f'<div class="card" style="margin-top:16px"><h2>Когда обычно в сети (МСК)</h2><div class="hrs">{hrs}</div>'
                f'<div class="hrx">{hx}</div><p class="muted small">Чаще всего: {esc(pr.peak_hours(rep["hours"]))}</p>'
                f'<p>С чего: {esc(dev)}</p><p>Игры: {games}</p></div>'
                f'<div class="card" style="margin-top:16px"><h2>🔔 Что присылать в ЛС</h2><form method="post" '
                f'action="/admin/watch/events">{csrf}<input type="hidden" name="u" value="{uid}"><input type="hidden" '
                f'name="d" value="{days}"><div class="kinds">{checks}</div><div class="save"><span class="muted small">'
                f'Пачкой раз в 20 с; только с серверов и каналов, которые видишь сам.</span><button class="btn" '
                f'type="submit">Сохранить</button></div></form></div>'
                f'<div class="card" style="margin-top:16px"><h2>Последние смены статуса</h2><table>{lr}</table></div>'
                f'<div class="btns" style="margin-top:16px"><a class="btn ghost" href="/admin/watch">↩️ Ко всем</a>'
                f'<form method="post" action="/admin/watch/remove" style="display:inline" onsubmit="return confirm('
                f'\'Перестать следить? История стирается.\')">{csrf}<input type="hidden" name="u" value="{uid}">'
                f'<button class="btn ghost" type="submit">🗑 Перестать следить</button></form></div>')

    async def h_watch_post(self, request):
        from cogs.web import csrf_of
        sess = self.need(request)
        me = sess["u"]
        if me not in self.owner_ids():
            raise web.HTTPFound("/")
        data = await read_form(request)
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            self.watch_back("Форма устарела — обнови страницу", err=True)
        cog, db = self.watch_cog(), self.bot.db
        act, u = request.match_info.get("act"), str(data.get("u", ""))
        if not cog or not as_id(u):
            self.watch_back("Не выбран человек", err=True)
        uid = int(u)
        mine = {r["user_id"] for r in pr.targets(db, me)}
        if act == "add":
            if uid not in self.watch_people(me):
                self.watch_back("Этого человека нет на серверах семей, где ты есть", err=True)
            if uid not in mine:
                if len(mine) >= 25:
                    self.watch_back("Не больше 25 человек", err=True)
                pr.add(db, me, uid)
                cog.refresh_ids()
                cog.track_now(uid)
            self.watch_back(f"Слежу за {cog.name(uid)}", uid=uid)
        if uid not in mine:
            self.watch_back("Ты за ним не следишь", err=True)
        if act == "events":
            pr.set_events(db, me, uid, data.getall("k", []))
            self.watch_back("Сохранено", uid=uid, days=data.get("d"))
        if act == "remove":
            pr.remove(db, me, uid)
            cog.refresh_ids()
            self.watch_back("Больше не слежу")
        self.watch_back("Неизвестное действие", err=True)
