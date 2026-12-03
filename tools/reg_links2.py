# language: Python 3.11, file: tools/reg_links2.py, target: local / runner
# Second pass: report pages found on the first sweep, plus TLS variants for
# hosts that refused the handshake. Read-only.
import asyncio
import re
import sys

import aiohttp

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

PAGES = {
    "at_stopline": "https://www.stopline.at/en/report",
    "pl_dyzurnet": "https://dyzurnet.pl/formularz-zgloszeniowy",
    "cz_stoponline": "https://stoponline.cz/en/report-illegal-content/",
    "de_medienanstalten": "https://www.die-medienanstalten.de/programmbeschwerde/",
    "be_childfocus_nl": "https://www.childfocus.be/nl",
    "be_childfocus_fr": "https://www.childfocus.be/fr",
    "ch_click_http": "http://www.clickandstop.ch/",
    "ch_click_naked": "https://clickandstop.ch/",
    "fr_arcom_http": "http://www.arcom.fr/",
    "fr_arcom_naked": "https://arcom.fr/",
    "uk_rhc_2": "https://reportharmfulcontent.com/report/step-1/",
}


def form_dump(page: str, limit: int = 7000) -> str:
    out = []
    for fm in re.finditer(r"<form\b[^>]*>.*?</form>", page, re.S | re.I):
        block = fm.group(0)
        if "cookies" in block[:300].lower():
            continue
        out.append(block[:limit])
    return "\n\n<!-- NEXT -->\n\n".join(out)


async def main() -> None:
    conn = aiohttp.TCPConnector(ssl=False)
    async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=30), connector=conn) as s:
        for name, url in PAGES.items():
            try:
                async with s.get(url, headers={"User-Agent": UA,
                                               "Accept-Language": "en-US,en;q=0.9"},
                                 allow_redirects=True) as r:
                    page = await r.text(errors="replace")
                    print(f"\n### {name} {r.status} {r.url} len={len(page)}")
                    title = re.search(r"<title[^>]*>(.*?)</title>", page,
                                      re.S | re.I)
                    print("title:", (title.group(1).strip()[:90]
                                     if title else ""))
                    caps = [c for c in ("recaptcha", "hcaptcha", "turnstile",
                                        "captcha") if c in page.lower()]
                    print("captcha:", caps or "-")
                    dump = form_dump(page)
                    print(dump[:7000] if dump else "NO FORM")
            except Exception as e:
                print(f"\n### {name} ERROR {type(e).__name__}: {e}")


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main())
