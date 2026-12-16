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

PERIODS = ((7, "7 дней"), (30, "30 дней"), (90, "90 дней"))
CSS = """#day{scroll-margin-top:130px}.stats.tgs{grid-template-columns:repeat(3,1fr);gap:10px}
.tgn{border-left:4px solid var(--muted)}.tgn.on{border-left-color:var(--ok)}.tgn.q{border-left-color:var(--warn)}
.tgl{position:relative;height:16px;border-radius:4px;background:var(--panel2);overflow:hidden}
.tgl i{position:absolute;top:0;bottom:0;min-width:3px;background:var(--gold)}
.tgl i.g{background:repeating-linear-gradient(45deg,var(--line) 0 4px,transparent 4px 8px);min-width:0}
.tgl.big{height:40px}.tgx{display:flex;justify-content:space-between;font-size:11px;color:var(--muted);margin-top:4px}
.tgr{display:grid;grid-template-columns:150px 1fr 170px;gap:12px;align-items:center;padding:8px 10px;margin:0 -10px;
border-radius:8px;color:var(--text);text-decoration:none}.tgr:hover{background:var(--panel2)}
.tgr.on{box-shadow:inset 3px 0 0 var(--gold);background:var(--panel2)}.tgr.on .tgl{background:var(--bg)}
.tgr b,.tgp b{font-variant-numeric:tabular-nums}.tgr>span:last-child{text-align:right}
.tgp{border-top:1px solid var(--line)}.tgp>summary,.tgp>div.row{display:flex;gap:6px 16px;flex-wrap:wrap;padding:11px 0;
list-style:none}.tgp>summary{cursor:pointer}.tgp>summary::-webkit-details-marker{display:none}
.tgp b{min-width:118px;font-size:16px}.tgp>summary:after{content:"подробно ▾";color:var(--muted);font-size:12px;
margin-left:auto}.tgp[open]>summary:after{content:"свернуть ▴"}.tgp ul{margin:0 0 12px;padding-left:18px;
color:var(--muted);font-variant-numeric:tabular-nums}.tgp li{margin:3px 0}
.tgh{display:grid;grid-template-columns:repeat(24,1fr);gap:3px;align-items:end;height:90px}
.tgh div{background:var(--gold);border-radius:3px 3px 0 0}.tgh div.z{background:var(--panel2)}
.tghx{display:grid;grid-template-columns:repeat(24,1fr);font-size:11px;color:var(--muted);text-align:center;margin-top:4px}
@media(max-width:700px){.tgs .card{padding:10px;margin-bottom:12px}.tgs .stat.s{font-size:16px}.tgr{grid-template-columns:1fr auto}.tgr .tgl{grid-column:1/-1;grid-row:2}}"""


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

    def tg_strip(self, d, k, z, big=False):
        a0 = dt.datetime.fromisoformat(k).replace(tzinfo=z).timestamp()
        def seg(a, b, cls, tip):
            return (f'<i{cls} style="left:{(a - a0) / 864:.2f}%;width:{(b - a) / 864:.2f}%" title="{tip} '
                    f'{tg.hm(a, z)}–{tg.hm(b, z)}"></i>')
        return (f'<div class="tgl{" big" if big else ""}">' + "".join(seg(a, b, ' class="g"', "нет данных") for a, b in d["gaps"])
                + "".join(seg(a, b, "", "в сети") for a, b in d["bars"]) + "</div>")

    def tg_days(self, rep, days, pick, now):
        out = []
        for k, d in reversed(list(rep["days"].items())):
            txt = f'<b>{tg.dur(d["sec"])}</b> <span class="muted small">· {tg.times(d["n"])}</span>' if d["n"] or d["sec"] \
                else '<span class="muted">не заходил</span>'
            out.append(f'<a class="tgr{" on" if k == pick else ""}" href="/admin/tg?d={days}&day={k}#day"><span>'
                       f'{tg.day_name(k, now, rep["zone"])}</span>{self.tg_strip(d, k, rep["zone"])}<span>{txt}</span></a>')
        return "".join(out)

    def tg_one_day(self, uid, rep, k, now):
        """Один день: крупная полоса и периоды активности, внутри каждого — точные заходы."""
        z, d = rep["zone"], rep["days"][k]
        a0 = dt.datetime.fromisoformat(k).replace(tzinfo=z).timestamp()
        gs = tg.groups(tg.sessions(self.bot.db, uid, a0, min(a0 + 86400, now), now))
        rows = []
        for g in reversed(gs):
            span, text = tg.group_line(g, z)
            head = f'<b>{"🟢 " if g["live"] else ""}{span}</b><span>{text}</span>'
            notes = {n for *_, n in g["items"] if n}
            if len(g["items"]) == 1 and not notes:
                rows.append(f'<div class="tgp"><div class="row">{head}</div></div>')
                continue
            li = "".join(f'<li>{tg.hm(a, z, True)} → {"сейчас" if live else tg.hm(b, z, True)} — {tg.exact(b - a)}'
                         f'{f" ({esc(n)})" if n else ""}</li>' for a, b, live, n in reversed(g["items"]))
            rows.append(f'<details class="tgp"><summary>{head}</summary><ul>{li}</ul></details>')
        sec = f'В сети {tg.dur(d["sec"])}, {tg.times(d["n"])}' if gs else "В этот день не заходил"
        gap = ('<p class="muted small">Штриховка — программа на ПК не работала, данных за это время нет.</p>'
               if d["gaps"] else "")
        hint = ('<p class="muted small">Заходы с перерывом меньше 10 минут собраны в один период. Нажми на него — увидишь '
                'каждый заход.</p>' if rows else "")
        return (f'<div class="card" id="day" style="margin-top:16px"><h2>{tg.day_name(k, now, z)}</h2><p>{sec}.</p>'
                f'{self.tg_strip(d, k, z, True)}<div class="tgx"><span>00:00</span><span>06:00</span><span>12:00</span>'
                f'<span>18:00</span><span>24:00</span></div>{gap}{hint}{"".join(rows)}</div>')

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
        days = int(request.query["d"]) if request.query.get("d") in {str(d) for d, _ in PERIODS} else 7
        now = time.time()
        rep = tg.report(db, me, days, now)
        z, st = rep["zone"], tg.state(db, me)
        cur, sub = tg.now_line(db, me, rep, now)
        keys = list(rep["days"])
        today = rep["days"][keys[-1]]
        pick = request.query.get("day")
        if pick not in rep["days"]:  # по умолчанию — последний день, когда заходил
            pick = next((k for k in reversed(keys) if rep["days"][k]["bars"]), keys[-1])
        tabs = "".join(f'<a class="btn {"" if d == days else "ghost "}sm" href="/admin/tg?d={d}">{n}</a>'
                       for d, n in PERIODS)
        yest = rep["days"][keys[-2]] if len(keys) > 1 else None
        cards = [("Сегодня в сети", tg.dur(today["sec"]), tg.times(today["n"])),
                 ("Вчера", tg.dur(yest["sec"]), tg.times(yest["n"])) if yest else ("Вчера", "—", "журнала ещё не было"),
                 ("В среднем за день", tg.dur(rep["avg"]), f"дней в журнале: {len(keys)}")]
        stt = "".join(f'<div class="card"><div class="muted small">{a}</div><div class="stat s">{b}</div>'
                      f'<div class="muted small">{c}</div></div>' for a, b, c in cards)
        hmx = max(rep["hours"]) or 1
        hrs = "".join(f'<div class="{"" if v else "z"}" style="height:{max(3, 100 * v / hmx):.0f}%" '
                      f'title="{h:02d}:00–{h + 1:02d}:00 — {tg.dur(v)}"></div>' for h, v in enumerate(rep["hours"]))
        hx = "".join(f"<span>{h if h % 3 == 0 else ''}</span>" for h in range(24))
        clock = f"{tg.zone_name(z)}, как на твоём ПК" if st["tz"] is not None else "московское"
        klass = "q" if not rep["alive"] else "on" if rep["live"] else ""
        restart = ('<p class="muted small" style="margin-bottom:0">Запусти на ПК <code>python tg_online.py</code> в папке '
                   '<code>tg-online</code> — журнал продолжится сам.</p>' if not rep["alive"] else "")
        on = st["notify"]
        csrf = f'<input type="hidden" name="csrf" value="{csrf_of(sess)}">'
        body = (f'<style>{CSS}</style><h1>✈️ Журнал Telegram</h1><p class="muted">Видишь только ты. Время {clock}.</p>'
                f'<div class="card tgn {klass}"><div class="stat s" style="margin-top:0">{cur}</div><div>{esc(sub)}</div>'
                f'{restart}</div><div class="stats tgs">{stt}</div>'
                f'<div class="card"><h2>По дням</h2><div class="btns">{tabs}</div><p class="muted small">Полоса — сутки от '
                f'00:00 до 24:00, жёлтое — был в сети. Нажми на день, чтобы открыть его ниже.</p>'
                f'{self.tg_days(rep, days, pick, now)}</div>{self.tg_one_day(me, rep, pick, now)}'
                f'<div class="card" style="margin-top:16px"><h2>В какие часы бывает чаще</h2><p>'
                f'Обычно: <b>{esc(pr.peak_hours(rep["hours"]))}</b> <span class="muted small">(за {days} дн.; чем выше '
                f'столбик, тем больше времени в сети)</span></p><div class="tgh">{hrs}</div><div class="tghx">{hx}</div></div>'
                f'<div class="btns" style="margin-top:16px"><form method="post" action="/admin/tg">{csrf}'
                f'<input type="hidden" name="notify" value="{0 if on else 1}"><button class="btn {"ghost" if on else ""}" '
                f'type="submit">{"🔕 Не писать в ЛС о заходах" if on else "🔔 Писать в ЛС, когда зашёл"}</button></form>'
                f'<a class="btn ghost" href="/admin">↩️ В раздел «Бот»</a></div>'
                f'<script>var held=false;document.querySelectorAll(".tgp summary").forEach(function(s){{s.addEventListener("click",'
                f'function(){{held=true}})}});setInterval(function(){{if(!document.hidden&&!held)location.reload()}},60000)</script>')
        return self.html(page("Журнал Telegram", body, sess, self.bot_name(), self.invite()))
