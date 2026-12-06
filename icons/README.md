# Arch V3 · icon pack (mono)

One monochrome glyph per emoji the bot prints in buttons and text. Outlines
come from the system emoji font (Segoe UI Emoji on Windows ships monochrome
base outlines), recolored to a single ink, tight-cropped and centered. No
color duplicates: one file per emoji.

## Layout

```
icons/
  make_icon_pack.py     generator (rerun to rebuild the pack)
  manifest.json         glyphs: emoji -> file + Unicode name, ink, font
  preview.png           contact sheet
  png/<codepoint>.png   512x512 RGBA, named by codepoint (1f5f3 = 🗳)
  publish_custom_emoji.py  uploads the pack as a custom emoji sticker set
```

Default ink is white `#ededed` (for Telegram's dark theme); `--color gray|black`
rebuilds the same set in another tone — only one variant is written per run:

```
python icons/make_icon_pack.py --color white
```

Flags are deliberately not in the pack: in a monochrome font 🇩🇪 degrades to
boxed letters, so the bot keeps the native flag emoji.

## Publishing as a Telegram custom emoji set

`publish_custom_emoji.py` reads `BOT_TOKEN` from the bot `.env`, converts the
PNGs to WEBP, creates a `custom_emoji` set owned by the given user and writes
the returned ids to `custom_emoji_ids.json`.

```
python icons/publish_custom_emoji.py --user 8661362112 --name arch_v3_mono
```

The bot ships plain Unicode emoji (`_cx()` is identity, no `<tg-emoji>` tags),
so the set is optional: publish it, then switch labels to
`<tg-emoji emoji-id="…">glyph</tg-emoji>` where the mono look is wanted.
White icons disappear on Telegram's light theme and black ones on dark, so
gray is the neutral default.
