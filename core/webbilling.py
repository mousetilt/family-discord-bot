# -*- coding: utf-8 -*-
"""Сайт: подписки. Вкладка семьи «💎 Тариф» (`t_plan`: что даёт каждый тариф, цены в ₽/€, проверка промокода,
активация подарочного кода, история) и раздел владельца бота `/admin/billing` (выдать/продлить/забрать подписку,
промокоды любых видов и пачками, оплата вручную, цены, выручка). Логика — core/billing.py.
Онлайн-оплата — core/payments.py (провайдеры включает владелец на /admin/billing); нет ни одного — в поддержку."""
import calendar
import hmac
import logging
import math
import secrets
import time
import urllib.parse

from aiohttp import web

from core import billing as B
from core.webform import form as read_form
from core import payments as P
from core.parse import as_id
from core.webpub import esc

CSS = """.plans{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:14px}
.plan{border:1px solid var(--line);border-radius:14px;padding:16px;background:var(--panel)}
.plan.cur{border-color:var(--acc);box-shadow:0 0 0 1px var(--acc) inset}.plan h3{margin:0 0 6px}
.plan ul{margin:8px 0 0;padding-left:18px}.plan li{margin:3px 0}.plan .pr{font-size:22px;font-weight:700}
.bill-f{display:flex;flex-wrap:wrap;gap:10px;align-items:end}.bill-f>label{display:flex;flex-direction:column;gap:4px;
font-size:13px;color:var(--muted)}.bill-f input,.bill-f select{min-width:120px}.bill-f input[type=checkbox]{min-width:0}
.chk{flex-direction:row!important;align-items:center;gap:6px!important}.code{font-family:monospace;font-weight:700}"""
DAY_PRESETS = ((7, "7 дней"), (14, "14 дней"), (30, "30 дней"), (60, "60 дней"), (90, "3 месяца"), (180, "полгода"),
               (365, "год"), (0, "навсегда"))


def day_ts(s, end=False):
    """'ГГГГ-ММ-ДД' (МСК) → unix: начало дня или конец (для «до»)."""
    try:
        t = time.strptime(str(s).strip(), "%Y-%m-%d")
    except ValueError:
        return 0
    ts = calendar.timegm(t) - 3 * 3600
    return ts + 86400 - 1 if end else ts


def num(v, default=0.0):
    try:
        n = float(str(v).replace(",", ".").replace(" ", ""))
    except ValueError:
        return default
    return n if math.isfinite(n) and abs(n) < 1e12 else default


def whole_days(v, hint=""):
    """Число дней из поля формы: «30 дней», пустое или 0 — ошибка, а не «навсегда»."""
    s = str(v or "").strip()
    if not (s.isascii() and s.isdigit() and 1 <= int(s) <= 3650):
        raise ValueError("Дни — целое число от 1 до 3650" + (f". {hint}" if hint else ""))
    return int(s)


def once():
    """Одноразовый номер формы: повтор (двойной клик, обновление страницы) узнаём по нему и второй раз не начисляем."""
    return f'<input type="hidden" name="once" value="{secrets.token_hex(12)}">'


AGAIN = "Уже сделано: эта форма отправлена раньше. Нужно ещё раз — открой страницу заново"


class BillingPages:
    """Подмешивается в cogs.web.Web."""

    # ---------- вкладка семьи ----------
    def plan_cards(self, cur_tier, cur):
        out = []
        for t in ("free", "plus", "pro"):
            base = 0 if t == "free" else B.base_price(self.bot.db, t, cur)
            pr = "0" if t == "free" else B.fmt_money(base, cur) + " / мес" if base > 0 else f"в {cur} не продаётся"
            perks = "".join(f"<li>{esc(p)}</li>" for p in B.PERKS[t])
            out.append(f'<div class="plan{" cur" if t == cur_tier else ""}"><h3>{esc(B.tier_name(t))}</h3>'
                       f'<div class="pr">{esc(pr)}</div><ul>{perks}</ul>'
                       f'{"<div class=muted style=margin-top:8px>✅ У вас сейчас</div>" if t == cur_tier else ""}</div>')
        return f'<div class="plans">{"".join(out)}</div>'

    def price_table(self, cur):
        db = self.bot.db
        head = "".join(f"<th>{m} мес{f' (−{B.period_disc(db, m)}%)' if B.period_disc(db, m) else ''}</th>"
                       for m in B.PERIODS)
        rows = "".join(f"<tr><td>{esc(B.tier_name(t))}</td>" + "".join(
            f"<td>{esc(B.fmt_money(B.price(db, t, m, cur), cur) if B.price(db, t, m, cur) > 0 else '—')}</td>"
            for m in B.PERIODS) + "</tr>" for t in B.PAID)
        return f'<div class="tbl"><table><tr><th>Тариф</th>{head}</tr>{rows}</table></div>'

    def t_plan(self, g, sess):
        from cogs.web import csrf_of
        db = self.bot.db
        q = getattr(self, "q", {}) or {}
        cur = q.get("cur") if q.get("cur") in B.CURRENCIES else "RUB"
        home = self.bot.is_home(g) and self.bot.home_id
        tier = self.bot.plan(g)
        r = B.row(db, g.id)
        if home:
            now_txt = "Главный сервер бота — 💎 Про всегда."
        elif tier in B.PAID and r:
            r = B.active_row(db, g.id) or r  # срок кончился, но под ним был тариф «навсегда» — действует он
            now_txt = f"{B.tier_name(tier)} — до {B.fmt_until(r['until'])}" if r["until"] else f"{B.tier_name(tier)} навсегда"
            if r["until"] and r["base"]:
                now_txt += f", потом снова {B.tier_name(r['base'])} навсегда"
            if r["until"] and r["until"] < time.time():
                now_txt += f" (льготные дни: оплата не прошла, ещё до {B.fmt_until(r['until'] + B.GRACE_DAYS * B.DAY)})"
        else:
            now_txt = "🆓 Бесплатный — всё работает на ваших ключах ИИ."
        curs = " ".join(f'<a class="btn {"sm" if c == cur else "ghost sm"}" href="/g/{g.id}?tab=plan&cur={c}">'
                        f'{esc(sym)} {c}</a>' for c, sym in B.CURRENCIES.items())
        # расчёт с промокодом
        t_sel = q.get("tier") if q.get("tier") in B.PAID else "pro"
        try:
            m_sel = int(q.get("months") or 1)
        except ValueError:
            m_sel = 1
        m_sel = m_sel if m_sel in B.PERIODS else 1
        code = B.norm_code(q.get("promo"))
        qt = B.quote(db, g.id, t_sel, m_sel, cur, code or None)
        res = ""
        if code or q.get("calc"):
            if qt["error"]:
                res = f'<div class="flash err">❌ {esc(qt["error"])}</div>'
            else:
                res = (f'<div class="item"><b>К оплате: {esc(B.fmt_money(qt["total"], cur))}</b>'
                       + (f' <s class="muted">{esc(B.fmt_money(qt["base"], cur))}</s>' if qt["discount"] else "")
                       + f'<div class="muted small">{esc(B.tier_name(t_sel))} на {qt["days"]} дн.'
                       + (f' (+{qt["bonus_days"]} в подарок)' if qt["bonus_days"] else "")
                       + (f' · промокод {esc(qt["promo"])} применён' if qt["promo"] else "") + '</div></div>')
        topts = "".join(f'<option value="{t}"{" selected" if t == t_sel else ""}>{esc(B.tier_name(t))}</option>'
                        for t in B.PAID)
        mopts = "".join(f'<option value="{m}"{" selected" if m == m_sel else ""}>{m} мес</option>' for m in B.PERIODS)
        # тестовый режим видит только владелец бота на главном сервере; остальным — только настоящая оплата
        provs = P.available(db, cur, test=bool(home)) if not home or sess["u"] in self.owner_ids() else []
        if qt["error"]:  # платить не за что: не продаётся, тариф уже выше или код не подошёл
            pay = f'<p class="muted small">{esc(qt["error"])}.</p>' if not (home or res) else ""
        elif home and not provs:
            pay = ""
        elif provs:
            pay = ("<p>🧪 Тестовая оплата: деньги ненастоящие, видишь только ты.</p>" if home else "") + (
                   f'<form method="post" action="/g/{g.id}/pay" class="bill-f" style="margin-top:12px">{once()}'
                   f'<input type="hidden" name="csrf" value="{csrf_of(sess)}"><input type="hidden" name="tier" '
                   f'value="{t_sel}"><input type="hidden" name="months" value="{m_sel}"><input type="hidden" '
                   f'name="cur" value="{cur}"><input type="hidden" name="promo" value="{esc(code)}">'
                   + "".join(f'<button class="btn" name="provider" value="{p.name}">{p.icon} Оплатить '
                             f'{esc(B.fmt_money(qt["total"], cur))} — {esc(p.title)}</button>' for p in provs)
                   + '</form><p class="muted small">Оплатишь ровно то, что посчитано выше (поменял тариф или '
                     'промокод — нажми «Посчитать»). Тариф включится сам через минуту после оплаты.</p>')
        else:
            other = [c for c in B.CURRENCIES if c != cur and P.available(db, c)]
            pay = ('<p class="muted small">' + (f'В {cur} онлайн-оплаты пока нет — переключи валюту на '
                                                 f'{", ".join(other)} выше. ' if other else '')
                   + 'Или напиши в <a href="/support">поддержку</a> — оформим вручную.</p>')
        calc = (f'<form method="get" action="/g/{g.id}" class="bill-f"><input type="hidden" name="tab" value="plan">'
                f'<input type="hidden" name="cur" value="{cur}"><input type="hidden" name="calc" value="1">'
                f'<label>Тариф<select name="tier">{topts}</select></label><label>Срок<select name="months">{mopts}'
                f'</select></label><label>Промокод<input name="promo" value="{esc(code)}" placeholder="если есть">'
                f'</label><button class="btn" type="submit">Посчитать</button></form>{res}{pay}')
        gift = (f'<form method="post" action="/g/{g.id}/redeem" class="bill-f">{once()}<input type="hidden" name="csrf" '
                f'value="{csrf_of(sess)}"><label>Подарочный код<input name="code" required placeholder="XXXX-XXXX">'
                f'</label><button class="btn" type="submit">🎁 Активировать</button></form>')
        hist = "".join(f"<tr><td>{time.strftime('%d.%m.%Y', time.gmtime(h['ts'] + 3 * 3600))}</td><td>"
                       f"{esc({'grant': 'выдан', 'revoke': 'снят', 'skip': 'без изменений', 'back': 'вернулся'}.get(h['kind'], h['kind']))}"
                       f"</td><td>{esc(B.tier_name(h['tier']))}</td><td>"
                       f"{esc((str(h['days']) + ' дн.') if h['days'] else ('навсегда' if h['kind'] == 'grant' else '—'))}"
                       # заметка к подарку — для владельца бота, семье её не показываем
                       f"</td><td class='muted small'>"
                       f"{esc('подарок' if h['source'] == 'gift' and h['kind'] != 'revoke' else h['note'] or '')}</td></tr>" for h in B.history(db, g.id))
        hist = (f'<div class="card"><h2>🧾 История</h2><div class="tbl"><table>{hist}</table></div></div>' if hist else "")
        return (f'<style>{CSS}</style><div class="card"><h2>💎 Ваш тариф</h2><p>{esc(now_txt)}</p>'
                f'<div class="btns">{curs}</div></div>{self.plan_cards(tier, cur)}'
                f'<div class="card" style="margin-top:16px"><h2>Цены</h2>{self.price_table(cur)}'
                f'<p class="muted small">Чем дольше срок — тем дешевле месяц. Продление добавляет дни к текущему сроку; '
                f'переход Плюс → Про пересчитывает оставшиеся дни по цене.</p></div>'
                f'<div class="card"><h2>🛒 Оформить</h2>{calc}</div><div class="card"><h2>🎁 Подарок</h2>'
                f'<p class="muted small">Есть подарочный код? Введи — тариф включится сразу.</p>{gift}</div>{hist}')

    async def h_redeem(self, request):
        from cogs.web import csrf_of
        sess = self.need(request)
        g = self.guild_for(request, sess)
        data = await read_form(request)
        to = f"/g/{g.id}?tab=plan"
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise web.HTTPFound(to + "&err=" + urllib.parse.quote("Форма устарела — обнови страницу"))
        if self.bot.is_home(g) and self.bot.home_id:
            raise web.HTTPFound(to + "&err=" + urllib.parse.quote("У главного сервера и так Про"))
        key = data.get("once")
        if key and self.bot.db.one("SELECT 1 FROM bill_once WHERE key=?", str(key)[:80]):
            raise web.HTTPFound(to + "&saved=" + urllib.parse.quote("Код уже активирован"))
        _, err = B.redeem_gift(self.bot.db, data.get("code"), g.id, sess["u"])
        if err:
            raise web.HTTPFound(to + "&err=" + urllib.parse.quote(err))
        B.first_time(self.bot.db, key)
        msg = f"Подарок активирован: {B.state_text(self.bot.db, g.id)}"
        self.bot.spawn(self.announce(g, sess, [f"🎁 {msg}"]), name="web-announce")
        self.bot.spawn(self.bill_notify(f"🎁 «{g.name}» активировала код: {B.state_text(self.bot.db, g.id)}"),
                       name="bill-note")
        raise web.HTTPFound(to + "&saved=" + urllib.parse.quote(msg))

    async def bill_notify(self, text):
        """Владельцу бота — в ЛС (подарки, оплаты)."""
        from core.botcore import safe_dm
        for uid in self.owner_ids():
            u = self.bot.get_user(uid)
            if u:
                await safe_dm(u, text[:1900])

    # ---------- онлайн-оплата ----------
    async def h_pay(self, request):
        from cogs.web import csrf_of
        sess = self.need(request)
        g = self.guild_for(request, sess)
        data = await read_form(request)
        db = self.bot.db
        tier, cur, code = data.get("tier"), data.get("cur"), B.norm_code(data.get("promo")) or None
        months = int(num(data.get("months"), 1))
        home = bool(self.bot.is_home(g) and self.bot.home_id)
        back = (f"/g/{g.id}?tab=plan&cur={urllib.parse.quote(str(cur))}&tier={urllib.parse.quote(str(tier))}"
                f"&months={months}&calc=1" + (f"&promo={code}" if code else ""))

        def fail(msg):
            return web.HTTPFound(back + "&err=" + urllib.parse.quote(msg))
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise fail("Форма устарела — обнови страницу")
        name = data.get("provider")
        test = P.is_test(db, name) if name in P.PROVIDERS else False
        if home and not (test and sess["u"] in self.owner_ids()):
            raise fail("У главного сервера и так Про")
        if test and not home:  # ненастоящие деньги — тариф не дают
            raise fail("Этот способ оплаты сейчас выключен")
        if tier not in B.PAID or months not in B.PERIODS or cur not in B.CURRENCIES:
            raise fail("Выбери тариф, срок и валюту")
        qt = B.quote(db, g.id, tier, months, cur, code)
        if qt["error"]:
            raise fail(qt["error"])
        prov = P.provider(db, name)
        old = P.same_order(db, g.id, qt, prov.name) if prov else None
        if not old and (busy := P.promo_busy(db, g.id, qt["promo"])):
            raise fail(busy)
        if qt["total"] <= 0 and qt["promo"]:  # промокод на 100 % — платить нечего
            until = B.apply_payment(db, "promo", f"free{data.get('once') or int(time.time() * 1000)}", g.id, tier, months, 0,
                                    cur, sess["u"], qt["promo"], qt["days"])
            if until is not None:
                self.bot.spawn(self.bill_notify(f"🏷 «{g.name}»: {B.state_text(db, g.id)} — бесплатно, по промокоду "
                                                f"{qt['promo']} на 100 %"), name="bill-note")
            raise web.HTTPFound(f"/g/{g.id}?tab=plan&saved=" + urllib.parse.quote(
                f"{B.state_text(db, g.id)} — по промокоду"))
        if not prov or cur not in prov.currencies:
            raise fail("Этот способ оплаты сейчас выключен")
        if old:  # тот же счёт ещё ждёт оплаты — новый не нужен
            raise web.HTTPFound(old["url"])
        if P.too_many(db, g.id):
            raise fail("Уже выставлено несколько счетов, и ни один не оплачен. Оплати один из них или подожди час")
        o = P.create_order(db, g.id, sess["u"], qt, prov.name)
        ctx = {"description": f"{self.bot_name()}: {B.tier_name(tier)} на {months} мес. — {g.name}",
               "return_url": f"{self.base_url()}/g/{g.id}/paid?o={o['id']}"}
        try:
            ext, url = await prov.create(o, ctx)
        except Exception as e:  # noqa: BLE001 — сеть/ключ: заказ отменяем, человеку — понятная ошибка
            db.q("UPDATE pay_orders SET status='failed' WHERE id=?", o["id"])
            logging.getLogger("billing").warning("Оплата %s: %s", prov.name, e)
            raise fail("Сервис оплаты не ответил — попробуй через минуту или другой способ")
        db.q("UPDATE pay_orders SET ext_id=?, url=?, status='open' WHERE id=?", ext, url, o["id"])
        raise web.HTTPFound(url)

    async def h_paid(self, request):
        sess = self.need(request)
        g = self.guild_for(request, sess)
        db = self.bot.db
        o = P.order(db, as_id(request.query.get("o")) or 0)
        to = f"/g/{g.id}?tab=plan"
        if not o or o["guild_id"] != g.id:
            raise web.HTTPFound(to)
        if o["status"] == "open":
            try:
                until = await P.check_order(db, o, self.bot.home_id)
            except Exception:  # noqa: BLE001 — сервис не ответил: проверит фоновый цикл
                until = None
            if until is not None:
                cog = self.bot.get_cog("Billing")
                if cog:
                    self.bot.spawn(cog.paid(P.order(db, o["id"]), until), name="bill-paid")
            o = P.order(db, o["id"])
        if o["status"] == "paid":
            msg = f"Оплата прошла! {B.state_text(db, g.id)} 🎩"
            raise web.HTTPFound(to + "&saved=" + urllib.parse.quote(msg))
        if o["status"] == "byhand":
            raise web.HTTPFound(to + "&err=" + urllib.parse.quote(
                "Этот счёт закрыт: оплату уже отметили вручную. Платил дважды — напиши в поддержку"))
        if o["status"] == "mismatch":
            raise web.HTTPFound(to + "&err=" + urllib.parse.quote(
                "Сумма оплаты не совпала с заказом — напиши в поддержку, разберёмся"))
        why = {"expired": "Счёт истёк — оплата по нему не прошла", "failed": "Оплата не прошла, тариф не включён",
               "test": "Это была тестовая оплата — тариф она не даёт"}.get(o["status"])
        if why:
            raise web.HTTPFound(f"{to}&cur={o['currency']}&tier={o['tier']}&months={o['months']}&calc=1"
                                + (f"&promo={urllib.parse.quote(o['promo'])}" if o["promo"] else "")
                                + "&err=" + urllib.parse.quote(f"{why}. Ниже — тот же расчёт, можно попробовать ещё раз"))
        raise web.HTTPFound(to + "&saved=" + urllib.parse.quote(
            "Ждём подтверждения оплаты — тариф включится сам в течение пары минут"))

    # ---------- /admin/billing ----------
    def guild_label(self, gid):
        g = self.bot.get_guild(int(gid))
        return g.name if g else f"сервер {gid}"

    def guild_options(self, sel=None, empty=None):
        gs = [g for g in self.bot.guilds if not (self.bot.is_home(g) and self.bot.home_id)]
        gs.sort(key=lambda g: (not self.bot.is_family(g), g.name.lower()))
        opts = f'<option value="">{esc(empty)}</option>' if empty else ""
        return opts + "".join(f'<option value="{g.id}"{" selected" if str(sel) == str(g.id) else ""}>'
                              f'{esc(g.name)}{"" if self.bot.is_family(g) else " (без семьи)"}</option>' for g in gs)

    async def h_billing(self, request):
        from cogs.web import csrf_of, page
        sess = self.need(request)
        if sess["u"] not in self.owner_ids():
            raise web.HTTPFound("/")
        db = self.bot.db
        csrf = f'<input type="hidden" name="csrf" value="{csrf_of(sess)}">'
        flash = ""
        if request.query.get("saved"):
            flash = f'<div class="flash">✅ {esc(request.query["saved"])}</div>'
        elif request.query.get("err"):
            flash = f'<div class="flash err">❌ {esc(request.query["err"])}</div>'
        t = int(time.time())
        subs = db.all("SELECT * FROM subs ORDER BY until=0 DESC, until DESC")
        act = [s for s in subs if B.active_row(db, s["guild_id"])]
        r30, rall = B.revenue(db, t - 30 * B.DAY), B.revenue(db)

        def money(rv):
            return " · ".join(B.fmt_money(s, c) for c, (s, _n) in rv.items()) or "—"
        stats = [("Платных семей", len(act)), ("⭐ Плюс", sum(1 for s in act if s["tier"] == "plus")),
                 ("💎 Про", sum(1 for s in act if s["tier"] == "pro")), ("За 30 дней", money(r30)),
                 ("Всего", money(rall))]
        st = "".join(f'<div class="card"><div class="muted small">{esc(k)}</div><div class="stat'
                     f'{" s" if len(str(v)) > 9 else ""}">{esc(v)}</div></div>' for k, v in stats)
        topts = "".join(f'<option value="{x}">{esc(B.tier_name(x))}</option>' for x in B.PAID)
        dopts = "".join(f'<option value="{d}"{" selected" if d == 30 else ""}>{esc(n)}</option>' for d, n in DAY_PRESETS)
        grant = (f'<div class="card"><h2>🎁 Выдать / продлить подписку</h2><form method="post" '
                 f'action="/admin/billing/grant" class="bill-f">{csrf}{once()}<label>Семья<select name="gid">'
                 f'{self.guild_options(empty="— выбери —")}</select></label><label>или ID сервера<input name="gid2" '
                 f'inputmode="numeric" placeholder="123…"></label><label>Тариф<select name="tier">{topts}</select></label>'
                 f'<label>Срок<select name="days">{dopts}</select></label><label>или дней<input name="days2" '
                 f'type="number" min="1" max="3650" placeholder="свой"></label><label>Заметка (семья не видит)<input name="note" '
                 f'placeholder="за что / кому"></label><button class="btn" type="submit">Выдать</button></form>'
                 f'<p class="muted small">Тот же тариф — дни добавляются к текущему сроку. Другой — оставшиеся дни '
                 f'пересчитываются по цене. Семье придёт сообщение в бот-команды.</p></div>')
        rows = []
        for s in subs:
            on = B.active_row(db, s["guild_id"]) is not None
            rows.append(
                f'<tr><td>{esc(self.guild_label(s["guild_id"]))}<div class="muted small">{s["guild_id"]}</div></td>'
                f'<td>{esc(B.tier_name(s["tier"]))}</td><td>{esc(B.fmt_until(s["until"]))}'
                f'{"" if on else " <span class=pill>кончилась</span>"}</td><td>{esc(s["source"] or "")}'
                f'<div class="muted small">{esc(s["note"] or "")}</div></td><td><form method="post" '
                f'action="/admin/billing/grant" class="btns">{csrf}{once()}<input type="hidden" name="gid" '
                f'value="{s["guild_id"]}"><input type="hidden" name="tier" value="{s["tier"]}"><button class="btn sm" '
                f'name="days" value="30">+30 дн.</button></form><form method="post" action="/admin/billing/revoke" '
                f'onsubmit="return confirm(\'Забрать подписку?\')">{csrf}<input type="hidden" name="gid" '
                f'value="{s["guild_id"]}"><button class="btn ghost sm">Забрать</button></form></td></tr>')
        subs_html = (f'<div class="card"><h2>📋 Подписки</h2><div class="tbl"><table><tr><th>Семья</th><th>Тариф</th>'
                     f'<th>До</th><th>Откуда</th><th></th></tr>{"".join(rows) or "<tr><td colspan=5 class=muted>Пока ни одной</td></tr>"}'
                     f'</table></div></div>')
        return self.html(page("Подписки", f'<style>{CSS}</style><h1>💎 Подписки</h1>{flash}<div class="stats">{st}'
                              f'</div>{self.providers_block(csrf)}{grant}{subs_html}{self.promo_block(csrf)}'
                              f'{self.manual_block(csrf, topts)}{self.prices_block(csrf)}{self.payments_block()}'
                              f'{self.orders_block(csrf)}'
                              f'<a class="btn ghost" href="/admin">↩️ К разделу «Бот»</a>', sess, self.bot_name(),
                              self.invite()))

    def promo_block(self, csrf):
        db = self.bot.db
        kopts = "".join(f'<option value="{k}">{esc(v)}</option>' for k, v in B.KINDS.items())
        topts = '<option value="">любой</option>' + "".join(
            f'<option value="{x}">{esc(B.tier_name(x))}</option>' for x in B.PAID)
        copts = "".join(f'<option value="{c}">{c}</option>' for c in B.CURRENCIES)
        form = (f'<form method="post" action="/admin/billing/promo" class="bill-f">{csrf}'
                f'<label>Код<input name="code" placeholder="пусто — сам придумаю"></label>'
                f'<label>Сколько кодов<input name="count" type="number" min="1" max="200" value="1"></label>'
                f'<label>Приставка (для пачки)<input name="prefix" placeholder="SUMMER"></label>'
                f'<label>Тип<select name="kind">{kopts}</select></label>'
                f'<label>Значение<input name="value" placeholder="% · сумма · сколько дней"></label>'
                f'<label class="chk"><input type="checkbox" name="forever" value="1"> подарок навсегда</label>'
                f'<label>Валюта (для суммы)<select name="currency">{copts}</select></label>'
                f'<label>Тариф<select name="tier">{topts}</select></label>'
                f'<label>От месяцев<input name="min_months" type="number" min="0" max="12" value="0"></label>'
                f'<label>Лимит использований<input name="max_uses" type="number" min="0" value="0" title="0 — без лимита">'
                f'</label><label>Действует с<input name="starts" type="date"></label>'
                f'<label>Действует до<input name="expires" type="date"></label>'
                f'<label>Только для семьи<select name="only_guild">{self.guild_options(empty="любой")}</select></label>'
                f'<label class="chk"><input type="checkbox" name="per_guild" value="1" checked> раз на семью</label>'
                f'<label class="chk"><input type="checkbox" name="first_only" value="1"> только первая оплата</label>'
                f'<label>Заметка<input name="note" placeholder="для кого"></label>'
                f'<button class="btn" type="submit">Создать</button></form>'
                '<p class="muted small"><b>Скидка %</b> и <b>скидка суммой</b> — при оплате. <b>+дни</b> — бонус к оплате. '
                '<b>Подарок</b> — семья вводит код во вкладке «💎 Тариф» и сразу получает тариф (выбери тариф!). '
                'Лимит 0 — без ограничений; пустые даты — без срока. «Сколько кодов» > 1 — пачка одноразовых личных кодов.</p>')
        rows = []
        for p in db.all("SELECT * FROM promos ORDER BY active DESC, created DESC LIMIT 300"):
            n = B.uses(db, p["code"])
            lim = []
            if p["tier"] and p["kind"] != "days":
                lim.append(f"только {B.tier_name(p['tier'])}")
            if p["min_months"]:
                lim.append(f"от {p['min_months']} мес")
            if p["per_guild"]:
                lim.append("раз на семью")
            if p["first_only"]:
                lim.append("первая оплата")
            if p["only_guild"]:
                lim.append(f"для «{self.guild_label(p['only_guild'])}»")
            if p["starts"]:
                lim.append(f"с {B.fmt_until(p['starts'])}")
            if p["expires"]:
                lim.append(f"до {B.fmt_until(p['expires'])}" + (" (истёк)" if p["expires"] < time.time() else ""))
            lim_n = f" / {p['max_uses']}" if p["max_uses"] else ""
            rows.append(
                f'<tr{"" if p["active"] else " style=opacity:.5"}><td class="code">{esc(p["code"])}<div class="muted small">'
                f'{esc(p["note"] or "")}</div></td><td>{esc(B.promo_text(p))}</td><td class="small">{esc(", ".join(lim) or "—")}'
                f'</td><td>{n}{lim_n}</td><td><form method="post" '
                f'action="/admin/billing/promo_toggle" class="btns">{csrf}<input type="hidden" name="code" '
                f'value="{esc(p["code"])}"><button class="btn ghost sm" name="a" value="{"off" if p["active"] else "on"}">'
                f'{"Выключить" if p["active"] else "Включить"}</button><button class="btn ghost sm" name="a" value="del" '
                f'onclick="return confirm(\'Удалить код?\')">🗑</button></form></td></tr>')
        table = (f'<div class="tbl"><table><tr><th>Код</th><th>Что даёт</th><th>Ограничения</th><th>Исп.</th><th></th>'
                 f'</tr>{"".join(rows)}</table></div>' if rows else '<p class="muted">Промокодов пока нет.</p>')
        return f'<div class="card"><h2>🏷 Промокоды</h2>{form}{table}</div>'

    def providers_block(self, csrf):
        db = self.bot.db
        cards = []
        for name, cls in P.PROVIDERS.items():
            c = P.conf(db, name)
            on = P.enabled(db, name)
            st = ("🟢 включено" if on else "⚪ выключено") + (" · тест, семьи не видят" if c.get("test") else "")
            err = db.get(f"bill:{name}:err")
            inputs = "".join(
                f'<label>{esc(lbl)}<input type="password" name="f:{k}" autocomplete="off" placeholder="'
                f'{"есть — пусто, чтобы не менять" if c.get(k) else "вставь сюда"}"></label>' for k, lbl in cls.fields)
            cards.append(
                f'<div class="item"><div class="mod-h"><b>{cls.icon} {esc(cls.title)}</b><span class="pill'
                f'{" ok" if on else ""}">{esc(st)}</span></div><div class="muted small">Валюты: '
                f'{", ".join(cls.currencies)}{(" · ❌ " + esc(err)) if err else ""}</div><form method="post" '
                f'action="/admin/billing/provider" class="bill-f">{csrf}<input type="hidden" name="name" '
                f'value="{name}">{inputs}<label class="chk"><input type="checkbox" name="test" value="1"'
                f'{" checked" if c.get("test") else ""}> тестовый режим</label><button class="btn" name="a" '
                f'value="on">💾 Проверить и включить</button><button class="btn ghost" name="a" value="off">'
                f'Выключить</button><button class="btn ghost" name="a" value="del">🗑 Удалить ключи</button>'
                f'</form></div>')
        return ('<div class="card"><h2>💳 Способы оплаты</h2><p class="muted small">Ключи хранятся зашифрованными и в '
                'копии базы не попадают. Оплату бот проверяет сам у сервиса по своему ключу — подделать её нельзя. '
                'Тестовый режим — ненастоящие деньги: кнопку оплаты видишь только ты и только на главном сервере, остальным '
                'семьям способ не показывается.</p>'
                f'{"".join(cards)}</div>')

    def orders_block(self, csrf=""):
        def fix(o):
            if not P.by_owner(o):
                return ""
            got = f" (пришло {B.fmt_money(o['got'], o['got_cur'] or o['currency'])})" if o["got"] is not None else ""
            return (f'<span class="muted small">{esc(got)}</span><form method="post" action="/admin/billing/order" '
                    f'onsubmit="return confirm(\'Выдать тариф по этому заказу? Если эту оплату уже зачислил вручную — не нажимай: '
                    f'тариф выдастся второй раз.\')">{csrf}<input type="hidden" name="oid" '
                    f'value="{o["id"]}"><button class="btn ghost sm">Зачесть</button></form>')
        names = {"new": "создан", "open": "ждёт оплаты", "paid": "✅ оплачен", "expired": "истёк", "failed": "ошибка",
                 "mismatch": "⚠️ не та сумма", "test": "🧪 тестовая, без тарифа", "byhand": "закрыт: оплата вручную"}
        rows = "".join(
            f"<tr><td>{o['id']}</td><td>{time.strftime('%d.%m %H:%M', time.gmtime(o['created'] + 3 * 3600))}</td>"
            f"<td>{esc(self.guild_label(o['guild_id']))}</td><td>{esc(B.tier_name(o['tier']))}, {o['months']} мес</td>"
            f"<td>{esc(B.fmt_money(o['amount'], o['currency']))}</td><td>{esc(o['provider'])}</td>"
            f"<td>{esc(names.get(o['status'], o['status']))}{' 🧪' if o['test'] else ''}{fix(o)}</td></tr>"
            for o in self.bot.db.all(  # двадцать новых и старые незакрытые: их «Зачесть» не должна уехать из списка
                "SELECT * FROM pay_orders WHERE id IN (SELECT id FROM pay_orders ORDER BY id DESC LIMIT 20) OR id IN (SELECT id "
                "FROM pay_orders WHERE status='open' AND created<=? ORDER BY id DESC LIMIT 20) ORDER BY id DESC",
                int(time.time()) - P.ORDER_TTL))
        return (f'<div class="card"><h2>🛒 Заказы</h2><div class="tbl"><table><tr><th>№</th><th>Когда</th><th>Семья</th>'
                f'<th>Что</th><th>Сумма</th><th>Через</th><th>Статус</th></tr>{rows}</table></div></div>' if rows else "")

    async def bill_order(self, data, sess):
        """Не та сумма, счёт закрыт из-за оплаты вручную или давно висит — владелец бота решил зачесть заказ."""
        db = self.bot.db
        o = P.order(db, as_id(data.get("oid")) or 0)
        if not o or not P.by_owner(o):
            raise ValueError("Этот заказ уже разобран")
        P.credit(db, o, float(o["got"] if o["got"] is not None else o["amount"]), o["got_cur"] or o["currency"],
                 test=bool(o["test"]))
        now = B.state_text(db, o["guild_id"])
        self.bot.spawn(self.tell_family(o["guild_id"], f"💎 Оплата зачтена — {now}. Спасибо! 🎩"), name="bill-pay")
        return f"Заказ №{o['id']} зачтён: {self.guild_label(o['guild_id'])} — {now}"

    async def bill_provider(self, data, sess):
        db = self.bot.db
        name = data.get("name")
        cls = P.PROVIDERS.get(name)
        if not cls:
            raise ValueError("Неизвестный способ оплаты")
        a = data.get("a")
        if a == "del":
            left = sum(1 for o in P.open_orders(db, waiting=True) if o["provider"] == name)
            P.set_conf(db, name, None)
            db.set(f"bill:{name}:on", "0")
            return f"{cls.title}: ключи удалены" + (f". ⚠️ Неоплаченных счетов: {left} — если их оплатят, бот не узнает, "
                                                    "зачисли вручную" if left else "")
        if a == "off":
            db.set(f"bill:{name}:on", "0")
            return f"{cls.title}: выключено"
        c = dict(P.conf(db, name))
        for k, _ in cls.fields:
            v = str(data.get(f"f:{k}") or "").strip()
            if v:
                c[k] = v[:300]
        c["test"] = bool(data.get("test"))
        if any(not c.get(k) for k, _ in cls.fields):
            raise ValueError("Заполни все поля")
        err = await cls(c).probe()
        if err:
            db.set(f"bill:{name}:err", err[:200])
            raise ValueError(f"{cls.title}: не подошло — {err}")
        P.set_conf(db, name, c)
        db.set(f"bill:{name}:on", "1")
        db.q("DELETE FROM settings WHERE key=?", f"bill:{name}:err")
        return f"{cls.title}: проверено и включено" + (" (тестовый режим)" if c["test"] else "")

    def manual_block(self, csrf, topts):
        mopts = "".join(f'<option value="{m}">{m} мес</option>' for m in B.PERIODS)
        copts = "".join(f'<option value="{c}">{c}</option>' for c in B.CURRENCIES)
        return (f'<div class="card"><h2>💰 Оплата вручную</h2><p class="muted small">Заплатили переводом — отметь '
                f'здесь: подписка продлится, оплата попадёт в выручку, промокод засчитается.</p><form method="post" '
                f'action="/admin/billing/payment" class="bill-f">{csrf}{once()}<label>Семья<select name="gid">'
                f'{self.guild_options(empty="— выбери —")}</select></label><label>Тариф<select name="tier">{topts}'
                f'</select></label><label>Срок<select name="months">{mopts}</select></label><label>Сумма<input '
                f'name="amount" required inputmode="decimal"></label><label>Валюта<select name="currency">{copts}'
                f'</select></label><label>Промокод<input name="promo" placeholder="если был"></label>'
                f'<button class="btn" type="submit">Зачислить</button></form></div>')

    def prices_block(self, csrf):
        db = self.bot.db
        cells = "".join(f'<label>{esc(B.tier_name(t))}, {c}<input name="p:{t}:{c}" inputmode="decimal" '
                        f'value="{B.base_price(db, t, c):g}"></label>' for t in B.PAID for c in B.CURRENCIES)
        disc = "".join(f'<label>Скидка за {m} мес, %<input name="d:{m}" type="number" min="0" max="90" '
                       f'value="{B.period_disc(db, m)}"></label>' for m in B.PERIODS if m > 1)
        return (f'<div class="card"><h2>🏷 Цены за месяц</h2><form method="post" action="/admin/billing/prices" '
                f'class="bill-f">{csrf}{cells}{disc}<label>Claude «Про», ответов в день<input name="cap" type="number" '
                f'min="1" value="{B.claude_cap(db)}"></label><label>Швейцар по шагам на ключе бота, центов в день на семью<input '
                f'name="steps_cap" type="number" min="0" value="{B.steps_cap(db)}"></label><button class="btn" type="submit">Сохранить</button></form>'
                f'<p class="muted small">Новые цены — для новых оплат; уже оплаченные сроки не меняются. <b>Цена 0 — тариф в '
                f'этой валюте не продаётся.</b></p></div>')

    def payments_block(self):
        rows = "".join(f"<tr><td>{time.strftime('%d.%m.%Y %H:%M', time.gmtime(p['ts'] + 3 * 3600))}</td>"
                       f"<td>{esc(self.guild_label(p['guild_id']))}</td><td>{esc(B.tier_name(p['tier']))}, "
                       f"{p['months']} мес</td><td>{esc(B.fmt_money(p['amount'], p['currency']))}</td>"
                       f"<td>{esc(p['provider'])}{(' · ' + esc(p['promo'])) if p['promo'] else ''}</td></tr>"
                       for p in self.bot.db.all("SELECT * FROM payments ORDER BY id DESC LIMIT 30"))
        return (f'<div class="card"><h2>🧾 Последние оплаты</h2><div class="tbl"><table><tr><th>Когда</th><th>Семья</th>'
                f'<th>Что</th><th>Сумма</th><th>Как</th></tr>{rows}</table></div></div>' if rows else "")

    async def h_billing_post(self, request):
        from cogs.web import csrf_of
        sess = self.need(request)
        if sess["u"] not in self.owner_ids():
            raise web.HTTPFound("/")
        data = await read_form(request)
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise web.HTTPFound("/admin/billing?err=" + urllib.parse.quote("Форма устарела — обнови страницу"))
        act = request.match_info.get("act")
        fn = {"grant": self.bill_grant, "revoke": self.bill_revoke, "promo": self.bill_promo,
              "promo_toggle": self.bill_promo_toggle, "payment": self.bill_payment, "prices": self.bill_prices,
              "provider": self.bill_provider, "order": self.bill_order}.get(act)
        try:
            msg = await fn(data, sess) if fn else "Неизвестное действие"
        except ValueError as e:
            raise web.HTTPFound("/admin/billing?err=" + urllib.parse.quote(str(e)))
        raise web.HTTPFound("/admin/billing?saved=" + urllib.parse.quote(msg))

    def pick_gid(self, data):
        v = str(data.get("gid2") or "").strip() or str(data.get("gid") or "").strip()
        gid = as_id(v)
        if not gid:
            raise ValueError("Выбери семью или впиши ID сервера")
        if self.bot.home_id and gid == self.bot.home_id:
            raise ValueError("У главного сервера и так Про")
        return gid

    async def tell_family(self, gid, text):
        g = self.bot.get_guild(gid)
        ch = self.bot.ch(g, "botcmd") if g else None
        if ch:
            try:
                await ch.send(text)
            except Exception:  # noqa: BLE001
                pass

    async def bill_grant(self, data, sess):
        gid = self.pick_gid(data)
        tier = data.get("tier")
        if tier not in B.PAID:
            raise ValueError("Выбери тариф")
        d2 = str(data.get("days2") or "").strip()
        days = whole_days(d2) if d2 else int(num(data.get("days"), 30))
        if days < 0 or days > 3650:
            raise ValueError("Срок — от 1 до 3650 дней или «навсегда»")
        with self.bot.db.tx():  # номер формы и подписка — вместе: двойной клик не выдаст второй раз
            if not B.first_time(self.bot.db, data.get("once")):
                return AGAIN
            until = B.grant(self.bot.db, gid, tier, days, "gift", sess["u"], str(data.get("note") or "") or "подарок")
        self.bot.spawn(self.tell_family(gid, f"🎁 Вашей семье подарили {B.tier_name(tier)} — до {B.fmt_until(until)}. "
                                             "Спасибо, что вы с нами! 🎩"), name="bill-gift")
        return f"{self.guild_label(gid)}: {B.tier_name(tier)} до {B.fmt_until(until)}"

    async def bill_revoke(self, data, sess):
        gid = self.pick_gid(data)
        B.revoke(self.bot.db, gid, sess["u"], "забрал владелец бота")
        return f"{self.guild_label(gid)}: подписка снята"

    async def bill_promo(self, data, sess):
        count = max(1, min(200, int(num(data.get("count"), 1))))
        kind = data.get("kind")
        common = dict(currency=data.get("currency"), tier=data.get("tier") or None,
                      min_months=int(num(data.get("min_months"))), max_uses=int(num(data.get("max_uses"))),
                      per_guild=bool(data.get("per_guild")), starts=day_ts(data.get("starts")),
                      expires=day_ts(data.get("expires"), end=True), first_only=bool(data.get("first_only")),
                      only_guild=as_id(data.get("only_guild")),
                      note=str(data.get("note") or ""), by=sess["u"])
        forever = bool(data.get("forever"))
        if kind == "days":
            value = 0 if forever else whole_days(data.get("value"), "Подарок навсегда — отметь галочку «навсегда»")
        elif forever:
            raise ValueError("«Навсегда» бывает только у подарочного кода")
        else:
            value = num(data.get("value"))
        if common["expires"] and common["expires"] < time.time():
            raise ValueError("Дата «до» уже прошла")
        if count == 1:
            code = B.create_promo(self.bot.db, data.get("code"), kind, value, **common)
            n = common["max_uses"]
            return (f"Промокод {code} создан: {B.promo_text(B.promo(self.bot.db, code))}, "
                    + (f"использований — {n}" if n else "без лимита использований"))
        common["max_uses"] = 1  # пачка — одноразовые личные коды
        codes = [B.create_promo(self.bot.db, B.gen_code(data.get("prefix") or ""), kind, value,
                                **common) for _ in range(count)]
        return f"Создано кодов: {len(codes)} ({B.promo_text(B.promo(self.bot.db, codes[0]))}) — первый {codes[0]}"

    async def bill_promo_toggle(self, data, sess):
        code, a = data.get("code"), data.get("a")
        if a == "del":
            return "Код удалён" if B.delete_promo(self.bot.db, code) else "Код уже использовали — выключен, не удалён"
        B.set_active(self.bot.db, code, a == "on")
        return "Код включён" if a == "on" else "Код выключен"

    async def bill_payment(self, data, sess):
        gid = self.pick_gid(data)
        tier, cur = data.get("tier"), data.get("currency")
        months = int(num(data.get("months"), 1))
        amount = num(data.get("amount"), -1)
        if tier not in B.PAID or cur not in B.CURRENCIES or months not in B.PERIODS or amount < 0:
            raise ValueError("Проверь тариф, срок, сумму и валюту")
        code = B.norm_code(data.get("promo")) or None
        days = None
        if code:
            qt = B.quote(self.bot.db, gid, tier, months, cur, code)
            if qt["error"]:
                raise ValueError(f"Промокод: {qt['error']}")
            days = qt["days"]
        ext = f"m{data.get('once') or int(time.time() * 1000)}"
        until = B.apply_payment(self.bot.db, "manual", ext, gid, tier, months, amount, cur, sess["u"], code, days)
        if until is None:
            return AGAIN
        closed, live = P.close_by_hand(self.bot.db, gid, tier, months)
        now = B.state_text(self.bot.db, gid)
        self.bot.spawn(self.tell_family(gid, f"💎 Оплата получена — {now}. Спасибо! 🎩"), name="bill-pay")
        return f"Зачислено: {self.guild_label(gid)} — {now}" + (f". Закрыл неоплаченных счетов: {closed}" if closed else "") + (
            f". Ещё не оплачено счетов: {live} — если семья оплатит и их, второй раз не зачислю и напишу тебе" if live else "")

    async def bill_prices(self, data, sess):
        db = self.bot.db
        for t in B.PAID:
            for c in B.CURRENCIES:
                v = num(data.get(f"p:{t}:{c}"), -1)
                if v >= 0:
                    db.set(f"bill:price:{t}:{c}", f"{v:g}")
        for m in B.PERIODS:
            if f"d:{m}" in data:
                db.set(f"bill:disc:{m}", str(max(0, min(90, int(num(data.get(f"d:{m}")))))))
        cap = int(num(data.get("cap"), 0))
        if cap > 0:
            db.set("bill:claude_cap", str(cap))
        steps = int(num(data.get("steps_cap"), -1))
        if steps >= 0:
            db.set("bill:steps_cap", str(steps))
        return "Цены сохранены"
