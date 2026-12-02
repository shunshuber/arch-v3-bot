# language: Python 3.11, file: tools/emoji_pack.py, target: GitHub runner
"""Resolve a custom emoji pack into {alt emoji: custom_emoji_id}.

Bot API getStickerSet returns every document of a custom emoji set with both
the fallback character and the id Telegram wants in tg-emoji / button icons.
Ids are scoped to the pack, not to the bot, so one harvest serves every bot
that can use the pack.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "emoji_pack.json"


def api(token: str, method: str, params: dict | None = None) -> dict:
    url = f"https://api.telegram.org/bot{token}/{method}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=25) as r:
        return json.loads(r.read().decode("utf-8"))


def main() -> int:
    pack = (sys.argv[1] if len(sys.argv) > 1 else "tgmacicons").strip()
    token = (os.getenv("BOT_TOKEN") or os.getenv("ARCH_BOT_TOKEN") or "").strip()
    if not token:
        print("no BOT_TOKEN")
        return 2
    try:
        j = api(token, "getStickerSet", {"name": pack})
    except urllib.error.HTTPError as e:
        # 400 with "invalid sticker set" means the short name is wrong
        print(f"getStickerSet {pack} failed: {e.code} {e.read()[:200]!r}")
        return 1
    if not j.get("ok"):
        print(f"getStickerSet {pack} refused: {j.get('description')}")
        return 1

    res = j["result"]
    emoji: dict[str, str] = {}
    dupes = 0
    for s in res.get("stickers") or []:
        eid = (s.get("custom_emoji_id") or "").strip()
        alt = (s.get("emoji") or "").strip()
        if not eid or not alt:
            continue
        if alt in emoji:
            dupes += 1
            continue
        emoji[alt] = eid

    doc = {
        "pack": res.get("name") or pack,
        "title": res.get("title") or "",
        "type": res.get("sticker_type") or "",
        "fetched": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "count": len(emoji),
        "emoji": emoji,
    }
    OUT.write_text(json.dumps(doc, ensure_ascii=False, indent=1,
                              sort_keys=True) + "\n", encoding="utf-8")
    print(f"[EMOJI] {doc['pack']} «{doc['title']}» type={doc['type']} "
          f"docs={len(res.get('stickers') or [])} uniq={len(emoji)} dupe={dupes}")
    for ch in ("⚡", "👤", "💰", "💎", "🔄", "📊", "🔒", "🔖", "⚙", "🏠"):
        print(f"  {ch} -> {emoji.get(ch, '—')}")
    print(f"[EMOJI] wrote {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
