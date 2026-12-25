# -*- coding: utf-8 -*-
"""Сайт: своя иерархия ролей и свои каналы (вкладки «Роли» и «Каналы»).

Роли — от ролей СЕРВЕРА: каждой — уровень (Глава … Младший состав … Гость) и доступы к функциям бота (казна, кадры…),
кнопка «➕ Создать роль». Каналы — от каналов СЕРВЕРА: каждому — «для бота это…», внизу — чего нет и создавать ли.
Логика — core/layout.py; старые формы «по ролям/каналам бота» остаются ниже, в «Расширенно»."""
import asyncio
import html
import logging
import re
import time
import urllib.parse

import discord
from aiohttp import web
from multidict import MultiDict

from . import layout, setupwiz
from core.webform import form as read_form

log = logging.getLogger("family-bot.web")

CSS = """<style>
.rl{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px}
.rr{border:1px solid var(--line);border-radius:14px;padding:12px 14px;background:rgba(255,255,255,.02);min-width:0}
.rr.on{border-color:rgba(88,101,242,.45)}
.rr .rn{display:flex;align-items:center;gap:8px;font-weight:600;min-width:0}
.rr .rn b{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.dot{width:12px;height:12px;border-radius:50%;flex:none;box-shadow:0 0 0 2px rgba(255,255,255,.06)}
.rr select{width:100%;margin-top:8px}
.acc{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px}
.acc label{display:inline-flex;align-items:center;gap:5px;font-size:12.5px;padding:4px 9px;border-radius:20px;
 background:var(--panel2);cursor:pointer;user-select:none;margin:0}
.acc input{margin:0;width:auto}
.acc label:has(input:checked){background:rgba(88,101,242,.28);color:#fff}
.cl{display:flex;flex-direction:column;gap:8px}
.cr{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.1fr);gap:8px;align-items:center;padding:8px 10px;
 border-radius:12px;border:1px solid var(--line);min-width:0}
.cr.on{border-color:rgba(88,101,242,.45);background:rgba(88,101,242,.06)}
.cr input[type=text],.cr select{width:100%;min-width:0;margin:0}
.cg{margin:14px 0 6px;font-size:12px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted)}
.need{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:8px}
.need label{display:flex;gap:8px;align-items:flex-start;padding:8px 10px;border:1px solid var(--line);border-radius:12px;
 margin:0;cursor:pointer}
.need input{width:auto;margin-top:3px}
.sug{font-size:12px;color:var(--warn);margin-top:6px}
.sugbar{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:12px}
@media(max-width:560px){.cr{grid-template-columns:1fr}.rl{grid-template-columns:1fr}}
</style>"""
# «Расставить подсказки»: только пустые поля, ничего не сохраняет — человек смотрит и жмёт «Сохранить»
SUG_JS = """<script>
document.querySelectorAll('[data-sugbtn]').forEach(function(b){b.addEventListener('click',function(){var n=0;
document.querySelectorAll('[data-sug]').forEach(function(s){if(!s.value){s.value=s.getAttribute('data-sug');n++;
var box=s.closest('.rr,.cr');if(box)box.classList.add('on')}});
document.querySelectorAll('[data-sugacc]').forEach(function(c){if(!c.checked){c.checked=true;n++}});
b.textContent=n?('✅ Расставлено: '+n+' — проверь и сохрани'):'Подсказок нет';b.disabled=true})});
</script>"""


def esc(x):
    return html.escape(str(x if x is not None else ""), quote=True)


def vals(data, name):
    getall = getattr(data, "getall", None)
    if getall is not None:
        return list(getall(name, []))
    v = data.get(name)
    return v if isinstance(v, list) else ([v] if v else [])


def put(data, name, values):
    """Заменить все значения поля формы (пусто — убрать поле)."""
    data.popall(name, None)
    for v in values:
        data.add(name, str(v))


def ids(raw):
    return [int(x) for x in str(raw or "").split(",") if x.strip().isdecimal()]


def color_of(r):
    v = getattr(getattr(r, "colour", None), "value", 0) or 0
    return f"#{v:06x}" if isinstance(v, int) and v else "#99aab5"


def is_voice(c):
    return getattr(c, "type", None) in (discord.ChannelType.voice, discord.ChannelType.stage_voice)


def is_text(c):
    return getattr(c, "type", None) in (discord.ChannelType.text, discord.ChannelType.news)


LEADER_ONLY = "роль «Глава» назначает, меняет и снимает только владелец сервера"


class LayoutPages:
    # ---------- роли ----------
    def role_guard(self, g, uid, what, data):
        """Что вошедшему нельзя менять в ролях, возвращаем в форме к прежнему — остальное сохранится. «Главу» привязывает,
        меняет и отвязывает только владелец сервера; к любому значению нельзя НОВО привязать роль, у которой больше
        власти, чем у вошедшего (layout.bind_refusal). → (форма, [что не изменено и почему])."""
        if what not in ("rolemap", "roles") or uid == g.owner_id:
            return data, []
        out, no = MultiDict(data), []
        (self.guard_map if what == "rolemap" else self.guard_adv)(g, g.get_member(uid), out, no)
        return out, list(dict.fromkeys(no))

    def guard_map(self, g, by, data, no):
        """Форма «Ваша иерархия»: lv:<роль> — уровень, ac:<роль> — доступы."""
        db, shown = self.bot.db, {r.id: r for r in self.server_roles(g)}
        cur = layout.current(db, g)
        heads = [x for x in layout.key_ids(db, g, "leader") if x in shown]
        listed = [x for x in ids(data.get("rids")) if x in shown]
        if not listed:
            return
        for rid in heads:
            if rid not in listed:  # в форме нет роли Главы — без неё он бы отвязался
                listed.append(rid)
                data[f"lv:{rid}"] = ""
                put(data, f"ac:{rid}", cur[rid][1])
        data["rids"] = ",".join(map(str, listed))
        for rid in listed:
            role, was = shown[rid], cur.get(rid, ("", []))
            lv = str(data.get(f"lv:{rid}") or "")
            if (lv == "leader") != (rid in heads):
                data[f"lv:{rid}"] = was[0]
                no.append(LEADER_ONLY)
            elif lv in layout.LEVEL_KEY and (why := layout.bind_refusal(db, g, by, role, layout.LEVEL_KEY[lv])):
                data[f"lv:{rid}"] = was[0]
                no.append(why)
            acc = []
            for a in vals(data, f"ac:{rid}"):
                why = layout.bind_refusal(db, g, by, role, a) if a in layout.ACCESS_NAME else None
                no.extend([why] if why else [])
                acc.extend([] if why else [a])
            put(data, f"ac:{rid}", acc)

    def guard_adv(self, g, by, data, no):
        """Форма «Расширенно»: r:<ключ> — роль бота, rx:<ключ> — ещё роли с тем же значением."""
        db = self.bot.db
        for k, _, main, own in self.role_rows(g):
            if f"r:{k}" not in data:
                continue
            raw = str(data.get(f"r:{k}") or "").strip()
            more = [int(x) for x in vals(data, f"rx:{k}") if str(x).isdecimal() and g.get_role(int(x))]
            if k == "leader":
                have = {x for x in layout.key_ids(db, g, k) if g.get_role(x)}
                was = main.id if main else None
                # пусто у роли, созданной ботом, — «не менять» (так же понимает save_roles)
                new = int(raw) if raw.isdecimal() else (None if raw or own else was)
                if new != was or set(more) - {new} != have - {was}:
                    put(data, f"r:{k}", [])
                    put(data, f"rx:{k}", [])
                    no.append(LEADER_ONLY)
                continue
            role = g.get_role(int(raw)) if raw.isdecimal() else None
            if role is not None and (why := layout.bind_refusal(db, g, by, role, k)):
                data[f"r:{k}"] = str(main.id) if main else ""
                no.append(why)
            whys = {x: layout.bind_refusal(db, g, by, g.get_role(x), k) for x in more}
            no.extend(w for w in whys.values() if w)
            put(data, f"rx:{k}", [x for x in more if not whys[x]])

    def server_roles(self, g):
        return [r for r in sorted(getattr(g, "roles", []) or [], key=lambda r: -r.position)
                if not r.managed and not r.is_default()]

    def bot_top(self, g):
        """Позиция самой высокой роли бота (None — не знаем)."""
        p = getattr(getattr(getattr(g, "me", None), "top_role", None), "position", None)
        return p if isinstance(p, int) else None

    def level_options(self, cur, boss=True):
        """boss — владелец сервера: «Главу» назначает только он, остальным этот уровень виден лишь у роли Главы."""
        return ('<option value="">— бот не учитывает —</option>' + "".join(
            f'<option value="{lv}"{" selected" if lv == cur else ""} title="{esc(about)}">{esc(name)}</option>'
            for lv, name, _, about in layout.LEVELS if boss or lv != "leader" or cur == lv))

    def access_boxes(self, field, have=(), sug=()):
        return '<div class="acc">' + "".join(
            f'<label title="{esc(about)}"><input type="checkbox" name="{field}" value="{k}"'
            f'{" checked" if k in have else ""}{" data-sugacc" if k in sug else ""}>{esc(name)}</label>'
            for k, name, about in layout.ACCESS) + "</div>"

    def t_roles(self, g, sess):
        db = self.bot.db
        cur = layout.current(db, g)
        roles = self.server_roles(g)
        top = self.bot_top(g) or 10 ** 6
        bot_made = {int(db.gget(g.id, f"role:{k}")) for k in layout.KEYS
                    if str(db.gget(g.id, f"role:{k}") or "").isdecimal() and not db.gget(g.id, f"rolemap:{k}")}
        cards, nsug, boss = [], 0, sess["u"] == g.owner_id
        ai = (setupwiz.saved(self.bot, g) or {}).get("roles") or {}
        for r in roles:
            lv, acc = cur.get(r.id, ("", []))
            hint, why = ("", []), ""
            if not lv and not acc and r.id not in bot_made:
                x = ai.get(str(r.id))
                if x:  # разбор ИИ (шаг «Анализ» мастера) главнее подсказки по названию
                    hint, why = (x.get("lvl") or "", list(x.get("acc") or [])), "🤖 " + (x.get("why") or "")
                else:
                    hint = layout.role_hint(r.name)
                if hint[0] == "leader" and not boss:
                    hint = ("", hint[1])
            nsug += bool(hint[0] or hint[1])
            n = len(getattr(r, "members", []) or [])
            tags = []
            if r.id in bot_made:
                tags.append('<span class="pill">создана ботом</span>')
            if r.position >= top:
                tags.append('<span class="pill warn" title="Роль выше роли бота: выдавать и снимать её бот не сможет">'
                            'выше бота</span>')
            cards.append(
                f'<div class="rr{" on" if lv or acc else ""}"><div class="rn"><span class="dot" style="background:'
                f'{color_of(r)}"></span><b>{esc(r.name)}</b><span class="muted small">· {n}</span>{"".join(tags)}</div>'
                f'<select name="lv:{r.id}"{f" data-sug={chr(34)}{hint[0]}{chr(34)}" if hint[0] else ""}>'
                f'{self.level_options(lv, boss)}</select>{self.access_boxes(f"ac:{r.id}", acc, hint[1])}'
                + (f'<div class="sug">💡 похоже: {esc(layout.describe(*hint))}'
                   f'{f" <span class=muted>— {esc(why)}</span>" if why else ""}</div>' if hint[0] or hint[1] else "")
                + '</div>')
        rids = ",".join(str(r.id) for r in roles)
        # роли бота, которых на сервере нет: создавать ли при «Собрать сервер»
        missing = []
        for lv, name, key, about in layout.LEVELS:
            if lv == "junior" or layout.key_ids(db, g, key) and any(g.get_role(x) for x in layout.key_ids(db, g, key)):
                continue
            missing.append((key, name, about))
        for k, name, about in layout.ACCESS:
            if not any(g.get_role(x) for x in layout.key_ids(db, g, k)):
                missing.append((k, name, about))
        service = [x for x in layout.SERVICE if not any(g.get_role(i) for i in layout.key_ids(db, g, x[0])) and not layout.role_idle(self.bot, g, x[0])]
        missing += service
        mk = "".join(f'<label><input type="checkbox" name="mk" value="{k}"'
                     f'{"" if layout.role_off(db, g, k) else " checked"}><span><b>{esc(n)}</b><br><span class="muted '
                     f'small">{esc(a)}</span></span></label>' for k, n, a in missing)
        mode = "bind" if layout.bind_only(db, g) else "create"
        build = (f'<div class="card"><h2>🏗 «Собрать сервер» и роли</h2><label class="f small">Недостающие роли бота'
                 f'</label><select name="mode"><option value="create"{" selected" if mode == "create" else ""}>'
                 f'Создавать только отмеченные ниже</option><option value="bind"{" selected" if mode == "bind" else ""}>'
                 f'Не создавать ни одной — у нас свои роли</option></select><input type="hidden" name="mks" '
                 f'value="{",".join(k for k, *_ in service)}">'
                 + (f'<p class="muted small" style="margin-top:12px">Этих уровней и доступов у вас пока нет. Отмеченные '
                    f'бот создаст при «Собрать сервер», неотмеченные — не нужны:</p><div class="need">{mk}</div>'
                    if missing else '<p class="muted small" style="margin-top:12px">Все уровни и доступы уже на ваших '
                                    'ролях — создавать нечего.</p>') + '</div>')
        intro = ('<div class="card"><h2>🎭 Ваша иерархия</h2><p class="muted">Бот берёт ВАШИ роли — ничего лишнего '
                 'не создаёт. Для каждой роли выбери <b>уровень</b> (где она в семье: руководство, старший, основной, '
                 'младший состав…) и <b>доступы</b> — что эта роль может делать через бота. На одном уровне может быть '
                 'сколько угодно ролей (например, «Капитан» и «Лейтенант» — оба старший состав); порядок внутри — как '
                 'в настройках сервера. Роли, где «бот не учитывает», — игровые, цветные и т.п.</p>'
                 '<p class="muted small">Доступы: ' + " · ".join(f"<b>{esc(n)}</b> — {esc(a)}"
                                                                 for _, n, a in layout.ACCESS) + '</p></div>')
        form = self.form(g, sess, "rolemap", f'<input type="hidden" name="rids" value="{rids}">'
                         f'<div class="card"><div class="sugbar"><h2 style="margin:0">Роли сервера</h2>{self.sug_btn(nsug)}</div>'
                         f'<div class="rl">{"".join(cards)}</div></div>{build}',
                         "Права бота сразу считаются по новым ролям")
        new = self.role_new_form(g, sess)
        adv = (f'<details class="card"><summary><b>⚙️ Расширенно: по ролям бота</b> <span class="muted small">'
               f'(название и цвет ролей, уведомления)</span></summary>{self.roles_advanced(g, sess)}</details>')
        return CSS + intro + new + form + adv + SUG_JS

    def sug_btn(self, n):
        return (f'<button type="button" class="btn ghost" data-sugbtn>💡 Расставить подсказки ({n})</button>'
                if n else "")

    def role_new_form(self, g, sess):
        from cogs.web import csrf_of
        presets = "".join(f'<option value="{k}">{esc(n)}</option>' for k, (n, _) in layout.PERM_PRESETS.items())
        return (f'<details class="card"><summary><b>➕ Создать роль</b> <span class="muted small">— сразу на сервере, '
                f'с уровнем и доступами</span></summary><form method="post" action="/g/{g.id}/rolenew">'
                f'<input type="hidden" name="csrf" value="{csrf_of(sess)}">'
                + (f'<input type="hidden" name="next" value="{esc(self.wiz_next)}">'.replace(
                    "step=channels", "step=roles") if getattr(self, "wiz_next", None) else "")
                + f'<div class="row2"><div><label class="f small">'
                f'Название (можно с эмодзи)</label><input type="text" name="name" maxlength="100" required '
                f'placeholder="🦅 Капитан"></div><div class="colw"><label class="f small">Цвет</label><input type="color" '
                f'name="color" value="#5865f2"></div></div><label class="f small">Уровень в семье</label><select '
                f'name="lv">{self.level_options("member", sess["u"] == g.owner_id)}</select><label class="f small">Доступы через бота</label>'
                f'{self.access_boxes("ac")}<label class="f small">Права в Discord</label><select name="perms">{presets}'
                f'</select><div class="acc" style="margin-top:10px"><label><input type="checkbox" name="hoist" '
                f'checked>показывать отдельно в списке</label><label><input type="checkbox" name="mention">можно '
                f'упоминать</label></div><div class="save"><span class="muted small">Роль встанет в иерархии по '
                f'уровню (ниже роли бота)</span><button class="btn" type="submit">➕ Создать</button></div></form>'
                f'</details>')

    async def save_rolemap(self, g, data):
        db = self.bot.db
        shown = {r.id: r for r in self.server_roles(g)}
        listed = [x for x in ids(data.get("rids")) if x in shown]
        if not listed:
            return [], None
        mapping = {}
        for rid in listed:
            lv = str(data.get(f"lv:{rid}") or "")
            lv = lv if lv in layout.LEVEL_KEY else ""
            acc = [a for a in vals(data, f"ac:{rid}") if a in layout.ACCESS_NAME]
            mapping[rid] = (lv, acc)
        changes = layout.apply_roles(db, g, mapping, {rid: shown[rid].position for rid in listed},
                                     {rid: shown[rid].name for rid in listed})
        mode = str(data.get("mode") or "")
        if mode in ("bind", "create") and mode != ("bind" if layout.bind_only(db, g) else "create"):
            db.gset(g.id, "build:roles", mode)
            changes.append("сборка: " + ("свои роли, ничего не создавать" if mode == "bind" else "создавать отмеченные"))
        want = set(vals(data, "mk"))
        # служебные (эфир, уведомления) — только те, что были в форме
        extra = [k for k in str(data.get("mks") or "").split(",") if k in layout.SERVICE_NAME]
        for key in layout.KEYS + extra:
            if any(g.get_role(x) for x in layout.key_ids(db, g, key)):
                continue
            off = key not in want
            if off != layout.role_off(db, g, key):
                if off:
                    db.gset(g.id, f"roleoff:{key}", 1)
                else:
                    db.gdel(g.id, f"roleoff:{key}")
                name = layout.LEVEL_NAME.get(next((lv for lv, _, k, _ in layout.LEVELS if k == key), ""), "") \
                    or layout.ACCESS_NAME.get(key) or layout.SERVICE_NAME.get(key, key)
                changes.append(f"{name}: " + ("не нужна" if off else "создать при сборке"))
        return changes, None

    def place_for(self, g, lv):
        """Позиция новой роли: сразу под самой низкой ролью уровнем выше, иначе — над ролями своего уровня и ниже."""
        cur = layout.current(self.bot.db, g)
        order = {l: i for i, (l, *_) in enumerate(layout.LEVELS)}
        mine = order.get(lv, len(order))
        higher, rest = [], []
        for r in self.server_roles(g):
            rl = cur.get(r.id, ("", []))[0]
            if not rl:
                continue
            (higher if order.get(rl, 99) < mine else rest).append(r.position)
        top = self.bot_top(g) or 10 ** 6
        if higher:
            p = min(higher) - 1
        elif rest:
            p = max(rest)
        else:
            return None
        p = min(p, top - 1)
        return p if p >= 1 else None

    async def h_role_new(self, request):
        from cogs.web import csrf_of
        import hmac
        sess = self.need(request)
        g = self.guild_for(request, sess)
        data = await read_form(request)
        back = f"/g/{g.id}?tab=roles"
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise web.HTTPFound(back + "&err=" + urllib.parse.quote("Форма устарела — обнови страницу"))
        name = " ".join(str(data.get("name") or "").split())[:100]
        if not name:
            raise web.HTTPFound(back + "&err=" + urllib.parse.quote("Нужно название роли"))
        lv = str(data.get("lv") or "")
        lv = lv if lv in layout.LEVEL_KEY else ""
        if lv == "leader" and sess["u"] != g.owner_id:
            raise web.HTTPFound(back + "&err=" + urllib.parse.quote("Роль уровня «Глава» создаёт только владелец "
                                                                    "сервера"))
        acc = [a for a in vals(data, "ac") if a in layout.ACCESS_NAME]
        col = str(data.get("color") or "")
        colour = discord.Colour(int(col[1:], 16)) if re.fullmatch(r"#[0-9a-fA-F]{6}", col) else discord.Colour.default()
        perms = layout.PERM_PRESETS.get(str(data.get("perms") or "none"), layout.PERM_PRESETS["none"])[1]
        pos = self.place_for(g, lv)
        try:
            role = await g.create_role(name=name, colour=colour, hoist=bool(data.get("hoist")),
                                       mentionable=bool(data.get("mention")),
                                       permissions=discord.Permissions(**perms), reason="Сайт-панель: новая роль")
        except discord.HTTPException as e:
            raise web.HTTPFound(back + "&err=" + urllib.parse.quote(f"Discord не дал создать роль ({e.status})"))
        if pos:
            try:
                await role.edit(position=pos, reason="Сайт-панель: место по уровню")
            except (discord.HTTPException, TypeError, ValueError):
                log.info("Новая роль %s: не встала на место %s", name, pos)
        cur = layout.current(self.bot.db, g)
        cur[role.id] = (lv, acc)
        all_roles = {r.id: r.position for r in self.server_roles(g)}
        all_roles.setdefault(role.id, pos or 1)
        layout.apply_roles(self.bot.db, g, {k: v for k, v in cur.items() if k in all_roles}, all_roles,
                           mark_off=False)
        text = f"новая роль «{name}»: {layout.describe(lv, acc)}"
        self.bot.spawn(self.announce(g, sess, [text]), name="web-announce")
        nxt = str(data.get("next") or "")
        if nxt.startswith(f"/g/{g.id}?tab=setup&step="):
            back = nxt  # из мастера — обратно на шаг «Роли»
        raise web.HTTPFound(back + "&saved=" + urllib.parse.quote("Роль создана: " + name))

    # ---------- каналы ----------
    def t_channels(self, g, sess):
        from core.webmeta import CHANNEL_PURPOSE
        db = self.bot.db
        chans = [c for c in getattr(g, "channels", []) or [] if is_text(c) or is_voice(c)]
        cur = layout.chan_current(db, g, lambda cid: g.get_channel(cid) is not None)
        purp = layout.purposes()

        def options(c):
            want = "voice" if is_voice(c) else "text"
            mine = cur.get(c.id, "")
            out, last = ['<option value="">— просто канал —</option>'], None
            for key, ctype, name, cat in purp:
                if ctype != want:
                    continue
                if cat != last:
                    if last is not None:
                        out.append("</optgroup>")
                    out.append(f'<optgroup label="{esc(cat)}">')
                    last = cat
                label = CHANNEL_PURPOSE.get(key, name).split(" — ")[0]
                out.append(f'<option value="{key}"{" selected" if key == mine else ""}>{esc(label)[:70]}</option>')
            if last is not None:
                out.append("</optgroup>")
            return "".join(out)

        groups = {}
        for c in chans:
            cat = getattr(c, "category", None)
            groups.setdefault((getattr(cat, "position", -1), getattr(cat, "id", 0), getattr(cat, "name", "")), []).append(c)
        rows, nsug, taken = [], 0, set(cur.values())
        ai = (setupwiz.saved(self.bot, g) or {}).get("channels") or {}
        for (_, _, cname), items in sorted(groups.items(), key=lambda x: x[0][0]):
            rows.append(f'<div class="cg">{esc(cname) or "Без категории"}</div>')
            for c in sorted(items, key=lambda c: (is_voice(c), c.position)):
                on = c.id in cur
                own = on and db.gget(g.id, f"chmap:{cur[c.id]}")
                tag = (' <span class="pill">создан ботом</span>' if on and not own else "")
                x = None if on else ai.get(str(c.id))
                if x:  # разбор ИИ главнее подсказки по названию
                    hint = x["key"] if x.get("key") not in taken else ""
                else:
                    hint = "" if on else layout.chan_hint(c.name, "voice" if is_voice(c) else "text", taken)
                if hint:
                    taken.add(hint)
                    nsug += 1
                rows.append(f'<div class="cr{" on" if on else ""}"><div style="display:flex;gap:6px;align-items:'
                            f'center;min-width:0"><span class="muted">{"🔊" if is_voice(c) else "#"}</span><input '
                            f'type="text" name="cn:{c.id}" maxlength="100" value="{esc(c.name)}" aria-label="Название">'
                            f'{tag}</div><select name="cc:{c.id}" aria-label="Для бота это"'
                            f'{f" data-sug={chr(34)}{hint}{chr(34)}" if hint else ""}>{options(c)}</select></div>')
        cids = ",".join(str(c.id) for c in chans)
        bound = set(cur.values())
        need, nkeys = [], []
        for key, ctype, name, cat in purp:
            if key in bound:
                continue
            nkeys.append(key)
            need.append(f'<label><input type="checkbox" name="need" value="{key}"'
                        f'{"" if layout.chan_off(db, g, key) else " checked"}><span><b>{esc(name)}</b><br><span '
                        f'class="muted small">{esc(CHANNEL_PURPOSE.get(key, ""))}</span></span></label>')
        need_card = (f'<div class="card"><h2>🏗 Чего у вас нет</h2><p class="muted small">Этих каналов бота на сервере '
                     f'нет. Отмеченные «Собрать сервер» создаст, неотмеченные — не нужны (бот их не создаст и сам не '
                     f'добавит). Если такой канал у вас есть под другим названием — просто выбери его выше.</p>'
                     f'<input type="hidden" name="need_keys" value="{",".join(nkeys)}">'
                     f'<div class="need">{"".join(need)}</div></div>') if need else ""
        intro = ('<div class="card"><h2>💬 Ваши каналы</h2><p class="muted">Все каналы сервера — текстовые и '
                 'голосовые. Справа выбери, <b>для чего этот канал боту</b>: куда слать объявления, где правила, какой '
                 'войс — собрание, а какой — собеседование. Любые названия и любые игры: «просто канал» бот не трогает, '
                 'но статистика и запись войса видят все войсы. Свои каналы бот не пересоздаёт и права в них не меняет. '
                 'Название меняется прямо здесь (Discord разрешает 2 переименования за 10 минут).</p></div>')
        form = self.form(g, sess, "chanmap", f'<input type="hidden" name="cids" value="{cids}"><div class="card">'
                         f'<div class="sugbar"><h2 style="margin:0">Каналы сервера</h2>{self.sug_btn(nsug)}</div>'
                         f'<div class="cl">{"".join(rows) or "<p class=muted>Каналов нет</p>"}</div></div>{need_card}',
                         "Назначения — сразу; названия — на сервере")
        adv = (f'<details class="card"><summary><b>⚙️ Расширенно: по каналам бота</b></summary>'
               f'{self.channels_advanced(g, sess)}</details>')
        return CSS + intro + form + adv + SUG_JS

    async def rename_channel(self, c, new, till):
        """Переименовать канал и не повесить страницу: на третий раз за 10 минут Discord не отказывает, а молча заставляет ждать.
        till — до какого момента (time.monotonic) ждём все каналы формы. → текст, почему не вышло, или None."""
        limit = "Discord разрешает 2 переименования канала за 10 минут — попробуй позже"
        now = time.monotonic()
        done = self.renames[c.id] = [t for t in self.renames.get(c.id, ()) if now - t < 600]
        if len(done) >= 2:
            return limit
        if till - now < 1:
            return "не успел, нажми «Сохранить» ещё раз"
        try:
            await asyncio.wait_for(c.edit(name=new, reason="Сайт-панель"), min(8, till - now))
        except asyncio.TimeoutError:
            return limit
        except discord.HTTPException as e:
            return f"Discord не дал переименовать ({e.status})"
        done.append(now)
        return None

    async def save_chanmap(self, g, data):
        db = self.bot.db
        listed = [g.get_channel(x) for x in ids(data.get("cids"))]
        listed = [c for c in listed if c is not None and (is_text(c) or is_voice(c))]
        if not listed:
            return [], None
        assign = {c.id: str(data.get(f"cc:{c.id}") or "") for c in listed}
        kinds = {c.id: "voice" if is_voice(c) else "text" for c in listed}
        names = {c.id: c.name for c in listed}
        want = set(vals(data, "need"))
        # «нужен» — только для назначений из списка «Чего у вас нет» (что в нём было — need_keys)
        need = {k: k in want for k in str(data.get("need_keys") or "").split(",") if k}
        changes, warns = layout.apply_channels(db, g, assign, {c.id for c in listed}, need, kinds, names)
        errs, till = [], time.monotonic() + 20
        for c in listed:
            new = " ".join(str(data.get(f"cn:{c.id}") or "").split())[:100]
            if new and new != c.name:
                was = c.name
                why = await self.rename_channel(c, new, till)
                if why:
                    errs.append(f"«{was}»: {why}")
                else:
                    changes.append(f"канал «{was}» → «{new}»")
        return changes + [f"⚠️ {x}" for x in warns + errs], None
