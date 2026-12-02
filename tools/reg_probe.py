# language: Python 3.11, file: reg_probe.py, target: GitHub runner, read-only
"""Read-only reachability probe for the three regulator complaint forms.

Runs on the runner because the bot submits from there: a form that loads on
this workstation says nothing about a datacenter IP in the US, and two of the
three sites already behave differently from here. Nothing is submitted — every
request is a GET, so no report ever lands while this maps the forms.
"""
import asyncio
import re
import ssl

import aiohttp

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

TARGETS = {
    "nrw": ["https://www.medienanstalt-nrw.de/zum-nachlesen/recht-und-aufsicht/beschwerde.html"],
    "iwf": ["https://www.iwf.org.uk/en/uk-report/",
            "https://report.iwf.org.uk/en/"],
    "pdc": ["https://www.pointdecontact.net/signaler",
            "https://www.pointdecontact.fr/signaler",
            "https://signalement.pointdecontact.fr/"],
}

CAPTCHA_MARKERS = ("g-recaptcha", "recaptcha", "hcaptcha", "turnstile",
                   "altcha", "cf-challenge")


def summarize(html: str) -> str:
    bits = []
    title = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    if title:
        bits.append("title=" + re.sub(r"\s+", " ", title.group(1))[:70])
    forms = re.findall(r"<form[^>]*>", html, re.I)
    bits.append(f"forms={len(forms)}")
    for f in forms[:4]:
        bits.append("  " + re.sub(r"\s+", " ", f)[:150])
    fields = []
    for tag in re.findall(r"<(?:input|textarea|select)\b[^>]*>", html)[:40]:
        n = re.search(r'name="([^"]*)"', tag)
        t = re.search(r'type="([^"]*)"', tag)
        if n:
            fields.append(f"{t.group(1) if t else 'text'}:{n.group(1)[:46]}")
    bits.append("  fields=" + ", ".join(fields[:22]))
    marks = {m: len(re.findall(m, html, re.I)) for m in CAPTCHA_MARKERS}
    bits.append("  captcha=" + str({k: v for k, v in marks.items() if v}))
    return "\n".join(bits)


async def one(session: aiohttp.ClientSession, name: str, url: str) -> str:
    try:
        async with session.get(url, allow_redirects=True, timeout=aiohttp.ClientTimeout(total=35)) as r:
            body = await r.text(errors="replace")
            head = f"{name} {url}\n  -> {r.status} {len(body)}b final={r.url}"
            if r.status >= 400:
                return head
            return head + "\n" + summarize(body)
    except Exception as e:
        return f"{name} {url}\n  -> {type(e).__name__}: {str(e)[:140]}"


async def main() -> None:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    conn = aiohttp.TCPConnector(ssl=ctx, force_close=True)
    async with aiohttp.ClientSession(
            connector=conn,
            headers={"User-Agent": UA,
                     "Accept-Language": "de-DE,de;q=0.9,en;q=0.8,fr;q=0.7",
                     "Accept": "text/html,application/xhtml+xml"}) as s:
        for group, urls in TARGETS.items():
            for u in urls:
                print(await one(s, group, u))
                print()


if __name__ == "__main__":
    asyncio.run(main())
