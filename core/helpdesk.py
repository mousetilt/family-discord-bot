# -*- coding: utf-8 -*-
"""ИИ-справочная: отвечает на вопросы о боте и сайте по «базе знаний» (FAQ, вкладки сайта, модули, команды).

Используют: поддержка сайта (`/support` — сначала ИИ, не справился или человек попросил — владельцу бота) и
«💬 Помощник» семьи (вкладка сайта — помогает настроить, с учётом состояния ИМЕННО этой семьи).
ИИ отвечает только по базе; не знает — честно говорит и предлагает позвать человека (`human: true`)."""
import re

TABS_HELP = {  # вкладка сайта → что там делают (ссылка /g/<id>?tab=<ключ>)
    "overview": "Обзор: сводка семьи, журнал изменений сайта, советы",
    "setup": "Мастер настройки: анализ сервера → профиль → ИИ → роли → каналы → модули → сборка сервера",
    "check": "Проверка: что не так с ботом на сервере (права, роли, каналы, ИИ) и кнопки «исправить»",
    "modules": "Модули: включить/выключить любую функцию бота и её части",
    "numbers": "Числа: сроки, лимиты, пороги (выговоры, срок новичка, экзамен, лимит Claude)",
    "texts": "Тексты и картинки: правила, «о семье», вопросы анкеты, чек-лист наставника, картинки панелей и заявки",
    "roles": "Роли: какая роль сервера — Глава, зам, старший состав и т.д., доступы; какие роли создавать при сборке",
    "channels": "Каналы: какой канал для чего боту; каких нет и надо ли их создавать",
    "stats": "Статистика войса и сообщений", "voice": "Запись войса: кто где был",
    "journal": "Журнал действий участников", "post": "Сообщения: отправить эмбед в канал или запланировать (с картинкой)",
    "more": "Ещё: места работы, шаблон ника, взносы, зарплаты, ставки рекрутёров",
    "profile": "Профиль семьи: название, проект/игра, сервер, цвет, ник бота",
    "persona": "Характер Швейцара: свой текст, готовые образы, генерация ИИ",
    "ai": "ИИ: ключи Groq/Gemini/Claude семьи, основной ИИ и ключ Cloudflare для картинок («Швейцар, нарисуй…»)",
    "game": "Игра: ключ официального API игры (вводит только владелец сервера, у каждой семьи свой), цены маркетплейса, "
            "рейтинг организаций, ПСН и капты, какая семья наша",
    "plan": "Тариф: подписка Плюс/Про, оплата, подарочные коды",
    "assistant": "Помощник: спросить ИИ, как что настроить",
    "recruit": "Набор: этапы вступления, вопросы заявки и экзамена, данные члена семьи (база данных, задание для повышения), тексты бота, "
               "генерация вопросов и заданий ИИ",
    "exam": "Экзамен: кто проходит тест прямо сейчас (вопрос, ответы, время) и последние попытки",
    "roster": "Состав семьи; клик по нику — карточка человека: сменить ранг, должности, роли сервера, отпуск на любой "
              "срок, работа в игре, выдать/снять выговор",
}

SYSTEM = """Ты — справочная бота «Швейцар» (Discord-бот для RP-семей + сайт-панель). Отвечай по-русски, коротко и
по шагам (что нажать, где), только по БАЗЕ ЗНАНИЙ и СОСТОЯНИЮ ниже. Не выдумывай кнопок, команд и функций, которых
нет в базе. Ссылки на вкладки сайта пиши как [Название](tab:ключ). Если вопрос не про бота, это ошибка/сбой,
нужно решение разработчика, деньги/оплата/возврат, удаление данных — или ты не уверен в ответе, поставь "human": true.
Верни JSON: {"answer": "ответ (до 1200 знаков, можно **жирный** и списки)", "human": true|false}"""


def knowledge(bot=None, commands=None):
    """Текст базы знаний (≈ до 9 тыс. знаков): FAQ, вкладки, модули, команды."""
    from . import family, webpub
    faq = "\n".join(f"В: {q}\nО: {re.sub(r'<[^>]+>', '', a)}" for q, a in webpub.FAQ)
    tabs = "\n".join(f"- {k}: {v}" for k, v in TABS_HELP.items())
    mods = "\n".join(f"- {title}: " + "; ".join(acts.values()) for _m, (title, acts) in family.MODULES.items())
    cmds = ""
    if commands:
        cmds = "\n".join(f"/{n} — {d}" for n, d, _a in commands)[:3500]
    return (f"ЧАСТЫЕ ВОПРОСЫ:\n{faq}\n\nВКЛАДКИ САЙТА (/g/<сервер>?tab=ключ):\n{tabs}\n\nМОДУЛИ:\n{mods[:2500]}"
            + (f"\n\nКОМАНДЫ DISCORD:\n{cmds}" if cmds else ""))


def family_state(bot, g):
    """Коротко о семье для помощника: тариф, ИИ, проблемы из «Проверки», выключенные модули."""
    from . import family, health
    lines = [f"Сервер: {g.name}"]
    try:
        lines.append(f"Тариф: {str(bot.plan(g))}")
    except Exception:  # noqa: BLE001
        pass
    try:
        ai = bot.ai_for(g)
        lines.append("ИИ: " + (str(getattr(ai, "name", "есть")) if ai.on else "выключен (нет ключа)"))
    except Exception:  # noqa: BLE001
        pass
    try:
        items = health.check(bot, g)
        bad = [f"- {i.text}" for i in items if getattr(i, "level", "") != health.OK][:12]
        lines.append("Проверка нашла:\n" + ("\n".join(bad) if bad else "- всё в порядке"))
    except Exception:  # noqa: BLE001
        pass
    try:
        off = [t for m, (t, _a) in family.MODULES.items() if not family.module_on(bot.db, g.id, m)]
        lines.append("Выключены модули: " + (", ".join(off) if off else "нет"))
    except Exception:  # noqa: BLE001
        pass
    return "\n".join(lines)


async def answer(ai, question, kb, state="", history=None):
    """→ {"answer": str, "human": bool}. ИИ упал — None."""
    hist = ""
    for q, a in (history or [])[-4:]:
        hist += f"Вопрос: {q}\nОтвет: {a}\n"
    prompt = (f"БАЗА ЗНАНИЙ:\n{kb}\n\n" + (f"СОСТОЯНИЕ СЕМЬИ:\n{state}\n\n" if state else "")
              + (f"РАНЬШЕ В ЭТОМ РАЗГОВОРЕ:\n{hist}\n" if hist else "") + f"ВОПРОС: {question[:2000]}")
    try:
        d = await ai.ask_json(SYSTEM, prompt, max_tokens=700)
    except Exception:  # noqa: BLE001 — лимит/сеть
        return None
    if not isinstance(d, dict) or not str(d.get("answer") or "").strip():
        return None
    return {"answer": str(d["answer"]).strip()[:1500], "human": bool(d.get("human"))}


def render(text, gid=None):
    """Ответ ИИ → HTML: экранирование, **жирный**, ссылки [Имя](tab:ключ) → вкладки сайта семьи."""
    import html
    t = html.escape(str(text or ""))
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t)

    def link(m):
        name, key = m.group(1), m.group(2)
        if key not in TABS_HELP:
            return name
        href = f"/g/{gid}?tab={key}" if gid else "/"
        return f'<a href="{href}">{name}</a>'
    t = re.sub(r"\[([^\]]{1,60})\]\(tab:(\w+)\)", link, t)
    return t.replace("\n", "<br>")
