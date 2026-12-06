# language: Python 3.11, file: publish_custom_emoji.py
# Uploads the mono pack as a Telegram custom_emoji sticker set via Bot API.
# Reads BOT_TOKEN from the bot .env; writes emoji ids for <tg-emoji> wiring.
from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import sys
from pathlib import Path

import aiohttp
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
PACK = Path(__file__).resolve().parent
API = "https://api.telegram.org/bot{token}/{method}"


def manifest_entries() -> list[tuple[str, str]]:
    """(file name, emoji) pairs from the pack manifest."""
    m = json.loads((PACK / "manifest.json").read_text(encoding="utf-8"))
    out = []
    for em, meta in m["glyphs"].items():
        out.append((Path(meta["file"]).name, em))
    return sorted(out)


def load_token() -> str:
    tok = os.getenv("BOT_TOKEN")
    if tok:
        return tok
    for line in (ROOT / ".env").read_text(encoding="utf-8",
                                         errors="ignore").splitlines():
        line = line.strip()
        if line.startswith("BOT_TOKEN="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    sys.exit("BOT_TOKEN not found in environment or .env")


async def call(session, token, method, data=None, files=None):
    form = aiohttp.FormData()
    for key, value in (data or {}).items():
        form.add_field(key, str(value))
    for key, (fname, blob, ctype) in (files or {}).items():
        form.add_field(key, blob, filename=fname, content_type=ctype)
    async with session.post(API.format(token=token, method=method),
                            data=form) as resp:
        body = await resp.json(content_type=None)
    if not body.get("ok"):
        raise RuntimeError(f"{method}: {body.get('description')}")
    return body["result"]


def batch_payload(entries: list[tuple[str, str]],
                  dim: int = 100) -> tuple[list[dict], dict]:
    """Stickers + multipart files for one request, attachments 0..n-1."""
    files, stickers = {}, []
    for i, (fname, em) in enumerate(entries):
        png = PACK / "png" / fname
        if not png.exists():
            sys.exit(f"missing {png} -- run make_icon_pack.py first")
        im = Image.open(png)
        if im.size != (dim, dim):
            im = im.resize((dim, dim), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "WEBP", quality=92)
        files[f"file{i}"] = (png.stem + ".webp", buf.getvalue(), "image/webp")
        stickers.append({
            "sticker": f"attach://file{i}",
            "format": "static",
            "emoji_list": [em],
        })
    return stickers, files


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", type=int, required=True,
                    help="Telegram user id that will own the set")
    ap.add_argument("--name", default="arch_v3_mono",
                    help="set short name; _by_<bot username> is appended")
    ap.add_argument("--title", default="Arch V3")
    ap.add_argument("--variant", default="white", choices=["gray", "black", "white"],
                    help="only recorded in the output file name")
    ap.add_argument("--reset", action="store_true",
                    help="delete the set first (ids change, old ones die)")
    args = ap.parse_args()

    token = load_token()
    entries = manifest_entries()
    if not entries:
        sys.exit("empty manifest")

    async with aiohttp.ClientSession() as session:
        me = await call(session, token, "getMe")
        name = args.name
        suffix = f"_by_{me['username']}"
        if not name.lower().endswith(suffix.lower()):
            name = f"{name}{suffix}"

        if args.reset:
            try:
                await call(session, token, "deleteStickerSet", {"name": name})
                print(f"deleted {name}")
            except RuntimeError as e:
                print(f"nothing to delete: {e}")

        have = set()
        try:
            existing = await call(session, token, "getStickerSet", {"name": name})
            by_emoji: dict[str, list[str]] = {}
            for s in existing["stickers"]:
                if s.get("emoji"):
                    by_emoji.setdefault(s["emoji"], []).append(s["file_id"])
            for em, fids in by_emoji.items():
                for extra in fids[1:]:
                    await call(session, token, "deleteStickerFromSet",
                               {"sticker": extra})
                have.add(em)
            print(f"set exists: {name} ({len(have)} glyphs)")
        except RuntimeError:
            first, files = batch_payload(entries[:1])
            data = {
                "user_id": str(args.user),
                "name": name,
                "title": args.title,
                "sticker_type": "custom_emoji",
                "stickers": json.dumps(first, ensure_ascii=False),
            }
            await call(session, token, "createNewStickerSet", data, files)
            have.add(entries[0][1])
            print(f"created {name}")

        todo = [(f, em) for f, em in entries if em not in have]
        for i, entry in enumerate(todo, 1):
            sticker, files = batch_payload([entry])
            data = {"user_id": str(args.user), "name": name,
                    "sticker": json.dumps(sticker[0], ensure_ascii=False)}
            await call(session, token, "addStickerToSet", data, files)
            if i % 10 == 0 or i == len(todo):
                print(f"added {i}/{len(todo)}")

        result = await call(session, token, "getStickerSet", {"name": name})

    ids = {}
    for s in result["stickers"]:
        if s.get("emoji") and s.get("custom_emoji_id"):
            ids.setdefault(s["emoji"], s["custom_emoji_id"])
    out = PACK / "custom_emoji_ids.json"
    out.write_text(json.dumps(ids, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    print(f"emoji ids: {len(ids)} -> {out}")


if __name__ == "__main__":
    asyncio.run(main())
