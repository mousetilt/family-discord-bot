# -*- coding: utf-8 -*-
"""Исправления после ревью, участок w3b: имя рядом с фамилией, копия базы, наборы SoundCloud, новости дела, соседи тестов."""
import time

from core.forum import analyze, find_person, surname_rx
from tests.test_fix_d3 import Cycle, folk

RX = surname_rx("Ульянов")


class NameBeside(Cycle):
    """Р-4: имя, отделённое от фамилии запятой, скобкой или прозвищем, — всё ещё имя этого человека."""
    ALL = folk("Ваня", "Никита", "Иван", "Роман")

    def who(self, text, title="Жалоба"):
        r = analyze(title, text, "Чужой", RX, self.ALL)
        return r["who"] and r["who"]["name"].split()[0]

    def test_separated_names(self):
        for text in ("Ответчик: Ваня «Ваньок» Ульянов", "Ник нарушителя: Ульянов, Ваня", "Ответчик: Ваня (Ульянов)",
                     "Ответчик: Ваня [Ульянов]", "Ответчик: Ваня-Ульянов", 'Ответчик: Ваня "Тигр" Ульянов', "Ответчик: Ваня, Ульянов",
                     "Ответчик: Ваня (Тигр) Ульянов", "Ответчик: Ульянов (Ваня)", "Ответчик: Ульянов «Тигр» Ваня", "Ответчик: «Ваня» Ульянов",
                     "Ответчик: Ulyanov, Vanya | 64524", "Ответчик Ульянов, Ваня Петрович", "Ответчик: Ваня Петрович «Тигр» Ульянов",
                     "Ответчик: Ульянов – Ваня", "Ответчик: сотрудник ФСБ Ульянов, позывной Тигр" + "\nНик нарушителя: Ульянов Ваня",
                     "Ник нарушителя: Ваня, сотрудник ФСБ, Ульянов", "Прошу наказать Ульянова, Ваню за ДТП"):
            self.assertEqual(self.who(text), "Ваня", text)
            self.assertEqual((find_person(self.ALL, text.split("\n")[-1], RX) or {}).get("name"), "Ваня Ульянов", text)

    def test_other_people_are_not_taken(self):
        for text in ("Ответчик: Сергей «Ваня» Ульянов", "Ответчик: Сергей Ульянов, Ваня", "Ответчик: Ульянов, Иван Кротов",
                     "Ответчик: Ульянов, Кротов Иван", "Прошу наказать Ульянова, Иванова, Петрова", "Ответчик: Ульянов, свидетель Иван",
                     "Ответчик: Ульянов, истец: Иван", "Ответчик: Кротов Иван (Ульянов)", "Прошу наказать Ульянова, Иван мне всё рассказал",
                     "Истец Мавроди Иван - Ульянов", "Ответчик: Ульянов, на видео Иван Кротов", "Ответчик: Романов-Ульянов",
                     "Ответчик: Ульянов, Романов", "Ответчик: Ульянов, Ivanov"):
            self.assertIsNone(self.who(text), text)

    def ask(self, title, body, **case):
        self.db.q("DELETE FROM forum_cases")
        row = dict(guild_id=5, thread_id=77, title=title, url="u", kind="иск", role="defendant", defendant="Ульянов", applicant="Чужой",
                   status="pending", body=body, updated_ts=1, **case)
        self.db.q(f"INSERT INTO forum_cases({', '.join(row)}) VALUES({', '.join('?' * len(row))})", *row.values())
        for k in ("forum:last", "forum:last_ok"):
            self.db.gset(5, k, int(time.time()))
        return self.fw.person_report(self.g, self.person)

    def setUp(self):
        super().setUp()
        self.person = type("M", (), {"id": 11, "display_name": "Ваня Ульянов"})()

    def test_old_unlinked_case_is_found(self):
        """Дело уже лежит в базе без привязки — человек его всё равно видит."""
        for body in ("Ответчик: Ваня «Ваньок» Ульянов", "Ник нарушителя: Ульянов, Ваня", "Ответчик: Ваня (Ульянов)"):
            r = self.ask("Исковое заявление", body)
            self.assertIn("Исковое заявление", r, body)
            self.assertNotIn("Чисто", r)
            self.assertNotIn("озможно", r)

    def test_nameless_case_is_maybe_yours(self):
        r = self.ask("Исковое заявление", "Ответчик: Ульянов")
        self.assertNotIn("Чисто", r)
        self.assertIn("Возможно, про тебя", r)
        self.assertIn("Исковое заявление", r)

    def test_someone_elses_case_stays_clean(self):
        for body, case in (("Ответчик: Сергей Ульянов", {}), ("Ответчик: Ульянов", {"member_id": 99}), ("Ответчик: Ульянов", {"head": 1})):
            self.assertIn("Чисто", self.ask("Иск", body, **case), body)
        self.assertNotIn("Чисто", self.ask("Иск", "Ответчик: Ульянов"))
        self.person.display_name = "Пётр Кротов"
        self.db.q("DELETE FROM forum_people")
        self.assertIn("Чисто", self.ask("Иск", "Ответчик: Ульянов"))  # человек с другой фамилией тут ни при чём
