# language: Python 3.11, file: regulators.py
# Three regulator forms driven head-first, no browser:
#   de  — LfM NRW, TYPO3 Form Framework (no captcha, __trustedProperties walk)
#   uk  — IWF, JSON portal API (reCAPTCHA v2 solved through CapMonster)
#   fr  — Point de Contact, Contact Form 7 REST (honeypots, no captcha token)
# Module is standalone: no snoser imports, so tests can import it directly.
import asyncio
import html as html_mod
import json
import os
import re
from urllib.parse import urljoin

import aiohttp

REG_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# ── regulator config ────────────────────────────────────
REGULATORS = {
    "de": {
        "e": "🇩🇪",
        "l": "LfM NRW",
        "country": "Германия",
        "site": "medienanstalt-nrw.de",
        "url": ("https://www.medienanstalt-nrw.de/zum-nachlesen/"
                "recht-und-aufsicht/beschwerde.html"),
        "reasons": {
            "child": {"label": "Сексуализация детей",
                      "native": "sexuelle Darstellung von Kindern und Jugendlichen"},
            "porn": {"label": "Порнография", "native": "Pornografie"},
            "violence": {"label": "Насилие", "native": "Gewaltdarstellung"},
            "drugs": {"label": "Наркотики", "native": "Drogenverherrlichung"},
            "other": {"label": "Другое", "native": "jugendgefährdende Inhalte"},
        },
        "text": (
            "Sehr geehrte Damen und Herren,\n\n"
            "ich möchte den folgenden Online-Inhalt bei der Landesanstalt "
            "für Medien NRW melden:\n\n{target}\n\n"
            "Auf diesem Angebot werden Inhalte verbreitet, die dem Bereich "
            "\"{reason}\" zuzuordnen sind. Die Inhalte sind öffentlich und "
            "ohne Altersverifikation zugänglich.\n\n"
            "Ich bitte um Prüfung des Sachverhalts und um Einleitung der "
            "erforderlichen Maßnahmen nach dem Jugendmedienschutz-"
            "Staatsvertrag (JMStV).\n\n"
            "Mit freundlichen Grüßen"
        ),
    },
    "uk": {
        "e": "🇬🇧",
        "l": "IWF",
        "country": "Великобритания",
        "site": "iwf.org.uk",
        "url": "https://www.iwf.org.uk/en/uk-report/",
        "reasons": {
            "child": {"label": "Материалы с детьми",
                      "native": "child sexual abuse material (images or videos)",
                      "media": "Images and/or videos showing"},
        },
        "text": (
            "I am reporting the following online location for suspected "
            "child sexual abuse material:\n\n{target}\n\n"
            "The reported location appears to host or link to indecent "
            "images or videos of children ({reason}). This material is "
            "publicly accessible and depicts the sexual abuse of minors.\n\n"
            "Please review this report and take the appropriate action with "
            "the hosting provider or platform."
        ),
    },
    "fr": {
        "e": "🇫🇷",
        "l": "Point de Contact",
        "country": "Франция",
        "site": "pointdecontact.net",
        "url": "https://www.pointdecontact.net/signaler",
        "reasons": {
            "child": {"label": "Сексуализация детей",
                      "native": ("Contenus à caractère sexuel mettant en "
                                 "scène des mineurs")},
            "porn": {"label": "Порнография",
                     "native": ("Contenus choquants (pornographie, torture, "
                                "viols, stupéfiants…)")},
            "violence": {"label": "Насилие",
                         "native": ("Contenus choquants (pornographie, "
                                    "torture, viols, stupéfiants…)")},
            "drugs": {"label": "Наркотики",
                      "native": ("Contenus choquants (pornographie, torture, "
                                 "viols, stupéfiants…)")},
            "personal": {"label": "Личные данные",
                         "native": ("Atteintes à l’identité (deepfakes, "
                                    "doxing, usurpation)")},
            "fraud": {"label": "Мошенничество",
                      "native": "Manipulation de l’information"},
        },
        "text": (
            "Madame, Monsieur,\n\n"
            "Je souhaite signaler le contenu suivant :\n\n{target}\n\n"
            "Ce contenu relève de la catégorie « {reason} ». Il est accessible "
            "publiquement et susceptible de porter atteinte aux personnes "
            "concernées.\n\n"
            "Je vous remercie de bien vouloir examiner ce signalement et de "
            "prendre les mesures nécessaires.\n\nCordialement,"
        ),
    },
}

REG_ORDER = ["de", "uk", "fr"]


def reg_reason(code: str, key: str) -> dict:
    reg = REGULATORS.get(code) or {}
    reasons = reg.get("reasons") or {}
    return reasons.get(key) or reasons.get("other") or {}


def reg_text(code: str, target_url: str, reason_key: str) -> str:
    reg = REGULATORS[code]
    native = reg_reason(code, reason_key).get("native") or reason_key
    return reg["text"].format(target=target_url, reason=native)


def reg_target_url(raw: str, entity: str = "", msg_id=None) -> str:
    """Any user input -> a public URL the regulator form can take."""
    raw = (raw or "").strip()
    if re.match(r"^https?://", raw, re.I):
        return raw
    ent = (entity or "").strip().lstrip("@")
    if not ent and re.match(r"^@?[\w.\-]+$", raw):
        ent = raw.lstrip("@")
    if ent and re.match(r"^[\w.\-]+$", ent):
        base = f"https://t.me/{ent}"
        return f"{base}/{msg_id}" if msg_id else base
    if raw and "." in raw and " " not in raw:
        return "https://" + raw.lstrip("/")
    return raw


# ── shared helpers ──────────────────────────────────────
def _attr(tag: str, key: str) -> str:
    m = (re.search(r"\b" + re.escape(key) + r'\s*=\s*"([^"]*)"', tag, re.I)
         or re.search(r"\b" + re.escape(key) + r"\s*=\s*'([^']*)'", tag, re.I))
    return html_mod.unescape(m.group(1)) if m else ""


def _text(raw: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", raw or "")).strip()


def _headers(referer: str = "", lang: str = "de-DE,de;q=0.9,en;q=0.8") -> dict:
    h = {"User-Agent": REG_UA, "Accept-Language": lang,
         "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8"}
    if referer:
        h["Referer"] = referer
    return h


async def _get_text(session: aiohttp.ClientSession, url: str,
                    lang: str = "de-DE,de;q=0.9,en;q=0.8") -> tuple[int, str]:
    async with session.get(url, headers=_headers(lang=lang),
                           allow_redirects=True) as r:
        return r.status, await r.text(errors="replace")


# ── LfM NRW (TYPO3 Form Framework) ──────────────────────
NRW_BASE = "https://medienanstalt-nrw.de"
_NRW_FORM_RE = re.compile(r"<form\b[^>]*>", re.I)


def parse_nrw_form(page: str) -> dict | None:
    """Find the internet-complaint form and return every field it renders.

    The honeypot name is random per render, so it is not hardcoded: every
    non-file input/text-area is carried through with the value the server
    rendered (the honeypot renders empty, which is exactly what it wants).
    """
    for m in _NRW_FORM_RE.finditer(page or ""):
        tag = m.group(0)
        form_id = _attr(tag, "id")
        action = _attr(tag, "action")
        if not form_id.startswith("beschwerdeInternet-"):
            continue
        if "perform.html" not in action:
            continue
        end = page.find("</form>", m.end())
        block = page[m.end():end if end != -1 else len(page)]
        fields: list[tuple[str, str]] = []
        for im in re.finditer(r"<input\b[^>]*>", block, re.I):
            itag = im.group(0)
            name = _attr(itag, "name")
            typ = (_attr(itag, "type") or "text").lower()
            if not name or typ in ("file", "submit", "button", "reset", "image"):
                continue
            if typ in ("checkbox", "radio") and "checked" not in itag.lower():
                continue
            fields.append((name, _attr(itag, "value")))
        for tm in re.finditer(r"<textarea\b([^>]*)>(.*?)</textarea>", block,
                              re.I | re.S):
            name = _attr(tm.group(1), "name")
            if name:
                fields.append((name, html_mod.unescape(tm.group(2))))
        for sm in re.finditer(r"<select\b([^>]*)>(.*?)</select>", block,
                              re.I | re.S):
            name = _attr(sm.group(1), "name")
            if not name:
                continue
            selected = ""
            for om in re.finditer(r"<option\b([^>]*)>(.*?)</option>",
                                  sm.group(2), re.I | re.S):
                if "selected" in om.group(1).lower():
                    selected = _attr(om.group(1), "value")
                    break
            if not selected:
                om = re.search(r"<option\b([^>]*)>", sm.group(2), re.I)
                selected = _attr(om.group(1), "value") if om else ""
            fields.append((name, selected))
        btn = None
        for bm in re.finditer(r"<button\b[^>]*>", block, re.I):
            btag = bm.group(0)
            if (_attr(btag, "type") or "submit").lower() != "submit":
                continue
            bname = _attr(btag, "name")
            if bname:
                btn = (bname, _attr(btag, "value") or "1")
                break
        return {"id": form_id, "action": action, "fields": fields,
                "button": btn}
    return None


def nrw_payload(form: dict, target_url: str, text: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for name, value in form["fields"]:
        if name.endswith("[website]"):
            value = target_url
        elif name.endswith("[subjectInternet]"):
            value = text
        out.append((name, value))
    if form.get("button"):
        out.append(form["button"])
    return out


def _nrw_success(page: str) -> bool:
    low = (page or "").lower()
    return any(m in low for m in (
        "vielen dank", "ihre beschwerde wurde", "erfolgreich übermittelt",
        "ist bei uns eingegangen", "wurde an uns übermittelt"))


def _nrw_error(page: str, status: int) -> str:
    for pat in (r'<span[^>]*class="[^"]*error[^"]*"[^>]*>(.*?)</span>',
                r'<p[^>]*class="[^"]*(?:error|danger)[^"]*"[^>]*>(.*?)</p>'):
        m = re.search(pat, page or "", re.I | re.S)
        if m:
            txt = _text(m.group(1))
            if txt:
                return txt[:180]
    if status >= 400:
        return f"HTTP {status}"
    return "форма не приняла данные"


async def send_de(target_url: str, text: str, reason_key: str = "") -> tuple[bool, str]:
    timeout = aiohttp.ClientTimeout(total=45)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        try:
            status, page = await _get_text(s, REGULATORS["de"]["url"])
        except Exception as e:
            return False, f"GET формы: {type(e).__name__}: {e}"
        form = parse_nrw_form(page)
        if not form:
            return False, "форма beschwerdeInternet не найдена"
        url = urljoin(NRW_BASE, form["action"])
        for _hop in range(3):
            payload = nrw_payload(form, target_url, text)
            data = aiohttp.FormData()
            for k, v in payload:
                data.add_field(k, v)
            try:
                async with s.post(url, data=data,
                                  headers=_headers(REGULATORS["de"]["url"])) as r:
                    status = r.status
                    body = await r.text(errors="replace")
            except Exception as e:
                return False, f"POST: {type(e).__name__}: {e}"
            if _nrw_success(body):
                return True, ""
            nxt = parse_nrw_form(body)
            if not nxt:
                return False, _nrw_error(body, status)
            form = nxt
            url = urljoin(NRW_BASE, form["action"])
        return False, "слишком много шагов формы"


# ── IWF (JSON portal API + reCAPTCHA v2) ────────────────
def parse_iwf_config(page: str) -> dict:
    def grab(key: str) -> str:
        m = re.search(re.escape(key) + r'\s*=\s*"([^"]*)"', page or "", re.I)
        return html_mod.unescape(m.group(1)) if m else ""
    return {
        "api": grab("data-api-url"),
        "portal": grab("data-portal-id"),
        "sitekey": grab("data-recaptcha-key"),
        "success": grab("data-success-url"),
    }


def _iwf_inputs(q: dict) -> list[dict]:
    ti = q.get("textInputs") or {}
    if isinstance(ti, dict):
        items = ti.get("inputs") or []
    elif isinstance(ti, list):
        items = ti
    else:
        items = []
    return [i for i in items if isinstance(i, dict)]


def _iwf_option(options: list[dict], reason_key: str, media: bool) -> dict | None:
    if media:
        needle = reg_reason("uk", reason_key).get("media") or ""
        for o in options:
            if needle.lower() in _text(o.get("title") or "").lower():
                return o
    for o in options:
        title = _text(o.get("title") or "").lower()
        if title == "no" or title.startswith("no "):
            return o
    return options[0] if options else None


def _iwf_next(q: dict, option: dict | None = None) -> str:
    if option:
        nxt = (option.get("goToNext") or {}).get("id")
        if nxt:
            return str(nxt)
    ti = q.get("textInputs") or {}
    if isinstance(ti, dict):
        nxt = (ti.get("goToNext") or {}).get("id")
        if nxt:
            return str(nxt)
    nxt = (q.get("goToNext") or {}).get("id")
    return str(nxt) if nxt else ""


def iwf_short(text: str, limit: int = 245) -> str:
    flat = re.sub(r"\s+", " ", text or "").strip()
    return flat if len(flat) <= limit else flat[:limit - 1].rstrip() + "…"


def _iwf_pick_option(options: list[dict], alias: str, reason_key: str) -> dict | None:
    if not options:
        return None
    if alias == "Media_Type_ID":
        needle = reg_reason("uk", reason_key).get("media") or ""
        for o in options:
            if needle.lower() in _text(o.get("title") or "").lower():
                return o
    for o in options:
        t = _text(o.get("title") or "").lower()
        if "website or social" in t or "web site" in t:
            return o
    for o in options:
        t = _text(o.get("title") or "").lower()
        if t == "no" or t.startswith("no "):
            return o
    for o in options:
        t = _text(o.get("title") or "").lower()
        if t in ("none", "other", "somewhere else"):
            return o
    return options[0]


def iwf_plan(tree: dict, reason_key: str, target_url: str,
             text: str) -> tuple[dict | None, str]:
    questions = [q for q in (tree.get("questions") or []) if isinstance(q, dict)]
    by_id = {str(q.get("id")): q for q in questions}
    if not questions:
        return None, "пустое дерево вопросов"
    entry = next((q for q in questions
                  if ((q.get("radioOptions") or {}).get("apiAlias")
                      == "Media_Type_ID")), questions[0])
    answers: list[dict] = []
    seen: set[str] = set()
    q = entry
    for _ in range(16):
        qid = str(q.get("id"))
        if qid in seen:
            break
        seen.add(qid)
        if q.get("isConfirmation"):
            return {"answers": answers, "confirm_id": q.get("id")}, ""
        ro = q.get("radioOptions") or {}
        option = None
        if ro.get("options"):
            alias = ro.get("apiAlias") or ""
            option = _iwf_pick_option(ro["options"], alias, reason_key)
            if not option:
                return None, f"нет варианта на вопросе {q.get('id')}"
            answers.append({"apiAlias": alias,
                            "value": option.get("apiValue")})
        for inp in _iwf_inputs(q):
            alias = inp.get("apiAlias") or inp.get("alias") or ""
            if not alias:
                continue
            low = alias.lower()
            if "url" in low:
                val = target_url
            elif "description" in low or "detail" in low:
                val = iwf_short(text)
            elif "email" in low or "first" in low or "last" in low or "country" in low or "organisation" in low:
                if inp.get("required"):
                    val = iwf_short(text)
                else:
                    continue
            else:
                if not inp.get("required"):
                    continue
                val = iwf_short(text)
            answers.append({"apiAlias": alias, "value": val})
        nxt = _iwf_next(q, option)
        if not nxt:
            conf = next((x for x in questions if x.get("isConfirmation")), None)
            if conf:
                return {"answers": answers, "confirm_id": conf.get("id")}, ""
            return None, f"тупик на вопросе {q.get('id')}"
        nq = by_id.get(str(nxt))
        if not nq:
            conf = next((x for x in questions if x.get("isConfirmation")), None)
            if conf:
                return {"answers": answers, "confirm_id": conf.get("id")}, ""
            if answers:
                return {"answers": answers, "confirm_id": None}, ""
            return None, f"вопрос {nxt} не найден"
        q = nq
    conf = next((x for x in questions if x.get("isConfirmation")), None)
    if conf:
        return {"answers": answers, "confirm_id": conf.get("id")}, ""
    return None, "слишком много шагов"


async def solve_recaptcha(page_url: str, sitekey: str,
                          key: str) -> tuple[str | None, str]:
    if not key:
        return None, "нет CAPMONSTER_KEY"
    task = {"type": "RecaptchaV2TaskProxyless", "websiteURL": page_url,
            "websiteKey": sitekey, "userAgent": REG_UA}
    try:
        async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30)) as s:
            async with s.post("https://api.capmonster.cloud/createTask",
                              json={"clientKey": key, "task": task}) as r:
                data = await r.json(content_type=None)
            if data.get("errorId") != 0:
                return None, str(data.get("errorDescription") or "createTask")
            task_id = data.get("taskId")
            for _ in range(40):
                await asyncio.sleep(3)
                async with s.post("https://api.capmonster.cloud/getTaskResult",
                                  json={"clientKey": key, "taskId": task_id}) as r:
                    res = await r.json(content_type=None)
                if res.get("status") == "ready":
                    token = (res.get("solution") or {}).get("gRecaptchaResponse")
                    if token:
                        return token, ""
                    return None, "пустой токен"
                if res.get("errorId") != 0:
                    return None, str(res.get("errorDescription") or "task error")
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"
    return None, "таймаут капчи"


async def send_uk(target_url: str, text: str, reason_key: str = "") -> tuple[bool, str]:
    timeout = aiohttp.ClientTimeout(total=90)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        try:
            status, page = await _get_text(s, REGULATORS["uk"]["url"],
                                           lang="en-GB,en;q=0.9")
        except Exception as e:
            return False, f"GET формы: {type(e).__name__}: {e}"
        cfg = parse_iwf_config(page)
        if not (cfg["api"] and cfg["portal"]):
            return False, "конфиг формы не найден"
        api = urljoin(REGULATORS["uk"]["url"], cfg["api"])
        try:
            async with s.get(api + f"/getallquestions/{cfg['portal']}/",
                             headers=_headers(REGULATORS["uk"]["url"], "en-GB,en;q=0.9")) as r:
                tree = await r.json(content_type=None)
        except Exception as e:
            return False, f"вопросы: {type(e).__name__}: {e}"
        plan, err = iwf_plan(tree, reason_key, target_url, text)
        if not plan:
            return False, err or "план не собран"
        if not any("url" in str(a.get("apiAlias") or "").lower()
                   or "description" in str(a.get("apiAlias") or "").lower()
                   for a in plan.get("answers") or []):
            return False, "план IWF неполный: нет URL/описания"
        token, err = await solve_recaptcha(REGULATORS["uk"]["url"],
                                           cfg["sitekey"],
                                           os.getenv("CAPMONSTER_KEY", "").strip())
        if not token:
            return False, f"капча: {err}"
        payload = {"recaptchaResponse": token,
                   "answeredQuestions": plan["answers"],
                   "portalId": int(cfg["portal"])}
        try:
            async with s.post(api + "/submitform/", json=payload,
                              headers={**_headers(REGULATORS["uk"]["url"], "en-GB,en;q=0.9"),
                                       "Content-Type": "application/json",
                                       "Origin": "https://www.iwf.org.uk"},
                              allow_redirects=False) as r:
                body = await r.text(errors="replace")
                if r.status == 200:
                    return True, ""
                if r.status in (401, 403):
                    return False, "капча отклонена сервером"
                return False, f"HTTP {r.status}: {_text(body)[:120]}"
        except Exception as e:
            return False, f"POST: {type(e).__name__}: {e}"


# ── Point de Contact (Contact Form 7) ───────────────────
PDC_HOSTS = ["https://www.pointdecontact.net/signaler/",
             "https://pointdecontact.fr/signaler"]


def parse_cf7_form(page: str) -> dict | None:
    for fm in re.finditer(r"<form\b[^>]*>(.*?)</form>", page or "",
                          re.S | re.I):
        block = fm.group(0)
        m = re.search(r'name="_wpcf7"\s+value="(\d+)"', block)
        if not m:
            continue
        fields: list[tuple[str, str]] = []
        for im in re.finditer(r"<input\b[^>]*>", block, re.I):
            tag = im.group(0)
            typ = (_attr(tag, "type") or "text").lower()
            name = _attr(tag, "name")
            if not name or typ in ("file", "submit", "button", "reset", "image"):
                continue
            if typ == "hidden":
                fields.append((name, _attr(tag, "value")))
        return {"id": m.group(1), "fields": fields}
    return None


def pdc_payload(form: dict, target_url: str, text: str,
                reason_key: str) -> list[tuple[str, str]]:
    native = reg_reason("fr", reason_key).get("native") or ""
    payload = dict(form["fields"])
    payload.update({
        "nature_infraction": native,
        "infraction_description": (text or "")[:1900],
        "infraction_support": "WEB",
        "url-defaut": target_url,
        "agence": "",
        "email": "",
        "mailhp": "",
        "cf7sr-recaptcha": "",
    })
    return list(payload.items())


async def send_fr(target_url: str, text: str, reason_key: str = "") -> tuple[bool, str]:
    last_err = ""
    timeout = aiohttp.ClientTimeout(total=40)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        for base in PDC_HOSTS:
            try:
                status, page = await _get_text(s, base, "fr-FR,fr;q=0.9")
            except Exception as e:
                last_err = f"{type(e).__name__}: {e}"
                continue
            form = parse_cf7_form(page)
            if not form:
                last_err = "форма CF7 не найдена"
                continue
            endpoint = (base.rstrip("/").split("/signaler")[0]
                        + f"/wp-json/contact-form-7/v1/contact-forms/"
                          f"{form['id']}/feedback")
            data = aiohttp.FormData()
            for k, v in pdc_payload(form, target_url, text, reason_key):
                data.add_field(k, v)
            try:
                async with s.post(endpoint, data=data,
                                  headers=_headers(base, "fr-FR,fr;q=0.9")) as r:
                    raw = await r.text(errors="replace")
            except Exception as e:
                last_err = f"POST: {type(e).__name__}: {e}"
                continue
            try:
                res = json.loads(raw)
            except Exception:
                last_err = f"ответ не JSON (HTTP {r.status})"
                continue
            state = str(res.get("status") or "")
            if state == "mail_sent":
                return True, ""
            msg = _text(res.get("message") or "")[:160]
            return False, msg or f"статус {state or 'пусто'}"
    return False, last_err or "сайт недоступен"


async def reg_send(code: str, target_url: str, text: str,
                   reason_key: str = "") -> tuple[bool, str]:
    if code == "de":
        return await send_de(target_url, text, reason_key)
    if code == "uk":
        return await send_uk(target_url, text, reason_key)
    if code == "fr":
        return await send_fr(target_url, text, reason_key)
    return False, f"неизвестный регулятор: {code}"
