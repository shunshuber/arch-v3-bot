# language: Python 3.11, file: tools/reg_links.py, target: local / runner
# Finds the real report path on sites whose known URL 404s, and dumps the
# raw form markup for the ones that already answered. Read-only.
import asyncio
import re
import sys

import aiohttp

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

HOMES = {
    "at_stopline": "https://www.stopline.at/",
    "pl_dyzurnet": "https://dyzurnet.pl/",
    "cz_stoponline": "https://stoponline.cz/",
    "be_childfocus": "https://www.childfocus.be/en",
    "nl_helpwanted": "https://helpwanted.nl/",
    "ch_clickandstop": "https://www.clickandstop.ch/",
    "kr_kocsc": "https://www.kocsc.or.kr/",
    "fr_arcom": "https://www.arcom.fr/",
    "de_medienanstalten": "https://www.die-medienanstalten.de/",
    "de_bzkj": "https://www.bzkj.de/",
}

DUMP = {
    "de_jugendschutz": "https://www.jugendschutz.net/verstoss-melden/",
    "de_fsm": "https://www.fsm.de/beschwerdestelle/",
    "uk_rhc": "https://reportharmfulcontent.com/report/",
}

WANT = re.compile(
    r"(meld|report|signal|beschwerd|zgłosz|zglos|nahlás|nahlas|denunc|"
    r"hinweis|verstoss|verstoß|illicit|illegal|abuse|beschwerde)", re.I)


async def get(s: aiohttp.ClientSession, url: str) -> tuple[int, str, str]:
    async with s.get(url, headers={"User-Agent": UA,
                                   "Accept-Language": "en-US,en;q=0.9,de;q=0.8"},
                     allow_redirects=True) as r:
        return r.status, str(r.url), await r.text(errors="replace")


def anchors(page: str, base: str) -> list[tuple[str, str]]:
    out = []
    for m in re.finditer(r'<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>', page,
                         re.S | re.I):
        href, label = m.group(1), re.sub(r"<[^>]+>", " ", m.group(2))
        label = re.sub(r"\s+", " ", label).strip()
        if not label:
            continue
        if WANT.search(label) or WANT.search(href):
            out.append((label[:60], href[:110]))
    seen, uniq = set(), []
    for label, href in out:
        if href in seen:
            continue
        seen.add(href)
        uniq.append((label, href))
    return uniq[:14]


def form_dump(page: str) -> str:
    parts = []
    for fm in re.finditer(r"<form\b[^>]*>.*?</form>", page, re.S | re.I):
        block = fm.group(0)
        if len(block) > 60000:
            block = block[:60000]
        parts.append(block)
    return "\n\n<!-- NEXT FORM -->\n\n".join(parts)


async def main() -> None:
    async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=30),
            connector=aiohttp.TCPConnector(ssl=False)) as s:
        for name, url in HOMES.items():
            try:
                st, final, page = await get(s, url)
            except Exception as e:
                print(f"\n### {name} ERROR {type(e).__name__}: {e}")
                continue
            print(f"\n### {name} {st} {final}")
            for label, href in anchors(page, final):
                print(f"   {label!r:62s} {href}")
        for name, url in DUMP.items():
            try:
                st, final, page = await get(s, url)
            except Exception as e:
                print(f"\n### FORM {name} ERROR {e}")
                continue
            print(f"\n### FORM {name} {st} {final} len={len(page)}")
            open(f"form_{name}.html", "w", encoding="utf-8").write(page)
            print(form_dump(page)[:9000])


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main())
