# language: Python 3.11, file: mirror.py, target: Linux runner / Windows dev, aiogram 3.13
"""Arch V3 mirrors - real sub-bots on the owner's own BotFather token.

A mirror is a child process of snoser.py started with BOT_TOKEN=<mirror token>
and MIRROR_CHILD=1: same handlers, same users.json / subs.json, its own polling
loop. The registry lives in mirrors.json and keeps tokens encrypted with a key
derived from the main BOT_TOKEN, so the file is safe to commit to a public repo.
"""
import asyncio
import base64
import hashlib
import json
import os
import shlex
import subprocess
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REGISTRY = ROOT / "mirrors.json"
LOG_DIR = ROOT / "mirrors"

MIRROR_MAX = 5            # mirrors per owner
RESTART_MAX = 8           # restarts allowed inside RESTART_WINDOW
RESTART_WINDOW = 3600
SUPERVISE_EVERY = 20
LOG_CAP = 1_500_000       # rotate a child log past this size

_running: dict[str, subprocess.Popen] = {}
_started_at: dict[str, float] = {}
_fernet_cache = None
_persist_hook = None


def set_persist_hook(fn) -> None:
    """snoser hands us commit_file_to_repo: the registry must survive a
    redeploy, and mirrors.json is the only place the tokens live."""
    global _persist_hook
    _persist_hook = fn


def _persist() -> None:
    if not _persist_hook:
        return
    try:
        _persist_hook("mirrors.json", "mirrors: registry", cooldown=0)
    except Exception:
        pass


# ---------------------------------------------------------------- storage

def _fernet():
    global _fernet_cache
    if _fernet_cache is not None:
        return _fernet_cache
    from cryptography.fernet import Fernet
    seed = ("arch-v3-mirror:" + (os.getenv("BOT_TOKEN") or "dev")).encode()
    key = base64.urlsafe_b64encode(hashlib.sha256(seed).digest())
    _fernet_cache = Fernet(key)
    return _fernet_cache


def _seal(token: str) -> str:
    return _fernet().encrypt(token.encode()).decode()


def _unseal(rec: dict) -> str | None:
    enc = rec.get("token_enc") or ""
    if not enc:
        return None
    try:
        return _fernet().decrypt(enc.encode()).decode()
    except Exception:
        return None


def _blank() -> dict:
    return {"version": 2, "mirrors": {}}


def load() -> dict:
    """Registry, migrated from the v1 {token: {owner, username}} layout."""
    try:
        raw = json.loads(REGISTRY.read_text(encoding="utf-8"))
    except Exception:
        return _blank()
    if not isinstance(raw, dict):
        return _blank()
    if raw.get("version") == 2:
        raw.setdefault("mirrors", {})
        return raw

    # v1 kept plaintext tokens as keys - reseal them once and never again
    data = _blank()
    for tok, v in raw.items():
        if not isinstance(v, dict):
            continue
        mid = uuid.uuid4().hex[:8]
        data["mirrors"][mid] = {
            "owner": v.get("owner"),
            "username": v.get("username") or "?",
            "token_enc": _seal(tok),
            "created": time.time(),
            "enabled": True,
            "restarts": 0,
            "last_error": "",
        }
    save(data)
    return data


def save(data: dict) -> None:
    tmp = REGISTRY.with_name(REGISTRY.name + f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    os.replace(tmp, REGISTRY)


def _store() -> dict:
    """Kept for the old call sites: {mid: rec}."""
    return load()["mirrors"]


# ---------------------------------------------------------------- registry api

def get(mid: str) -> dict | None:
    return _store().get(mid)


def for_owner(owner_id: int) -> list[dict]:
    out = []
    for mid, rec in _store().items():
        if int(rec.get("owner") or 0) == int(owner_id):
            out.append({**rec, "id": mid})
    out.sort(key=lambda r: r.get("created") or 0)
    return out


def all_mirrors() -> list[dict]:
    return [{**rec, "id": mid} for mid, rec in _store().items()]


def count(owner_id: int) -> int:
    return len(for_owner(owner_id))


def is_owner(uid: int, mid: str) -> bool:
    rec = get(mid)
    return bool(rec) and int(rec.get("owner") or 0) == int(uid)


def register(owner_id: int, token: str, username: str) -> tuple[str | None, str]:
    """(mirror_id, reason). reason is empty on success."""
    data = load()
    mirrors = data["mirrors"]
    if any(_unseal(r) == token for r in mirrors.values()):
        return None, "уже добавлено"
    mine = [r for r in mirrors.values() if int(r.get("owner") or 0) == int(owner_id)]
    if len(mine) >= MIRROR_MAX:
        return None, f"лимит {MIRROR_MAX}"
    mid = uuid.uuid4().hex[:8]
    mirrors[mid] = {
        "owner": int(owner_id),
        "username": username.lstrip("@"),
        "token_enc": _seal(token),
        "created": time.time(),
        "enabled": True,
        "restarts": 0,
        "last_error": "",
    }
    save(data)
    _persist()
    return mid, ""


def set_enabled(mid: str, on: bool) -> None:
    data = load()
    if mid in data["mirrors"]:
        data["mirrors"][mid]["enabled"] = bool(on)
        save(data)
        _persist()


def forget(mid: str) -> None:
    data = load()
    data["mirrors"].pop(mid, None)
    save(data)
    _persist()
    try:
        (LOG_DIR / f"{mid}.log").unlink()
    except Exception:
        pass


# ---------------------------------------------------------------- processes

def _child_cmd() -> list[str]:
    override = os.getenv("MIRROR_CMD", "").strip()
    if override:
        return shlex.split(override, posix=(os.name != "nt"))
    return [sys.executable, str(ROOT / "snoser.py")]


def _log_tail_lines(mid: str, limit: int = 4000) -> str:
    p = LOG_DIR / f"{mid}.log"
    try:
        with open(p, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - limit))
            return fh.read().decode("utf-8", "replace")
    except Exception:
        return ""


def tail(mid: str, n: int = 12) -> list[str]:
    lines = [ln for ln in _log_tail_lines(mid).splitlines() if ln.strip()]
    return lines[-n:]


def spawn(mid: str) -> tuple[bool, str]:
    rec = get(mid)
    if not rec:
        return False, "нет в реестре"
    if not rec.get("enabled", True):
        return False, "выключено"
    proc = _running.get(mid)
    if proc and proc.poll() is None:
        return True, "уже работает"
    token = _unseal(rec)
    if not token:
        return False, "токен не расшифровывается"

    env = os.environ.copy()
    env.update({
        "BOT_TOKEN": token,
        "MIRROR_CHILD": "1",
        "MIRROR_ID": mid,
        "MIRROR_OWNER": str(rec.get("owner") or ""),
        "PYTHONUNBUFFERED": "1",
    })
    # a mirror must never run the cashier / transplant worker of the main bot;
    # MAIN_BOT_TOKEN stays so mirror activity is still logged by the main bot
    for k in ("ARCH_CASHIER", "TRANSPLANT_WORKER"):
        env.pop(k, None)

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / f"{mid}.log"
    try:
        if log_path.exists() and log_path.stat().st_size > LOG_CAP:
            log_path.unlink()
    except Exception:
        pass
    try:
        logf = open(log_path, "ab", buffering=0)
    except Exception as e:
        return False, f"лог: {e}"

    try:
        logf.write(f"\n--- spawn {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n".encode())
        proc = subprocess.Popen(
            _child_cmd(), cwd=str(ROOT), env=env,
            stdout=logf, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
    except Exception as e:
        logf.close()
        return False, f"запуск: {e}"

    _running[mid] = proc
    _started_at[mid] = time.time()
    data = load()
    if mid in data["mirrors"]:
        data["mirrors"][mid]["restarts"] = int(data["mirrors"][mid].get("restarts") or 0) + 1
        data["mirrors"][mid]["last_start"] = time.time()
        save(data)
    return True, ""


def stop(mid: str) -> None:
    proc = _running.pop(mid, None)
    _started_at.pop(mid, None)
    if not proc:
        return
    try:
        proc.terminate()
        proc.wait(timeout=3)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def remove(mid: str) -> None:
    stop(mid)
    forget(mid)


def _health_note(mid: str) -> str:
    """A child process can be alive and still useless: revoked token, a second
    poller on the same token, or no route to Telegram. Read its own log."""
    low = _log_tail_lines(mid, 2500).lower()
    if "unauthorized" in low or "401" in low:
        return "токен отозван или неверный"
    if "conflict" in low:
        return "конфликт поллинга: на этом токене уже кто-то сидит"
    if "cannot connect" in low or "clientconnectorerror" in low:
        return "нет связи с Telegram"
    return ""


def status(mid: str) -> dict:
    rec = get(mid) or {}
    proc = _running.get(mid)
    alive = bool(proc and proc.poll() is None)
    if alive:
        state = "running"
    elif not rec.get("enabled", True):
        state = "stopped"
    elif proc:
        state = "crashed"
    else:
        state = "dead"
    return {
        "id": mid,
        "state": state,
        "running": alive,
        "warning": _health_note(mid) if alive else "",
        "pid": proc.pid if alive else None,
        "uptime": (time.time() - _started_at.get(mid, 0)) if alive else 0,
        "restarts": int(rec.get("restarts") or 0),
        "enabled": bool(rec.get("enabled", True)),
        "username": rec.get("username") or "?",
        "created": rec.get("created") or 0,
        "owner": rec.get("owner"),
        "last_error": rec.get("last_error") or "",
    }


def spawn_all() -> int:
    n = 0
    for mid, rec in _store().items():
        if not rec.get("enabled", True):
            continue
        ok, _ = spawn(mid)
        n += 1 if ok else 0
    return n


async def supervise_once() -> None:
    """One supervisor tick: restart dead children, park crash loops."""
    for mid, rec in list(_store().items()):
        if not rec.get("enabled", True):
            continue
        st = status(mid)
        if st["running"]:
            continue
        proc = _running.get(mid)
        if proc is not None and proc.poll() is not None:
            err = tail(mid, 6)
            if err:
                data = load()
                if mid in data["mirrors"]:
                    data["mirrors"][mid]["last_error"] = err[-1][:300]
                    save(data)
        if int(rec.get("restarts") or 0) >= RESTART_MAX:
            data = load()
            if mid in data["mirrors"]:
                cause = data["mirrors"][mid].get("last_error") or "причина неизвестна"
                data["mirrors"][mid]["enabled"] = False
                data["mirrors"][mid]["last_error"] = (
                    f"краш-луп: {RESTART_MAX}+ перезапусков · {cause}"[:300])
                save(data)
                _persist()
            continue
        spawn(mid)


async def supervise() -> None:
    """Keep children alive for the lifetime of the main process."""
    while True:
        await asyncio.sleep(SUPERVISE_EVERY)
        try:
            await supervise_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            continue


# ---------------------------------------------------------------- helpers

async def validate_token(token: str) -> str | None:
    """Bot API getMe -> username, or None if the token is dead."""
    import aiohttp
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(f"https://api.telegram.org/bot{token}/getMe",
                             timeout=aiohttp.ClientTimeout(total=12)) as r:
                j = await r.json(content_type=None)
                if j.get("ok"):
                    return (j.get("result") or {}).get("username")
    except Exception:
        return None
    return None


def summary_line() -> str:
    allm = all_mirrors()
    alive = sum(1 for m in allm if status(m["id"])["running"])
    return f"{alive}/{len(allm)}"


# ---------------------------------------------------------------- legacy shims
# old call sites imported these names; keep them working so a stale import in
# another module cannot take the bot down

def start_mirror(token: str) -> bool:
    for mid, rec in _store().items():
        if _unseal(rec) == token:
            ok, _ = spawn(mid)
            return ok
    return False


def stop_mirror(token: str) -> None:
    for mid, rec in _store().items():
        if _unseal(rec) == token:
            stop(mid)


def list_mirrors_for(owner_id: int) -> list[dict]:
    return [{"token": "", "id": m["id"], "username": m["username"],
             "running": status(m["id"])["running"]} for m in for_owner(owner_id)]


def count_mirrors(owner_id: int) -> int:
    return count(owner_id)


def register_mirror(owner_id: int, token: str, username: str) -> bool:
    mid, _ = register(owner_id, token, username)
    return bool(mid)


def _mirror_store() -> dict:
    return _store()
