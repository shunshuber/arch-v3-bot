# language: Python 3.11, file: tools/reg_probe.py, target: local / runner
# Read-only survey of regulator report endpoints: status, form action,
# field names, captcha markers. Writes nothing, submits nothing.
import asyncio
import json
import re
import sys

import aiohttp

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

SITES = {
    # Germany
    "de_jugendschutz": "https://www.jugendschutz.net/verstoss-melden/",
    "de_fsm": "https://www.fsm.de/beschwerde",
    "de_medienanstalten": "https://www.die-medienanstalten.de/beschwerde",
    "de_bzkj": "https://www.bzkj.de/bzkj/service/beschwerde",
    # France
    "fr_arcom": "https://www.arcom.fr/signaler-un-contenu",
    "fr_pharos": "https://signalement.gouv.fr/",
    # UK
    "uk_rhc": "https://reportharmfulcontent.com/report/",
    "uk_ofcom": "https://www.ofcom.org.uk/complaints",
    # global / en
    "int_inhope": "https://www.inhope.org/EN/inhope-report",
    "ca_cybertip": "https://www.cybertip.ca/app/en/report",
    "au_esafety": "https://www.esafety.gov.au/report",
    "nz_netsafe": "https://www.netsafe.org.nz/report/",
    "us_ncmec": "https://report.cybertip.org/",
    # hotlines
    "at_stopline": "https://www.stopline.at/de/meldung",
    "ch_clickandstop": "https://www.clickandstop.ch/de/melden",
    "pl_dyzurnet": "https://dyzurnet.pl/zglos",
    "cz_stoponline": "https://stoponline.cz/",
    "be_childfocus": "https://www.childfocus.be/en/report",
    "nl_helpwanted": "https://helpwanted.nl/report",
    "br_safernet": "https://new.safernet.org.br/denuncie",
    # asia / mena
    "kr_kcsc": "https://www.kcsc.re.kr/",
    "id_kominfo": "https://aduankonten.id/",
    "my_mcmc": "https://www.mcmc.gov.my/en/contact-us/complaint",
    "pk_pta": "https://www.pta.gov.pk/",
    "tr_btk": "https://www.ihbarweb.org.tr/",
    "sa_citc": "https://www.citc.gov.sa/en/Pages/default.aspx",
    "ae_tdra": "https://www.tdra.gov.ae/",
    "ru_rkn": "https://eais.rkn.gov.ru/",
    "it_agcom": "https://www.agcom.it/",
    "es_cnmc": "https://www.cnmc.es/",
    "at_rtr": "https://www.rtr.at/",
}

CAPTCHA_HINTS = ("recaptcha", "hcaptcha", "turnstile", "cf-turnstile",
                 "g-recaptcha", "captcha", "smartcaptcha")


def form_summary(page: str) -> list[dict]:
    out = []
    for fm in re.finditer(r"<form\b([^>]*)>(.*?)</form>", page or "",
                          re.S | re.I):
        tag, block = fm.group(1), fm.group(2)
        action = ""
        am = re.search(r'action\s*=\s*["\']([^"\']*)', tag, re.I)
        if am:
            action = am.group(1)
        fields = []
        for im in re.finditer(r"<(?:input|textarea|select)\b([^>]*)>", block, re.I):
            attrs = im.group(1)
            nm = re.search(r'name\s*=\s*["\']([^"\']+)', attrs, re.I)
            if nm:
                typ = re.search(r'type\s*=\s*["\']([^"\']+)', attrs, re.I)
                fields.append(nm.group(1) + (":" + typ.group(1) if typ else ""))
        out.append({"action": action, "fields": fields[:30],
                    "len": len(block)})
    return out


async def probe(name: str, url: str, sem: asyncio.Semaphore) -> dict:
    async with sem:
        row = {"name": name, "url": url}
        try:
            async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=25),
                    connector=aiohttp.TCPConnector(ssl=False)) as s:
                async with s.get(url, headers={"User-Agent": UA,
                                               "Accept-Language": "en-US,en;q=0.9,de;q=0.8,fr;q=0.7"},
                                 allow_redirects=True) as r:
                    page = await r.text(errors="replace")
                    row["status"] = r.status
                    row["final"] = str(r.url)
                    low = page.lower()
                    row["captcha"] = [c for c in CAPTCHA_HINTS if c in low]
                    row["forms"] = form_summary(page)
                    row["len"] = len(page)
                    title = re.search(r"<title[^>]*>(.*?)</title>", page,
                                      re.S | re.I)
                    row["title"] = (title.group(1).strip()[:90]
                                    if title else "")
        except Exception as e:
            row["error"] = f"{type(e).__name__}: {e}"
        return row


async def main() -> None:
    sem = asyncio.Semaphore(6)
    rows = await asyncio.gather(*[probe(n, u, sem) for n, u in SITES.items()])
    for r in sorted(rows, key=lambda x: x["name"]):
        st = r.get("status") or r.get("error")
        forms = r.get("forms") or []
        cap = ",".join(r.get("captcha") or []) or "-"
        print(f"{r['name']:22s} {str(st):28s} forms={len(forms)} "
              f"cap={cap[:34]:34s} {r.get('title','')[:60]}")
        for f in forms[:2]:
            if f["fields"]:
                print(f"    action={f['action'][:70]}")
                print(f"    fields={','.join(f['fields'][:18])}")
    with open("reg_probe.json", "w", encoding="utf-8") as fh:
        json.dump(rows, fh, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main())
