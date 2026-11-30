"""Monitoring core — rewritten on the KitiShow0/monitor base.

Source: https://github.com/KitiShow0/monitor (main.py). Kept the proven
accuracy design and adapted it to Arch V3's session pool instead of a single
SESSION_STRING, and to snoser's `_session_lock` / `_connect_safe` /
`session_fingerprint` / `pin_for_session`:

- `Status` + `BAD_STATUSES` (BANNED / DELETED / NOT_FOUND) — what counts as
  "gone"; everything else is never a kill;
- `check_once` — `contacts.ResolveUsernameRequest`, type mismatch checks
  (channel vs group vs bot vs account), `entity.deleted`, `ChannelForbidden`,
  `ChannelPrivate`, `ChannelBanned`, `global_restriction` (only platform
  "all" — ios/android-only does NOT count);
- `safe_check` — FloodWait honoring up to `MAX_FLOOD_WAIT`, one retry;
- `check_target_status` — a ban verdict needs `CONFIRM_ATTEMPTS` identical
  bad results in a row (`CONFIRM_DELAY` between), else UNKNOWN;
- `STRIKES_TO_ALERT` — `watch_sweep` needs N consecutive bad sweeps;
- `supervise` — restart any crashed task forever with growing backoff;
- `save_data`/`load_data` — atomic `os.replace`, never drop a known entry;
- `CHECK_INTERVAL`, `DELAY_BETWEEN_TARGETS`, `WATCHDOG_INTERVAL`,
  `MAX_FLOOD_WAIT`, `VIP_USER_ID` (=Arch admin 6783917438),
  `normalize_username` (t.me links, @, query), `find_entity`, `UsernameRe`.

Differences vs upstream, deliberately: sessions come from snoser's pool with
sticky proxies + per-account locking (not one global Telethon client), and
unknown/session errors are `Status.UNKNOWN` — never a kill.
"""
from __future__ import annotations

import asyncio
import re
from enum import Enum

from telethon import errors
from telethon import types as tl_types
from telethon.tl.functions.contacts import ResolveUsernameRequest

# ── accuracy settings (KitiShow0/monitor) ────────────────
CHECK_INTERVAL = 600
CONFIRM_ATTEMPTS = 3
CONFIRM_DELAY = 3.0
STRIKES_TO_ALERT = 2
DELAY_BETWEEN_TARGETS = 1.5
MAX_FLOOD_WAIT = 120
WATCHDOG_INTERVAL = 60

VIP_USER_ID = 6783917438

USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")


class Status(Enum):
    OK = "ok"
    BANNED = "banned"
    DELETED = "deleted"
    NOT_FOUND = "not_found"
    MISMATCH = "mismatch"
    UNKNOWN = "unknown"


BAD_STATUSES = {Status.BANNED, Status.DELETED, Status.NOT_FOUND}


def normalize_username(raw: str) -> str:
    s = (raw or "").strip()
    s = re.sub(r"^(https?://)?(www\.)?(t\.me|telegram\.me)/", "", s, flags=re.I)
    s = s.lstrip("@")
    s = re.split(r"[/?#\s]", s)[0]
    return s


def global_restriction(entity) -> tuple[bool, str]:
    """True only if restricted on ALL platforms (ios/android-only doesn't count)."""
    for r in getattr(entity, "restriction_reason", None) or []:
        if (getattr(r, "platform", "") or "").lower() == "all":
            return True, getattr(r, "reason", "") or "unknown"
    return False, ""


def find_entity(resolved):
    peer = resolved.peer
    if isinstance(peer, tl_types.PeerUser):
        for u in resolved.users:
            if u.id == peer.user_id:
                return u
    elif isinstance(peer, tl_types.PeerChannel):
        for c in resolved.chats:
            if c.id == peer.channel_id:
                return c
    return None


async def check_once(client, target_type: str, username: str,
                     checker_health: dict | None = None) -> tuple[Status, str]:
    try:
        if not client.is_connected():
            await client.connect()
        resolved = await client(ResolveUsernameRequest(username))
        if checker_health is not None:
            checker_health["checker_ok"] = True
    except errors.UsernameNotOccupiedError:
        if checker_health is not None:
            checker_health["checker_ok"] = True
        return Status.NOT_FOUND, f"Юзернейм @{username} не существует (свободен)."
    except errors.UsernameInvalidError:
        return Status.UNKNOWN, "Некорректный юзернейм."
    except errors.FloodWaitError:
        raise
    except errors.ChannelBannedError:
        return Status.BANNED, f"@{username} заблокирован Telegram."
    except errors.ChannelPrivateError:
        return Status.UNKNOWN, "Канал приватный или недоступен."
    except errors.RPCError as e:
        if "FROZEN" in str(e).upper() and checker_health is not None:
            checker_health["checker_ok"] = False
        return Status.UNKNOWN, "Ошибка Telegram API."
    except (ConnectionError, OSError, asyncio.TimeoutError):
        return Status.UNKNOWN, "Сетевая ошибка."
    except Exception:
        return Status.UNKNOWN, "Неожиданная ошибка."

    entity = find_entity(resolved)
    if entity is None:
        return Status.UNKNOWN, "Не удалось получить сущность."

    if isinstance(entity, tl_types.User):
        if target_type in ("channel", "group"):
            return Status.MISMATCH, f"@{username} это не канал/группа, а пользователь или бот."
        if target_type == "bot" and not entity.bot:
            return Status.MISMATCH, f"@{username} это обычный аккаунт, а не бот."
        if target_type == "account" and entity.bot:
            return Status.MISMATCH, f"@{username} это бот, а не аккаунт."
        if entity.deleted:
            return Status.DELETED, f"Аккаунт @{username} удалён."
        restricted, reason = global_restriction(entity)
        if restricted:
            kind = "Бот" if entity.bot else "Аккаунт"
            return Status.BANNED, f"{kind} @{username} заблокирован Telegram (причина: {reason})."
        return Status.OK, ""

    if isinstance(entity, tl_types.Channel):
        if target_type in ("bot", "account"):
            return Status.MISMATCH, f"@{username} это канал или группа, а не пользователь."
        if target_type == "channel" and not entity.broadcast:
            return Status.MISMATCH, f"@{username} это группа, а не канал."
        if target_type == "group" and entity.broadcast and not entity.megagroup:
            return Status.MISMATCH, f"@{username} это канал, а не группа."
        restricted, reason = global_restriction(entity)
        if restricted:
            return Status.BANNED, f"Ресурс @{username} заблокирован Telegram (причина: {reason})."
        return Status.OK, ""

    if isinstance(entity, tl_types.ChannelForbidden):
        return Status.UNKNOWN, "Нет доступа к каналу."

    return Status.UNKNOWN, "Неизвестный тип сущности."


async def safe_check(client, target_type: str, username: str,
                     checker_health: dict | None = None) -> tuple[Status, str]:
    for _ in range(2):
        try:
            return await check_once(client, target_type, username, checker_health)
        except errors.FloodWaitError as e:
            if e.seconds > MAX_FLOOD_WAIT:
                return Status.UNKNOWN, "FloodWait."
            await asyncio.sleep(e.seconds + 1)
    return Status.UNKNOWN, "FloodWait."


async def check_target_status(client, target_type: str, username: str,
                              checker_health: dict | None = None
                              ) -> tuple[Status, str]:
    """A ban verdict needs CONFIRM_ATTEMPTS identical bad results in a row."""
    bad_results = []
    for i in range(CONFIRM_ATTEMPTS):
        status, msg = await safe_check(client, target_type, username, checker_health)
        if status not in BAD_STATUSES:
            return status, msg
        bad_results.append((status, msg))
        if i < CONFIRM_ATTEMPTS - 1:
            await asyncio.sleep(CONFIRM_DELAY)
    if len({s for s, _ in bad_results}) == 1:
        return bad_results[-1]
    return Status.UNKNOWN, "Нестабильный результат проверки."


async def supervise(name: str, factory, log=None) -> None:
    """Restart a task forever if it crashes, with growing backoff."""
    _log = log or (lambda *a, **k: None)
    delay = 5
    while True:
        try:
            await factory()
            _log(f"monitor task {name} finished, restarting")
            delay = 5
        except asyncio.CancelledError:
            raise
        except Exception as e:
            _log(f"monitor task {name} crashed: {e!r}, restart in {delay}s")
        await asyncio.sleep(delay)
        delay = min(delay * 2, 120)


def save_data(data: dict, path: str) -> bool:
    """Atomic monotonic-ish persistence: temp file + os.replace."""
    import json
    import os
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
        return True
    except Exception:
        return False


def load_data(path: str) -> dict:
    import json
    import os
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        try:
            os.replace(path, path + ".broken")
        except Exception:
            pass
        return {}
