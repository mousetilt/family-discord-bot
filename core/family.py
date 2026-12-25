# -*- coding: utf-8 -*-
"""Профиль семьи на конкретном сервере: название, родительный падеж, игровой сервер, «титул» для пиара.
Хранится в guild_settings (family:*); чего нет — берётся из окружения (config), т.е. у домашней семьи всё как было.
brand() подставляет профиль в любой текст, написанный под семью по умолчанию."""
import re

from . import config

DEFAULT_TITLE = "Ульяновская Династия"
FIELDS = {  # ключ: (подпись, значение по умолчанию)
    "name": ("Название семьи", config.FAMILY),
    "gen": ("Родительный падеж («семья …»)", config.FAMILY_GEN),
    "server": ("Игровой сервер", config.GAME_SERVER),
    "title": ("Титул для пиара", DEFAULT_TITLE),
    # игровой проект (core/projects.py): «Россия Онлайн», «Majestic RP» или любое название
    "project": ("Проект: Россия Онлайн / Majestic RP / …", None),
}


# Дерево настроек (/настройки, шаг «Модули» мастера): модуль → его отдельные действия.
# Хранение: mod:<модуль> — рубильник всего модуля, mod:<модуль>:<действие> — отдельное действие ("1"/"0").
# Новую отключаемую фичу — добавить сюда и проверить в коде: bot.feature(guild, "модуль:действие").
MODULES = {
    "assistant": ("🎩 Швейцар в чате", {
        "chat": "Отвечает в чате (ИИ-помощник)",
        "voicemsg": "Понимает голосовые сообщения: в ЛС — все, на сервере — ответом на сообщение бота",
        "brief": "Сквозной разбор по данным семьи: дела, люди, база (лучше всего с Claude)",
        "followup": "Понимает продолжение разговора без «Швейцар» (1,5 мин после ответа; ИИ решает по смыслу)",
        "history": "Ищет по истории чатов: кто, что и когда писал (только в каналах, которые видит спросивший)",
        "alive": "Живые ответы: на вопросы о семье отвечает своими словами, а не сухой справкой",
        "analyst": "Аналитик: на любой вопрос о семье сам собирает ответ из данных — словами, таблицей, графиком",
        "image": "Рисует и правит картинки: «Швейцар, нарисуй…», ответом на фото — «поменяй…»",
    }),
    "persona": ("🧠 Характер Швейцара", {
        "greet": "Встречает входящих в войс",
        "visit": "Проведывает тех, кто сидит один",
        "catchup": "Пересказ голосом «что пропустил» при входе в войс (каждый включает себе: /помощник пересказ)",
        "tease": "Подколы и дерзость (выкл — вежливый)",
        "memory": "Помнит людей: досье, обиды, прозвища",
    }),
    "moderation": ("🛡 Модерация", {
        "antispam": "Анти-спам: мут за флуд и масс-пинги",
        "invites": "Чужие приглашения (реклама)",
        "scam": "Скам и фишинг-ссылки",
        "realmoney": "Сделки за реальные деньги",
        "ai": "ИИ-проверка сообщений",
        "autopunish": "Авто-наказания (удаление + мут за тяжёлое)",
        "raid": "Анти-рейд: волна входов за минуту → режим рейда (мут новичков, свежие аккаунты — вон)",
        "nuke": "Анти-нюк: кто-то массово удаляет каналы/роли или банит → снять с него роли и тревога",
        "conflicts": "ИИ замечает, когда в чате разгорается ссора, и тихо сообщает руководству (без наказаний)",
        "automod": "Встроенный AutoMod Discord: реклама, скам, «за реал», спам и массовые упоминания блокируются ДО "
                   "публикации (только у гостей; семью не трогает)",
    }),
    "treasury": ("💰 Казна", {
        "dues": "Членские взносы и должники",
        "salary": "Зарплаты из казны",
        "fines": "Штрафы",
        "remind": "Напоминания в ЛС: штрафы (раз в день) и взнос (за 2 дня до конца периода)",
        "cards": "Картинки: табло баланса на панели канала казны и чек к каждой операции (приход, расход, штраф…)",
    }),
    "hr": ("🗂 Кадры", {
        "exam": "Экзамен при вступлении (выкл — анкета сразу к рекрутёрам)",
        "quest": "База данных: игровые данные каждого члена семьи, новичка без них не повысить (сайт → «Набор»)",
        "auto": "Авто-перевод новичка в Члены семьи после срока (выкл — спросит)",
        "remind": "Напоминания наставнику по ходу испытательного срока",
        "ai_mentor": "ИИ-наставник: наставник не ответил новичку в ветке за 10 минут — бот отвечает по базе знаний",
        "sensor": "ТЕСТ: «🔎 Пробить» в заявке — серверы и роли человека с discord-sensor.com (сайт → «Набор»)",
        "nick": "Контроль ника по шаблону (/ник шаблон): ЛС, если ник не по форме",
        "surname": "При приёме ставить в ник фамилию семьи: Ivan_Petrov → Ivan_Ulyanov, Мария Петрова → Мария Ульянова",
    }),
    "auto": ("🤖 Автоматизация", {
        "search": "Поиск в интернете для ответов Швейцара",
        "missed": "«Что я пропустил» — ИИ-сводка за часы",
        "drafts": "ИИ-черновики объявлений, ивентов, пиар-постов",
        "schedule": "Отложенные объявления",
        "relay": "Ретранслятор внешних анонсов в новости (/ретранслятор)",
        "covers": "Обложки к новостям: фото из новости или картинка ИИ с заголовком (ретранслятор, черновики)",
    }),
    "jobs": ("💼 Кто где работает", {
        "board": "Канал с таблицей мест работы (МВД, больница, Вести…): каждый отмечает себя кнопкой",
        "guests": "Показывать в таблице людей не из семьи (выкл — только семья; отметки остальных сохраняются)",
    }),
    "game": ("🎮 Данные из игры", {
        "prices": "Цены маркетплейса: «почём Sultan?», история и график (ключ API — сайт → «Игра»)",
        "rating": "Рейтинг организаций: место семьи в сводке и канале",
        "zones": "ПСН, зоны каптов, войны: кто держит, кто забирал, сообщения о смене владельца",
        "arena": "Матчи арены: режимы, банки, кто чаще создаёт",
    }),
    "garage": ("🚗 Автопарк", {
        "log": "Реестр машин семьи, журнал и канал автопарка",
    }),
    "forum": ("⚖️ Суды и жалобы (форум)", {
        "watch": "Следить за жалобами, исками и обращениями против семьи на форуме (нужен аккаунт: /форум вход)",
        "ping": "Пинговать того, на кого подали (дело против Главы — Главу)",
    }),
    "lawyer": ("⚖️ ИИ-юрист", {
        "channel": "Отвечает в канале юриста и на упоминания",
        "quiz": "Квиз недели по законам и правилам: 5 вопросов в общем чате (суббота), итоги в объявлениях",
        "update": "Сам раз в сутки проверяет документы базы со ссылками и пишет в канал юриста, что появилось, "
                  "пропало и изменилось",
    }),
    "reports": ("📊 Отчёты", {
        "digest": "Сводка Главе в ЛС",
        "weekly": "Еженедельный отчёт активности",
        "newspaper": "Газета недели: черновик в бот-команды по воскресеньям, публикация кнопкой",
        "insights": "Разбор по цифрам: активность, состав, заявки, рекрутёры (речью: «как у нас дела за неделю»)",
    }),
    "events": ("📣 Сборы", {
        "discord": "Сбор со временем — ещё и событие сервера Discord (видно в шапке, Discord сам напоминает)",
        "results": "Итоги сбора: кто пришёл, кто обещал и не пришёл + кнопка «Премия пришедшим»",
        "dm": "За час до сбора — ЛС отметившимся с кнопками «Приду» / «Не смогу»",
        "choice": "Распределение: объявление с кнопками выбора (кто куда идёт), автору — таблица в ЛС",
    }),
    "voice": ("🎙 Войсы", {
        "moved": "Перенесли человека в войс, куда ему нельзя (друга семьи — в семейный) — он может там говорить; "
                 "доступ снимается, когда он выйдет",
        "minutes": "Запись собраний: в «📋 Собрание» есть совет и ещё кто-то — бот сам заходит, записывает и "
                   "расшифровывает всё сказанное, после — черновой отчёт Главе в ЛС и в канал совета",
        "music": "Команды музыки голосом: «Швейцар, пауза», «другую песню», «включи …» — сразу, без ИИ",
    }),
    "journal": ("📜 Журнал действий", {
        "voice": "Вход, выход и переходы по войсам",
        "mic": "Микрофон, звук, камера, стрим (и серверный мут)",
        "members": "Ники, роли, аватары, тайм-ауты, вход/выход с сервера",
        "messages": "Изменённые и удалённые сообщения",
        "server": "Каналы, роли, права, приглашения, баны, кики (журнал аудита)",
    }),
    "service": ("🛠 Служебное", {
        "backup": "Ежедневная копия базы владельцу",
        "watchdog": "Сторож: ЛС Главе, если ИИ/голос/связь лежат дольше 10 минут",
        "hosting": "Напоминать владельцу продлить хостинг (только домашний сервер)",
        "boards": "Живые картинки на панелях: заявки, кадры, база данных, личные комнаты и другие",
    }),
}
# Числа семьи (/настройки → «🔢 Числа»): ключ set:<имя> в guild_settings → (подпись, по умолчанию, мин, макс).
# Раньше это были переменные окружения хоста — одни на все семьи, и семья не могла их поменять без кода.
NUMBERS = {
    "warn_limit": ("Выговоров до разбора исключения", 3, 1, 10),
    "warn_days": ("Выговор сгорает через, дней (0 — никогда)", config.WARN_DAYS, 0, 365),
    "digest_days": ("Сводка Главе раз в, дней (0 — выкл)", config.DIGEST_DAYS, 0, 30),
    "market_days": ("Объявление на рынке живёт, дней", config.MARKET_DAYS, 1, 60),
    "probation_days": ("Испытательный срок, дней", config.MENTOR_DAYS, 1, 60),
    "exam_questions": ("Вопросов в экзамене", config.EXAM_QUESTIONS, 3, 30),
    "exam_pass": ("Нужно верных ответов", config.EXAM_PASS, 1, 30),
    "exam_time": ("Время на экзамен, минут", config.EXAM_TIME_MIN, 3, 60),
    "about_questions": ("Вопросов о себе в заявке (0 — не спрашивать)", 2, 0, 5),
    "exam_retry": ("Пересдача через, минут", config.EXAM_RETRY_MIN, 0, 10080),
    "journal_days": ("Журнал действий хранится, дней", 30, 1, 180),
    "app_ping_hours": ("Пинг кадрам, если заявку не взяли за, часов (0 — выкл)", 2, 0, 72),
    "auto_idle_days": ("Автоперевод: не переводить, если не появлялся, дней (0 — не смотреть)", 5, 0, 60),
    "claude_daily": ("Claude: вызовов в день (0 — без лимита)", 300, 0, 20000),
    "steps_cents": ("Швейцар по шагам: сколько центов в день (0 — выключено)", 100, 0, 100000),
    "ask_daily": ("Claude: вопросов обо всём в день на всю семью (дальше отвечает бесплатный ИИ)", 60, 0, 5000),
    "ask_person": ("Claude: вопросов обо всём в день на человека (руководству — без ограничения)", 10, 0, 1000),
    "image_daily": ("Картинок в день на всю семью (0 — не рисовать)", 30, 0, 200),
    "image_person": ("Картинок в день на человека (0 — только руководство)", 5, 0, 50),
    "visit_from": ("Проведывать в войсе: с какого часа (МСК)", 8, 0, 23),
    "visit_to": ("Проведывать в войсе: до какого часа (МСК)", 2, 0, 23),
    "alone_min": ("Проведать, если человек один в войсе, минут", 20, 5, 240),
    "greet_hours": ("Встречать одного человека в войсе не чаще, часов", 4, 1, 48),
    "follow_sec": ("Продолжение разговора без «Швейцар», секунд", 90, 30, 600),
    "choice_remind_hours": ("Напоминание не выбравшим (распределение) не чаще, часов", 3, 1, 48),
}
# в одной группе не больше 5 чисел: окно Discord вмещает максимум 5 полей (иначе оно не откроется)
NUMBER_GROUPS = {"discipline": ("⚖️ Дисциплина и новички", ["warn_limit", "warn_days", "probation_days",
                                                            "auto_idle_days"]),
                 "periods": ("🗓 Сроки и напоминания", ["digest_days", "market_days", "journal_days",
                                                       "app_ping_hours", "choice_remind_hours"]),
                 "persona": ("🎩 Швейцар: войс и разговор", ["visit_from", "visit_to", "alone_min", "greet_hours",
                                                          "follow_sec"]),
                 "exam": ("🧠 Экзамен", ["exam_questions", "exam_pass", "exam_time", "exam_retry",
                                           "about_questions"]),
                 "ai": ("🤖 ИИ: Claude и картинки", ["claude_daily", "ask_daily", "ask_person", "image_daily", "image_person"]),
                 "steps": ("🪜 Швейцар по шагам (Claude)", ["steps_cents"])}
# Тексты семьи (/настройки → «📜 Тексты»): ключ text:<имя>. Пусто — текст по умолчанию из config (под семью).
TEXTS = {
    "lawyer": ("⚖️ Инструкция юристу", "Как отвечать ИИ-юристу: порядок, стиль, ваши правила (можно из своего ИИ-чата)"),
    "rules": ("📜 Правила семьи", "Текст правил: канал правил и база ИИ-юриста"),
    "welcome": ("🏛 О семье", "Текст канала «о семье»: кто мы и как вступить"),
    "checklist": ("🎓 Чек-лист наставника", "Пункты испытательного срока — по одному в строке (до 20)"),
    "situational": ("💬 Вопросы анкеты", "Вопросы о себе — по одному в строке: «Вопрос | подсказка» (из них берутся 2)"),
}


def number(db, gid, key):
    """Число семьи из /настройки (или значение по умолчанию), с ограничением диапазона."""
    _, default, lo, hi = NUMBERS[key]
    raw = db.gget(gid, f"set:{key}") if gid else None
    if raw is None and key == "probation_days" and gid:
        raw = db.gget(gid, "probation:days")  # старый ключ (/наставник срок)
    try:
        return max(lo, min(hi, int(raw))) if raw not in (None, "") else default
    except (TypeError, ValueError):
        return default


def safe_num(bot, guild, key):
    """bot.num, но без падений (в тестах и до загрузки базы) — тогда значение по умолчанию."""
    try:
        return int(bot.num(guild, key))
    except Exception:  # noqa: BLE001
        return NUMBERS[key][1]


def in_hours(hour, start, end):
    """Час внутри окна [start, end) по кругу суток: (8, 2) — с 08:00 до 02:00; start == end — круглые сутки."""
    if start == end:
        return True
    return start <= hour < end if start < end else (hour >= start or hour < end)


def text(db, gid, key):
    """Текст семьи (или None — тогда берётся текст по умолчанию)."""
    v = db.gget(gid, f"text:{key}") if gid else None
    return v if v and v.strip() else None


def checklist(db, gid):
    t = text(db, gid, "checklist")
    items = [ln.strip(" •-–\t") for ln in t.splitlines() if ln.strip(" •-–\t")] if t else []
    return items[:20] or list(config.MENTOR_CHECKLIST)


def situational(db, gid):
    t = text(db, gid, "situational")
    out = []
    for ln in (t.splitlines() if t else []):
        q, _, hint = ln.strip(" •-–\t").partition("|")
        if q.strip():
            out.append((q.strip()[:45], (hint.strip() or "Ответь честно и развёрнуто")[:100]))
    return out if len(out) >= 2 else list(config.SITUATIONAL)


DEFAULT_OFF = {"hr:quest", "hr:sensor", "hr:auto", "hr:nick", "hr:surname", "game", "auto:relay", "moderation:automod", "forum", "lawyer:quiz"}  # "модуль" или "модуль:действие", которые по умолчанию выключены

# старые ключи feat:* (до дерева) → новое место; старые значения читаются, если новое не задано
LEGACY = {
    "ai_chat": ("assistant", "chat"),
    "ai_moderation": ("moderation", "ai"),
    "lawyer_channel": ("lawyer", "channel"),
    "voice_greet": ("persona", "greet"),
    "voice_visit": ("persona", "visit"),
    "digest": ("reports", "digest"),
    "backup": ("service", "backup"),
    "weekly_report": ("reports", "weekly"),
}
_LEGACY_BACK = {v: k for k, v in LEGACY.items()}
# совместимость: плоский список «ключ: подпись» старых модулей
FEATURES = {k: f"{MODULES[m][0]} · {MODULES[m][1][a]}" for k, (m, a) in LEGACY.items()}


def split_key(key):
    """«persona:visit» / «persona» / старый «voice_visit» → (модуль, действие|None)."""
    key = str(key or "").removeprefix("mod:")
    if key in LEGACY:
        return LEGACY[key]
    mod, _, act = key.partition(":")
    return mod, (act or None)


def _on(v, default):
    return (default if v is None else v) != "0"


def module_on(db, gid, mod):
    return _on(db.gget(gid, f"mod:{mod}"), "0" if mod in DEFAULT_OFF else "1")


def action_on(db, gid, mod, act):
    """Только флаг действия (без рубильника модуля)."""
    v = db.gget(gid, f"mod:{mod}:{act}")
    if v is None and (mod, act) in _LEGACY_BACK:
        v = db.gget(gid, f"feat:{_LEGACY_BACK[(mod, act)]}")
    return _on(v, "0" if f"{mod}:{act}" in DEFAULT_OFF else "1")


def feature(db, gid, key):
    """Включено ли у семьи: «модуль», «модуль:действие» или старый ключ feat:*. Без сервера — всё включено."""
    if not gid:
        return True
    mod, act = split_key(key)
    if mod not in MODULES:
        return _on(db.gget(gid, f"feat:{key}"), "1")
    if not module_on(db, gid, mod):
        return False
    return act is None or action_on(db, gid, mod, act)


def set_module(db, gid, mod, on):
    db.gset(gid, f"mod:{mod}", "1" if on else "0")


def set_action(db, gid, mod, act, on):
    db.gset(gid, f"mod:{mod}:{act}", "1" if on else "0")


def profile(db, gid):
    """{'name','gen','server','title','project'} для сервера gid (int)."""
    from . import projects
    out = {}
    for k, (_, default) in FIELDS.items():
        v = db.gget(gid, f"family:{k}") if gid else None
        out[k] = (v or "").strip() or (default if default is not None else projects.PROJECTS.get(
            projects.DEFAULT, projects.PROJECTS["ro"])["name"] or "RP-проект")
    return out


def quote(text):
    """Название или текст, который написал человек, — внутрь шаблона бота. brand() подставляет профиль семьи во весь готовый текст,
    и договор с настоящими «Ульяновыми» вышел бы от себя к себе; невидимый знак внутри слова его останавливает."""
    text = str(text or "")
    from . import projects
    for word in {DEFAULT_TITLE, config.FAMILY_GEN, config.FAMILY, config.GAME_SERVER, projects.PROJECTS["ro"]["name"]} - {"", None}:
        text = re.sub(re.escape(word), lambda m: m[0][0] + "\u2060" + m[0][1:], text, flags=re.I)
    return text


def keep(db, gid, text):
    """Текст человека или ИИ — в сообщение бота слово в слово: «война с Ульяновыми» у другой семьи не станет войной с собой."""
    return text if not text or brand(db, gid, text) == text else quote(text)


def brand(db, gid, text):
    """Текст «под Ульяновых» → под семью этого сервера. Для семьи по умолчанию — без изменений."""
    if not text or not isinstance(text, str) or not gid:
        return text
    p = profile(db, gid)
    pairs = [(DEFAULT_TITLE, p["title"]), (config.FAMILY_GEN, p["gen"]), (config.FAMILY, p["name"]),
             (config.GAME_SERVER, p["server"])]
    for old, new in pairs:
        if old and old != new:
            text = text.replace(old, new)
    from . import projects
    return projects.rebrand(text, projects.info(db, gid))
