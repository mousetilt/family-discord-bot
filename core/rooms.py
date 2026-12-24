# -*- coding: utf-8 -*-
"""Права личной голосовой комнаты: закрыть, скрыть, пустить, выгнать, передать. Без сети и базы — только права канала.

Право закрываем сразу всем ролям (и @everyone), а открываем людям поимённо: в закрытой и скрытой комнате остаются бот, хозяин,
те, кто внутри, и те, кого пустили. Discord получает готовые права одним запросом — cogs/voice_rooms.py."""
import re

import discord

PO = discord.PermissionOverwrite
OWNER_PERMS = dict(view_channel=True, connect=True, speak=True, manage_channels=True, move_members=True, mute_members=True)
STREAM_PERMS = dict(OWNER_PERMS, stream=True, use_voice_activation=True)  # хозяин закрытого стрима
INVITE_PERMS = dict(view_channel=True, connect=True, speak=True, use_voice_activation=True)  # кого пустил хозяин
INSIDE_PERMS = dict(view_channel=True, connect=True, speak=True)  # кто был внутри, когда комнату закрыли: может вернуться
BOT_PERMS = dict(view_channel=True, connect=True, speak=True, send_messages=True, embed_links=True, attach_files=True,
                 read_message_history=True, move_members=True, manage_channels=True)
LIMITS = [0, 2, 3, 4, 5, 6, 8, 10, 15, 20]  # что предлагает список «Лимит»; 0 — без лимита


def is_role(target):
    """Ключ прав канала — роль? Роль или человек, которых нет в памяти бота, лежат там номером (Object)."""
    return isinstance(target, discord.Role) or getattr(target, "type", None) is discord.Role


def closed(overwrites, default_role, name, lead=()):
    """Закрыто ли право всем ролям: connect — комната закрыта, view_channel — скрыта (руководству, lead, её видно всегда)."""
    return default_role in overwrites and all(getattr(p, name) is False for t, p in overwrites.items() if is_role(t) and t.id not in lead)


def shut(ch, name, lead=()):
    return closed(ch.overwrites, ch.guild.default_role, name, lead)


def bare_name(name):
    """Имя комнаты без значка бота впереди."""
    return re.sub(r"^\s*[🔊🔴]\s*", "", str(name or "")).strip()


def full_name(name, private):
    return f"{'🔴' if private else '🔊'} {' '.join(bare_name(name).split())}"[:100]


class Rights:
    """Права комнаты, какими они станут. Берём текущие, меняем и отправляем `ow` одним edit(overwrites=…)."""

    def __init__(self, guild, overwrites, owner_id, private=False, lead=()):
        """lead — номера ролей руководства: скрытую комнату они видят, иначе за порядком в ней следить некому."""
        self.guild, self.owner_id, self.private, self.lead = guild, owner_id, private, set(lead)
        self.ow = {t: PO(**dict(p)) for t, p in overwrites.items()}  # копия: права категории портить нельзя

    def find(self, uid):
        return next((t for t in self.ow if t.id == uid), None)

    def _add(self, who, perms, force=False):
        """Добавить личные права. Без force не спорим с тем, что уже задано лично (запрет после «Выгнать» остаётся)."""
        have = getattr(self.guild.me, "guild_permissions", None)
        p = self.ow.setdefault(self.find(who.id) or who, PO())
        for name, on in perms.items():
            # права, которого нет у самого бота, Discord выдать не даст — и отклонит весь запрос
            if (force or getattr(p, name) is None) and (have is None or getattr(have, name)):
                setattr(p, name, on)

    def own(self, member):
        """Права хозяина."""
        self.owner_id = member.id
        self._add(member, STREAM_PERMS if self.private else OWNER_PERMS, force=True)

    def keep_bot(self):
        """Боту комната видна и доступна всегда: иначе не поставить панель, не войти с музыкой и не открыть обратно."""
        if self.guild.me is not None:
            self._add(self.guild.me, BOT_PERMS, force=True)

    def closed(self, name):
        return closed(self.ow, self.guild.default_role, name, self.lead)

    def close(self, name, inside):
        """Закрыть право (connect · view_channel) всем ролям. Бот, хозяин и те, кто внутри, его сохраняют."""
        self.ow.setdefault(self.guild.default_role, PO())
        for t, p in self.ow.items():
            if is_role(t):
                setattr(p, name, False)
        if name == "view_channel":
            for r in [r for r in self.guild.roles if r.id in self.lead]:
                self.ow.setdefault(self.find(r.id) or r, PO()).view_channel = True
        self.keep_bot()
        owner = self.find(self.owner_id) or self.guild.get_member(self.owner_id)
        if owner is not None:
            self.own(owner)
        for m in inside:
            self._add(m, INSIDE_PERMS)

    def reopen(self, name, base, keep=()):
        """Вернуть право ролям — как в категории (base). Личное не трогаем: кого выгнали, тот так и не зайдёт.
        Комната снова открыта и видна всем — права «был внутри, когда закрывали» больше не нужны; keep — чьи не снимать."""
        roles = {t.id: p for t, p in base.items()}
        for t, p in self.ow.items():
            if is_role(t):
                was = roles.get(t.id)
                setattr(p, name, getattr(was, name) if was is not None else None)
        if self.closed("connect") or self.closed("view_channel"):
            return
        spare = PO(**INSIDE_PERMS).pair()
        for t in [t for t, p in self.ow.items() if not is_role(t) and t.id not in keep and p.pair() == spare]:
            del self.ow[t]

    def let_in(self, people):
        """Пустить: зайдут и в закрытую, и в скрытую комнату. Прежний запрет снимается."""
        for m in people:
            self.ow.pop(self.find(m.id), None)
            self._add(m, INVITE_PERMS, force=True)

    def ban(self, people):
        for m in people:
            self.ow.pop(self.find(m.id), None)
            self.ow[m] = PO(connect=False)

    def pass_to(self, new, inside):
        """Новый хозяин — new. Прежний отдаёт свои права, но если он внутри закрытой комнаты — может вернуться."""
        old = self.find(self.owner_id)
        if old is not None:
            del self.ow[old]
        for m in inside:
            if m.id == self.owner_id and (self.closed("connect") or self.closed("view_channel")):
                self._add(m, INVITE_PERMS, force=True)
        self.own(new)
