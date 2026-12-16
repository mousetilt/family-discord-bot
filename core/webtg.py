# -*- coding: utf-8 -*-
"""Сайт: журнал онлайна Telegram — `/admin/tg`, ТОЛЬКО владелец бота, каждый видит лишь то, что прислала его
программа. Данные и приём — core/tgonline.py."""
import datetime as dt
import hmac
import time

import discord
from aiohttp import web

from core import presence as pr, tgonline as tg
from core.webpub import esc

PERIODS = ((1, "Сегодня"), (7, "7 дней"), (30, "30 дней"), (90, "90 дней"))
LIST_MAX = 400
CSS = """.tgr{display:grid;grid-template-columns:52px 1fr 96px;gap:10px;align-items:center;margin:5px 0;font-size:13px}
.tgl{position:relative;height:18px;border-radius:4px;background:var(--panel2);overflow:hidden}
.tgl i{position:absolute;top:0;bottom:0;min-width:2px;background:var(--gold)}
.tgl i.g{background:repeating-linear-gradient(45deg,var(--line) 0 4px,transparent 4px 8px);min-width:0}
.tgx{display:flex;justify-content:space-between;font-size:10px;color:var(--muted)}
.tgr b{text-align:right;font-weight:500;font-variant-numeric:tabular-nums}
.hrs{display:grid;grid-template-columns:repeat(24,1fr);gap:2px}.hrs div{height:26px;border-radius:3px;background:var(--gold)}
.hrs div.z{background:var(--panel2)}.hrx{display:grid;grid-template-columns:repeat(24,1fr);font-size:10px;
color:var(--muted);text-align:center}.tgd summary{cursor:pointer;padding:8px 0}.tgd td{font-variant-numeric:tabular-nums}
@media(max-width:600px){.tgr{grid-template-columns:42px 1fr 74px;gap:6px;font-size:12px}
.stats{grid-template-columns:1fr 1fr}}"""
WD = "пн вт ср чт пт сб вс".split()


def _d(k):
    d = dt.date.fromisoformat(k)
    return f"{d:%d.%m}", WD[d.weekday()]


class TgPages:
    """Подмешивается в cogs.web.Web."""

    async def api_tg(self, request, uid, body):
        from core.webapi import jerr, jok
        db = self.bot.db
        if request.method == "POST":
            err, fresh = tg.push(db, uid, body)
            if err:
                return jerr(err)
            if fresh and tg.state(db, uid)["notify"]:
                self.bot.spawn(self.tg_ping(uid), name="tg-ping")
        return jok(have=tg.have(db, uid), limit=tg.MAX_ROWS)

    async def tg_ping(self, uid):
        try:
            user = self.bot.get_user(uid) or await self.bot.fetch_user(uid)
            await user.send("✈️ Telegram: второй аккаунт зашёл в сеть.")
        except discord.HTTPException:  # ЛС закрыты — не страшно
            pass

    def tg_day_rows(self, rep):
        out = []
        for k, d in reversed(list(rep["days"].items())):
            if not d["bars"] and not d["gaps"] and (not rep["first"] or k < pr.day_of(rep["first"])):
                continue  # журнал ещё не вёлся
            a0 = dt.datetime.fromisoformat(k).replace(tzinfo=pr.MSK).timestamp()
            bars = "".join(f'<i class="g" style="left:{(a - a0) / 864:.2f}%;width:{(b - a) / 864:.2f}%" '
                           f'title="нет данных {tg.hm(a)}–{tg.hm(b)}"></i>' for a, b in d["gaps"])
            bars += "".join(f'<i style="left:{(a - a0) / 864:.2f}%;width:{(b - a) / 864:.2f}%" '
                            f'title="{tg.hm(a)}–{tg.hm(b)} · {tg.dur(b - a)}"></i>' for a, b in d["bars"])
            day, wd = _d(k)
            out.append(f'<div class="tgr"><span>{day} <span class="muted">{wd}</span></span><div class="tgl">{bars}</div>'
                       f'<b>{tg.dur(d["sec"])}</b></div>')
        return "".join(out)

    def tg_list(self, rep):
        groups, shown = {}, rep["sessions"][-LIST_MAX:]
        for s in reversed(shown):
            groups.setdefault(pr.day_of(s[0]), []).append(s)
        out = []
        for i, (k, items) in enumerate(groups.items()):
            rows = "".join(
                f'<tr><td>{dt.datetime.fromtimestamp(a, pr.MSK):%H:%M:%S}</td><td>'
                f'{"🟢 сейчас в сети" if live else f"{dt.datetime.fromtimestamp(b, pr.MSK):%H:%M:%S}"}</td>'
                f'<td>{tg.dur(b - a)}</td><td class="muted small">{esc(note)}</td></tr>' for a, b, live, note in items)
            day, wd = _d(k)
            out.append(f'<details class="tgd"{" open" if not i else ""}><summary><b>{day}</b> {wd} · заходов {len(items)} · '
                       f'{tg.dur(sum(b - a for a, b, *_ in items))}</summary><table><tr><th>Зашёл</th><th>Вышел</th>'
                       f'<th>Был</th><th></th></tr>{rows}</table></details>')
        if len(rep["sessions"]) > LIST_MAX:
            out.append(f'<p class="muted small">Показаны последние {LIST_MAX} из {len(rep["sessions"])}.</p>')
        return "".join(out) or '<p class="muted">За этот период заходов нет.</p>'

    async def h_tg(self, request):
        from cogs.web import csrf_of, page
        sess = self.need(request)
        me = sess["u"]
        if me not in self.owner_ids():
            raise web.HTTPFound("/")
        db = self.bot.db
        if request.method == "POST":
            data = await request.post()
            if hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
                tg.set_notify(db, me, data.get("notify") == "1")
            raise web.HTTPFound("/admin/tg")
        days = int(request.query["d"]) if request.query.get("d") in {str(d) for d, _ in PERIODS} else 1
        now = time.time()
        rep = tg.report(db, me, days, now)
        cur, sub = tg.now_line(db, me, rep, now)
        tabs = "".join(f'<a class="btn {"" if d == days else "ghost "}sm" href="/admin/tg?d={d}">{n}</a>'
                       for d, n in PERIODS)
        cards = [("В сети", tg.dur(rep["total"])), ("Заходов", rep["count"]), ("Дольше всего", tg.dur(rep["longest"]))]
        if days > 1:
            cards.append(("В среднем в день", tg.dur(rep["avg"])))
        stt = "".join(f'<div class="card"><div class="muted small">{k}</div><div class="stat'
                      f'{" s" if len(str(v)) > 9 else ""}">{v}</div></div>' for k, v in cards)
        hmx = max(rep["hours"]) or 1
        hrs = "".join(f'<div class="{"" if v else "z"}" style="opacity:{0.25 + 0.75 * v / hmx if v else 1:.2f}" '
                      f'title="{h:02d}:00–{h + 1:02d}:00 · {tg.dur(v)}"></div>' for h, v in enumerate(rep["hours"]))
        hx = "".join(f"<span>{h if h % 3 == 0 else ''}</span>" for h in range(24))
        gap = (f'<p class="muted small">Штриховка — программа на ПК не работала ({pr.dur(rep["gap"])}), за это время '
               f'данных нет.</p>' if rep["gap"] >= 60 else "")
        on = tg.state(db, me)["notify"]
        csrf = f'<input type="hidden" name="csrf" value="{csrf_of(sess)}">'
        body = (f'<style>{CSS}</style><h1>✈️ Журнал Telegram</h1><p class="muted">Видишь только ты. Время московское, '
                f'страница обновляется раз в минуту, пока не раскрываешь дни.</p>'
                f'<div class="card"><div class="stat s">{cur}</div><div class="muted">{esc(sub)}</div></div>'
                f'<div class="btns" style="margin-top:12px">{tabs}</div>'
                f'<div class="stats" style="margin-top:12px">{stt}</div>'
                f'<div class="card" style="margin-top:16px"><h2>Когда был в сети</h2>{self.tg_day_rows(rep)}'
                f'<div class="tgr"><span></span><div class="tgx"><span>0</span><span>6</span><span>12</span><span>18</span>'
                f'<span>24</span></div><span></span></div>{gap}</div>'
                f'<div class="card" style="margin-top:16px"><h2>По часам</h2><div class="hrs">{hrs}</div><div class="hrx">'
                f'{hx}</div><p class="muted small">Чаще всего: {esc(pr.peak_hours(rep["hours"]))}</p></div>'
                f'<div class="card" style="margin-top:16px"><h2>Все заходы</h2>{self.tg_list(rep)}</div>'
                f'<div class="btns" style="margin-top:16px"><form method="post" action="/admin/tg">{csrf}'
                f'<input type="hidden" name="notify" value="{0 if on else 1}"><button class="btn {"ghost" if on else ""}" '
                f'type="submit">{"🔕 Не писать в ЛС о заходах" if on else "🔔 Писать в ЛС, когда зашёл"}</button></form>'
                f'<a class="btn ghost" href="/admin">↩️ В раздел «Бот»</a></div>'
                f'<script>var held=false;document.querySelectorAll(".tgd summary").forEach(function(s){{s.addEventListener("click",'
                f'function(){{held=true}})}});setInterval(function(){{if(!document.hidden&&!held)location.reload()}},60000)</script>')
        return self.html(page("Журнал Telegram", body, sess, self.bot_name(), self.invite()))
