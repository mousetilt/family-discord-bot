# -*- coding: utf-8 -*-
"""Фамилия семьи в нике (core/surname): формы фамилии, пол, разные ники, шаблоны, лимит Discord."""
import unittest
from unittest.mock import patch

from core import names, surname

U = "Ульяновы"


class Forms(unittest.TestCase):
    """Название семьи → мужская и женская фамилия."""
    SAME = {"Черных", "Седых", "Шевченко", "Корлеоне", "Шелби", "Сопрано", "Медичи", "Росси", "Бонд", "Эскобар", "Мартин", "Corleone", "Shelby"}
    GOOD = {
        "Ульяновы": "Ульянов Ульянова", "Легасовы": "Легасов Легасова", "Соловьёвы": "Соловьёв Соловьёва", "Пушкины": "Пушкин Пушкина",
        "Птицыны": "Птицын Птицына", "Вяземские": "Вяземский Вяземская", "Троцкие": "Троцкий Троцкая", "Трубецкие": "Трубецкой Трубецкая",
        "Донские": "Донской Донская", "Толстые": "Толстой Толстая", "Петросяны": "Петросян Петросян", "Ковальчуки": "Ковальчук Ковальчук",
        "Римские-Корсаковы": "Римский-Корсаков Римская-Корсакова", "Ульянов": "Ульянов Ульянова", "Вяземский": "Вяземский Вяземская",
        "УЛЬЯНОВЫ": "Ульянов Ульянова", "⚜️ ульяновы ⚜️": "Ульянов Ульянова", "Семья Ульяновых": "Ульянов Ульянова",
        "Клан Волковых": "Волков Волкова", "Ульяновы Family": "Ульянов Ульянова", "Ulyanovy": "Ulyanov Ulyanova", "Romanovs": "Romanov Romanova",
        "«Ульяновы» · Арбатский": "Ульянов Ульянова", "Ульяновы RP": "Ульянов Ульянова", "Великие Вороновы": "Воронов Воронова",
        "Легасовы и Ко": "Легасов Легасова",
        "Vyazemskie": "Vyazemsky Vyazemskaya"}
    BAD = ("Толстые Коты", "Русские Медведи", "Быстрые Машины", "Ульяновы и Легасовы", "Белые волки", "Волки", "Тигры", "Совы", "Братство", "Империя", "Легион", "Магазин", "Психи", "Бешеные", "Black Rose",
           "Ульяновская Династия", "", None, "🔥", "777")

    def test_forms(self):
        for name, want in {**self.GOOD, **{n: f"{n} {n}" for n in self.SAME}}.items():
            self.assertEqual(surname.forms(name), tuple(want.split()), name)
        for name in self.BAD:
            self.assertIsNone(surname.forms(name), name)

    def test_without_dictionary(self):
        with patch.object(names, "_MORPH", None):
            for name in ("Ульяновы", "Вяземские", "Трубецкие", "Римские-Корсаковы", "Семья Ульяновых", "Черных", "Шевченко", "Корлеоне"):
                self.assertEqual(surname.forms(name), tuple(self.GOOD.get(name, f"{name} {name}").split()), name)
            for name in ("Волки", "Братство", "Легион", "Империя", "Тигры"):
                self.assertIsNone(surname.forms(name), name)

    def test_latin(self):
        for ru, en in (("Ульянов", "Ulyanov"), ("Ульянова", "Ulyanova"), ("Вяземский", "Vyazemsky"), ("Вяземская", "Vyazemskaya"),
                       ("Соловьёв", "Solovyov"), ("Королёв", "Korolev"), ("Васильев", "Vasiliev"), ("Зайцев", "Zaitsev"), ("Михайлов", "Mikhailov"),
                       ("Щербаков", "Shcherbakov"), ("Черных", "Chernykh"), ("Корлеоне", "Corleone"), ("Римский-Корсаков", "Rimsky-Korsakov")):
            self.assertEqual(surname.latin(ru), en)


class Sex(unittest.TestCase):
    MEN = ("Иван", "Никита", "Илья", "Саша", "Женя", "Данила", "Лука", "Миша", "Магомед", "Мустафа", "Тони", "Ivan", "Nikita", "Ilya", "Sasha",
           "Zhenya", "Dmitry", "Sergei", "Tony", "John", "Lev")
    WOMEN = ("Мария", "Анна", "Любовь", "Николь", "Адель", "Элис", "София", "Maria", "Yulia", "Olga", "Kate", "Emily", "Mary", "Anya")

    def test_names(self):
        for n in self.MEN:
            self.assertEqual(surname.sex(n), "m", n)
        for n in self.WOMEN:
            self.assertEqual(surname.sex(n), "f", n)

    def test_old_surname_helps(self):
        for name, old, want in (("Саша", "Петрова", "f"), ("Женя", "Вяземская", "f"), ("Саша", "Петров", "m"), ("Sasha", "Petrova", "f"),
                                ("Мишель", "Петрова", "f"), ("Мишель", "Петров", "m"), ("Мишель", "Дюбуа", None),
                                ("Никита", "Петрова", "m"), ("Мария", "Петров", "f")):  # имя без сомнений — фамилия не переубедит
            self.assertEqual(surname.sex(name, old), want, (name, old))

    def test_without_dictionary(self):
        with patch.object(names, "_MORPH", None):
            for n in ("Никита", "Илья", "Саша", "Женя", "Иван", "Nikita", "Ilya", "Sasha"):
                self.assertEqual(surname.sex(n), "m", n)
            for n in ("Мария", "Анна", "Николь", "Maria", "Kate"):
                self.assertEqual(surname.sex(n), "f", n)
            self.assertEqual(surname.sex("Саша", "Петрова"), "f")


class Nicks(unittest.TestCase):
    def test_in_place(self):
        """Без шаблона меняется только фамилия: разделители, ID, должность и прозвище остаются."""
        for nick, want in {
            "Ivan_Petrov": "Ivan_Ulyanov", "Maria_Petrova": "Maria_Ulyanova", "Иван Петров": "Иван Ульянов", "Анна Фатеева [77]": "Анна Ульянова [77]",
            "Ivan Petrov | 12345": "Ivan Ulyanov | 12345", "[12345] Иван Петров": "[12345] Иван Ульянов", "Ivan-Petrov": "Ivan-Ulyanov",
            "Иван Петров 12345": "Иван Ульянов 12345", "Петров Иван": "Ульянов Иван", "Petrov Ivan [5]": "Ulyanov Ivan [5]",
            "Иван Иванович Петров": "Иван Иванович Ульянов", "Петров Иван Иванович": "Ульянов Иван Иванович", "Иван П.": "Иван Ульянов",
            "Иван «Кот» Петров": "Иван «Кот» Ульянов", "[OG] Ivan Petrov": "[OG] Ivan Ulyanov", "Ivan Petrov | Лидер": "Ivan Ulyanov | Лидер",
            "Иван Петров | Главный Кадровик": "Иван Ульянов | Главный Кадровик", "Мария Петрова-Водкина": "Мария Ульянова",
            "Анна-Мария Петрова": "Анна-Мария Ульянова", "ivan_petrov": "Ivan_Ulyanov", "IVAN PETROV": "Ivan Ulyanov", "Иван": "Иван Ульянов",
            "Ivan [123]": "Ivan Ulyanov [123]", "Саша Петрова": "Саша Ульянова", "Саша Коваль": "Саша Ульянов", "Никита  Петров": "Никита Ульянов",
            "Ivan Петров": "Ivan Ulyanov", "Tony Montana": "Tony Ulyanov", "Kate Miller": "Kate Ulyanova", "Lev Tolstoy": "Lev Ulyanov",
            "Мартин Иден": "Мартин Ульянов", "Иван Ульянов [5]": "Иван Ульянов [5]", "Мария Ульянова": "Мария Ульянова",
            "꧁Иван Петров꧂": "꧁Иван Ульянов꧂",
        }.items():
            self.assertEqual(surname.change(nick, U), want, nick)

    def test_not_understood(self):
        """Не поняли — ник не трогаем."""
        for nick in ("", None, "Kotik", "Котик", "xXDarkXx", "12345", "🔥🔥", "Мишель Дюбуа", "Иван Петров Лидер", "Dr. Ivan Petrov",
                     "Романов Блэк", "José García"):
            self.assertIsNone(surname.change(nick, U), nick)
        for family in ("Белые волки", "Волки", "Братство", ""):
            self.assertIsNone(surname.change("Иван Петров", family), family)
        self.assertIsNone(surname.change("Иван Петров", "Corleone"))  # кириллицей эту фамилию не написать наугад

    def test_server_nick(self):
        """Ник с сервера может быть каким угодно: без известного имени не трогаем, хотя слов и два."""
        for nick in ("Dark Lord", "Тёмный Рыцарь", "Злой Кот", "Best Player [1]"):
            self.assertIsNone(surname.change(nick, U, sure=True), nick)
        self.assertEqual(surname.change("Ivan Petrov | 5", U, sure=True), "Ivan Ulyanov | 5")

    def test_other_families(self):
        for nick, family, want in (
                ("Андрей_Егоров", "Легасовы", "Андрей_Легасов"), ("Мария Петрова", "Вяземские", "Мария Вяземская"),
                ("Maria_Petrova", "Вяземские", "Maria_Vyazemskaya"), ("Мария Петрова", "Шевченко", "Мария Шевченко"),
                ("Ivan_Petrov", "Corleone", "Ivan_Corleone"), ("Ivan_Petrov", "Корлеоне", "Ivan_Corleone"),
                ("Мишель Дюбуа", "Корлеоне", "Мишель Корлеоне")):  # фамилия одна на всех — пол не нужен
            self.assertEqual(surname.change(nick, family), want, (nick, family))

    def test_template(self):
        for template, static, want in (
                ("Имя Фамилия [ID]", "123", "Ivan Ulyanov [123]"), ("Имя_Фамилия", "123", "Ivan_Ulyanov"), ("Имя_Фамилия | ID", "123", "Ivan_Ulyanov | 123"),
                ("ID | Имя Фамилия", 123, "123 | Ivan Ulyanov"), ("Фамилия Имя (ID)", "123", "Ulyanov Ivan (123)"),
                ("Имя Фамилия [ID]", None, "Ivan Ulyanov"), ("[ID] Имя Фамилия", "", "Ivan Ulyanov"), ("Имя [ID] Фамилия", None, "Ivan Ulyanov"),
                ("Имя [ID]", "5", None)):  # фамилии в шаблоне нет — менять нечего
            self.assertEqual(surname.change("Ivan_Petrov", U, template, static), want, (template, static))
        self.assertEqual(surname.change("Ivan Petrov 2 [137700]", U, "Имя Фамилия [ID]"), "Ivan Ulyanov [137700]")  # ID — из самого ника

    def test_limit(self):
        """32 знака: ID и фамилия целиком, имя короче; должность уходит первой."""
        for nick, family, template, static, want in (
                ("Константин Петров", "Рождественские", "Имя Фамилия [ID]", "1234567890", "Конс Рождественский [1234567890]"),
                ("Александр-Константин Петров", "Римские-Корсаковы", "Имя Фамилия [ID]", "1234567", "Алекс Римский-Корсаков [1234567]"),
                ("Александр Петров | Глава [12345]", "Рождественские", None, None, "Александр Рождественский [12345]")):
            got = surname.change(nick, family, template, static)
            self.assertEqual(got, want)
            self.assertLessEqual(len(got), surname.MAX)

    def test_without_dictionary(self):
        with patch.object(names, "_MORPH", None):
            for nick, want in {"Ivan_Petrov": "Ivan_Ulyanov", "Мария Петрова [77]": "Мария Ульянова [77]", "Саша Петрова": "Саша Ульянова",
                               "Никита Смирнов": "Никита Ульянов", "Nikita_Smirnov": "Nikita_Ulyanov", "Петров Иван": None, "Котик": None}.items():
                self.assertEqual(surname.change(nick, U), want, nick)


if __name__ == "__main__":
    unittest.main()
