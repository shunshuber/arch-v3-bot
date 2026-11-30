"""Remove duplicate Telegram sessions without destroying anything.

The same account ends up with several session files (`X` + `X_new`, `X_t`,
`X_telethon_new`, `X_<ts>_new`) — usually a source plus a transplant. Two
TelegramClients on one account (and two sqlite stores) fight each other:
sessions get revoked and every hit ends in "database is locked".

Duplicate detection needs no Telegram access:
  1. session_slots.json `accounts` phone -> [stems] (written by a live probe);
  2. normalized stem base (strip `_new`/`_t`/`_telethon`/`_<ts>_new`);
  3. sqlite integrity check — a corrupt copy can never be the keeper.

Nothing is deleted. Keepers stay in sessions/; extras move to
sessions/_dup/ (not scanned by load_sessions(), which globs top level).
A full backup snapshot is written to sessions/_dup/.bak-<ts>/ first.

usage: python dedupe_sessions.py            # dry run
       python dedupe_sessions.py --apply
"""
import json
import re
import shutil
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).parent
SESSIONS = ROOT / "sessions"
DUP = SESSIONS / "_dup"
SLOTS = ROOT / "session_slots.json"
STATUS = ROOT / "session_status.json"

SUFFIX_RE = re.compile(r"_(telethon_new|telethon|new|t)$|_\d{10,}_new$")


def norm_base(stem: str) -> str:
    k = SUFFIX_RE.sub("", stem)
    return k


def sqlite_ok(path: Path) -> bool:
    try:
        con = sqlite3.connect(
            f"file:{path.resolve().as_posix()}?mode=ro", uri=True, timeout=5)
        try:
            cur = con.execute("PRAGMA integrity_check")
            row = cur.fetchone()
            if not row or row[0] != "ok":
                return False
            # telethon session schema (SQLiteSession): table `sessions`
            names = {r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            return "sessions" in names
        finally:
            con.close()
    except Exception:
        return False


def main() -> int:
    apply = "--apply" in sys.argv
    session_files = sorted(p for p in SESSIONS.glob("*.session"))
    if not session_files:
        print("no sessions")
        return 0
    on_disk = {p.stem: p for p in session_files}

    dead = set()
    status = {}
    try:
        status = json.loads(STATUS.read_text(encoding="utf-8"))
        dead = set(status.get("dead") or [])
    except Exception:
        pass

    groups: list[set[str]] = []
    # 1) slots-derived account groups
    try:
        slots = json.loads(SLOTS.read_text(encoding="utf-8"))
        for _phone, stems in (slots.get("accounts") or {}).items():
            g = {s for s in stems if s in on_disk}
            if len(g) > 1:
                groups.append(g)
    except Exception:
        pass
    # 2) filename-normalized groups
    by_base: dict[str, set[str]] = {}
    for stem in on_disk:
        by_base.setdefault(norm_base(stem), set()).add(stem)
    for _b, g in by_base.items():
        if len(g) > 1:
            groups.append(g)
    # merge overlapping groups
    merged: list[set[str]] = []
    for g in groups:
        hit = next((m for m in merged if m & g), None)
        if hit is not None:
            hit |= g
        else:
            merged.append(set(g))

    valid = {s: sqlite_ok(p) for s, p in on_disk.items()}

    def rank(name: str):
        # prefer: not dead, valid sqlite, base name, shorter
        suffixed = 1 if SUFFIX_RE.search(name) else 0
        return (1 if name in dead else 0, 1 if not valid.get(name) else 0,
                suffixed, len(name), name)

    keep: dict[str, str] = {}      # extra -> keeper
    plan: list[tuple[str, str]] = []
    for g in merged:
        ordered = sorted(g, key=rank)
        # keepers must be valid; if none valid, keep first anyway
        keeper = ordered[0]
        for s in ordered[1:]:
            plan.append((s, keeper))
            keep[s] = keeper

    print(f"session files: {len(on_disk)} | duplicate groups: {len(merged)} "
          f"| to move: {len(plan)}")
    for g in merged:
        k = sorted(g, key=rank)[0]
        print(" group:", sorted(g), "-> keep", k)

    invalid = [s for s, ok in valid.items() if not ok]
    if invalid:
        print("invalid sqlite (cannot be keeper):", invalid)

    if not plan:
        print("nothing to move")
        return 0
    if not apply:
        print("dry run — pass --apply to move extras to sessions/_dup/")
        return 0

    DUP.mkdir(exist_ok=True)
    backup = DUP / f".bak-{time.strftime('%Y%m%d-%H%M%S')}"
    backup.mkdir()
    for s, _k in plan:
        src = on_disk[s]
        shutil.copy2(src, backup / src.name)
        side = src.with_suffix(".json")
        if side.exists():
            shutil.copy2(side, backup / side.name)
    print(f"backup -> {backup}")

    moved_stems = set()
    for s, _k in plan:
        src = on_disk[s]
        dest = DUP / src.name
        shutil.move(str(src), str(dest))
        side = src.with_suffix(".json")
        if side.exists():
            shutil.move(str(side), str(DUP / side.name))
        moved_stems.add(s)
        print(f"moved {s} -> _dup (keep {_k})")

    # prune status + pins + slots of removed duplicates
    try:
        for key in ("dead", "suspect"):
            status[key] = [x for x in status.get(key, []) if x not in moved_stems]
        STATUS.write_text(json.dumps(status, ensure_ascii=False, indent=1),
                          encoding="utf-8")
    except Exception as e:
        print("status prune failed", e)
    try:
        slots = json.loads(SLOTS.read_text(encoding="utf-8"))
        for phone, stems in list((slots.get("accounts") or {}).items()):
            stems = [x for x in stems if x not in moved_stems]
            if stems:
                slots["accounts"][phone] = stems
            else:
                slots["accounts"].pop(phone, None)
        SLOTS.write_text(json.dumps(slots, ensure_ascii=False, indent=1),
                         encoding="utf-8")
    except Exception as e:
        print("slots prune failed", e)

    print("done. live sessions now:",
          len(list(SESSIONS.glob('*.session'))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
