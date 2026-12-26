# -*- coding: utf-8 -*-
"""Настройки семьи без правки кода.
/ии ключ     — семья вставляет СВОЙ ключ Groq / Gemini (бесплатно) и/или Claude (платно) — модалка, бот проверяет
/ии основной — какой провайдер главный (по умолчанию бесплатный; Claude — только по выбору)
/ии статус   — какой ИИ работает у семьи, модели и сколько запросов потрачено сегодня
/ии удалить  — убрать ключи семьи
/настройки   — дерево модулей: модуль целиком и его отдельные действия (mod:<модуль>:<действие>)
На домашнем сервере ИИ работает на ключах хоста; у остальных семей — только на своих (без ключа ИИ выключен)."""
import logging

import discord
from discord import app_commands
from discord.ext import commands

from core import config, livepanel, secret
from core.ai import AI, KEYED, NAMES
from core.family import MODULES, NUMBER_GROUPS, NUMBERS, TEXTS, action_on, module_on, set_action, set_module
from core.family import text as family_text

log = logging.getLogger("family-bot.control")
PROVIDERS = {"groq": "Groq — console.groq.com → API Keys", "gemini": "Gemini — aistudio.google.com → Get API key",
             "claude": "Claude (платно) — console.anthropic.com → API Keys"}


def mask(key):
    key = key or ""
    return f"{key[:4]}…{key[-4:]}" if len(key) > 10 else "задан"


def allowed(bot, inter):
    return bool(inter.guild) and (inter.user.id == inter.guild.owner_id or bot.has(inter.user, ["leader", "deputy"]))


class KeyModal(discord.ui.Modal, title="Ключи ИИ семьи"):
    groq = discord.ui.TextInput(label="Groq API key (console.groq.com)", required=False, max_length=200,
                                placeholder="gsk_… · пусто — не менять · «-» — удалить")
    gemini = discord.ui.TextInput(label="Gemini API key (aistudio.google.com)", required=False, max_length=200,
                                  placeholder="AIza… · пусто — не менять · «-» — удалить")
    claude = discord.ui.TextInput(label="Claude API key — платно (anthropic.com)", required=False,
                                  max_length=200, placeholder="sk-ant-… · пусто — не менять · «-» — удалить")

    def __init__(self, bot):
        super().__init__()
        self.bot = bot

    async def on_submit(self, inter: discord.Interaction):
        await inter.response.defer(ephemeral=True, thinking=True)
        g, db, out = inter.guild, self.bot.db, []
        for prov, field in (("groq", self.groq), ("gemini", self.gemini), ("claude", self.claude)):
            val = "".join((field.value or "").split())
            if not val:
                continue
            if val == "-":
                db.gdel(g, f"ai:{prov}")
                out.append(f"🗑 {NAMES[prov]}: ключ удалён")
                continue
            err = await AI(db, keys={prov: val}, scope=g.id).probe(prov)
            if err:
                out.append(f"❌ {NAMES[prov]}: ключ не сохранён — {err}")
                continue
            secret.write(db, f"ai:{prov}", val, g)
            out.append(f"✅ {NAMES[prov]}: ключ проверен и сохранён ({mask(val)})")
        if not out:
            out.append("Ничего не изменилось — все поля пустые.")
        ai = self.bot.ai_for(g)
        out.append(f"\nСейчас у семьи: **{ai.name if ai.on else 'ИИ выключен'}**"
                   + (f" (резерв — {NAMES[ai.backup]})" if ai.on and ai.backup else ""))
        if ai.tight and "gemini" not in ai.keys:
            out.append("У бесплатного Groq маленький лимит (8000 токенов в минуту): руководству помощник отвечает примерно раз в "
                       "минуту и видит меньше людей и каналов. Добавь ещё и ключ Gemini — он тоже бесплатный.")
        if "claude" in ai.keys and not ai.is_claude:
            out.append("Claude подключён, но основной — бесплатный. Сделать Claude основным: `/ии основной`.")
        log.warning("ИИ-ключи семьи на «%s» изменены (%s)", g.name, inter.user)
        await inter.followup.send("\n".join(out), ephemeral=True)


# ─────────────── дерево модулей (/настройки и шаг «Модули» мастера) ───────────────
TEXT_MAX = 1900  # у Discord сообщение — до 2000 знаков, длиннее он не принимает вовсе


def fit(head, rows):
    """Заголовок + строки в одно сообщение: не влезли — укорачиваем самые длинные строки, ни одну не теряем."""
    head = list(head)
    room = TEXT_MAX - sum(len(x) + 1 for x in head)
    width = max((len(r) for r in rows), default=0)
    while width > 20 and sum(min(len(r), width) + 1 for r in rows) > room:
        width -= 1
    return "\n".join(head + [r if len(r) <= width else r[:width - 1].rstrip() + "…" for r in rows])


def render(bot, guild, mod=None):
    if mod:
        title, acts = MODULES[mod]
        on = module_on(bot.db, guild.id, mod)
        lines = [f"**{title}** — модуль {'🟢 включён' if on else '⚫ выключен целиком'}",
                 "Отметь в списке, какие действия должны работать:" if on else
                 "Включи модуль кнопкой, чтобы настроить его действия.", ""]
        return fit(lines, [f"{'🟢' if on and action_on(bot.db, guild.id, mod, a) else '⚫'} {label}"
                           for a, label in acts.items()])
    lines = ["**⚙️ Настройки семьи** — выбери модуль в списке: там его действия, их можно включать по одному.", ""]
    rows = []
    for m, (title, acts) in MODULES.items():
        n = sum(action_on(bot.db, guild.id, m, a) for a in acts) if module_on(bot.db, guild.id, m) else None
        rows.append(f"⚫ {title} — выключен" if n is None else
                    f"{'🟢' if n == len(acts) else '🟡' if n else '⚫'} {title} — {n}/{len(acts)}")
    return fit(lines, rows)


def module_changed(bot, guild, mod):
    """Переключили действия модуля (здесь или на сайте) — сразу перерисовать то, что от них зависит."""
    if mod == "jobs":  # таблица «кто где работает»: картинка или список, показывать ли людей не из семьи
        jb = bot.get_cog("Jobs")
        if jb and jb.on(guild):
            bot.spawn(jb.refresh(guild), name="jobs-refresh")
    elif mod == "company":  # включили — канал и панель появляются сразу
        cog = bot.get_cog("Company")
        if cog:
            bot.spawn(cog.appear(guild), name="company-appear")
        call = bot.get_cog("CompanyCall")  # роль «📋 Контракты» и её кнопка в «уведомлениях»
        if call:
            bot.spawn(call.appear(guild), name="company-call")
    elif mod == "events":  # включили сбор общего фото — канал и список появляются сразу
        photos = bot.get_cog("Photos")
        if photos:
            bot.spawn(photos.appear(guild), name="photos-appear")
    elif mod == "hr":  # «Подать заявку» показывает шаги: экзамен могли выключить
        apps = bot.get_cog("Applications")
        if apps:
            bot.spawn(apps.refresh_apply(guild), name="apply-refresh")
    elif mod in ("service", "treasury"):  # живые картинки включили или выключили — панели не ждут получаса
        bot.spawn(livepanel.refresh_all(bot, guild), name="panels-refresh")


class ModulePick(discord.ui.Select):
    def __init__(self, bot, guild):
        self.bot = bot
        opts = [discord.SelectOption(label=title[:100], value=m,
                                     description=", ".join(acts.values())[:100])
                for m, (title, acts) in MODULES.items()]
        super().__init__(placeholder="Выбери модуль…", options=opts)

    async def callback(self, inter: discord.Interaction):
        if not allowed(self.bot, inter):
            return await inter.response.send_message("⛔ Только для Главы, заместителя или владельца.", ephemeral=True)
        m = self.values[0]
        await inter.response.edit_message(content=render(self.bot, inter.guild, m),
                                          view=ModulesView(self.bot, inter.guild, m, self.view.back))


class ActionSelect(discord.ui.Select):
    def __init__(self, bot, guild, mod):
        self.bot, self.mod = bot, mod
        acts = MODULES[mod][1]
        opts = [discord.SelectOption(label=label[:100], value=a, default=action_on(bot.db, guild.id, mod, a))
                for a, label in acts.items()]
        super().__init__(placeholder="Отметь, что должно работать", min_values=0, max_values=len(opts), options=opts)

    async def callback(self, inter: discord.Interaction):
        if not allowed(self.bot, inter):
            return await inter.response.send_message("⛔ Только для Главы, заместителя или владельца.", ephemeral=True)
        on = set(self.values)
        for a in MODULES[self.mod][1]:
            set_action(self.bot.db, inter.guild.id, self.mod, a, a in on)
        module_changed(self.bot, inter.guild, self.mod)
        log.warning("Настройки «%s»: %s → %s (%s)", inter.guild.name, self.mod, sorted(on), inter.user)
        await inter.response.edit_message(content=render(self.bot, inter.guild, self.mod) + "\n\n✅ Сохранено.",
                                          view=ModulesView(self.bot, inter.guild, self.mod, self.view.back))


# ─────────────── числа и тексты семьи (/настройки → «🔢 Числа», «📜 Тексты») ───────────────
async def refresh_after_settings(bot, guild):
    """Поменяли тексты или числа — обновить то, что их показывает: правила, «о семье», панель заявок, базу юриста."""
    bot.kb.invalidate()
    ss, apps = bot.get_cog("ServerSetup"), bot.get_cog("Applications")
    try:
        if ss:
            await ss.refresh_texts(guild)
        if apps:
            await apps.post_panels(guild, True)
    except Exception:
        log.exception("Обновление панелей после настроек «%s»", guild.name)


async def refresh_brand(bot, guild):
    """Сменили название, цвет или подпись семьи — они на каждой панели и картинке: обновить все сразу."""
    await refresh_after_settings(bot, guild)
    for key in livepanel.keys():
        livepanel.forget(guild, key)
    await livepanel.refresh_all(bot, guild)


class NumbersModal(discord.ui.Modal):
    def __init__(self, bot, guild, group):
        title, keys = NUMBER_GROUPS[group]
        super().__init__(title=title[:45])
        self.bot, self.keys, self.inputs = bot, keys, {}
        for k in keys:
            label, default, lo, hi = NUMBERS[k]
            ti = discord.ui.TextInput(label=label[:45], default=str(bot.num(guild, k)), max_length=6,
                                      placeholder=f"{lo}–{hi}, по умолчанию {default}")
            self.inputs[k] = ti
            self.add_item(ti)

    async def on_submit(self, inter: discord.Interaction):
        if not allowed(self.bot, inter):
            return await inter.response.send_message("⛔ Только для Главы, заместителя или владельца.", ephemeral=True)
        out, bad = [], []
        for k, ti in self.inputs.items():
            label, _, lo, hi = NUMBERS[k]
            try:
                v = int(str(ti.value).strip())
            except ValueError:
                bad.append(label)
                continue
            v = max(lo, min(hi, v))
            self.bot.db.gset(inter.guild, f"set:{k}", v)
            if k == "probation_days":
                self.bot.db.gset(inter.guild, "probation:days", v)  # старый ключ /наставник срок — в ногу
            out.append(f"• {label}: **{v}**")
        if self.bot.num(inter.guild, "exam_pass") > self.bot.num(inter.guild, "exam_questions"):
            out.append("⚠️ Верных ответов нужно больше, чем вопросов — бот будет требовать все вопросы.")
        await inter.response.send_message("✅ Сохранено:\n" + "\n".join(out) +
                                          (f"\n❌ Не число: {', '.join(bad)}" if bad else ""), ephemeral=True)
        log.warning("Настройки «%s»: числа %s (%s)", inter.guild.name, [k for k in self.inputs], inter.user)
        await refresh_after_settings(self.bot, inter.guild)


def text_default(bot, guild, key):
    """Текущий текст семьи для правки (свой или стандартный)."""
    if key == "rules":
        return bot.rules_text(guild)
    if key == "welcome":
        return bot.welcome_text(guild)
    if key == "checklist":
        return "\n".join(bot.checklist(guild))
    if key == "lawyer":
        return family_text(bot.db, guild.id, key) or ""
    return "\n".join(f"{q} | {h}" for q, h in bot.situational(guild))


class TextModal(discord.ui.Modal):
    def __init__(self, bot, guild, key):
        title, hint = TEXTS[key]
        super().__init__(title=title[:45])
        self.bot, self.key = bot, key
        self.body = discord.ui.TextInput(label=hint[:45], style=discord.TextStyle.paragraph, max_length=4000,
                                         default=text_default(bot, guild, key)[:4000], required=False,
                                         placeholder="Пусто — вернуть стандартный текст")
        self.add_item(self.body)

    async def on_submit(self, inter: discord.Interaction):
        if not allowed(self.bot, inter):
            return await inter.response.send_message("⛔ Только для Главы, заместителя или владельца.", ephemeral=True)
        val = str(self.body.value or "").strip()
        title = TEXTS[self.key][0]
        if self.key == "situational" and val and len([ln for ln in val.splitlines() if ln.strip()]) < 2:
            return await inter.response.send_message("❌ Нужно хотя бы 2 вопроса — по одному в строке.", ephemeral=True)
        if val:
            self.bot.db.gset(inter.guild, f"text:{self.key}", val)
        else:
            self.bot.db.gdel(inter.guild, f"text:{self.key}")
        await inter.response.send_message(f"✅ {title}: {'сохранено' if val else 'вернул стандартный'}. "
                                          "Панели и база юриста обновятся сами.", ephemeral=True)
        log.warning("Настройки «%s»: текст %s (%s)", inter.guild.name, self.key, inter.user)
        await refresh_after_settings(self.bot, inter.guild)


class SettingPick(discord.ui.Select):
    """Выбор: какую группу чисел или какой текст править."""

    def __init__(self, bot, kind):
        self.bot, self.kind = bot, kind
        if kind == "num":
            opts = [discord.SelectOption(label=t[:100], value=g, description=", ".join(NUMBERS[k][0] for k in ks)[:100])
                    for g, (t, ks) in NUMBER_GROUPS.items()]
        else:
            opts = [discord.SelectOption(label=t[:100], value=k, description=h[:100]) for k, (t, h) in TEXTS.items()]
        super().__init__(placeholder="Что настроить?", options=opts)

    async def callback(self, inter: discord.Interaction):
        if not allowed(self.bot, inter):
            return await inter.response.send_message("⛔ Только для Главы, заместителя или владельца.", ephemeral=True)
        v = self.values[0]
        modal = NumbersModal(self.bot, inter.guild, v) if self.kind == "num" else TextModal(self.bot, inter.guild, v)
        await inter.response.send_modal(modal)


def numbers_text(bot, guild):
    lines = ["**🔢 Числа семьи** — выбери группу, откроется окно с текущими значениями:"]
    for g, (t, keys) in NUMBER_GROUPS.items():
        lines.append(f"\n{t}")
        lines += [f"• {NUMBERS[k][0]}: **{bot.num(guild, k)}**" for k in keys]
    return "\n".join(lines)


class ModulesView(discord.ui.View):
    """mod=None — список модулей; mod — один модуль: рубильник + действия. back — колбэк «назад в мастер» (или None)."""

    def __init__(self, bot, guild, mod=None, back=None):
        super().__init__(timeout=600)
        self.bot, self.mod, self.back = bot, mod, back
        if mod is None:
            self.add_item(ModulePick(bot, guild))
            for label, emoji, kind in (("Числа", "🔢", "num"), ("Тексты", "📜", "text")):
                b = discord.ui.Button(label=label, emoji=emoji, style=discord.ButtonStyle.primary, row=4)
                b.callback = self._settings(kind)
                self.add_item(b)
            if back:
                b = discord.ui.Button(label="Назад в мастер", emoji="↩️", style=discord.ButtonStyle.secondary, row=4)
                b.callback = back
                self.add_item(b)
            return
        on = module_on(bot.db, guild.id, mod)
        if on:
            self.add_item(ActionSelect(bot, guild, mod))
        tg = discord.ui.Button(label="Выключить модуль целиком" if on else "Включить модуль",
                               emoji="🔌", style=discord.ButtonStyle.danger if on else discord.ButtonStyle.success, row=4)
        tg.callback = self._toggle
        up = discord.ui.Button(label="Ко всем модулям", emoji="↩️", style=discord.ButtonStyle.secondary, row=4)
        up.callback = self._up
        self.add_item(tg)
        self.add_item(up)

    def _settings(self, kind):
        async def cb(inter: discord.Interaction):
            if not allowed(self.bot, inter):
                return await inter.response.send_message("⛔ Только для Главы, заместителя или владельца.",
                                                         ephemeral=True)
            v = discord.ui.View(timeout=600)
            v.add_item(SettingPick(self.bot, kind))
            text = numbers_text(self.bot, inter.guild) if kind == "num" else (
                "**📜 Тексты семьи** — выбери, откроется окно с текущим текстом. Очистить поле — вернуть стандартный.\n"
                + "\n".join(f"• {t} — {'свой' if self.bot.db.gget(inter.guild, f'text:{k}') else 'стандартный'}"
                            for k, (t, _) in TEXTS.items()))
            await inter.response.send_message(text, view=v, ephemeral=True)
        return cb

    async def _toggle(self, inter: discord.Interaction):
        if not allowed(self.bot, inter):
            return await inter.response.send_message("⛔ Только для Главы, заместителя или владельца.", ephemeral=True)
        on = not module_on(self.bot.db, inter.guild.id, self.mod)
        set_module(self.bot.db, inter.guild.id, self.mod, on)
        module_changed(self.bot, inter.guild, self.mod)
        log.warning("Настройки «%s»: модуль %s → %s (%s)", inter.guild.name, self.mod, on, inter.user)
        await inter.response.edit_message(content=render(self.bot, inter.guild, self.mod),
                                          view=ModulesView(self.bot, inter.guild, self.mod, self.back))

    async def on_error(self, inter: discord.Interaction, error: Exception, item):
        log.exception("Настройки «%s»: ошибка кнопки", getattr(inter.guild, "name", "?"), exc_info=error)
        text = "⚠️ Не получилось применить настройку. Открой `/настройки` заново и попробуй ещё раз."
        try:
            if inter.response.is_done():
                await inter.followup.send(text, ephemeral=True)
            else:
                await inter.response.send_message(text, ephemeral=True)
        except discord.HTTPException:
            pass

    async def _up(self, inter: discord.Interaction):
        await inter.response.edit_message(content=render(self.bot, inter.guild),
                                          view=ModulesView(self.bot, inter.guild, None, self.back))


class Control(commands.Cog):
    ai_group = app_commands.Group(name="ии", description="ИИ семьи: свои бесплатные ключи и статус",
                                  default_permissions=discord.Permissions(manage_guild=True), guild_only=True)

    def __init__(self, bot):
        self.bot = bot

    async def _deny(self, inter):
        await inter.response.send_message("⛔ Только для Главы, заместителя или владельца сервера.", ephemeral=True)

    @ai_group.command(name="ключ", description="Ключ Groq/Gemini (бесплатно) или Claude (платно) — бот проверит")
    async def ai_key(self, inter: discord.Interaction):
        if not allowed(self.bot, inter):
            return await self._deny(inter)
        await inter.response.send_modal(KeyModal(self.bot))

    @ai_group.command(name="статус", description="Какой ИИ работает у семьи и сколько запросов сегодня")
    async def ai_status(self, inter: discord.Interaction):
        if not allowed(self.bot, inter):
            return await self._deny(inter)
        g, ai = inter.guild, self.bot.ai_for(inter.guild)
        lines = [f"🤖 ИИ семьи: **{ai.name if ai.on else 'выключен'}**"
                 + (f", резерв — {', '.join(NAMES[b] for b in ai.backups)}" if ai.on and ai.backups else "")]
        if ai.on:
            fast, strong = ai.active_model(), ai.active_model(smart=True)
            lines.append(f"🧠 Модель: `{fast}`" + (f", сложные задачи — `{strong}`" if strong != fast else ""))
        primary = self.bot.db.gget(g, "ai:primary")
        lines.append("⭐ Основной: " + (f"{NAMES.get(primary, primary)} (выбран)" if primary else
                                       "по умолчанию (бесплатный)")
                     + (" — но ключа нет, работает запасной" if primary and primary not in ai.keys else ""))
        home = self.bot.is_home(g)
        for prov, how in PROVIDERS.items():
            k = secret.read(self.bot.db, f"ai:{prov}", g)
            host = home and self.bot.ai.keys.get(prov)
            state = mask(k) + " (свой)" if k else (f"{mask(host)} (ключ хостинга)" if host else "нет")
            if secret.lost(self.bot.db, f"ai:{prov}", g):
                state = "свой ключ не читается (сменился токен бота) — введи заново" + (f"; пока {state}" if host else "")
            lines.append(f"{'🔑' if k or host else '▫️'} {NAMES[prov]}: {state}  ·  {how}")
        if home:
            lines.append("🏠 Домашний сервер: ключ из `/ии ключ` главнее ключа хостинга, ключ хостинга — запасной.")
        else:
            if not ai.on:
                lines.append("\nБез ключа ИИ-функции (Швейцар, юрист, ИИ-модерация, голос) не работают. Ключ бесплатный — "
                             "`/ии ключ`. Голосовым командам нужен именно Groq.")
        lines.append(f"📈 Запросов сегодня: {ai.used_today()}/{config.AI_DAILY_LIMIT}")
        if ai.keys.get("claude"):
            lim = ai.claude_limit
            lines.append(f"💸 Claude сегодня: {ai.claude_used()}" + (f"/{lim}" if lim else " (без лимита)") +
                         " — лимит: /настройки → Числа → ИИ")
        await inter.response.send_message("\n".join(lines), ephemeral=True)

    @ai_group.command(name="основной", description="Какой ИИ главный у семьи (по умолчанию — бесплатный)")
    @app_commands.rename(provider="провайдер")
    @app_commands.choices(provider=[app_commands.Choice(name="По умолчанию (бесплатный)", value="auto")] +
                          [app_commands.Choice(name=NAMES[p], value=p) for p in KEYED])
    async def ai_primary(self, inter: discord.Interaction, provider: app_commands.Choice[str]):
        if not allowed(self.bot, inter):
            return await self._deny(inter)
        g, v = inter.guild, provider.value
        if v == "auto":
            self.bot.db.gdel(g, "ai:primary")
        else:
            self.bot.db.gset(g, "ai:primary", v)
        ai = self.bot.ai_for(g)
        text = f"⭐ Основной ИИ: **{provider.name}**. Сейчас работает: **{ai.name if ai.on else 'ИИ выключен'}**."
        if v != "auto" and ai.provider != v:
            text += f"\n⚠️ Ключа {NAMES[v]} нет — пока работает запасной. Вставь ключ: `/ии ключ`."
        if ai.is_claude:
            text += ("\n💳 Claude платный: обычные запросы — дешёвая модель, сложные (юрист, разбор дел, сводки) — "
                     "сильная. Кончится лимит или деньги на ключе — бот сам перейдёт на Gemini/Groq.")
        log.warning("ИИ «%s»: основной → %s (%s)", g.name, v, inter.user)
        await inter.response.send_message(text, ephemeral=True)

    @ai_group.command(name="удалить", description="Удалить ключи ИИ семьи")
    async def ai_del(self, inter: discord.Interaction):
        if not allowed(self.bot, inter):
            return await self._deny(inter)
        for prov in PROVIDERS:
            self.bot.db.gdel(inter.guild, f"ai:{prov}")
        self.bot.db.gdel(inter.guild, "ai:primary")
        await inter.response.send_message("🗑 Ключи ИИ семьи удалены.", ephemeral=True)

    @app_commands.command(name="настройки", description="Модули бота и их отдельные действия: что включить, что выключить")
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.guild_only()
    async def settings_cmd(self, inter: discord.Interaction):
        if not allowed(self.bot, inter):
            return await self._deny(inter)
        await inter.response.send_message(render(self.bot, inter.guild), view=ModulesView(self.bot, inter.guild),
                                          ephemeral=True)


async def setup(bot):
    await bot.add_cog(Control(bot))
