# -*- coding: utf-8 -*-
"""Сайт: журнал своего онлайна, Telegram + Discord в одной таблице — `/admin/tg`, ТОЛЬКО владелец бота, каждый видит лишь то, что прислала его
программа. Данные и приём — core/tgonline.py."""
import datetime as dt
import hmac
import time

import discord
from aiohttp import web

from core import presence as pr, tgonline as tg
from core.webpub import esc
from core.webform import form as read_form

PERIODS = ((7, "7 дней"), (30, "30 дней"), (90, "90 дней"))
CSS = """#day{scroll-margin-top:130px}.stats.tgs{grid-template-columns:repeat(3,1fr);gap:10px}
.tgn{border-left:4px solid var(--muted)}.tgn.on{border-left-color:var(--ok)}.tgn.q{border-left-color:var(--warn)}
.tgl{position:relative;height:16px;border-radius:4px;background:var(--panel2);overflow:hidden}
.tgl i{position:absolute;top:0;bottom:0;min-width:3px;background:var(--gold)}
.tgl i.g{background:repeating-linear-gradient(45deg,var(--line) 0 4px,transparent 4px 8px);min-width:0}
.tgl i.dc{background:#7c86f5}.tgl+.tgl{margin-top:3px}.tgl.big{height:30px}.tgd2 .tgl{height:11px}.tgd2 .tgl.big{height:20px}
.tgk{display:inline-block;width:10px;height:10px;border-radius:3px;background:var(--gold);margin-right:5px}.tgk.dc{background:#7c86f5}
.tgnow{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px}.tgp .src{min-width:96px}
.tgr small{display:block;color:var(--muted);font-size:12px}.tgx{display:flex;justify-content:space-between;font-size:11px;color:var(--muted);margin-top:4px}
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
@media(max-width:700px){.tgs .card{padding:10px;margin-bottom:12px}.tgs .stat.s{font-size:16px}.tgr{grid-template-columns:1fr auto}.tgr>.tgl,.tgr>.tgd2{grid-column:1/-1;grid-row:2}}"""


class TgPages:
    """Подмешивается в cogs.web.Web."""

    async def api_tg(self, request, uid, body):
        from core.webapi import jerr, jok
        db = self.bot.db
        if request.method == "POST":
            before = tg.have(db, uid)["sessions"]
            err, fresh = tg.push(db, uid, body)
            if err:
                return jerr(err)
            cog, z = self.watch_cog(), tg.zone(db, uid)
            if tg.state(db, uid)["notify"]:
                if cog:
                    for a, b in tg.just_left(db, uid, before):
                        cog.push(uid, f"✈️ ⚫ **Telegram** вышел: зашёл {tg.hm(a, z, True)}, вышел {tg.hm(b, z, True)}, "
                                      f"был **{tg.hms(int(b) - int(a))}**", b)
                if fresh and cog:
                    a = db.one("SELECT MAX(start) m FROM tg_sessions WHERE user_id=? AND end IS NULL", uid)["m"]
                    cog.push(uid, "✈️ 🟢 **Telegram** зашёл в сеть", a)
                elif fresh:
                    self.bot.spawn(self.tg_ping(uid), name="tg-ping")
        return jok(have=tg.have(db, uid), limit=tg.MAX_ROWS)

    async def tg_ping(self, uid):
        try:
            user = self.bot.get_user(uid) or await self.bot.fetch_user(uid)
            await user.send("✈️ Telegram: второй аккаунт зашёл в сеть.")
        except discord.HTTPException:  # ЛС закрыты — не страшно
            pass

    def tg_lanes(self, d, k, rep, big=False):
        """Полоса Telegram и, если выбран аккаунт, под ней — Discord."""
        z = rep["zone"]
        one = self.tg_strip(d["bars"], d["gaps"], k, z, big)
        if not rep["ids"]:
            return one
        return f'<div class="tgd2">{one}{self.tg_strip(d["dbars"], d["dgaps"], k, z, big, " dc")}</div>'

    def tg_strip(self, bars, gaps, k, z, big=False, cls=""):
        a0 = dt.datetime.fromisoformat(k).replace(tzinfo=z).timestamp()
        def seg(a, b, cls, tip):
            return (f'<i{cls} style="left:{(a - a0) / 864:.2f}%;width:{(b - a) / 864:.2f}%" title="{tip} '
                    f'{tg.hm(a, z)}–{tg.hm(b, z)}"></i>')
        return (f'<div class="tgl{" big" if big else ""}">' + "".join(seg(a, b, ' class="g"', "нет данных") for a, b in gaps)
                + "".join(seg(a, b, f' class="{cls.strip()}"' if cls else "", "в сети") for a, b in bars) + "</div>")

    def tg_days(self, rep, days, pick, now):
        out = []
        for k, d in reversed(list(rep["days"].items())):
            if rep["ids"]:
                txt = (f'<b>{tg.dur(d["all"])}</b><small><span class="tgk"></span>{tg.dur(d["sec"])} &nbsp;<span '
                       f'class="tgk dc"></span>{tg.dur(d["dsec"])}</small>' if d["all"] else
                       '<span class="muted">не заходил</span>')
            else:
                txt = f'<b>{tg.dur(d["sec"])}</b> <span class="muted small">· {tg.times(d["n"])}</span>' if d["n"] or d["sec"] \
                    else '<span class="muted">не заходил</span>'
            out.append(f'<a class="tgr{" on" if k == pick else ""}" href="/admin/tg?d={days}&day={k}#day"><span>'
                       f'{tg.day_name(k, now, rep["zone"])}</span>{self.tg_lanes(d, k, rep)}<span>{txt}</span></a>')
        return "".join(out)

    def tg_one_day(self, uid, rep, k, now):
        """Один день: крупная полоса и периоды активности, внутри каждого — точные заходы."""
        z, d = rep["zone"], rep["days"][k]
        a0 = dt.datetime.fromisoformat(k).replace(tzinfo=z).timestamp()
        db, end = self.bot.db, min(a0 + 86400, now)
        gs = [("", g) for g in tg.groups(tg.sessions(db, uid, a0, end, now))]
        gs += [("dc", g) for g in tg.groups(tg.discord_sessions(db, rep["ids"], a0, end, now))]
        gs.sort(key=lambda x: (x[1]["end"], x[1]["start"]))
        rows = []
        for src, g in reversed(gs):
            span, text = tg.group_line(g, z)
            head = f'<b>{"🟢 " if g["live"] else ""}{span}</b>'
            if rep["ids"]:
                head += f'<span class="src"><span class="tgk {src}"></span>{"Discord" if src else "Telegram"}</span>'
            head += f"<span>{text}</span>"
            notes = {n for *_, n in g["items"] if n}
            if len(g["items"]) == 1 and not notes:
                rows.append(f'<div class="tgp"><div class="row">{head}</div></div>')
                continue
            li = "".join(f'<li>{tg.hm(a, z, True)} → {"сейчас" if live else tg.hm(b, z, True)} — {tg.exact(b - a)}'
                         f'{f" ({esc(n)})" if n else ""}</li>' for a, b, live, n in reversed(g["items"]))
            rows.append(f'<details class="tgp"><summary>{head}</summary><ul>{li}</ul></details>')
        if rep["ids"]:
            sec = (f'В сети {tg.dur(d["all"])}: Telegram {tg.dur(d["sec"])}, Discord {tg.dur(d["dsec"])}' if gs else
                   "В этот день не заходил")
        else:
            sec = f'В сети {tg.dur(d["sec"])}, {tg.times(d["n"])}' if gs else "В этот день не заходил"
        gap = ('<p class="muted small">Штриховка — данных за это время нет: программа на ПК или бот не работали.</p>'
               if d["gaps"] or d["dgaps"] else "")
        hint = ('<p class="muted small">Заходы с перерывом меньше 10 минут собраны в один период. Нажми на него — увидишь '
                'каждый заход.</p>' if rows else "")
        return (f'<div class="card" id="day" style="margin-top:16px"><h2>{tg.day_name(k, now, z)}</h2><p>{sec}.</p>'
                f'{self.tg_lanes(d, k, rep, True)}<div class="tgx"><span>00:00</span><span>06:00</span><span>12:00</span>'
                f'<span>18:00</span><span>24:00</span></div>{gap}{hint}{"".join(rows)}</div>')

    def tg_accounts(self, me, rep, csrf):
        """Какие аккаунты Discord из списка слежки — мои."""
        cog, rows = self.watch_cog(), pr.targets(self.bot.db, me)
        boxes = "".join(f'<label style="display:flex;gap:8px;margin:6px 0"><input type="checkbox" name="id" '
                        f'value="{r["user_id"]}"{" checked" if r["user_id"] in rep["ids"] else ""}> '
                        f'{esc(str(cog.name(r["user_id"]) if cog else r["user_id"]))}</label>' for r in rows)
        form = (f'<form method="post" action="/admin/tg"><input type="hidden" name="csrf" value="{csrf}"><input '
                f'type="hidden" name="act" value="discord">{boxes}<button class="btn sm" type="submit">Сохранить</button>'
                f'</form>' if rows else "")
        return (f'<div class="card" style="margin-top:16px"><h2>Мои аккаунты Discord</h2><p class="muted small">Сменил '
                f'аккаунт — добавь новый в <a href="/admin/watch">слежку</a> и отметь здесь. Отмеченные считаются '
                f'одним человеком, старая история остаётся.</p>{form}</div>')

    async def h_tg(self, request):
        from cogs.web import csrf_of, page
        sess = self.need(request)
        me = sess["u"]
        if me not in self.owner_ids():
            raise web.HTTPFound("/")
        db = self.bot.db
        if request.method == "POST":
            data = await read_form(request)
            if hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
                if data.get("act") == "discord":
                    tg.set_discord(db, me, [int(x) for x in data.getall("id", []) if str(x).isdecimal()])
                else:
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
            pick = next((k for k in reversed(keys) if rep["days"][k]["all"]), keys[-1])
        tabs = "".join(f'<a class="btn {"" if d == days else "ghost "}sm" href="/admin/tg?d={d}">{n}</a>'
                       for d, n in PERIODS)
        yest = rep["days"][keys[-2]] if len(keys) > 1 else None

        def parts(d):
            return (f'<div><span class="tgk"></span>{tg.dur(d["sec"])}</div><div><span class="tgk dc"></span>{tg.dur(d["dsec"])}</div>'
                    if rep["ids"] else tg.times(d["n"]))
        cards = [("Сегодня в сети", tg.dur(today["all"]), parts(today)),
                 ("Вчера", tg.dur(yest["all"]), parts(yest)) if yest else ("Вчера", "—", "журнала ещё не было"),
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
        now_cards = (f'<div class="card tgn {klass}"><div class="muted small"><span class="tgk"></span>Telegram</div>'
                     f'<div class="stat s" style="margin-top:0">{cur}</div><div>{esc(sub)}</div>{restart}</div>')
        if rep["ids"]:
            dcur, dsub = tg.discord_now(db, rep, now)
            dk = "q" if dcur.startswith("❔") else "on" if any(x[2] for x in rep["dsessions"]) else ""
            now_cards += (f'<div class="card tgn {dk}"><div class="muted small"><span class="tgk dc"></span>Discord</div>'
                          f'<div class="stat s" style="margin-top:0">{dcur}</div><div>{esc(dsub)}</div></div>')
        legend = ('<span class="tgk"></span>Telegram, <span class="tgk dc"></span>Discord. Справа — сколько был в сети хоть '
                  'где-то: если сидел сразу в двух, время не двоится.' if rep["ids"] else "жёлтое — был в сети.")
        csrf = f'<input type="hidden" name="csrf" value="{csrf_of(sess)}">'
        body = (f'<style>{CSS}</style><h1>🕒 Мой онлайн: Telegram и Discord</h1><p class="muted">Видишь только ты. Время {clock}.</p>'
                f'<div class="tgnow">{now_cards}</div><div class="stats tgs">{stt}</div>'
                f'<div class="card"><h2>По дням</h2><div class="btns">{tabs}</div><p class="muted small">Полоса — сутки от '
                f'00:00 до 24:00: {legend} Нажми на день, чтобы открыть его ниже.</p>'
                f'{self.tg_days(rep, days, pick, now)}</div>{self.tg_one_day(me, rep, pick, now)}'
                f'<div class="card" style="margin-top:16px"><h2>В какие часы бывает чаще</h2><p>'
                f'Обычно: <b>{esc(pr.peak_hours(rep["hours"]))}</b> <span class="muted small">(за {days} дн.; чем выше '
                f'столбик, тем больше времени в сети)</span></p><div class="tgh">{hrs}</div><div class="tghx">{hx}</div></div>'
                f'{self.tg_accounts(me, rep, csrf_of(sess))}'
                f'<div class="btns" style="margin-top:16px"><form method="post" action="/admin/tg">{csrf}'
                f'<input type="hidden" name="notify" value="{0 if on else 1}"><button class="btn {"ghost" if on else ""}" '
                f'type="submit">{"🔕 Не писать в ЛС о Telegram" if on else "🔔 Писать в ЛС, когда зашёл в Telegram"}</button></form>'
                f'<a class="btn ghost" href="/admin">↩️ В раздел «Бот»</a></div>'
                f'<script>var held=false;document.querySelectorAll(".tgp summary").forEach(function(s){{s.addEventListener("click",'
                f'function(){{held=true}})}});setInterval(function(){{if(!document.hidden&&!held)location.reload()}},60000)</script>')
        return self.html(page("Мой онлайн", body, sess, self.bot_name(), self.invite()))
