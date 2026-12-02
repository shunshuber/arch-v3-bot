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
import sys
from pathlib import Path

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import regulators as R  # noqa: E402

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


async def module_check(name: str, html: str) -> str:
    """Run the exact parser the bot uses and show what it extracted."""
    try:
        if name == "nrw":
            f = R.parse_nrw_form(html)
            if not f:
                return "  module: NRW form NOT parsed"
            known = ("__state", "__trustedProperties", "website",
                     "subjectInternet", "firstName", "lastName", "email")
            hp = [n.rsplit("][", 1)[-1].rstrip("]") for n, _ in f["fields"]
                  if not any(k in n for k in known)]
            return (f"  module: nrw id={f['id']} fields={len(f['fields'])} "
                    f"button={f['button']} honeypot={hp}")
        if name == "iwf":
            cfg = R.parse_iwf_config(html)
            out = [f"  module: iwf cfg={cfg}"]
            if cfg["api"] and cfg["portal"]:
                api = cfg["api"].rstrip("/") + f"/getallquestions/{cfg['portal']}/"
                tree = await _iwf_tree(api)
                if isinstance(tree, str):
                    return out[0] + f"\n  questions: ERR {tree}"
                qs = tree.get("questions") or []
                out.append(f"  questions: {len(qs)}")
                for q in qs[:12]:
                    ro = q.get("radioOptions") or {}
                    opts = [(o.get("apiValue"), R._text(o.get("title") or "")[:28], (o.get('goToNext') or {}).get('id'))
                            for o in (ro.get("options") or [])][:6]
                    texts = [i.get("apiAlias") for i in R._iwf_inputs(q)]
                    nxt = R._iwf_next(q)
                    out.append(
                        f"   q{q.get('id')} {str(q.get('question') or '')[:40]!r} "
                        f"radio={ro.get('apiAlias') or '-'} opts={opts} "
                        f"texts={texts} next={nxt} conf={q.get('isConfirmation')}")
                for key in ("child", "other"):
                    plan, err = R.iwf_plan(tree, key, "https://t.me/probe", "probe")
                    out.append(f"  plan {key}: err={err!r} "
                               f"answers={plan and plan['answers']} "
                               f"confirm={plan and plan['confirm_id']}")
            return "\n".join(out)
        if name == "pdc":
            f = R.parse_cf7_form(html)
            if not f:
                return "  module: CF7 form NOT parsed"
            return (f"  module: pdc cf7 id={f['id']} hidden={len(f['fields'])} "
                    f"fields={[n for n, _ in f['fields']]}")
    except Exception as e:
        return f"  module: ERR {type(e).__name__}: {e}"
    return ""


async def _iwf_tree(api: str):
    try:
        async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30),
                headers={"User-Agent": UA, "Accept": "application/json"}) as s:
            async with s.get("https://www.iwf.org.uk" + api) as r:
                if r.status != 200:
                    return f"HTTP {r.status}"
                return await r.json(content_type=None)
    except Exception as e:
        return f"{type(e).__name__}: {str(e)[:120]}"


async def one(session: aiohttp.ClientSession, name: str, url: str) -> str:
    try:
        async with session.get(url, allow_redirects=True, timeout=aiohttp.ClientTimeout(total=35)) as r:
            body = await r.text(errors="replace")
            head = f"{name} {url}\n  -> {r.status} {len(body)}b final={r.url}"
            if r.status >= 400:
                return head
            return (head + "\n" + summarize(body)
                    + "\n" + await module_check(name, body))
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
