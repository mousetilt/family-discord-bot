# -*- coding: utf-8 -*-
"""Упрощение UX (Фаза 1, docs/КАРТА_УПРОЩЕНИЯ_КОМАНД.md).
/помощь — интерактивная «что я умею»: что сказать Швейцару, какую кнопку нажать, статус ИИ и голоса.
/панель — панель руководства (разделы с кнопками); копия закреплена в канале «🎛・панель-руководства».
Панель участника — закреплена в канале «🎛・панель» (видит только семья) (ставится при сборке сервера).
Панели модулей (заявки, кадры, модерация, автопарк, дипломатия, игра, чёрный список, казна) — CHANNEL_PANELS.
Команды помнить не нужно: почти всё — речью («Швейцар, …») или кнопками панелей.

Живые картинки: над панелью — рисунок с цифрами (данные — core/boards, рисунок — core/panelart), под ним короткий текст.
Нет рисунка (выключен тумблер, сбой) — текст полный. Данные сменились — `Hub.refresh_channel(guild, канал)`: само решит,
перерисовать сейчас или чуть позже одной правкой; те же цифры второй раз не рисуем (core/livepanel.same).

Кнопка панели вызывает СУЩЕСТВУЮЩУЮ слэш-команду (её же проверки прав). Что спросить у человека, раннер понимает из
сигнатуры команды: участник → выбор участника, варианты → список, текст/число → модалка. Старые команды живут как были."""
import asyncio
import functools
import inspect
import logging
import typing

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from core import appemoji, boards, config, gameapi, livepanel, newsart, panelart
from core.botcore import RoleError, fail_text, role_why
from core.family import MODULES, module_on, action_on

log = logging.getLogger("family-bot.hub")

STAFF = config.LEAD + ["hr_head", "treasurer", "recruiter", "diplomat", "events", "mentor", "senior"]

# раздел помощи: (эмодзи, название, только для руководства?, [строки])
HELP = {
    "music": ("🎵", "Музыка", False, [
        "🗣 «Швейцар, включи Кино — Группа крови» · «пауза» · «дальше» · «громкость 60» · «что играет?» · «выключи музыку»",
        "⌨️ Ярлыки: `/играть`, `/радио`, `/музыка`",
    ]),
    "voice": ("🎙", "Голос и войс", False, [
        "🗣 «Швейцар, зайди и слушай» — дальше можно командовать голосом, начиная со слова «Швейцар»",
        "🗣 «позови Дашу» · «зайди к Пете и спроси, как дела» · «выйди из войса»",
        "🗣 Руководство: «перенеси нас всех в балкон» · «выключи всем микрофоны» · «объяви сбор голосом»",
    ]),
    "market": ("🛒", "Рынок", False, [
        "🗣 «Швейцар, что есть на рынке по Элегии?»",
        "🔘 Панель участника → **Рынок**: поиск, мои объявления, продать, узнать цену",
    ]),
    "me": ("👤", "Я и мой профиль", False, [
        "🔘 Панель участника → **Моё**: профиль, что Швейцар о тебе помнит, мои выговоры",
        "🔘 Панель участника → **Отпуск**: уйти в отпуск / вернуться (в отпуске не считаешься неактивным)",
        "🗣 «Швейцар, забудь меня» — стереть досье · «напомни через 20 минут зайти в игру» · «брось кубик»",
    ]),
    "rooms": ("🔊", "Комнаты, эфиры, бусты", False, [
        "🔘 Панель участника → **Моя комната**: открыть, закрыть, имя, лимит, пустить, выгнать, передать",
        "🔘 Панель участника → **Эфиры и бусты**: объявить свой эфир, кто сейчас в эфире, бусты",
    ]),
    "law": ("⚖️", "Юрист и правила", False, [
        "🗣 «Швейцар, какой штраф за езду без прав?» — ответит по законам и правилам проекта",
        "✍️ Или просто напиши вопрос в канал юриста",
        "🔘 Панель участника → **Обучение**: найти в базе знаний, тренировка экзамена",
    ]),
    "staff": ("🎖", "Ранги и выговоры", True, [
        "🗣 «выговор Пете за опоздание» · «сними выговоры Пете» · «назначь Петю рекрутёром» · «сделай Петю старшим»",
        "🗣 «мут Пете на 30 минут за флуд» · «исключи Петю из семьи» (с подтверждением)",
        "🔘 `/панель` → **Кадры**",
    ]),
    "apps": ("📋", "Заявки и экзамен", True, [
        "Заявки подаются кнопкой в канале заявок — бот сам проводит экзамен и зовёт на собеседование",
        "🔘 `/панель` → **Заявки**: открытые заявки, обращения, наставники, вопросы экзамена",
    ]),
    "activity": ("📊", "Активность и сборы", True, [
        "🗣 «кто неактив за неделю?» · «топ активности» · «сводка» · «объяви сбор на 20:00 у банка»",
        "🗣 «опрос: во сколько едем? 19:00, 20:00» · «напиши всем в ЛС, что сегодня сбор»",
        "🔘 `/панель` → **Активность**",
    ]),
    "money": ("💰", "Казна и взносы", True, [
        "Включается в `/настройки` → «Казна». Ведут: Глава, зам, совет, казначей, старший состав. Суммы — вирты.",
        "🗣 «внеси в казну 50к от Пети за сделку» · «расход 20к на тачку» · «Петя сдал взнос» · «сколько в казне?»",
        "🗣 «кто не сдал взнос?» · Глава/зам: «взнос 100к в неделю» · «ставка рекрутёрам 30к»",
        "🗣 «начисли зарплаты по ставкам» · «выплати организаторам по 50к за ивент» · «заплати Пете 30к»",
        "🗣 «штраф Пете 30к за опоздание» · «выговор Пете за неявку и штраф 50к» · «кто со штрафами?» · «Петя оплатил штраф»",
        "🔘 `/панель` → **Казна**: баланс, внести, расход, взнос, должники, история, отчёт · **Зарплаты** · **Штрафы**",
    ]),
    "guard": ("🛡", "Модерация и ЧС", True, [
        "Бот сам ловит спам, рекламу, скам и сделки за реал — решения приходят в канал модерации с кнопками",
        "🗣 «пробей Петю по ЧС» · «внеси Петю в ЧС за кидок» · «включи режим рейда»",
        "🔘 `/панель` → **Модерация**: защита, рейд, ЧС · канал «⛔・чёрный-список»: добавить, убрать, проверить, весь список",
    ]),
    "diplo": ("🤝", "Дипломатия", True, [
        "🔘 `/панель` → **Дипломатия**: договоры, отношения, позвать на переговоры",
    ]),
    "setup": ("⚙️", "Настройка бота", True, [
        "🧙 `/настройка` — мастер по шагам: семья → роли → каналы → модули → ИИ → собрать сервер",
        "⚙️ `/настройки` — что включено: каждый модуль и его отдельные действия",
        "🔘 `/панель` — все кнопки руководства в одном месте",
    ]),
}


def is_staff(bot, member):
    return isinstance(member, discord.Member) and (member.id == member.guild.owner_id or bot.has(member, STAFF))


def status_lines(bot, guild):
    """Короткий статус: ИИ, голос, модули."""
    ai = bot.ai_for(guild)
    out = [f"🤖 ИИ: **{ai.name}**" if ai.on else "🤖 ИИ: **выключен** — руководство может подключить бесплатный ключ "
                                                  "(`/настройка` → шаг «ИИ»)"]
    jv = bot.get_cog("Jarvis")
    if jv:
        try:
            voice = bool(jv.whisper_key(guild))
        except Exception:
            voice = False
        here = guild.id in getattr(jv, "listeners", {})
        out.append(f"🎙 Голосовые команды: **{'работают' if voice else 'нужен ключ Groq'}**"
                   + (" · Швейцар сейчас в войсе" if here else ""))
    total = sum(len(a) for _, a in MODULES.values())
    on = sum(1 for m, (_, acts) in MODULES.items() if module_on(bot.db, guild.id, m)
             for a in acts if action_on(bot.db, guild.id, m, a))
    out.append(f"⚙️ Включено функций: **{on}/{total}**")
    return out


def help_home(bot, member):
    g = member.guild
    lines = ["Ничего учить не надо — есть три способа:",
             "🗣 **Сказать** — напиши в чат «**Швейцар, …**» (или упомяни меня) и попроси своими словами. "
             "В войсе — то же самое голосом.",
             "🔘 **Нажать** — панель участника в канале «🎛・панель»" + (", для руководства — `/панель`"
                                                                       if is_staff(bot, member) else "") + ".",
             "⌨️ **Команда** — только для редкого; набери `/` и увидишь, что тебе доступно.", "",
             *status_lines(bot, g), "", "Выбери раздел ниже, чтобы увидеть примеры."]
    mt = bot.get_cog("Maintenance")
    if mt and is_staff(bot, member):  # руководству — состояние бота от сторожа
        lines.insert(-2, mt.health_line())
    e = bot.embed("🎩 Что я умею", "\n".join(lines), config.COLOR, g)
    return e


def help_section(bot, member, key):
    emoji, title, lead, lines = HELP[key]
    e = bot.embed(f"{emoji} {title}" + (" · руководство" if lead else ""), "\n".join(lines), config.COLOR,
                  member.guild)
    return e


class HelpSelect(discord.ui.Select):
    def __init__(self, bot, member, current=None):
        self.bot = bot
        staff = is_staff(bot, member)
        opts = [discord.SelectOption(label="Главное", value="home", emoji=appemoji.get("🏠", member.guild), default=current is None)]
        for key, (emoji, title, lead, _) in HELP.items():
            if lead and not staff:
                continue
            opts.append(discord.SelectOption(label=title, value=key, emoji=appemoji.get(emoji, member.guild), default=current == key))
        super().__init__(placeholder="Раздел помощи…", options=opts[:25])

    async def callback(self, inter: discord.Interaction):
        key = self.values[0]
        e = help_home(self.bot, inter.user) if key == "home" else help_section(self.bot, inter.user, key)
        await inter.response.edit_message(embed=e, view=HelpView(self.bot, inter.user, None if key == "home" else key))


class HelpView(discord.ui.View):
    def __init__(self, bot, member, current=None):
        super().__init__(timeout=600)
        self.add_item(HelpSelect(bot, member, current))


# ═══════════════ панели ═══════════════
# действие: ключ → (эмодзи, подпись, команда, фиксированные аргументы). Команда None — особое действие (см. SPECIAL).
ACTIONS = {
    # заявки
    "apps": ("📥", "Открытые заявки", "заявки", {}),
    "appeals": ("📬", "Обращения", "обращения", {}),
    "m_assign": ("🧑‍🏫", "Назначить наставника", "наставник назначить", {}),
    "m_list": ("📋", "Наставники", "наставник список", {}),
    "m_top": ("🏆", "Рейтинг наставников", "наставник рейтинг", {}),
    "exam_q": ("❓", "Вопросы экзамена", "экзамен вопросы", {}),
    "manual": ("🛂", "Принять вручную", "принять", {}),
    "rec_stats": ("📊", "Статистика рекрутёров", "рекрутёры статистика", {}),
    "rec_rate": ("✏️", "Ставка рекрутёрам", "рекрутёры ставка", {}),
    "rec_pay": ("💸", "Выплатить рекрутёрам", "рекрутёры выплатить", {}),
    "m_days": ("⏳", "Срок испытательного", "наставник срок", {}),
    "exam_pass": ("📝", "Сдать экзамен (новичкам)", "экзамен сдать", {}),
    # кадры
    "rank": ("🔁", "Ранг", "ранг", {}),
    "post": ("🎖", "Должность", "должность", {}),
    "warn": ("⚖️", "Выговор", "выговор", {}),
    "warns": ("📄", "Все выговоры", "выговоры", {"member": None, "everyone": True}),
    "unwarn": ("⚪", "Снять выговор", "снять-выговор", {"warn_id": None}),
    "mute": ("🔇", "Мут", "мут", {}),
    "expel": ("🚪", "Исключить", "исключить", {}),
    "nick_tpl": ("✏️", "Шаблон ника", "ник шаблон", {}),
    "nick_check": ("🔎", "Кто с ником не по форме", "ник проверка", {}),
    # активность
    "report": ("📊", "Отчёт", "отчёт", {}),
    "top": ("🏆", "Топ", "топ", {}),
    "inactive": ("💤", "Неактив", "неактив", {}),
    "digest": ("🗞", "Сводка", "сводка", {}),
    "gather": ("📣", "Объявить сбор", "сбор", {}),
    "announce": ("📢", "Объявление", "объявление", {}),
    "choice": ("🗳", "Распределение", "распределение", {}),
    "draft": ("📝", "ИИ-черновик", "черновик", {}),
    "sched": ("⏰", "Объявление на время", "запланировать", {}),
    "sched_list": ("🗓", "Запланированные", "запланированные", {}),
    "relay_set": ("📰", "Ретранслятор новостей", "ретранслятор настроить", {}),
    "missed": ("🕰", "Что я пропустил", "пропустил", {}),
    "search": ("🔎", "Поиск в интернете", "поиск", {}),
    "chron": ("📖", "Глава летописи", "летопись глава", {}),
    # модерация
    "sec": ("🛡", "Защита: статус", "защита статус", {}),
    "raid_on": ("🚨", "Режим рейда: вкл", "защита рейд", {"on": True}),
    "raid_off": ("✅", "Режим рейда: выкл", "защита рейд", {"on": False}),
    "bl_list": ("⛔", "ЧС: список", "чс список", {}),
    "bl_check": ("🔎", "ЧС: проверить", "чс проверить", {}),
    "bl_add": ("➕", "ЧС: добавить", "чс добавить", {}),
    "bl_del": ("➖", "ЧС: убрать", "чс убрать", {"bl_id": None}),
    # дипломатия
    "treaties": ("📜", "Договоры", "договор список", {}),
    "nego": ("🕊", "Позвать на переговоры", "переговоры пригласить", {}),
    "rel_set": ("🌐", "Отношения с семьёй", "отношения установить", {}),
    "treaty_add": ("✍️", "Заключить договор", "договор заключить", {}),
    # автопарк
    "car_list": ("🚗", "Машины семьи", "автопарк список", {}),
    "car_add": ("➕", "Добавить машину", "автопарк добавить", {}),
    "car_give": ("🔁", "Передать машину", "автопарк передать", {}),
    "car_status": ("🔧", "Ремонт / в строю", "автопарк статус", {}),
    "car_remove": ("🗑", "Списать машину", "автопарк списать", {}),
    "car_hist": ("📜", "История машины", "автопарк история", {}),
    # данные из игры (cogs/game.py)
    "g_price": ("💵", "Почём?", "игра цена", {}),
    "g_rating": ("🏆", "Рейтинг семей", "игра рейтинг", {}),
    "g_zones": ("⚔️", "Кто держит точки", "игра точки", {}),
    "g_market": ("🛒", "Маркетплейс", "игра маркет", {}),
    "g_orgs": ("🏛", "Организации", "игра организации", {}),
    "g_arena": ("🥊", "Арена", "игра арена", {}),
    "g_hist": ("🔄", "История точек", "игра история", {}),
    # база знаний
    "kb_list": ("📚", "Документы", "база список", {}),
    "kb_find": ("🔎", "Найти в базе", "база найти", {}),
    "kb_text": ("📝", "Добавить текст", "база текст", {}),
    "kb_link": ("🔗", "Добавить ссылку", "база ссылка", {}),
    "kb_rules": ("📜", "Правила проекта", "база правила-проекта", {}),
    "kb_update": ("🔄", "Обновить ссылки", "база обновить", {}),
    # казна
    "tr_balance": ("💰", "Баланс", "казна баланс", {}),
    "tr_in": ("➕", "Внести", "казна внести", {}),
    "tr_out": ("➖", "Расход", "казна расход", {}),
    "tr_due": ("✅", "Взнос сдан", "казна взнос", {}),
    "tr_debtors": ("📋", "Кто должен", "казна должники", {}),
    "tr_history": ("🧾", "История", "казна история", {}),
    "tr_report": ("📊", "Отчёт", "казна отчёт", {}),
    "tr_dues": ("⚙️", "Настроить взнос", "казна настроить-взнос", {}),
    "tr_recount": ("🔄", "Перерасчёт", "казна перерасчёт", {}),
    # штрафы
    "fine_add": ("🧾", "Выписать штраф", "казна штраф", {}),
    "fine_list": ("📋", "Кто не оплатил", "казна штрафы", {}),
    "fine_paid": ("✅", "Отметить оплату", "казна штраф-оплачен", {}),
    "fine_cancel": ("↩️", "Отменить штраф", "казна штраф-отменить", {}),
    # зарплаты
    "sal_rates": ("📋", "Ставки", "казна ставки", {}),
    "sal_rate": ("✏️", "Задать ставку", "казна ставка", {}),
    "sal_all": ("💸", "Выплатить всем по ставкам", "казна зарплата", {}),
    "sal_pay": ("🎉", "Выплата за ивент / разовая", "казна выплатить", {}),
    "sal_role": ("👥", "Выплатить роли", "казна выплатить-роли", {}),
    # настройка
    "wizard": ("🧙", "Мастер настройки", None, {}),
    "modules": ("⚙️", "Модули", "настройки", {}),
    "ai": ("🤖", "Статус ИИ", "ии статус", {}),
    "perms": ("🔐", "Права по каналам", "права", {}),
    # участник
    "profile": ("🪪", "Мой профиль", "профиль", {"member": None}),
    "dossier": ("🧠", "Что Швейцар помнит", "помощник досье", {}),
    "forget": ("🧹", "Забудь меня", "помощник забудь_меня", {}),
    "my_warns": ("⚖️", "Мои выговоры", "выговоры", {"member": None, "everyone": False}),
    "vac": ("🌴", "Уйти в отпуск", "отпуск", {}),
    "back": ("👋", "Я вернулся", "вернулся", {}),
    "r_open": ("🔓", "Открыть", "комната открыть", {}),
    "r_close": ("🔒", "Закрыть", "комната закрыть", {}),
    "r_name": ("✏️", "Название", "комната имя", {}),
    "r_limit": ("👥", "Лимит", "комната лимит", {}),
    "r_kick": ("👢", "Выгнать", "комната выгнать", {}),
    "r_allow": ("✅", "Пустить", "комната пустить", {}),
    # собрание
    "meet_give": ("🎙", "Дать слово", "собрание слово", {}),
    "meet_take": ("🔇", "Забрать слово", "собрание забрать", {}),
    "meet_quiet": ("🤫", "Тишина всем", "собрание тишина", {}),
    "meet_who": ("📋", "Кто со словом", "собрание кто", {}),
    "meet_rec": ("🔴", "Запись вкл/выкл", "собрание запись", {}),
    "meet_rep": ("📝", "Отчёт собрания", "собрание отчёт", {}),
    "r_give": ("🤝", "Передать", "комната передать", {}),
    "mk_search": ("🔎", "Поиск", "рынок поиск", {}),
    "mk_mine": ("📦", "Мои объявления", "рынок мои", {}),
    "mk_sell": ("💰", "Продать", "продать", {}),
    "mk_price": ("🏷", "Узнать цену", "цена", {}),
    "stream": ("🔴", "Я в эфире", "эфир", {}),
    "streams": ("📺", "Кто в эфире", "эфиры", {}),
    "boost": ("💎", "Бусты", "буст прогресс", {}),
    "boost_role": ("🎨", "Роль за буст", "буст роль", {}),
    "exam_try": ("📝", "Тренировка экзамена", "экзамен тренировка", {}),
    "lawyer": ("⚖️", "Спросить юриста", "юрист", {}),
    "help": ("❔", "Помощь", None, {}),
    "paid": ("🧾", "Сдал взнос / штраф", "сдал", {}),
    "promote_nb": ("🎓", "Новичков — в члены", "перевести-новичков", {}),
    "who": ("👥", "Кто… (списки)", "кто", {}),
    "export": ("📤", "Выгрузить в Excel", "выгрузка", {}),
}
SETUP_ROLES = ["leader", "deputy"]
# раздел: ключ → (эмодзи, название, кому виден (None — всем в семье), [действия])
LEAD_SECTIONS = {
    "apps": ("📋", "Заявки", config.HR + ["mentor"], ["apps", "manual", "appeals", "m_assign", "m_list", "m_days", "m_top",
                                                     "exam_q", "rec_stats", "rec_rate"]),
    "staff": ("🎖", "Кадры", config.LEAD + ["hr_head", "senior"],
              ["rank", "post", "warn", "warns", "unwarn", "mute", "expel", "promote_nb", "who", "nick_tpl", "nick_check"]),
    "activity": ("📊", "Активность", STAFF, ["report", "top", "inactive", "export", "digest", "gather", "announce", "choice", "draft", "sched",
                                         "sched_list", "relay_set", "chron"]),
    "mod": ("🛡", "Модерация", config.LEAD + ["hr_head", "senior"],
            ["sec", "raid_on", "raid_off", "bl_list", "bl_check", "bl_add", "bl_del"]),
    "diplo": ("🤝", "Дипломатия", config.DIPLO, ["treaties", "nego", "rel_set", "treaty_add"]),
    "meeting": ("📋", "Собрание", config.LEAD, ["meet_give", "meet_take", "meet_quiet", "meet_who", "meet_rec", "meet_rep"]),
    "treasury": ("💰", "Казна", config.TREASURY, ["tr_balance", "tr_in", "tr_out", "tr_due", "tr_debtors",
                                               "tr_history", "tr_report", "tr_dues", "tr_recount"]),
    "salary": ("💸", "Зарплаты", config.TREASURY, ["sal_rates", "sal_rate", "sal_all", "sal_pay", "sal_role",
                                                         "rec_pay"]),
    "fines": ("🧾", "Штрафы", config.TREASURY + ["hr_head"], ["fine_add", "fine_list", "fine_paid", "fine_cancel"]),
    "kb": ("📚", "База знаний", config.LEAD + ["hr_head", "mentor"],
           ["kb_list", "kb_find", "kb_text", "kb_link", "kb_rules", "kb_update"]),
    "garage": ("🚗", "Автопарк", config.LEAD + ["senior", "treasurer"],
               ["car_list", "car_add", "car_give", "car_status", "car_remove", "car_hist"]),
    "setup": ("⚙️", "Настройка", SETUP_ROLES, ["wizard", "modules", "ai", "perms"]),
}
MEMBER_SECTIONS = {
    "me": ("👤", "Моё", config.FAMILY_PLUS, ["profile", "paid", "missed", "search", "dossier", "my_warns", "forget"]),
    "vac": ("🌴", "Отпуск", config.FAMILY_PLUS, ["vac", "back"]),
    "room": ("🔊", "Моя комната", config.FAMILY_PLUS, ["r_open", "r_close", "r_name", "r_limit", "r_allow", "r_kick", "r_give"]),
    "market": ("🛒", "Рынок", config.FAMILY_PLUS, ["mk_search", "mk_mine", "mk_sell", "mk_price"]),
    "fun": ("🔴", "Эфиры и бусты", config.FAMILY_PLUS, ["stream", "streams", "boost", "boost_role"]),
    "learn": ("🎓", "Обучение", config.FAMILY_PLUS, ["exam_try", "exam_pass", "lawyer", "kb_find"]),
    "cars": ("🚗", "Автопарк", config.FAMILY_PLUS, ["car_list", "car_hist"]),
}
# «Игра» и «Чёрный список» — только на панелях своих каналов: у семей без ключа API раздел «Игра» был бы пустым,
# а чёрный список у руководства уже есть в «Модерации»
SECTIONS = {**LEAD_SECTIONS, **MEMBER_SECTIONS, "game": ("🎮", "Данные из игры", config.FAMILY_PLUS,
                                                        ["g_price", "g_market", "g_orgs", "g_rating", "g_zones",
                                                         "g_hist", "g_arena"]),
            "black": ("⛔", "Чёрный список", config.FAMILY_RANKS, ["bl_add", "bl_del", "bl_check", "bl_list"])}
# на панели чёрного списка приставка «ЧС:» лишняя
LABELS = {"black": {"bl_add": "Добавить", "bl_del": "Убрать", "bl_check": "Проверить", "bl_list": "Список"}}
# Команды, скрытые из списка «/» у рядовых участников (default_permissions) — они заменены кнопками и речью.
# Право Discord у них только прячет команду; сама команда проверяет доступ внутри, поэтому кнопки панели работают.
# Админ сервера может вернуть любую из них ролям: Настройки сервера → Интеграции → бот.
HIDDEN_FOR_MEMBERS = {"спросить", "отпуск", "вернулся", "выговоры", "профиль", "топ",
                      "эфир", "эфиры", "цена", "продать", "юрист", "экзамен", "буст",
                      "комната", "собрание", "распределение", "казна", "база", "журнал", "кто", "перевести-новичков", "выгрузка", "форум"}
# тоже скрыты из «/» правом Discord, но доступ проверяют сами: Глава, заместитель, владелец сервера (control.allowed)
OWN_ACCESS = {"настройки", "ии"}
WHO = {"appeals": config.LEAD}  # команда проверяет должность внутри себя — остальным кнопку в разделе не показываем
TEXTY = {"text", "question", "note", "reason", "what"}  # такие поля — многострочные


def can_see(bot, member, need):
    if not isinstance(member, discord.Member):
        return False
    if need is None:
        return True
    if need is SETUP_ROLES and (member.id == member.guild.owner_id or member.guild_permissions.administrator):
        return True
    return member.id == member.guild.owner_id or bot.has(member, need)


def find_command(bot, qname):
    for c in bot.tree.walk_commands():
        if isinstance(c, app_commands.Command) and c.qualified_name == qname:
            return c
    return None


def wants_choice_obj(cmd, name):
    """Аргумент объявлен как app_commands.Choice[...] (а не просто str с вариантами)?"""
    try:
        ann = inspect.signature(cmd.callback).parameters[name].annotation
    except (KeyError, TypeError, ValueError):
        return False
    return ann is app_commands.Choice or typing.get_origin(ann) is app_commands.Choice


class Plan:
    """Что спросить у человека перед вызовом команды."""

    def __init__(self, cmd, fixed):
        self.cmd, self.fixed = cmd, dict(fixed)
        self.users, self.channels, self.choices, self.texts, self.missing = [], [], [], [], []
        T = discord.AppCommandOptionType
        for p in cmd.parameters:
            if p.name in self.fixed:
                continue
            if p.choices:
                self.choices.append(p)
            elif p.type == T.user:
                self.users.append(p)
            elif p.type == T.channel:
                self.channels.append(p)
            elif p.type in (T.string, T.integer, T.number):
                self.texts.append(p)
            elif p.type == T.boolean:
                if p.required:
                    self.choices.append(p)  # Да/Нет
            elif p.required:
                self.missing.append(p)  # файл, роль — кнопкой не спросить
        # в модалке максимум 5 полей: лишние необязательные отбрасываем
        while len(self.texts) > 5:
            opt = next((p for p in reversed(self.texts) if not p.required), None)
            if not opt:
                self.missing.append(self.texts.pop())
                continue
            self.texts.remove(opt)
        while len(self.users) + len(self.choices) > 4:
            opt = next((p for p in reversed(self.choices + self.users) if not p.required), None)
            if not opt:
                break
            (self.choices if opt in self.choices else self.users).remove(opt)
        if self.channels and len(self.users + self.channels + self.choices + self.texts) > 5:  # в одно окно не влезло
            self.missing += [p for p in self.channels if p.required]
            self.channels = []

    def choice_value(self, p, value):
        if p.type == discord.AppCommandOptionType.boolean and not p.choices:
            return value == "1"
        ch = next((c for c in p.choices if str(c.value) == value), None)
        if ch is None:
            return None
        return ch if wants_choice_obj(self.cmd, p.name) else ch.value


def plabel(p):
    name = (p.display_name or p.name).replace("_", " ")
    return name[:1].upper() + name[1:]


async def deny(inter, text="⛔ Недостаточно прав."):
    if not inter.response.is_done():
        await inter.response.send_message(text, ephemeral=True, view=cando_view(inter.guild) if inter.guild else
                                          discord.utils.MISSING)


def abilities(bot, member):
    """Что этому человеку доступно: (речью — подписи действий, разделы панели)."""
    speech = []
    asst = bot.get_cog("Assistant")
    if asst:
        from cogs.assistant import LABEL, PERMS
        speech = [LABEL[a] for a in PERMS if a in LABEL and asst.may(member, a)]
    sections = [f"{e} {t}" for k, (e, t, need, _) in SECTIONS.items() if can_see(bot, member, need)]
    return list(dict.fromkeys(speech)), sections


def abilities_text(bot, member):
    speech, sections = abilities(bot, member)
    out = [f"**Что ты можешь, {member.display_name}:**"]
    if sections:
        out.append("🎛 **Кнопками** (`/панель` и канал панели): " + ", ".join(sections))
    if speech:
        out.append("🗣 **Словами Швейцару** («Швейцар, …»): " + ", ".join(speech))
    if len(out) == 1:
        out.append("Пока только болтать со Швейцаром. Права дают роли — спроси руководство.")
    out.append("Подробно: `/помощь`.")
    text = "\n\n".join(out)
    return text if len(text) <= 1900 else text[:1890] + "…"


class CanDoButton(discord.ui.DynamicItem[discord.ui.Button], template=r"hub:cando"):
    """«Что я могу?» под любым отказом «не по чину»: список того, что человеку доступно."""

    def __init__(self, guild=None):
        super().__init__(discord.ui.Button(label="Что я могу?", emoji=appemoji.get("❓", guild), style=discord.ButtonStyle.secondary,
                                           custom_id="hub:cando"))

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(inter.guild)

    async def callback(self, inter: discord.Interaction):
        if not isinstance(inter.user, discord.Member):
            return await inter.response.send_message("Спроси на сервере семьи — там видно твои роли.", ephemeral=True)
        await inter.response.send_message(abilities_text(inter.client, inter.user), ephemeral=True,
                                          allowed_mentions=discord.AllowedMentions.none())


def cando_view(guild=None):
    v = discord.ui.View(timeout=None)
    v.add_item(CanDoButton(guild))
    return v


async def can_run(bot, inter, cmd):
    """Проверки команды (как при обычном вызове) + права Discord, если своих проверок у команды нет."""
    if not inter.guild or not bot.is_family(inter.guild):
        await deny(inter, "Семья на этом сервере не подключена.")
        return False
    # право Discord действует только у корня: у команды внутри группы (/помощник досье) оно ничего не значит —
    # набрать её руками может каждый, доступ проверяет сама команда. Кнопка не должна быть строже.
    root = cmd.root_parent or cmd
    perms = root.default_permissions
    if perms and not cmd.checks and root.name not in HIDDEN_FOR_MEMBERS | OWN_ACCESS \
            and not perms.is_subset(inter.user.guild_permissions):
        await deny(inter)
        return False
    try:
        ok = await cmd._check_can_run(inter)
    except app_commands.AppCommandError:
        ok = False
    if not ok:
        await deny(inter)
    return ok


class PrivateResponse(discord.InteractionResponse):
    """Ответ команды, вызванной кнопкой панели, — всегда «видно только тебе»: в канале панели ничего не остаётся."""
    __slots__ = ()

    async def send_message(self, *args, **kwargs):
        kwargs["ephemeral"] = True
        return await super().send_message(*args, **kwargs)

    async def defer(self, *, ephemeral=False, thinking=False):
        if self._parent.type is discord.InteractionType.component and not thinking:
            return await super().defer(ephemeral=ephemeral)  # «правлю сообщение кнопки» — нового сообщения нет
        return await super().defer(ephemeral=True, thinking=thinking)

    async def send_modal(self, modal, /):
        """Из отправленного окна Discord не даёт открыть другое (400, код 50035) — открываем его кнопкой."""
        if self._parent.type is not discord.InteractionType.modal_submit:
            return await super().send_modal(modal)
        return await self.send_message(f"👉 Остался один шаг — «{modal.title}».", view=NextWindow(modal))


class NextWindow(discord.ui.View):
    """Кнопка «Продолжить»: открывает второе окно команды, запущенной из окна панели."""

    def __init__(self, modal):
        super().__init__(timeout=840)  # дальше личное сообщение уже не поправить
        self.modal = modal

    @discord.ui.button(label="Продолжить", emoji="▶️", style=discord.ButtonStyle.success)
    async def go(self, inter: discord.Interaction, _button: discord.ui.Button):
        if self.modal.is_finished():  # окно уже отправляли: второй раз Discord его не примет
            return await inter.response.send_message("Это уже отправлено. Нужно ещё раз — нажми кнопку на панели.",
                                                     ephemeral=True)
        await inter.response.send_modal(self.modal)  # закрыл окно случайно — кнопку можно нажать снова


def make_private(inter):
    """Подменить inter.response до первого обращения (Interaction хранит его в слоте _cs_response)."""
    try:
        if not inter.response.is_done():
            inter._cs_response = PrivateResponse(inter)
    except (AttributeError, TypeError):
        pass


async def execute(bot, inter, cmd, kwargs):
    if not await can_run(bot, inter, cmd):
        return
    log.info("Панель: %s → /%s", inter.user, cmd.qualified_name)
    make_private(inter)
    try:
        await cmd.callback(cmd.binding, inter, **kwargs)
    except Exception as e:
        if isinstance(e, RoleError):  # роль выше бота и т.п. — настройка сервера, а не сбой: разработчику не пишем
            log.info("Панель: /%s — %s", cmd.qualified_name, e)
            text = f"❌ {role_why(e)}"
        else:
            log.exception("Панель: /%s упала", cmd.qualified_name)
            text = fail_text(e)
        try:
            if inter.response.is_done():
                await inter.followup.send(text, ephemeral=True)
            else:
                await inter.response.send_message(text, ephemeral=True)
        except discord.HTTPException:
            pass


def room_for(p):
    """Сколько знаков дать полю окна: не больше, чем примет сама команда."""
    size = 1500 if p.name in TEXTY else 200
    return min(size, int(p.max_value)) if p.type == discord.AppCommandOptionType.string and p.max_value else size


class ArgModal(discord.ui.Modal):
    def __init__(self, bot, plan, values, title):
        super().__init__(title=title[:45])
        self.bot, self.plan, self.values = bot, plan, values
        self.inputs = {}
        for p in plan.texts:
            hint = (p.description or "")
            if p.type != discord.AppCommandOptionType.string:
                lo, hi = p.min_value, p.max_value
                hint = f"число{f' от {lo}' if lo is not None else ''}{f' до {hi}' if hi is not None else ''}. " + hint
            ti = discord.ui.TextInput(label=plabel(p)[:45], required=p.required, placeholder=hint[:100] or None,
                                      style=discord.TextStyle.paragraph if p.name in TEXTY else discord.TextStyle.short,
                                      max_length=room_for(p))
            self.inputs[p.name] = (p, ti)
            self.add_item(ti)

    async def on_submit(self, inter: discord.Interaction):
        kwargs = dict(self.values)
        for name, (p, ti) in self.inputs.items():
            ok, val = parse_text(p, ti.value)
            if not ok:
                return await inter.response.send_message(f"❌ «{plabel(p)}» — нужно число.", ephemeral=True)
            if val is not None:
                kwargs[name] = val
        await execute(self.bot, inter, self.plan.cmd, kwargs)


def parse_text(p, raw):
    """Значение из текстового поля → (ок, значение|None). Числа — с ограничениями команды."""
    T = discord.AppCommandOptionType
    raw = (raw or "").strip()
    if not raw:
        return True, None
    if p.type == T.string:
        return True, raw
    try:
        num = int(raw.replace(" ", "")) if p.type == T.integer else float(raw.replace(",", "."))
    except ValueError:
        return False, None
    if p.min_value is not None:
        num = max(p.min_value, num)
    if p.max_value is not None:
        num = min(p.max_value, num)
    return True, num


class OneModal(discord.ui.Modal):
    """Всё в одном окне: выбор участника или канала, варианты и текст (Discord разрешает выпадающие списки в модалке).
    До 5 полей; больше — старый путь «выбор → Дальше → модалка» (ArgView)."""

    def __init__(self, bot, plan, title):
        super().__init__(title=title[:45])
        self.bot, self.plan, self.fields = bot, plan, {}
        for p in plan.users:
            sel = discord.ui.UserSelect(min_values=1 if p.required else 0, max_values=1, required=p.required)
            self.fields[p.name] = ("user", p, sel)
            self.add_item(discord.ui.Label(text=plabel(p)[:45], component=sel))
        for p in plan.channels:
            sel = discord.ui.ChannelSelect(channel_types=list(p.channel_types or []), min_values=1 if p.required else 0, max_values=1,
                                           required=p.required)
            self.fields[p.name] = ("channel", p, sel)
            self.add_item(discord.ui.Label(text=plabel(p)[:45], component=sel))
        for p in plan.choices:
            opts = ([discord.SelectOption(label=str(c.name)[:100], value=str(c.value)) for c in p.choices[:25]]
                    if p.choices else [discord.SelectOption(label="Да", value="1"),
                                       discord.SelectOption(label="Нет", value="0")])
            sel = discord.ui.Select(options=opts, min_values=1 if p.required else 0, max_values=1, required=p.required)
            self.fields[p.name] = ("choice", p, sel)
            self.add_item(discord.ui.Label(text=plabel(p)[:45], component=sel))
        for p in plan.texts:
            hint = p.description or ""
            if p.type != discord.AppCommandOptionType.string:
                lo, hi = p.min_value, p.max_value
                hint = f"число{f' от {lo}' if lo is not None else ''}{f' до {hi}' if hi is not None else ''}. " + hint
            ti = discord.ui.TextInput(required=p.required, placeholder=hint[:100] or None,
                                      style=discord.TextStyle.paragraph if p.name in TEXTY else discord.TextStyle.short,
                                      max_length=room_for(p))
            self.fields[p.name] = ("text", p, ti)
            self.add_item(discord.ui.Label(text=plabel(p)[:45], component=ti))

    async def on_submit(self, inter: discord.Interaction):
        kwargs = dict(self.plan.fixed)
        for name, (kind, p, c) in self.fields.items():
            if kind == "text":
                ok, val = parse_text(p, c.value)
                if not ok:
                    return await inter.response.send_message(f"❌ «{plabel(p)}» — нужно число.", ephemeral=True)
            elif kind == "user":
                val = c.values[0] if c.values else None
            elif kind == "channel":  # команда ждёт сам канал, а не его описание из окна
                val = c.values[0].resolve() if c.values else None
            else:
                val = self.plan.choice_value(p, c.values[0]) if c.values else None
            if val is None and p.required:
                return await inter.response.send_message(f"❌ Заполни «{plabel(p)}».", ephemeral=True)
            if val is not None:
                kwargs[name] = val
        await execute(self.bot, inter, self.plan.cmd, kwargs)


class ArgUser(discord.ui.UserSelect):
    def __init__(self, p, row):
        self.p = p
        super().__init__(placeholder=f"{plabel(p)}{'' if p.required else ' (необязательно)'}"[:150],
                         min_values=1 if p.required else 0, max_values=1, row=row)

    async def callback(self, inter: discord.Interaction):
        self.view.values[self.p.name] = self.values[0] if self.values else None
        await inter.response.defer()


class ArgChoice(discord.ui.Select):
    def __init__(self, plan, p, row):
        self.plan, self.p = plan, p
        if p.choices:
            opts = [discord.SelectOption(label=str(c.name)[:100], value=str(c.value)) for c in p.choices[:25]]
        else:
            opts = [discord.SelectOption(label="Да", value="1"), discord.SelectOption(label="Нет", value="0")]
        super().__init__(placeholder=f"{plabel(p)}{'' if p.required else ' (необязательно)'}"[:150],
                         min_values=1 if p.required else 0, max_values=1, options=opts, row=row)

    async def callback(self, inter: discord.Interaction):
        self.view.values[self.p.name] = self.plan.choice_value(self.p, self.values[0]) if self.values else None
        await inter.response.defer()


class ArgView(discord.ui.View):
    def __init__(self, bot, plan, title):
        super().__init__(timeout=600)
        self.bot, self.plan, self.title = bot, plan, title
        self.values = dict(plan.fixed)
        row = 0
        for p in plan.users:
            self.add_item(ArgUser(p, row))
            row += 1
        for p in plan.choices:
            self.add_item(ArgChoice(plan, p, row))
            row += 1
        go = discord.ui.Button(label="Дальше" if plan.texts else "Готово", emoji="▶️",
                               style=discord.ButtonStyle.success, row=4)
        go.callback = self._go
        self.add_item(go)

    async def _go(self, inter: discord.Interaction):
        lack = [plabel(p) for p in self.plan.users + self.plan.choices
                if p.required and self.values.get(p.name) is None]
        if lack:
            return await inter.response.send_message("Сначала выбери: " + ", ".join(lack), ephemeral=True)
        kwargs = {k: v for k, v in self.values.items() if v is not None or k in self.plan.fixed}
        if self.plan.texts:
            return await inter.response.send_modal(ArgModal(self.bot, self.plan, kwargs, self.title))
        await execute(self.bot, inter, self.plan.cmd, kwargs)


async def start_action(bot, inter: discord.Interaction, key):
    if key not in ACTIONS:
        return await deny(inter, "Эта кнопка устарела — открой панель заново.")
    emoji, label, qname, fixed = ACTIONS[key]
    if key == "help":
        return await bot.get_cog("Hub").send_help(inter)
    if key == "wizard":
        ss = bot.get_cog("ServerSetup")
        return await (ss.open_wizard(inter) if ss else deny(inter, "Модуль настройки не загружен."))
    cmd = find_command(bot, qname)
    if not cmd:
        return await deny(inter, "Эта функция сейчас недоступна (модуль не загружен).")
    plan = Plan(cmd, fixed)
    if plan.missing:
        return await deny(inter, f"Для этого нужен файл или выбор, который кнопкой не передать — набери `/{qname}`.")
    if not await can_run(bot, inter, cmd):
        return
    title = f"{emoji} {label}"
    if key == "mk_sell":  # категория, тип и само объявление — сразу одним окном
        return await cmd.binding.sell_window(inter)
    if (plan.users or plan.channels or plan.choices) and len(plan.users + plan.channels + plan.choices + plan.texts) <= 5:
        try:  # одно окно вместо «выбор → Дальше → модалка»
            return await inter.response.send_modal(OneModal(bot, plan, title))
        except (discord.HTTPException, TypeError, ValueError) as e:
            log.info("Панель: одно окно не вышло (%s) — пошагово", e)
            if inter.response.is_done():
                return
            if plan.channels:
                return await deny(inter, f"Окно не открылось. Набери команду: `/{qname}`.")
    if plan.users or plan.choices:
        return await inter.response.send_message(f"**{title}**", view=ArgView(bot, plan, title), ephemeral=True)
    if plan.texts:
        return await inter.response.send_modal(ArgModal(bot, plan, dict(plan.fixed), title))
    await execute(bot, inter, cmd, dict(plan.fixed))


def act_label(sec, key):
    return LABELS.get(sec, {}).get(key) or ACTIONS[key][1]


def may_use(bot, member, key):
    """Пустит ли человека проверка команды (staff_only, treasury_only знают, кому можно). Без такой проверки — скажет сама команда."""
    if key in WHO and not bot.has(member, WHO[key]):
        return False
    cmd = find_command(bot, ACTIONS[key][2]) if ACTIONS[key][2] else None
    return cmd is None or all(bot.has(member, f.keys) for f in cmd.checks if getattr(f, "keys", None))


def section_view(bot, sec, member=None):
    """Кнопки раздела; member — только те, что ему по должности."""
    v = discord.ui.View(timeout=None)
    for i, key in enumerate(k for k in SECTIONS[sec][3][:25] if member is None or may_use(bot, member, k)):
        v.add_item(ActionButton(key, row=i // 4, label=act_label(sec, key), guild=getattr(member, "guild", None)))
    return v


def panel_view(sections, member=None, bot=None, extra_help=False, guild=None):
    guild = guild or getattr(member, "guild", None)
    v = discord.ui.View(timeout=None)
    keys = [k for k, s in sections.items() if member is None or can_see(bot, member, s[2])]
    for i, k in enumerate(keys[:20]):
        v.add_item(SectionButton(k, row=i // 4, guild=guild))
    if extra_help:
        v.add_item(ActionButton("help", row=min(4, len(keys) // 4 + 1), guild=guild))
    return v


class SectionButton(discord.ui.DynamicItem[discord.ui.Button], template=r"hub:s:(?P<k>\w+)"):
    def __init__(self, k, row=None, guild=None):
        emoji, title, *_ = SECTIONS.get(k, ("❔", k, None, []))
        super().__init__(discord.ui.Button(label=title, emoji=appemoji.get(emoji, guild), style=discord.ButtonStyle.primary,
                                           custom_id=f"hub:s:{k}", row=row))
        self.k = k

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["k"], guild=inter.guild)

    async def callback(self, inter: discord.Interaction):
        bot = inter.client
        if self.k not in SECTIONS:
            return await deny(inter, "Эта кнопка устарела — открой панель заново.")
        if not inter.guild or not bot.is_family(inter.guild):
            return await deny(inter, "Семья на этом сервере не подключена.")
        emoji, title, need, _ = SECTIONS[self.k]
        if not can_see(bot, inter.user, need):
            return await deny(inter, "⛔ Этот раздел — для руководства." if self.k in LEAD_SECTIONS
                              else "Этот раздел — для семьи.")
        view = section_view(bot, self.k, inter.user)
        if not view.children:
            return await deny(inter, "Здесь для твоей должности пока ничего нет.")
        await inter.response.send_message(f"**{appemoji.text(emoji, inter.guild)} {title}** — выбери действие:", view=view, ephemeral=True)


class ActionButton(discord.ui.DynamicItem[discord.ui.Button], template=r"hub:a:(?P<k>\w+)"):
    def __init__(self, k, row=None, label=None, guild=None):
        emoji, name, *_ = ACTIONS.get(k, ("❔", k, None, {}))
        super().__init__(discord.ui.Button(label=(label or name)[:80], emoji=appemoji.get(emoji, guild), style=discord.ButtonStyle.secondary,
                                           custom_id=f"hub:a:{k}", row=row))
        self.k = k

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["k"], guild=inter.guild)

    async def callback(self, inter: discord.Interaction):
        await start_action(inter.client, inter, self.k)


# Панели в каналах модулей: канал → (заголовок, разделы, модуль-рубильник). Кнопки — сразу действия разделов,
# сверху — живая сводка: рисунок (BOARDS) или текст (status). Права проверяет сама команда, так что кнопки безопасны в
# любом канале. Новая панель появится сама при следующем запуске бота (ServerSetup.on_ready → Hub.post_panels).
CHANNEL_PANELS = {
    "treasury_log": ("💰 Казна семьи", ["treasury", "salary", "fines"], "treasury"),
    "review": ("📋 Набор в семью", ["apps"], None),
    "warns": ("🎖 Кадры", ["staff"], None),
    "modqueue": ("🛡 Модерация", ["mod"], None),
    "diplo_archive": ("🤝 Дипломатия", ["diplo"], None),
    "garage": ("🚗 Автопарк семьи", ["garage"], "garage"),
    "game": ("🎮 События игры", ["game"], "game"),
    "blacklist_ch": ("⛔ Чёрный список", ["black"], None),
}
VERSIONS = {"hub_member": 8, "hub_lead": 6, "ch_treasury_log": 3}  # остальные — 2; менять, только если нужно переставить панель заново
NET = (discord.DiscordException, aiohttp.ClientError, OSError)  # Discord не ответил или отказал


def treasury_data(bot, guild):
    return bot.get_cog("Treasury").board_data(guild)


# ключ панели → (данные, рисунок)
BOARDS = {
    "hub_member": (boards.member, panelart.summary),
    "hub_lead": (boards.lead, panelart.summary),
    "ch_treasury_log": (treasury_data, panelart.treasury),
    "ch_review": (boards.review, panelart.summary),
    "ch_warns": (boards.staff, panelart.summary),
    "ch_modqueue": (boards.moderation, panelart.summary),
    "ch_diplo_archive": (boards.diplomacy, panelart.summary),
    "ch_garage": (boards.garage, panelart.summary),
    "ch_game": (boards.game, panelart.summary),
    "ch_blacklist_ch": (boards.black, panelart.black),
}
# текст под рисунком: что делать. Цифры и списки уже нарисованы
SHORT = {
    "hub_member": "Нажми раздел, и бот покажет его кнопки. Команды учить не нужно.\n"
                  "🗣 Или напиши в чат: «**Швейцар, …**» и попроси своими словами.",
    "hub_lead": "Нажми раздел, потом действие: бот сам спросит, кого и что.\n"
                "🗣 Или скажи: «Швейцар, выговор Пете за опоздание».",
    "ch_treasury_log": "Внести, потратить, отметить взнос, штраф или зарплату: кнопки ниже. После операции сюда придёт чек.\n"
                       "🗣 Или скажи: «Швейцар, внеси в казну 50к от Пети».",
    "ch_review": "Заявки приходят сюда карточками, решай кнопками под карточкой. Ниже остальное: принять вручную, наставники, "
                 "вопросы экзамена, рекрутёры.\n🗣 Или скажи: «Швейцар, прими Петю вручную».",
    "ch_warns": "Ранг, должность, выговор, мут: нажми кнопку, и бот спросит, кого.\n"
                "🗣 Или скажи: «Швейцар, сними выговоры Пете».",
    "ch_modqueue": "Подозрительные сообщения приходят сюда карточками, решай кнопками под карточкой. Ниже режим рейда и чёрный "
                   "список.\n🗣 Или скажи: «Швейцар, включи режим рейда».",
    "ch_diplo_archive": "Отношения с семьями, договоры и приглашение на переговоры: кнопки ниже.\n"
                        "🗣 Или скажи: «Швейцар, у нас союз с Петровыми».",
    "ch_garage": "Список и историю смотрит вся семья, добавляют и передают машины те, кто ведёт автопарк.\n"
                 "🗣 Или скажи: «Швейцар, запиши Elegy у Пети, номер А123».",
    "ch_game": "Цены, рейтинг, точки и арена: нажми кнопку, ответ увидишь только ты.\n"
               "🗣 Или спроси: «Швейцар, почём Sultan?»",
    "ch_blacklist_ch": "Проверить человека и открыть список может вся семья, вносят и убирают руководство и начальник кадров.\n"
                       "🗣 Или спроси: «Швейцар, пробей Петю по ЧС».",
}


def channel_status(bot, guild, key):
    """Живая сводка для панели канала без рисунка (или None)."""
    try:
        if key == "treasury_log":
            tr = bot.get_cog("Treasury")
            return tr.digest_line(guild) if tr else None
        if key == "garage":
            gar = bot.get_cog("Garage")
            return gar.summary(guild, 15) if gar else None
        if key == "blacklist_ch":
            bl = bot.get_cog("Blacklist")
            return bl.summary(guild) if bl else None
        if key == "review":
            db = bot.db
            apps = db.one("SELECT COUNT(*) n FROM applications WHERE guild_id=? AND status IN ('new','taken','interview')",
                          guild.id)["n"]
            prob = db.one("SELECT COUNT(*) n FROM mentorships WHERE guild_id=? AND status='active'", guild.id)["n"]
            return f"📥 Открытых заявок: **{apps}** · 🎓 на испытательном сроке: **{prob}**"
    except Exception:
        log.exception("Сводка панели %s", key)
    return None


def channel_embed(bot, guild, key, short=False):
    title, secs, _ = CHANNEL_PANELS[key]
    lines = [SHORT[f"ch_{key}"]] if short else []
    if not short:
        status = channel_status(bot, guild, key)
        if status:
            lines += [status, ""]
        for sec in secs:
            e, t, _, acts = SECTIONS[sec]
            lines.append(f"{e} **{t}** — " + ", ".join(act_label(sec, a) for a in acts))
        lines += ["", "🗣 Или скажи: «Швейцар, …» — своими словами."]
    gar = bot.get_cog("Garage") if key == "garage" and short else None
    if gar:  # номера записей и владельцы: по ним выбирают машину в кнопках ниже
        cars = gar.cars(guild)
        lines += ["", livepanel.clip([gar.line(guild, v) for v in cars], 3000)] if cars else []
    if key == "game" and short:  # назвать источник рядом с данными велят условия API игры
        lines.append(gameapi.source(bot.db, guild.id))
    emb = bot.embed(None if short else title, "\n".join(lines), config.GOLD if key == "treasury_log" else config.COLOR, guild)
    emb.set_footer(text="Панель обновляется сама · " + bot.brand(guild, config.FOOTER))
    return emb


def channel_view(key, guild=None):
    v, n = discord.ui.View(timeout=None), 0
    for sec in CHANNEL_PANELS[key][1]:
        for a in SECTIONS[sec][3]:
            if n < 25:
                v.add_item(ActionButton(a, row=n // 5, label=act_label(sec, a), guild=guild))
                n += 1
    return v


def lead_embed(bot, guild):
    lines = ["Всё управление — кнопками. Нажми раздел, потом действие: бот сам спросит, кого и что.",
             "🗣 А можно просто сказать: «Швейцар, выговор Пете за опоздание».", ""]
    lines += [f"{e} **{t}** — " + ", ".join(ACTIONS[a][1] for a in acts[:4]) + ("…" if len(acts) > 4 else "")
              for e, t, _, acts in LEAD_SECTIONS.values()]
    return bot.embed("🛡 Панель руководства", "\n".join(lines), config.COLOR, guild)


def member_embed(bot, guild):
    lines = ["Нажми раздел — бот покажет кнопки. Команды учить не надо.",
             "🗣 Или просто напиши в чат: «**Швейцар, …**» и попроси своими словами.", ""]
    lines += [f"{e} **{t}** — " + ", ".join(ACTIONS[a][1] for a in acts) for e, t, _, acts in MEMBER_SECTIONS.values()]
    return bot.embed("👤 Панель участника", "\n".join(lines), config.GOLD, guild)


def panel_embed(bot, guild, key, short):
    """Текст панели: под рисунком — короткий, без рисунка — полный."""
    if key.startswith("ch_"):
        return channel_embed(bot, guild, key[3:], short)
    if short:
        return bot.embed(None, SHORT[key], config.GOLD if key == "hub_member" else config.COLOR, guild)
    return (member_embed if key == "hub_member" else lead_embed)(bot, guild)


def panel_buttons(key, guild=None):
    if key == "hub_member":
        return panel_view(MEMBER_SECTIONS, extra_help=True, guild=guild)
    return panel_view(LEAD_SECTIONS, guild=guild) if key == "hub_lead" else channel_view(key[3:], guild)


EMBLEM = "family_emblem2"  # сменился герб — новое имя: Discord не даёт заменить картинку эмодзи


def emoji_png(path):
    """Картинка → PNG 128×128 (лимит Discord на эмодзи — 256 КБ, герб в assets весит больше мегабайта)."""
    import io as _io
    from PIL import Image
    im = Image.open(path).convert("RGBA")
    im.thumbnail((128, 128))
    buf = _io.BytesIO()
    im.save(buf, "PNG", optimize=True)
    return buf.getvalue()


class Hub(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.emblem = None  # эмодзи приложения с гербом — работает на всех серверах семей без загрузки на каждый
        for key in BOARDS:
            livepanel.register(key, functools.partial(self.redraw, key=key))

    # ---------- каналы панелей: только сама панель, остальное убираем ----------
    CLEAN = {"panel": "hub_member", "lead_panel": "hub_lead"}  # канал → ключ панели в нём

    def _ours(self, g, key):
        """Чистим только канал, который создал сам бот. Привязанный семьёй (chmap) — живой канал с перепиской."""
        return not self.bot.db.gget(g, f"chmap:{key}")

    def _panel_channel(self, msg):
        g = msg.guild
        if not g or not self.bot.is_family(g):
            return None
        for key, pk in self.CLEAN.items():
            c = self.bot.ch(g, key)
            if c and c.id == msg.channel.id and self._ours(g, key):
                return pk
        return None

    @commands.Cog.listener()
    async def on_message(self, msg):
        pk = self._panel_channel(msg)
        if not pk:
            return
        mine = msg.author.id == getattr(self.bot.user, "id", 0) and msg.type is discord.MessageType.default
        # человек написал — убираем сразу; сообщение бота — через 30 с, если оно не стало панелью (id панели
        # записывается уже после отправки)
        await asyncio.sleep(30 if mine else 2)
        if str(msg.id) == str(self.bot.db.gget(msg.guild, f"panel:{pk}") or "") or not self._panel_channel(msg):
            return
        try:
            await msg.delete()
        except discord.HTTPException:
            pass

    async def sweep(self, guild):
        """На старте: в каналах панелей убрать всё, кроме самой панели (то, что насыпалось раньше)."""
        await asyncio.sleep(90)  # сначала ServerSetup перевыложит панели новой версии
        for key, pk in self.CLEAN.items():
            c = self.bot.ch(guild, key)
            keep = str(self.bot.db.gget(guild, f"panel:{pk}") or "")
            if not c or not keep or not self._ours(guild, key):
                continue
            try:
                async for m in c.history(limit=100):
                    if str(m.id) != keep:
                        await m.delete()
            except discord.HTTPException:
                pass

    @commands.Cog.listener()
    async def on_ready(self):
        """Эмодзи приложения (Discord хранит их у бота, а не у сервера): загружаем герб один раз."""
        for g in list(self.bot.home_guilds):
            self.bot.spawn(self.sweep(g), name="panel-sweep")
        if self.emblem:
            return
        try:
            have = {e.name: e for e in await self.bot.fetch_application_emojis()}
            e = have.get(EMBLEM)
            if e is None:
                e = await self.bot.create_application_emoji(name=EMBLEM, image=emoji_png(config.ASSETS / "family" / "icon.png"))
                if have.get("family_emblem"):  # герб прежнего оформления
                    await have["family_emblem"].delete()
            self.emblem = str(e)
        except (discord.HTTPException, OSError, AttributeError) as ex:
            log.info("Эмодзи приложения не загружено: %s", ex)

    async def send_help(self, inter: discord.Interaction):
        e = help_home(self.bot, inter.user)
        if self.emblem and e.title and self.bot.is_home(inter.guild):  # герб — бренд домашней семьи
            e.title = f"{self.emblem} {e.title}"
        view = HelpView(self.bot, inter.user)
        web = self.bot.get_cog("Web")
        if web and getattr(web, "started", None) and inter.guild:
            try:
                view.add_item(discord.ui.Button(label="Сайт: мой кабинет и настройки", emoji="🌐",
                                                url=f"{web.base_url()}/me/{inter.guild.id}"))
            except Exception:  # noqa: BLE001 — в окне нет места под кнопку — не страшно
                pass
        await inter.response.send_message(embed=e, view=view, ephemeral=True)

    @app_commands.command(name="помощь", description="Что умеет бот: что сказать, куда нажать")
    @app_commands.guild_only()
    async def help_cmd(self, inter: discord.Interaction):
        await self.send_help(inter)

    @app_commands.command(name="панель", description="Панель руководства: заявки, кадры, активность, модерация, настройка")
    @app_commands.guild_only()
    async def panel_cmd(self, inter: discord.Interaction):
        if not is_staff(self.bot, inter.user) and not inter.user.guild_permissions.administrator:
            return await inter.response.send_message(
                "Панель руководства — для должностных лиц. Тебе — панель участника в канале «🎛・панель» и `/помощь`.",
                ephemeral=True)
        await inter.response.send_message(embed=lead_embed(self.bot, inter.guild),
                                          view=panel_view(LEAD_SECTIONS, inter.user, self.bot), ephemeral=True)

    async def post_panels(self, guild, repost):
        """Вызывается из сборки сервера (/настройка) и при каждом запуске бота: чего нет — отправит и закрепит, что есть — не
        тронет (картинки на стоящих панелях обновляет redraw)."""
        bot = self.bot
        if int(bot.db.gget(guild, "panelv:hub_member") or 0) < 2 and bot.ch(guild, "panel"):
            # v1 стояла в «о семье», которую видят гости — убираем её оттуда
            await self.take_away(guild, "hub_member", "welcome")
        if bot.ch(guild, "lead_panel") and not bot.db.gget(guild, "hub_lead:moved"):
            await self.take_away(guild, "hub_lead", "botcmd")  # раньше стояла в бот-командах
            bot.db.gset(guild, "hub_lead:moved", 1)
        for key in ["hub_member", "hub_lead"] + [f"ch_{k}" for k, (_, _, mod) in CHANNEL_PANELS.items() if not mod or bot.feature(guild, mod)]:
            old = bot.db.gget(guild, f"panel:{key}")
            try:
                msg = await self.put(guild, key, repost)
            except discord.HTTPException as e:  # в один канал писать нельзя — остальные панели всё равно ставим
                log.warning("Панель %s на «%s» не поставлена: %s", key, guild.name, str(e)[:150])
                continue
            if key.startswith("ch_") and msg and str(msg.id) != str(old or ""):
                try:
                    await msg.pin(reason="Панель модуля")
                except discord.HTTPException as e:
                    log.info("Панель %s на «%s» не закреплена: %s", key, guild.name, str(e)[:150])

    async def take_away(self, guild, key, channel):
        """Убрать панель с прежнего места: она переезжает в другой канал."""
        old, c = self.bot.db.gget(guild, f"panel:{key}"), self.bot.ch(guild, channel)
        if old and c:
            try:
                await c.get_partial_message(int(old)).delete()
            except discord.HTTPException as e:
                log.info("Старая панель %s на «%s» не убрана: %s", key, guild.name, str(e)[:150])
        self.bot.db.gdel(guild, f"panel:{key}")

    def place(self, guild, key):
        """Ключ канала, в котором стоит панель."""
        if key.startswith("ch_"):
            return key[3:]
        return "panel" if key == "hub_member" else "lead_panel" if self.bot.ch(guild, "lead_panel") else "botcmd"

    async def put(self, guild, key, repost):
        """Поставить панель, если её нет или просили заново. → сообщение или None (нет канала)."""
        async def make():
            livepanel.forget(guild, key)
            return await self.content(guild, key, await self.data(guild, key))
        return await self.bot.panel_once(guild, key, self.place(guild, key), repost, make, version=VERSIONS.get(key, 2))

    # ---------- живые картинки ----------
    def drawn(self, guild, key):
        """Рисовать ли панель: у казны главный — её тумблер «Картинки», у остальных — «Живые картинки на панелях»."""
        return self.bot.feature(guild, "treasury:cards") if key == "ch_treasury_log" else livepanel.on(self.bot, guild)

    async def data(self, guild, key):
        """Данные для рисунка вместе с аватарками. None — панель будет текстом: выключено, в канал нельзя прикладывать файлы, сбой."""
        c = self.bot.ch(guild, self.place(guild, key))
        if not c or not self.drawn(guild, key) or not c.permissions_for(guild.me).attach_files:
            return None
        return await self.faces(boards.take(f"панель {key}", BOARDS[key][0], self.bot, guild))

    async def faces(self, data):
        """Ряд людей: вместо участника — байты его аватарки (не загрузилась — на картинке будет буква)."""
        row = (data or {}).get("wide") or {}
        if row.get("kind") == "people" and row["items"]:
            got = await livepanel.avatars([m for _, m, _ in row["items"]])
            row["items"] = [(name, got.get(m.id), sub) for name, m, sub in row["items"]]
        return data

    async def content(self, guild, key, data, edit=False):
        """Панель целиком → аргументы send/edit. Рисунок вышел — текст короткий, нет — полный, как раньше."""
        jpg = None
        if data and key == "ch_treasury_log":
            jpg = await self.bot.get_cog("Treasury").board_jpg(guild, data)
        elif data:
            jpg = await livepanel.picture(self.bot, guild, BOARDS[key][1], data)
        return livepanel.attach({"embed": panel_embed(self.bot, guild, key, bool(jpg)), "view": panel_buttons(key, guild)}, jpg, edit=edit)

    async def redraw(self, guild, key):
        """Поправить стоящую панель. Ничего не изменилось — не рисуем и сообщение не трогаем. Панель удалили руками —
        не навязываем: снова поставит следующий запуск бота или сборка сервера."""
        mid, c = self.bot.db.gget(guild, f"panel:{key}"), self.bot.ch(guild, self.place(guild, key))
        mod = CHANNEL_PANELS[key[3:]][2] if key.startswith("ch_") else None
        if not mid or not c or (mod and not self.bot.feature(guild, mod)):
            return
        data = await self.data(guild, key)
        text = panel_embed(self.bot, guild, key, data is not None).to_dict()
        if livepanel.same(guild, key, [data, text, newsart.family_look(self.bot, guild), appemoji.text("🎩", guild)]):
            return
        try:
            await c.get_partial_message(int(mid)).edit(**await self.content(guild, key, data, edit=True))
        except discord.NotFound:
            log.info("Панель %s на «%s» удалили — не обновляю", key, guild.name)
        except NET as e:
            livepanel.forget(guild, key)  # попробуем в следующий раз
            log.warning("Панель %s на «%s» не обновилась: %s", key, guild.name, str(e)[:150])

    async def restyle(self, guild):
        """Сменились значки семьи (core/appemoji) — переставить их на кнопках стоящих панелей."""
        for key in ("hub_member", "hub_lead", *(f"ch_{k}" for k in CHANNEL_PANELS)):
            livepanel.forget(guild, key)
            await self.redraw(guild, key)

    async def refresh_channel(self, guild, key):
        """Данные канала изменились (операция в казне, новая заявка, запись в ЧС…) — обновить его панель и панель руководства.
        С картинками частые изменения склеиваются в одну правку, без них текст правим сразу."""
        if key not in CHANNEL_PANELS:
            return
        if livepanel.on(self.bot, guild):
            livepanel.touch(self.bot, guild, f"ch_{key}", *(["hub_lead"] if key in ("review", "treasury_log") else []), delay=5)
        else:
            await self.redraw(guild, f"ch_{key}")

    @commands.Cog.listener()
    async def on_family_event(self, guild, kind, data):
        if kind in ("relation", "treaty"):
            await self.refresh_channel(guild, "diplo_archive")

    @commands.Cog.listener()
    async def on_member_update(self, before, after):
        """Роли поменяли (ранг, отпуск, руками в Discord) — состав на панелях другой."""
        if set(before.roles) != set(after.roles) and self.bot.is_family(after.guild):
            livepanel.touch(self.bot, after.guild, "ch_warns", "hub_member", delay=30)


async def setup(bot):
    bot.add_dynamic_items(SectionButton, ActionButton, CanDoButton)
    await bot.add_cog(Hub(bot))
