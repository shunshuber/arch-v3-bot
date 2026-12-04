# language: Python 3.11, file: tools/prune_probe.py, target: GitHub runner
# Parallel session probe for pruning. Read-only: never deletes or writes
# status -- prints one JSON line per bucket so the caller decides.
#
# Dedup is by me.id, not by filename: "<id>_new" and "<id>_2" are re-uploads of
# the same account, and a stale duplicate keeps stealing turns from the live
# one. Unreachable through a pinned proxy gets a second chance direct: the
# runner has clean egress, a dead socks node must not be read as a dead session.
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import snoser  # noqa: E402
from telethon import TelegramClient  # noqa: E402

CONCURRENCY = 8
TIMEOUT = 25


async def _try(sess: Path, px, tag: str) -> tuple:
    fp = snoser.session_fingerprint(sess.stem)
    client = None
    try:
        client = TelegramClient(
            str(sess.with_suffix("")), fp["api_id"], fp["api_hash"],
            proxy=px, device_model=fp["device"],
            system_version=fp["system_version"],
            app_version=fp["app_version"], lang_code=fp["lang_code"])
        await asyncio.wait_for(client.connect(), timeout=TIMEOUT)
        if not await client.is_user_authorized():
            return "revoked", None, None, "not authorized", tag
        me = await asyncio.wait_for(client.get_me(), timeout=TIMEOUT)
        if me is None:
            return "unreachable", None, None, "get_me returned None", tag
        return "alive", me.id, (me.phone or ""), (me.username or ""), tag
    except Exception as e:
        return "unreachable", None, None, f"{type(e).__name__}: {e}"[:160], tag
    finally:
        if client is not None:
            try:
                await client.disconnect()
            except Exception:
                pass


async def probe(sess: Path, proxies: list, sem: asyncio.Semaphore) -> dict:
    name = sess.stem
    async with sem:
        px = snoser.pin_for_session(name, proxies)
        bucket, me_id, phone, info, tag = await _try(sess, px, "proxy")
        if bucket == "unreachable" and px is not None:
            b2, me2, ph2, i2, t2 = await _try(sess, None, "direct")
            if b2 != "unreachable":
                bucket, me_id, phone, info, tag = b2, me2, ph2, i2, t2
            else:
                info = f"{info} | direct: {i2}"
        return {"bucket": bucket, "file": name, "me_id": me_id,
                "phone": phone, "username": info if bucket == "alive" else None,
                "info": info, "via": tag}


async def main() -> None:
    # mirror the bot's boot logic so pins ride a live pool
    snoser._GHOST_ALIVE = await snoser.ghost_probe()
    if not snoser._GHOST_ALIVE:
        paid = snoser._read_paid_file()
        snoser._PAID_ALIVE = (await snoser.proxy_probe(paid[0])
                              if paid else False)
    proxies = snoser.load_pin_proxies()
    sessions = sorted((ROOT / "sessions").glob("*.session"))
    print(f"pool: ghost={snoser._GHOST_ALIVE} "
          f"paid={snoser._PAID_ALIVE} proxies={len(proxies)} "
          f"sessions={len(sessions)}", flush=True)

    sem = asyncio.Semaphore(CONCURRENCY)
    rows = await asyncio.gather(*[probe(s, proxies, sem) for s in sessions])

    buckets = {"alive": [], "revoked": [], "unreachable": []}
    for r in rows:
        buckets[r["bucket"]].append(r["file"])
        print(f"{r['bucket'].upper():11s} {r['file']:18s} via={r['via']:6s} "
              f"me={r['me_id']} {r['info']}", flush=True)

    groups: dict[str, list[str]] = {}
    for r in rows:
        if r["bucket"] == "alive" and r["me_id"]:
            groups.setdefault(str(r["me_id"]), []).append(r["file"])
    dupes = {k: v for k, v in groups.items() if len(v) > 1}
    print(f"unique_accounts={len(groups)} duplicate_groups={len(dupes)}",
          flush=True)
    for me_id, files in sorted(dupes.items()):
        print(f"DUPE {me_id}: {', '.join(files)}", flush=True)

    out = {"alive": buckets["alive"], "revoked": buckets["revoked"],
           "unreachable": buckets["unreachable"],
           "accounts": groups, "duplicates": dupes, "rows": rows}
    print("PRUNE_JSON " + json.dumps(out, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
