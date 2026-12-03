# language: Python 3.11, file: tools/prune_probe.py, target: GitHub runner
# Parallel session probe for pruning. Read-only: never deletes or writes
# status — prints one JSON line per bucket so the caller decides.
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import snoser  # noqa: E402
from telethon import TelegramClient  # noqa: E402

CONCURRENCY = 10
TIMEOUT = 25


async def probe(sess: Path, proxies: list, sem: asyncio.Semaphore) -> tuple:
    name = sess.stem
    async with sem:
        px = snoser.pin_for_session(name, proxies)
        fp = snoser.session_fingerprint(name)
        client = None
        try:
            client = TelegramClient(
                str(sess.with_suffix("")), fp["api_id"], fp["api_hash"],
                proxy=px, device_model=fp["device"],
                system_version=fp["system_version"],
                app_version=fp["app_version"], lang_code=fp["lang_code"])
            await asyncio.wait_for(client.connect(), timeout=TIMEOUT)
            if not await client.is_user_authorized():
                return "revoked", name, "not authorized"
            me = await asyncio.wait_for(client.get_me(), timeout=TIMEOUT)
            return "alive", name, f"{me.phone} @{me.username}"
        except Exception as e:
            return "unreachable", name, f"{type(e).__name__}: {e}"
        finally:
            if client is not None:
                try:
                    await client.disconnect()
                except Exception:
                    pass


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
    out = {"alive": [], "revoked": [], "unreachable": []}
    for bucket, name, info in rows:
        out[bucket].append(name)
        print(f"{bucket.upper():11s} {name}  {info}", flush=True)
    print("PRUNE_JSON " + json.dumps(out, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
