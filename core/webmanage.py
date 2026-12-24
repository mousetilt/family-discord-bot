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

import discord
from aiohttp import web

from . import warnlist
from .botcore import RoleError, role_why, warn_note
from .layout import is_admin, no_new_power
from .parse import as_id
from core.webform import form as read_form

ROLE_LIMIT = 60  # ролей сервера в форме


def role_fits(g, by, role):
    """Права роли не шире прав выдающего — иначе через роль можно получить больше, чем у тебя есть."""
    return is_admin(g, by) or role.permissions <= by.guild_permissions


def more_power(role):
    """Отказ из-за no_new_power — словами."""
    return f"у роли «{role.name}» больше прав на сервере, чем у тебя, — выдать её может администратор"


class ManagePages:
    # ---------- права ----------
    def actor(self, g, sess):
        """Вошедший на сайт как участник сервера (от его имени действуем) или None."""
        return g.get_member(int(sess.get("u") or 0))

    def editable_roles(self, g, by, m=None):
        """Роли сервера, которые можно выдавать/снимать: ниже роли бота и (кроме владельца) ниже роли вошедшего, с правами
        не шире, чем у него самого. m — чья карточка: роль с правами шире у него можно забрать (но не выдать)."""
        me = g.me
        top = getattr(getattr(me, "top_role", None), "position", 0)
        mine = 10 ** 6 if by is not None and by.id == g.owner_id else getattr(getattr(by, "top_role", None), "position", 0)
        out = []
        for r in sorted(g.roles, key=lambda x: -x.position):
            if r.is_default() or r.managed or r.position >= top or r.position >= mine:
                continue
            if by is None or not (role_fits(g, by, r) or (m is not None and r in m.roles)):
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
            on = bool(bot.key_roles(m, [k]))  # и дополнительные роли (rolex:) — тоже должность
            posts.append(f'<label class="chk"><input type="checkbox" name="post" value="{k}"{" checked" if on else ""}>'
                         f' {esc(v)}</label>')
        post = form("🎖 Должности (галочка — есть)", '<div class="chks">' + "".join(posts) + "</div>"
                    f'<input type="hidden" name="had" value="{",".join(["0", *(k for k in config.STAFF_POSTS if bot.key_roles(m, [k]))])}">'
                    '<input type="hidden" name="posts_sent" value="1">', "posts", "Сохранить должности") if posts else ""
        # роли сервера
        roles = self.editable_roles(g, by, m)
        rl = "".join(f'<label class="chk"><input type="checkbox" name="role" value="{r.id}"{" checked" if r in m.roles else ""}>'
                     f' {esc(r.name)}{"" if role_fits(g, by, r) else " <span class=muted>— только снять</span>"}</label>'
                     for r in roles)
        role = form("🎭 Роли сервера (ниже бота и тебя; с правами шире твоих — только снять)",
                    f'<div class="chks" style="max-height:260px;overflow:auto">{rl}</div>'
                    f'<input type="hidden" name="shown" value="{",".join(str(r.id) for r in roles)}">'
                    f'<input type="hidden" name="had" value="{",".join(["0", *(str(r.id) for r in roles if r in m.roles)])}">', "roles", "Сохранить роли") if rl else ""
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
        uid = as_id(request.match_info.get("uid"))
        if not uid:
            raise web.HTTPFound(f"/g/{g.id}?tab=roster")
        back = f"/g/{g.id}?tab=stats&u={uid}"
        data = await read_form(request)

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
                from . import quest
                if why := bot.rank_deny(by, m, key) or quest.rank_block(bot, m, key):
                    go(why.replace("`", ""))
                if (rr := bot.role(g, key)) is not None and not no_new_power(g, by, rr):
                    go("Нельзя: " + more_power(rr))
                await bot.set_rank(m, key, by, reason="Сайт")
                msg = f"{m.display_name} → {config.BASE_RANKS[key]}"
            elif do == "posts":
                want = set(data.getall("post", []))
                had = {x for x in str(data.get("had") or "").split(",") if x}  # что стояло, когда открывали карточку
                changes = []
                for k, v in config.STAFF_POSTS.items():
                    r = bot.role(g, k)
                    if r is None or (k in want) == bool(bot.key_roles(m, [k])) or (had and (k in want) == (k in had)):
                        continue
                    ok, why = bot.can_post(by, m, k)
                    if not ok:
                        changes.append(f"⛔ {v}: {why}")
                        continue
                    added = k in want
                    if added and not no_new_power(g, by, r):
                        changes.append(f"⛔ {v}: у роли больше прав на сервере, чем у тебя")
                        continue
                    try:
                        await bot.set_post(m, k, added, reason=f"Сайт: {by}")
                    except (RoleError, discord.HTTPException) as e:  # одна не вышла — остальные всё равно меняем
                        changes.append(f"❌ {v}: {role_why(e)}")
                        continue
                    await bot.log(g, f"🎖 {m.mention} — {'назначен на должность' if added else 'снята должность'} "
                                     f"**{v}** ({by.mention}, сайт)", "hrlog", 0x8E24AA)
                    bot.emit(g, "post", member=m, post=k, added=added, by=by)
                    changes.append(("+ " if added else "− ") + v)
                msg = f"Должности {m.display_name}: " + (", ".join(changes) or "без изменений")
            elif do == "roles":
                if not self.can_manage(g, sess["u"]):
                    go("Роли меняют владелец, Глава и заместитель")
                allowed = {r.id: r for r in self.editable_roles(g, by, m)}
                shown = {int(x) for x in str(data.get("shown") or "").split(",") if x.isdecimal()}
                want = {int(x) for x in data.getall("role", []) if str(x).isdecimal()}
                had = {int(x) for x in str(data.get("had") or "").split(",") if x.isdecimal()}
                if had:  # меняем только то, что человек сам отметил или снял: остальное могли поменять, пока карточка была открыта
                    want = {i for i in allowed if (i in want if (i in want) != (i in had) else allowed[i] in m.roles)}
                add = [r for i, r in allowed.items() if i in want and r not in m.roles and role_fits(g, by, r)]
                # снимаем то, с чего сняли галочку: роль, которой в форме не было (выдали только что), не трогаем
                rem = [r for i, r in allowed.items() if i not in want and r in m.roles
                       and (i in shown if shown else role_fits(g, by, r))]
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
                msg = f"Выговор {m.display_name} ({n}/{bot.num(g, 'warn_limit')})" + ("" if not warn_note(n) else
                                                                                      ". ⚠️ В канал выговоров написать не смог")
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
                ok, why = bot.can_unwarn(by, m.id)
                if not r or not ok:
                    go(why or "Выговор не найден")
                if not warnlist.lift(db, g.id, wid):
                    go("Этот выговор уже снят")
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

    # ---------- кто видит экзамены: руководство, кадры, рекрутеры ----------
    def can_exam(self, g, uid):
        from core import config
        m = g.get_member(int(uid or 0))
        if not m:
            return False
        return self.can_manage(g, uid) or bool(self.bot.has(m, config.HR))

    def can_skip(self, g, sess):
        """Кнопка «пропустить тест» — только совет, начальник кадров, старший состав (и Глава/замы)."""
        from core import config
        m = self.actor(g, sess)
        return bool(m is not None and self.bot.has(m, config.EXAM_SKIP))

    def exam_guild(self, request, sess):
        try:
            g = self.bot.get_guild(int(request.match_info["gid"]))
        except (KeyError, ValueError):
            g = None
        if not g or g not in self.bot.home_guilds or not self.can_exam(g, sess["u"]):
            raise web.HTTPFound("/")
        return g

    async def h_exam_page(self, request):
        """/exam/<id> — экзамены для рекрутёров и кадров (без остальной панели семьи)."""
        from cogs.web import esc
        sess = self.need(request)
        g = self.exam_guild(request, sess)
        self.q = request.query
        flash = ""
        if request.query.get("saved"):
            flash = f'<div class="flash">{esc(request.query.get("saved"))}</div>'
        if request.query.get("err"):
            flash += f'<div class="flash err">❌ {esc(request.query.get("err"))}</div>'
        body = (f'<div class="mod-h" style="margin-bottom:12px"><h1>🧠 Экзамены · {esc(g.name)}</h1>'
                f'<a class="btn ghost" href="/me/{g.id}">↩️ Мой профиль</a></div>{flash}'
                + self.t_exam(g, sess, base=f"/exam/{g.id}"))
        return self.html(self.page_of("Экзамены", body, sess))

    def t_exam(self, g, sess, base=None):
        from cogs.web import csrf_of, esc
        db = self.bot.db
        base = base or f"/g/{g.id}"
        csrf = csrf_of(sess)
        can_skip = self.can_skip(g, sess)
        skip_url = f"/exam/{g.id}/skip" if can_skip else ""

        def skip_btn(uid, label="⏭ Пропустить тест"):
            if not can_skip:
                return ""
            return (f'<form method="post" action="{skip_url}" style="display:inline"><input type="hidden" name="csrf" '
                    f'value="{csrf}"><input type="hidden" name="uid" value="{uid}"><input type="hidden" name="back" '
                    f'value="{esc(base)}"><button class="btn ghost sm">{label}</button></form>')
        try:
            rows = db.all("SELECT id, user_id, score, total, passed, training, created_at, details FROM exam_attempts "
                          "WHERE guild_id=? ORDER BY id DESC LIMIT 40", g.id)
        except Exception:  # noqa: BLE001
            rows = []
        hist = "".join(
            f'<tr><td>{esc((r["created_at"] or "")[:16].replace("T", " "))}</td><td>{esc(self.name_of(g, r["user_id"]))}'
            f'</td><td>{r["score"]}/{r["total"]}</td><td>'
            f'{"🎓 тренировка" if r["training"] else ("✅ сдал" if r["passed"] else "❌ не сдал")}</td><td>'
            + (f'<a href="/exam/{g.id}/a/{r["id"]}">ответы →</a>' if r["details"] else '<span class="muted">—</span>')
            + '</td></tr>' for r in rows) or '<tr><td colspan="5" class="muted">Попыток пока не было</td></tr>'
        # застряли на тесте или не сдали (заявка не дошла до вопросов о себе)
        try:
            stuck = db.all("SELECT id, user_id, status, exam_score, exam_total, created_at FROM applications WHERE "
                           "guild_id=? AND status IN ('exam','exam_failed') AND (situational IS NULL OR situational='') "
                           "AND COALESCE(exam_skipped,0)=0 ORDER BY id DESC LIMIT 20", g.id)
        except Exception:  # noqa: BLE001
            stuck = []
        st = "".join(f'<tr><td>№{r["id"]}</td><td>{esc(self.name_of(g, r["user_id"]))}</td><td>'
                     f'{"❌ не сдал " + str(r["exam_score"]) + "/" + str(r["exam_total"]) if r["status"] == "exam_failed" else "на тесте / не закончил"}'
                     f'</td><td>{skip_btn(r["user_id"])}</td></tr>' for r in stuck)
        note = ("Пропустить тест — человек сразу перейдёт к вопросам о себе, заявка придёт как обычно (принимать её "
                "всё равно вам)." if can_skip else "Пропустить тест могут совет семьи, начальник отдела кадров и "
                "старший состав.")
        stuck_html = (f'<div class="card"><h2>⏳ На тесте или не сдали</h2><p class="muted small">{note}</p><div class="tbl"><table>{st}</table></div></div>' if st else "")
        # заранее: гости сервера без ролей семьи — новые сверху
        guests = [m for m in g.members if not m.bot and not self.bot.in_family(m)]
        guests.sort(key=lambda m: getattr(m, "joined_at", None) or 0, reverse=True)
        opts = "".join(f'<option value="{m.id}">{esc(m.display_name)}</option>' for m in guests[:150])
        pre = (f'<form class="card" method="post" action="{skip_url}"><input type="hidden" name="csrf" value="{csrf}">'
               f'<input type="hidden" name="back" value="{esc(base)}"><h2>⏭ Разрешить без теста заранее</h2><p class="muted '
               f'small">Человек ещё не подал заявку (например, только зашёл, роль «Гость»). Когда подаст — теста не '
               f'будет, сразу вопросы о себе.</p><select name="uid">{opts}</select><div class="btns"><button class="btn" '
               f'type="submit">Разрешить без теста</button></div></form>' if opts and can_skip else "")
        js = (f'<script>(function(){{var box=document.getElementById("live"),CS={__import__("json").dumps(csrf)},'
              f'SK={__import__("json").dumps(skip_url)},BK={__import__("json").dumps(base)};function e(s){{var d=document.'
              f'createElement("div");d.textContent=s==null?"":String(s);return d.innerHTML}}function draw(list){{if(!list.'
              f'length){{box.innerHTML=\'<p class="muted">Сейчас никто не проходит тест. Страница обновится сама, как '
              f'только начнут.</p>\';return}}box.innerHTML=list.map(function(s){{var q=s.qs.map(function(x){{if(x.state=='
              f'"now")return \'<li><b>⏳ \'+e(x.q)+\'</b><div class="muted small">\'+x.options.map(e).join(" · ")+'
              f'\'</div></li>\';return \'<li>\'+(x.state=="ok"?"✅ ":"❌ ")+e(x.q)+\'<div class="muted small">ответил: \''
              f'+e(x.picked)+(x.state=="bad"?" · верно: "+e(x.right):"")+\'</div></li>\'}}).join("");var m=Math.floor('
              f's.left/60),sec=("0"+s.left%60).slice(-2);var sk=(s.training||!SK)?"":\'<form method="post" action="\'+SK+\'" '
              f'style="display:inline"><input type="hidden" name="csrf" value="\'+CS+\'"><input type="hidden" name="uid" '
              f'value="\'+s.uid+\'"><input type="hidden" name="back" value="\'+e(BK)+\'"><button class="btn ghost sm">'
              f'⏭ Пропустить тест</button></form>\';return \'<div class="card"><div class="mod-h"><h2>\'+e(s.name)+'
              f'(s.training?" · тренировка":"")+\'</h2><span class="pill">вопрос \'+Math.min(s.idx+1,s.total)+" из "+'
              f's.total+\'</span></div><p>✅ \'+s.right+\' · ❌ \'+s.wrong+\' · нужно \'+s.need+\' · ⏱ \'+m+":"+sec+'
              f'\'</p><ol>\'+q+\'</ol>\'+sk+\'</div>\'}}).join("")}}function tick(){{fetch(BK+"/exam.json",'
              f'{{credentials:"same-origin"}}).then(function(r){{return r.json()}}).then(draw).catch(function(){{}})}}'
              f'tick();setInterval(tick,3000)}})()</script>')
        return (f'<div class="card"><h2>🧠 Экзамен — прямо сейчас</h2><p class="muted small">Видно, на каком вопросе '
                f'человек, что ответил, где ошибся и сколько осталось времени. Обновляется само каждые 3 секунды.</p>'
                f'<div id="live"><p class="muted">Загружаю…</p></div></div>{stuck_html}{pre}'
                f'<div class="card"><h2>Последние попытки</h2><div class="tbl"><table><tr><th>Когда</th><th>Кто</th>'
                f'<th>Счёт</th><th>Итог</th><th></th></tr>{hist}</table></div></div>{js}')

    async def h_exam_json(self, request):
        sess = self.need(request)
        g = self.exam_guild(request, sess)
        return web.json_response(self.exam_state(g))

    async def h_exam_skip(self, request):
        from cogs.web import csrf_of
        sess = self.need(request)
        g = self.exam_guild(request, sess)
        data = await read_form(request)
        back = str(data.get("back") or f"/exam/{g.id}")
        if not back.startswith((f"/exam/{g.id}", f"/g/{g.id}")):
            back = f"/exam/{g.id}"
        back += "?tab=exam" if back.startswith("/g/") else ""
        sep = "&" if "?" in back else "?"
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise web.HTTPFound(back + sep + "err=" + urllib.parse.quote("Форма устарела — обнови страницу"))
        apps, by = self.bot.get_cog("Applications"), self.actor(g, sess)
        uid = as_id(data.get("uid"))
        if apps is None or by is None or not uid:
            raise web.HTTPFound(back + sep + "err=" + urllib.parse.quote("Не получилось"))
        msg = await apps.skip_exam(g, uid, by)
        if not msg.startswith("✅"):  # отказ (кнопка рекрутёрам скрыта, а адрес доступен) — в журнал «пропущен» не пишем
            raise web.HTTPFound(back + sep + "err=" + urllib.parse.quote(msg.lstrip("⛔❌ ")))
        try:
            await self.announce(g, sess, [f"Тест пропущен: {self.name_of(g, uid)}"])
        except Exception:  # noqa: BLE001
            pass
        raise web.HTTPFound(back + sep + "saved=" + urllib.parse.quote(msg))

    async def h_exam_attempt(self, request):
        """Одна попытка: каждый вопрос, что ответил, верный ответ."""
        import json as _json

        from cogs.web import esc
        sess = self.need(request)
        g = self.exam_guild(request, sess)
        aid = as_id(request.match_info.get("aid")) or 0
        r = self.bot.db.one("SELECT * FROM exam_attempts WHERE guild_id=? AND id=?", g.id, aid)
        if not r:
            raise web.HTTPFound(f"/exam/{g.id}")
        try:
            items = _json.loads(r["details"] or "[]")
        except ValueError:
            items = []
        li = []
        for i, x in enumerate(items, 1):
            ok = x.get("picked") == x.get("correct")
            opts = x.get("options") or []
            picked = opts[x["picked"]] if isinstance(x.get("picked"), int) and 0 <= x["picked"] < len(opts) else "—"
            right = opts[x["correct"]] if isinstance(x.get("correct"), int) and 0 <= x["correct"] < len(opts) else "—"
            li.append(f'<div class="card"><b>{i}. {"✅" if ok else "❌"} {esc(x.get("q"))}</b><div class="muted small">'
                      f'{esc(x.get("topic") or "")}</div><p>Ответил: <b>{esc(picked)}</b>'
                      + ("" if ok else f'<br>Верно: <b>{esc(right)}</b>') + '</p></div>')
        head = (f'<div class="mod-h" style="margin-bottom:12px"><h1>🧠 {esc(self.name_of(g, r["user_id"]))} · '
                f'{r["score"]}/{r["total"]} {"✅ сдал" if r["passed"] else "❌ не сдал"}</h1><a class="btn ghost" '
                f'href="/exam/{g.id}">↩️ Ко всем</a></div><p class="muted">{esc((r["created_at"] or "")[:16].replace("T", " "))}'
                f'{" · тренировка" if r["training"] else ""}</p>')
        body = head + ("".join(li) or '<p class="muted">Подробностей нет — попытка была до обновления.</p>')
        return self.html(self.page_of("Попытка экзамена", body, sess))
