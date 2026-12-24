# -*- coding: utf-8 -*-
"""Сайт для каждого в семье и для старшего состава.

* «Мой профиль» (`/me/<id>`): + мои настройки (заходить ли Швейцару ко мне в войс, пересказ, «забудь меня»), что
  Швейцар обо мне помнит, личные рекомендации (`portrait.advice_for`). Настройки сервера рядовым недоступны.
* «👥 Люди семьи» (`/team/<id>`): руководство + старший состав + отдел кадров — ярлыки по каждому (активный, пропал,
  конфликтный, спокойный…), совет руководству, по кнопке — пересказ ИИ (только эти цифры)."""
import hmac
import html
import json
import time
import urllib.parse

from aiohttp import web

from . import config, portrait
from core.webform import form as read_form

TEAM_ROLES = config.LEAD + ["senior", "hr_head"]
CSS = """<style>
.tg{display:inline-flex;align-items:center;gap:4px;padding:3px 9px;border-radius:999px;font-size:12px;font-weight:600;
 background:var(--panel2);margin:2px 4px 2px 0}
.tg.conflict,.tg.gone,.tg.debtor{background:rgba(240,97,109,.16);color:#ffb3b9}
.tg.spat,.tg.fading{background:rgba(242,184,75,.16);color:#ffd892}
.tg.motor,.tg.soul,.tg.calm{background:rgba(62,207,142,.14);color:#9ff0c9}
.pp{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:12px}
.pc{border:1px solid var(--line);border-radius:14px;padding:12px 14px;min-width:0}
.pc .ph{display:flex;gap:10px;align-items:center;min-width:0}.pc .ph b{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pc .nums{font-size:12.5px;color:var(--muted);margin-top:6px}.pc .tip{font-size:13px;margin-top:6px;border:0;padding:0;display:block}
.pc .ai{font-size:13px;margin-top:6px;color:#cdd3ff}
.adv{display:flex;gap:10px;padding:9px 0;border-top:1px dashed var(--line)}.adv:first-of-type{border-top:0}
.pref{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:10px 0;border-top:1px dashed var(--line)}
.pref:first-of-type{border-top:0}
.tfil{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0 12px}.tfil a{padding:5px 10px;border-radius:999px;background:var(--panel2);
 color:var(--text);font-size:13px}.tfil a.on{background:var(--gold);color:#1a1405}
</style>"""


def esc(x):
    return html.escape(str(x if x is not None else ""), quote=True)


class PeoplePages:
    def can_team(self, g, uid):
        m = g.get_member(uid)
        if not m:
            return False
        return self.can_manage(g, uid) or bool(self.bot.has(m, TEAM_ROLES))

    # ---------- мой профиль: настройки и рекомендации ----------
    def me_extra(self, g, sess, part="all"):
        from cogs.web import csrf_of
        uid = sess["u"]
        m = g.get_member(uid)
        if not m:
            return ""
        db = self.bot.db
        novisit = bool(db.gget(g.id, f"persona:novisit:{uid}"))
        catchup = bool(db.gget(g.id, f"persona:catchup:{uid}"))
        csrf = csrf_of(sess)

        def toggle(name, on, title, about):
            return (f'<div class="pref"><div><b>{esc(title)}</b><div class="muted small">{esc(about)}</div></div>'
                    f'<form method="post" action="/me/{g.id}/prefs"><input type="hidden" name="csrf" value="{csrf}">'
                    f'<input type="hidden" name="a" value="{name}:{"off" if on else "on"}"><button class="btn '
                    f'{"" if on else "ghost "}sm" type="submit">{"✅ Включено" if on else "Выключено"}</button></form></div>')
        prefs = (toggle("visits", not novisit, "🚪 Швейцар заходит ко мне в войс",
                        "когда сидишь один — может зайти поболтать")
                 + toggle("catchup", catchup, "🕰 Пересказ «что я пропустил»",
                          "зашёл в войс после 12+ ч — Швейцар коротко расскажет голосом"))
        score, notes = 0, []
        per = self.bot.get_cog("Persona")
        if per:
            try:
                score, notes = per.get(g.id, uid)
            except Exception:  # noqa: BLE001
                pass
        mem = "".join(f'<li><span class="muted">{esc(n.get("d", ""))}</span> {esc(n["s"])}</li>' for n in notes[-12:])
        dossier = (f'<div class="pref"><div><b>🎩 Что Швейцар обо мне помнит</b><div class="muted small">Отношение: '
                   f'{score:+d} из 100</div>{f"<ul>{mem}</ul>" if mem else "<div class=muted small>Пока ничего.</div>"}'
                   f'</div><form method="post" action="/me/{g.id}/prefs" onsubmit="return confirm(\'Стереть всё, что '
                   f'Швейцар о тебе помнит?\')"><input type="hidden" name="csrf" value="{csrf}"><input type="hidden" '
                   f'name="a" value="forget"><button class="btn ghost sm" type="submit">🧹 Забыть меня</button></form></div>')
        adv = []
        if part != "bottom":  # расчёт по всей семье — только для верхней части
            try:
                adv = portrait.advice_for(self.bot, g, m)
            except Exception:  # noqa: BLE001
                adv = []
        advice = "".join(f'<div class="adv"><div>{esc(i)}</div><div>{esc(t)}</div></div>' for i, t in adv)
        team = (f'<div class="card"><h2>👥 Люди семьи</h2><p class="muted">Для старшего состава: кто активный, кто '
                f'пропал, с кем бывают споры — и что учесть.</p><a class="btn" href="/team/{g.id}">Открыть</a></div>'
                if self.can_team(g, uid) else "")
        if self.can_exam(g, uid):
            team += (f'<div class="card"><h2>🧠 Экзамены</h2><p class="muted">Для рекрутёров и кадров: кто проходит тест '
                     f'прямо сейчас, ответы и ошибки, пропустить тест человеку.</p>'
                     f'<a class="btn" href="/exam/{g.id}">Открыть</a></div>')
        if self.can_voice(g, uid):
            team += (f'<div class="card"><h2>🎙 Запись войса</h2><p class="muted">Для старшего состава и совета: кто в '
                     f'каком войсе сидел, когда заходил и выходил, микрофоны — вживую и за любой день.</p>'
                     f'<a class="btn" href="/voice/{g.id}">Открыть</a></div>')
        top = CSS + (f'<div class="card"><h2>💡 Рекомендации</h2>{advice}</div>' if advice else "")
        bottom = f'<div class="card"><h2>⚙️ Мои настройки</h2>{prefs}{dossier}</div>' + team
        return top if part == "top" else bottom if part == "bottom" else top + bottom

    async def h_me_prefs(self, request):
        from cogs.web import csrf_of
        sess = self.need(request)
        try:
            g = self.bot.get_guild(int(request.match_info["gid"]))
        except (KeyError, ValueError):
            g = None
        uid = sess["u"]
        if not g or g not in self.bot.home_guilds or not g.get_member(uid):
            raise web.HTTPFound("/")
        data = await read_form(request)
        back = f"/me/{g.id}"
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise web.HTTPFound(back)
        a = str(data.get("a") or "")
        db = self.bot.db
        msg = ""
        if a in ("visits:on", "visits:off"):
            if a.endswith("off"):
                db.gset(g.id, f"persona:novisit:{uid}", 1)
                msg = "Швейцар к тебе сам больше не зайдёт"
            else:
                db.gdel(g.id, f"persona:novisit:{uid}")
                msg = "Швейцар иногда будет заглядывать"
        elif a in ("catchup:on", "catchup:off"):
            if a.endswith("on"):
                db.gset(g.id, f"persona:catchup:{uid}", 1)
                db.gset(g.id, f"persona:catchup_seen:{uid}", int(time.time()))
                msg = "Пересказ включён"
            else:
                db.gdel(g.id, f"persona:catchup:{uid}")
                msg = "Пересказ выключен"
        elif a == "forget":
            per = self.bot.get_cog("Persona")
            if per:
                per.forget(g.id, uid)
            else:
                db.q("DELETE FROM persona WHERE guild_id=? AND user_id=?", g.id, uid)
            msg = "Стёр. Кто ты вообще такой? Начинаем с чистого листа"
        raise web.HTTPFound(back + ("?saved=" + urllib.parse.quote(msg) if msg else ""))

    # ---------- люди семьи (старший состав) ----------
    def team_guild(self, request, sess):
        try:
            g = self.bot.get_guild(int(request.match_info["gid"]))
        except (KeyError, ValueError):
            g = None
        if not g or g not in self.bot.home_guilds or not self.can_team(g, sess["u"]):
            raise web.HTTPFound("/")
        return g

    async def h_team(self, request):
        from cogs.web import csrf_of, guild_icon, page
        sess = self.need(request)
        g = self.team_guild(request, sess)
        rows = portrait.team(self.bot, g)
        flt = request.query.get("t", "")
        try:
            ai = json.loads(self.bot.db.gget(g.id, "team:ai") or "null") or {}
        except ValueError:
            ai = {}
        counts = {}
        for _, _, tags, _ in rows:
            for t in tags:
                counts[t] = counts.get(t, 0) + 1
        fil = (f'<div class="tfil"><a class="{"on" if not flt else ""}" href="/team/{g.id}">Все · {len(rows)}</a>'
               + "".join(f'<a class="{"on" if flt == t else ""}" href="/team/{g.id}?t={t}">{portrait.TAGS[t][0]} '
                         f'{esc(portrait.TAGS[t][1])} · {n}</a>' for t, n in sorted(counts.items(),
                                                                                     key=lambda x: -x[1])) + "</div>")
        cards = []
        for m, f, tags, tip in rows:
            if flt and flt not in tags:
                continue
            av = getattr(getattr(m, "display_avatar", None), "url", None)
            img = f'<img class="av" src="{esc(av)}" width="34" height="34" alt="">' if av else '<span class="av"></span>'
            tg = "".join(f'<span class="tg {t}" title="{esc(portrait.TAGS[t][2])}">{portrait.TAGS[t][0]} '
                         f'{esc(portrait.TAGS[t][1])}</span>' for t in tags)
            note = (ai.get("people") or {}).get(str(m.id))
            cards.append(f'<div class="pc"><div class="ph">{img}<b>{esc(m.display_name)}</b></div><div>{tg}</div>'
                         f'<div class="nums">{esc(portrait.line(f))}</div>'
                         + (f'<div class="tip">💡 {esc(tip)}</div>' if tip else "")
                         + (f'<div class="ai">🤖 {esc(note)}</div>' if note else "") + "</div>")
        adv = "".join(f"<li>{esc(a)}</li>" for a in ai.get("advice") or [])
        when = time.strftime("%d.%m %H:%M", time.gmtime(int(ai.get("ts") or 0) + 3 * 3600)) if ai else ""
        on = getattr(self.bot.ai_for(g), "on", False)
        aibox = ('<div class="card"><h2>🤖 Взгляд ИИ</h2>'
                 + (f'<p class="muted small">Разбор от {when} — только по цифрам ниже, без домыслов.</p><ul>{adv}</ul>'
                    if ai else '<p class="muted">ИИ пересказывает цифры: кому что поручить, за кем присмотреть.</p>')
                 + (f'<form method="post" action="/team/{g.id}/ai"><input type="hidden" name="csrf" '
                    f'value="{csrf_of(sess)}"><button class="btn" type="submit">🤖 {"Обновить" if ai else "Разобрать"}'
                    f'</button></form>' if on else '<p class="muted small">У семьи нет ключа ИИ.</p>') + "</div>")
        body = (CSS + f'<div class="gh">{guild_icon(g)}<div><h1>👥 Люди семьи</h1><div class="muted">{esc(g.name)} · '
                f'видно руководству и старшему составу</div></div></div>'
                + (f'<div class="flash">✅ {esc(request.query.get("saved"))}</div>' if request.query.get("saved") else "")
                + '<div class="card"><p class="muted">Ярлыки ставятся только по фактам из базы за 7 и 30 дней: войс, '
                  'сообщения, споры (их замечает ИИ-модерация), нарушения, выговоры, штрафы, с кем человек сидит. '
                  'Это подсказка, а не приговор — решать вам.</p>' + fil + '</div>'
                + aibox + f'<div class="pp">{"".join(cards) or "<p class=muted>Никого.</p>"}</div>'
                + f'<p style="margin-top:16px"><a class="btn ghost" href="/me/{g.id}">↩️ Мой профиль</a></p>')
        return self.html(page("Люди семьи", body, sess, self.bot_name(), self.invite()))

    async def h_team_ai(self, request):
        from cogs.web import csrf_of
        sess = self.need(request)
        g = self.team_guild(request, sess)
        data = await read_form(request)
        back = f"/team/{g.id}"
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise web.HTTPFound(back)
        last = self.bot.db.gget(g.id, "team:ai_at")
        if last and str(last).isdecimal() and time.time() - int(last) < 600:
            raise web.HTTPFound(back + "?saved=" + urllib.parse.quote("ИИ уже разбирал меньше 10 минут назад"))
        self.bot.db.gset(g.id, "team:ai_at", int(time.time()))
        res = await portrait.ai_notes(self.bot, g, portrait.team(self.bot, g))
        raise web.HTTPFound(back + "?saved=" + urllib.parse.quote("Готово" if res else "ИИ не ответил — попробуй позже"))
