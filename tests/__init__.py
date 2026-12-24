# -*- coding: utf-8 -*-
"""Тестам — своя временная база: в family.db рядом с кодом могут лежать настоящие данные семьи.
Кто при запуске загрузится первым, заранее не известно, а путь к базе читается один раз, при загрузке core.config."""
import os
import sqlite3
import tempfile

os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(prefix="family_tests_"), "test.db"))
REAL = os.path.normcase(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "family.db"))


def _guarded(real):
    def connect(database, *a, **k):
        if not isinstance(database, bytes) and os.path.normcase(os.path.abspath(database)) == REAL:
            raise AssertionError("тест открывает настоящую базу family.db — дай ему временную (DB_PATH или DB(':memory:'))")
        return real(database, *a, **k)
    return connect


sqlite3.connect = _guarded(sqlite3.connect)
