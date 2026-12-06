# -*- coding: utf-8 -*-
"""Сайт: управление человеком и экзамен вживую.

* Карточка человека (`/g/<id>?tab=stats&u=<uid>`) у руководства → блок «🛠 Управление»: ранг, должности, роли сервера,
  отпуск (любой срок, бессрочно), работа в игре, выговор (+штраф), снять выговор. POST `/g/<id>/manage/<uid>`
  (`do=…`). Всё через те же функции, что и команды Discord (`set_rank`, `can_post`, `give_warn`,
  `Staff.start_vacation`, `Jobs.set_job`) и с теми же проверками прав — от имени ВОШЕДШЕГО на сайт человека
  (`by` = его Member на сервере). Каждое действие — в журнал сайта (`announce`).
* Вкладка «🧠 Экзамен» (`t_exam`): кто проходит тест прямо сейчас (`Applications.sessions` в памяти) — вопрос, ответы
  (верно/нет), время; обновляется сама каждые 3 с через `/g/<id>/exam.json`. Ниже — последние попытки из базы.
Подмешивается в Web."""
import hmac
import time
import urllib.parse

from aiohttp import web

ROLE_LIMIT = 60  # ролей сервера в форме


class ManagePages:
    # ---------- права ----------
    def actor(self, g, sess):
        """Вошедший на сайт как участник сервера (от его имени действуем) или None."""
        return g.get_member(int(sess.get("u") or 0))

    def editable_roles(self, g, by):
        """Роли сервера, которые можно выдавать/снимать: ниже роли бота и (кроме владельца) ниже роли вошедшего."""
        me = g.me
        top = getattr(getattr(me, "top_role", None), "position", 0)
        mine = 10 ** 6 if by is not None and by.id == g.owner_id else getattr(getattr(by, "top_role", None), "position", 0)
        out = []
        for r in sorted(g.roles, key=lambda x: -x.position):
            if r.is_default() or r.managed or r.position >= top or r.position >= mine:
                continue
            out.append(r)
        return out[:ROLE_LIMIT]

    # ---------- блок на карточке человека ----------
    def manage_block(self, g, sess, uid):
        from cogs.web import csrf_of, esc
        from core import config
        m = g.get_member(int(uid or 0))
        by = self.actor(g, sess)
        if m is None or m.bot or by is None:
            return ""
        db, bot = self.bot.db, self.bot
        csrf = csrf_of(sess)
        act = f"/g/{g.id}/manage/{m.id}"

        def form(title, inner, do, btn, cls="btn sm"):
            return (f'<form method="post" action="{act}" class="mform"><input type="hidden" name="csrf" value="{csrf}">'
                    f'<input type="hidden" name="do" value="{do}"><label class="f">{title}</label>{inner}'
                    f'<div class="btns"><button class="{cls}" type="submit">{btn}</button></div></form>')

        # ранг
        cur = next((k for k in config.BASE_RANKS if (r := bot.role(g, k)) is not None and r in m.roles), None)
        ropts = "".join(f'<option value="{k}"{" selected" if k == cur else ""}>{esc(v)}</option>'
                        for k, v in config.BASE_RANKS.items())
        rank = form("🔁 Ранг", f'<select name="rank">{ropts}</select>', "rank", "Сменить ранг")
        # должности
        posts = []
        for k, v in config.STAFF_POSTS.items():
            r = bot.role(g, k)
            if r is None:
                continue
            on = r in m.roles
            posts.append(f'<label class="chk"><input type="checkbox" name="post" value="{k}"{" checked" if on else ""}>'
                         f' {esc(v)}</label>')
        post = form("🎖 Должности (галочка — есть)", '<div class="chks">' + "".join(posts) + "</div>"
                    '<input type="hidden" name="posts_sent" value="1">', "posts", "Сохранить должности") if posts else ""
        # роли сервера
        roles = self.editable_roles(g, by)
        rl = "".join(f'<label class="chk"><input type="checkbox" name="role" value="{r.id}"{" checked" if r in m.roles else ""}>'
                     f' {esc(r.name)}</label>' for r in roles)
        role = form("🎭 Роли сервера (только те, что ниже бота и тебя)",
                    f'<div class="chks" style="max-height:260px;overflow:auto">{rl}</div>'
                    '<input type="hidden" name="roles_sent" value="1">', "roles", "Сохранить роли") if rl else ""
        # отпуск
        vac = db.one("SELECT until, reason FROM vacations WHERE guild_id=? AND user_id=?", g.id, m.id)
        if vac:
            till = str(vac["until"] or "")[:10]
            vnow = (f'<p class="muted small">🌙 Сейчас в отпуске до {esc(till)}: {esc(vac["reason"] or "")}</p>')
            vend = form("", vnow, "vac_end", "👋 Вернуть из отпуска", "btn ghost sm")
        else:
            vend = ""
        vform = form("🌴 Отпуск (любой срок)", '<input type="text" name="until" maxlength="60" placeholder="14 · 3 месяца '
                     '· до 15.03.2027 · бессрочно (армия)" required><input type="text" name="reason" maxlength="200" '
                     'placeholder="Причина: армия, учёба, работа…">', "vac", "Оформить отпуск")
        # работа
        job_html = ""
        try:
            from cogs.jobs import jobs_of
            jobs = jobs_of(bot, g)
            j = db.one("SELECT job, post FROM member_jobs WHERE guild_id=? AND user_id=?", g.id, m.id)
            curj = j["job"] if j else ""
            jopts = '<option value="">— не отмечен —</option>' + "".join(
                f'<option value="{esc(x)}"{" selected" if x == curj else ""}>{esc(x)}</option>' for x in jobs)
            if curj and curj not in jobs:
                jopts += f'<option value="{esc(curj)}" selected>{esc(curj)}</option>'
            job_html = form("💼 Где работает в игре", f'<select name="job">{jopts}</select><input type="text" name="jpost" '
                            f'maxlength="60" placeholder="Должность там (необязательно)" value="{esc((j["post"] if j else "") or "")}">',
                            "job", "Сохранить работу")
        except Exception:  # noqa: BLE001 — модуль работы не загружен
            job_html = ""
        # выговоры
        warns = db.all("SELECT id, reason, created_at FROM warns WHERE guild_id=? AND user_id=? AND active=1 "
                       "ORDER BY id DESC LIMIT 10", g.id, m.id)
        wl = "".join(f'<form method="post" action="{act}" class="wrow"><input type="hidden" name="csrf" value="{csrf}">'
                     f'<input type="hidden" name="do" value="unwarn"><input type="hidden" name="wid" value="{w["id"]}">'
                     f'<span>🔴 №{w["id"]} · {esc((w["created_at"] or "")[:10])} · {esc(w["reason"] or "")}</span>'
                     f'<button class="btn ghost sm">⚪ Снять</button></form>' for w in warns)
        warn = form("⚖️ Выговор", '<input type="text" name="reason" maxlength="300" required placeholder="Причина">'
                    '<input type="text" name="fine" maxlength="20" placeholder="Штраф, например 30к (необязательно)">',
                    "warn", "Выдать выговор", "btn sm danger") + (f'<div class="muted small" style="margin-top:8px">'
                                                                  f'Активные выговоры:</div>{wl}' if wl else "")
        css = ('<style>.mgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:14px}'
               '.mform{display:flex;flex-direction:column;gap:6px}.chks{display:flex;flex-direction:column;gap:4px}'
               '.wrow{display:flex;gap:8px;align-items:center;justify-content:space-between;margin-top:6px}'
               '.btn.danger{background:#c0392b;color:#fff}</style>')
        return (f'{css}<details class="card" open><summary><h2 style="display:inline">🛠 Управление: '
                f'{esc(m.display_name)}</h2></summary><p class="muted small">Действуешь от своего имени в Discord — '
                f'с теми же правами, что и в командах бота. Всё пишется в журнал.</p><div class="mgrid">'
                f'<div class="card">{rank}</div>' + (f'<div class="card">{post}</div>' if post else "")
                + f'<div class="card">{vform}{vend}</div>' + (f'<div class="card">{job_html}</div>' if job_html else "")
                + f'<div class="card">{warn}</div>' + (f'<div class="card">{role}</div>' if role else "")
                + '</div></details>')

    async def h_manage(self, request):
        from cogs.web import csrf_of
        from core import config
        sess = self.need(request)
        g = self.guild_for(request, sess)
        try:
            uid = int(request.match_info["uid"])
        except (KeyError, ValueError):
            raise web.HTTPFound(f"/g/{g.id}?tab=roster")
        back = f"/g/{g.id}?tab=stats&u={uid}"
        data = await request.post()

        def go(err=None, ok=None):
            q = ("&err=" + urllib.parse.quote(err)) if err else ("&saved=" + urllib.parse.quote(ok or "Готово"))
            raise web.HTTPFound(back + q)
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            go("Форма устарела — обнови страницу")
        bot, db = self.bot, self.bot.db
        by, m = self.actor(g, sess), g.get_member(uid)
        if by is None:
            go("Тебя нет на этом сервере — действовать от твоего имени нельзя")
        if m is None or m.bot:
            go("Человека нет на сервере")
        do = str(data.get("do") or "")
        msg = None
        try:
            if do == "rank":
                key = str(data.get("rank") or "")
                if key not in config.BASE_RANKS:
                    go("Нет такого ранга")
                if m.id == by.id:
                    go("Себе ранг не меняют")
                if not bot.has(by, config.LEAD + ["hr_head"]) or not bot.outranks(by, m):
                    go("Нет прав: ранг меняют руководство и начальник кадров, и только тем, кто ниже")
                await bot.set_rank(m, key, by, reason="Сайт")
                msg = f"{m.display_name} → {config.BASE_RANKS[key]}"
            elif do == "posts":
                want = set(data.getall("post", []))
                changes = []
                for k, v in config.STAFF_POSTS.items():
                    r = bot.role(g, k)
                    if r is None or (k in want) == (r in m.roles):
                        continue
                    ok, why = bot.can_post(by, m, k)
                    if not ok:
                        changes.append(f"⛔ {v}: {why}")
                        continue
                    added = k in want
                    await (m.add_roles(r, reason=f"Сайт: {by}") if added else m.remove_roles(r, reason=f"Сайт: {by}"))
                    await bot.log(g, f"🎖 {m.mention} — {'назначен на должность' if added else 'снята должность'} "
                                     f"**{v}** ({by.mention}, сайт)", "hrlog", 0x8E24AA)
                    bot.emit(g, "post", member=m, post=k, added=added, by=by)
                    changes.append(("+ " if added else "− ") + v)
                msg = f"Должности {m.display_name}: " + (", ".join(changes) or "без изменений")
            elif do == "roles":
                if not self.can_manage(g, sess["u"]):
                    go("Роли меняют владелец, Глава и заместитель")
                allowed = {r.id: r for r in self.editable_roles(g, by)}
                want = {int(x) for x in data.getall("role", []) if str(x).isdigit()}
                add = [r for i, r in allowed.items() if i in want and r not in m.roles]
                rem = [r for i, r in allowed.items() if i not in want and r in m.roles]
                if add:
                    await m.add_roles(*add, reason=f"Сайт: {by}")
                if rem:
                    await m.remove_roles(*rem, reason=f"Сайт: {by}")
                if add or rem:
                    await bot.log(g, f"🎭 {m.mention}: роли " + ", ".join([f"+{r.name}" for r in add] +
                                                                         [f"−{r.name}" for r in rem]) + f" ({by.mention}, сайт)")
                msg = f"Роли {m.display_name}: +{len(add)} −{len(rem)}"
            elif do in ("vac", "vac_end"):
                st = bot.get_cog("Staff")
                if st is None:
                    go("Модуль кадров не загружен")
                if do == "vac":
                    res = await st.start_vacation(g, m, None, str(data.get("reason") or "")[:200] or None,
                                                  str(data.get("until") or "")[:60], by=by)
                else:
                    if not st.may_vacation(by, m):
                        go("Вернуть из отпуска другого может только руководство или кадры")
                    res = await st.end_vacation(g, m)
                if res.startswith(("⛔", "❌")) or res.startswith("Только"):
                    go(res.lstrip("⛔❌ "))
                msg = f"{m.display_name}: {res}"
            elif do == "job":
                jb = bot.get_cog("Jobs")
                if jb is None:
                    go("Модуль «кто где работает» не загружен")
                if not bot.has(by, config.LEAD + ["senior", "hr_head"]) and by.id != m.id:
                    go("Отмечать работу другим может руководство")
                job = str(data.get("job") or "").strip()[:40]
                if not job:
                    db.q("DELETE FROM member_jobs WHERE guild_id=? AND user_id=?", g.id, m.id)
                    msg = f"{m.display_name}: работа снята"
                else:
                    jb.set_job(g, m.id, job, str(data.get("jpost") or "").strip()[:60] or None)
                    msg = f"{m.display_name}: работает — {job}"
                try:
                    await jb.refresh(g)
                except Exception:  # noqa: BLE001
                    pass
            elif do == "warn":
                if not bot.has(by, config.LEAD + ["hr_head"]) or not bot.outranks(by, m):
                    go("Нет прав: выговор выдают руководство и начальник кадров тем, кто ниже")
                reason = str(data.get("reason") or "").strip()[:300]
                if len(reason) < 2:
                    go("Укажи причину")
                n = await bot.give_warn(g, m, by, reason + " (сайт)")
                msg = f"Выговор {m.display_name} ({n}/{bot.num(g, 'warn_limit')})"
                fine = str(data.get("fine") or "").strip()
                tr = bot.get_cog("Treasury")
                if fine and tr:
                    res = await tr.speech(g, by, {"type": "fine_add", "amount": fine, "reason": reason}, m)
                    msg += " · " + str(res)[:120]
            elif do == "unwarn":
                if not bot.has(by, config.LEAD):
                    go("Снимают выговоры только руководство")
                wid = int(data.get("wid") or 0)
                r = db.one("SELECT * FROM warns WHERE guild_id=? AND id=? AND user_id=?", g.id, wid, m.id)
                if not r:
                    go("Выговор не найден")
                db.q("UPDATE warns SET active=0 WHERE id=?", wid)
                await bot.log(g, f"⚪ Снят выговор №{wid} с {m.mention} ({by.mention}, сайт)", "warns")
                msg = f"Снят выговор №{wid} с {m.display_name}"
            else:
                go("Неизвестное действие")
        except web.HTTPException:
            raise
        except Exception as e:  # noqa: BLE001 — Discord не дал (права бота/иерархия)
            go(f"Discord не дал это сделать: {str(e)[:120]}")
        try:
            await self.announce(g, sess, [msg])
        except Exception:  # noqa: BLE001
            pass
        go(ok=msg)

    # ---------- экзамен вживую ----------
    def exam_state(self, g):
        """Тесты, которые идут прямо сейчас (из памяти Applications)."""
        apps = self.bot.get_cog("Applications")
        out = []
        for (gid, uid), s in list(getattr(apps, "sessions", {}).items()) if apps else []:
            if gid != g.id:
                continue
            m = g.get_member(uid)
            total = len(s.questions)
            right = sum(1 for q, a in zip(s.questions, s.answers) if q["correct"] == a)
            try:
                left = max(0, int(s.time_min * 60 - (time.time() - s.started.timestamp())))
            except Exception:  # noqa: BLE001
                left = 0
            qs = []
            for i, q in enumerate(s.questions):
                if i < len(s.answers):
                    a = s.answers[i]
                    qs.append({"q": q["q"], "state": "ok" if a == q["correct"] else "bad",
                               "picked": q["options"][a] if 0 <= a < len(q["options"]) else "?",
                               "right": q["options"][q["correct"]]})
                elif i == len(s.answers):
                    qs.append({"q": q["q"], "state": "now", "options": q["options"]})
            out.append({"uid": uid, "name": getattr(m, "display_name", str(uid)), "idx": s.idx, "total": total,
                        "right": right, "wrong": len(s.answers) - right, "need": s.need(), "left": left,
                        "training": bool(s.training), "app": s.app_id, "qs": qs})
        return out

    def t_exam(self, g, sess):
        from cogs.web import esc
        db = self.bot.db
        try:
            rows = db.all("SELECT user_id, score, total, passed, training, created_at FROM exam_attempts "
                          "WHERE guild_id=? ORDER BY id DESC LIMIT 25", g.id)
        except Exception:  # noqa: BLE001
            rows = []
        hist = "".join(f'<tr><td>{esc((r["created_at"] or "")[:16].replace("T", " "))}</td><td>'
                       f'{esc(self.name_of(g, r["user_id"]))}</td><td>{r["score"]}/{r["total"]}</td><td>'
                       f'{"🎓 тренировка" if r["training"] else ("✅ сдал" if r["passed"] else "❌ не сдал")}</td></tr>'
                       for r in rows) or '<tr><td colspan="4" class="muted">Попыток пока не было</td></tr>'
        js = (f'<script>(function(){{var box=document.getElementById("live");function e(s){{var d=document.createElement'
              f'("div");d.textContent=s==null?"":String(s);return d.innerHTML}}function draw(list){{if(!list.length){{box.'
              f'innerHTML=\'<p class="muted">Сейчас никто не проходит тест. Страница обновится сама, как только начнут.'
              f'</p>\';return}}box.innerHTML=list.map(function(s){{var q=s.qs.map(function(x,i){{if(x.state=="now")'
              f'return \'<li><b>⏳ \'+e(x.q)+\'</b><div class="muted small">\'+x.options.map(e).join(" · ")+\'</div></li>\';'
              f'return \'<li>\'+(x.state=="ok"?"✅ ":"❌ ")+e(x.q)+\'<div class="muted small">ответил: \'+e(x.picked)+'
              f'(x.state=="bad"?" · верно: "+e(x.right):"")+\'</div></li>\'}}).join("");var m=Math.floor(s.left/60),'
              f'sec=("0"+s.left%60).slice(-2);return \'<div class="card"><div class="mod-h"><h2>\'+e(s.name)+'
              f'(s.training?" · тренировка":"")+\'</h2><span class="pill">вопрос \'+Math.min(s.idx+1,s.total)+" из "+'
              f's.total+\'</span></div><p>✅ \'+s.right+\' · ❌ \'+s.wrong+\' · нужно \'+s.need+\' · ⏱ \'+m+":"+sec+'
              f'\'</p><ol>\'+q+\'</ol></div>\'}}).join("")}}function tick(){{fetch("/g/{g.id}/exam.json",'
              f'{{credentials:"same-origin"}}).then(function(r){{return r.json()}}).then(draw).catch(function(){{}})}}'
              f'tick();setInterval(tick,3000)}})()</script>')
        return (f'<div class="card"><h2>🧠 Экзамен — прямо сейчас</h2><p class="muted small">Видно, на каком вопросе '
                f'человек, что ответил и сколько осталось времени. Обновляется само каждые 3 секунды.</p>'
                f'<div id="live"><p class="muted">Загружаю…</p></div></div><div class="card"><h2>Последние попытки</h2>'
                f'<div class="tbl"><table><tr><th>Когда</th><th>Кто</th><th>Счёт</th><th>Итог</th></tr>{hist}'
                f'</table></div></div>{js}')

    async def h_exam_json(self, request):
        sess = self.need(request)
        g = self.guild_for(request, sess)
        return web.json_response(self.exam_state(g))
