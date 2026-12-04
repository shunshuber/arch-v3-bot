# language: Python 3.11, file: dsa_http.py, target: telegram.org/dsa-report
"""DSA complaint over plain HTTP: Turnstile via CapMonster, anonymous
session, then the DSA Bot dialog. No browser in production.

Wire format is per-session obfuscated: field names come from
DSA.options.params, the method name from DSA.options.methods, and every
response key is an alias from DSA.options.wire.envelope.
"""

from __future__ import annotations

import asyncio
import html as html_mod
import json
import os
import re
import time

import aiohttp
from aiohttp_socks import ProxyConnector

BASE = "https://telegram.org"
REPORT_URL = BASE + "/dsa-report"
SITEKEY = "0x4AAAAAABCHiDxTcTJ4azUp"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
XHR = {"X-Requested-With": "XMLHttpRequest"}

CAP_KEY = os.getenv("CAPMONSTER_KEY", "").strip()
DEADLINE = float(os.getenv("DSA_DEADLINE") or "100")
CAP_POLL = float(os.getenv("DSA_CAP_POLL") or "45")
MAX_PROXIES = int(os.getenv("DSA_PROXIES") or "2")
DEBUG = os.getenv("DSA_DEBUG") == "1"
REQ_TIMEOUT = aiohttp.ClientTimeout(total=18, connect=8)

# user-facing reason key -> option label on the DSA menu
REASON_LABELS = {
    "spam": ["scam or spam"],
    "fraud": ["scam or spam"],
    "fake": ["scam or spam"],
    "child": ["child abuse"],
    "violence": ["violence"],
    "drugs": ["illegal goods"],
    "porn": ["illegal adult content"],
    "personal": ["personal data"],
    "terrorism": ["terrorism"],
    "copyright": ["not illegal"],
    "other": ["other", "none of the above"],
}
CONFIRM_LABELS = ["submit", "send report", "confirm", "yes", "done", "report"]


def _proxies() -> list[str]:
    path = os.path.join(os.path.dirname(__file__), "proxies.txt")
    out: list[str] = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "://" not in line:
                    line = "socks5://" + line
                out.append(line)
    except OSError:
        pass
    return out[:12]


# a proxy either serves the real form or bounces to the telegram.org
# index page (runner-direct does too) — only form-mark pages are usable
FORM_MARK = "data-cdata"


async def _serves_form(proxy: str) -> bool:
    connector = ProxyConnector.from_url(proxy, rdns=True)
    try:
        async with aiohttp.ClientSession(
                connector=connector,
                headers={"User-Agent": UA,
                         "Accept-Language": "en-US,en;q=0.9"},
                timeout=aiohttp.ClientTimeout(total=9, connect=5)) as s:
            async with s.get(REPORT_URL) as r:
                page = await r.text()
            return FORM_MARK in page
    except Exception:
        return False


async def _working_proxies() -> list[str]:
    """Probe the pool in parallel; a dead or bouncing proxy costs one GET."""
    res = await asyncio.gather(*[_serves_form(u) for u in _proxies()])
    return [u for u, ok in zip(_proxies(), res) if ok]


def _hostport(proxy: str) -> tuple[str, int]:
    m = re.search(r"@?([\w.\-]+):(\d+)", proxy)
    return (m.group(1), int(m.group(2))) if m else ("", 0)


def _plain(fragment: str) -> str:
    """Visible text: obfuscated letters live in aria-hidden spans."""
    s = re.sub(r'<span[^>]*aria-hidden="true"[^>]*>.*?</span>', "",
               fragment, flags=re.S)
    s = re.sub(r"<!--.*?-->", "", s, flags=re.S)
    s = html_mod.unescape(re.sub(r"<[^>]+>", " ", s))
    return " ".join(s.split())


def _dialog_form(fragment: str) -> dict | None:
    """Real option form: hidden msg_id + label/value pairs. Commented
    decoys carry random values and junk letters, so comments are cut.
    Markup tolerates arbitrary whitespace inside tags (the feed itself
    splits attributes across lines)."""
    frag = re.sub(r"<!--.*?-->", "", fragment or "", flags=re.S)
    msg_id = None
    for tag in re.findall(r"<input[^>]*>", frag):
        if not re.search(r"type\s*=\s*[\"']?hidden", tag):
            continue
        vm = re.search(r"value\s*=\s*[\"']([^\"']+)[\"']", tag)
        if vm and re.fullmatch(r"\d+_[0-9a-f]{4,}", vm.group(1)):
            msg_id = vm.group(1)
    if not msg_id:
        return None
    options: list[tuple[str, str]] = []
    for m in re.finditer(
            r"<label[^>]*radio-item-block[^>]*>(.*?)</label>", frag, re.S):
        blk = m.group(1)
        vm = re.search(r"<input[^>]*type\s*=\s*[\"']?radio", blk)
        if not vm:
            continue
        val = re.search(r"value\s*=\s*[\"']?(\d+)", blk)
        lm = re.search(r"radio-label[^>]*>(.*)", blk, re.S)
        if val and lm:
            options.append((val.group(1), _plain(lm.group(1))))
    if not options:
        return None
    return {"msg_id": msg_id, "options": options}


def _pick(form: dict, wanted: list[str]) -> str | None:
    for want in wanted:
        for value, label in form["options"]:
            if want in label.lower():
                return value
    return None


def _payload(opts: dict, method: str, data: dict) -> dict:
    wire = opts.get("wire") or {}
    params = opts.get("params") or {}
    out = {params.get(k, k): v for k, v in data.items()}
    out[wire.get("method", "method")] = (
        opts.get("methods") or {}).get(method, method)
    out[wire.get("gtag", "gtag")] = opts.get("gtag", "")
    return out


async def _api(s: aiohttp.ClientSession, opts: dict,
               method: str, data: dict) -> dict:
    url = BASE + opts["apiUrl"]
    async with s.post(url, data=_payload(opts, method, data),
                      headers=XHR) as r:
        raw = await r.text()
        status = r.status
    if status == 401:
        raise RuntimeError("dsa: 401")
    if status != 200:
        raise RuntimeError(f"dsa api: {status}")
    try:
        obj = json.loads(raw)
    except ValueError:
        raise RuntimeError("dsa api: non-json")
    env = ((opts.get("wire") or {}).get("envelope") or {})
    rev = {v: k for k, v in env.items()}
    return {rev.get(k, k): v for k, v in obj.items()}


async def _solve(host: str, port: int, action: str, cdata: str) -> str | None:
    if not CAP_KEY:
        raise RuntimeError("dsa: нет CAPMONSTER_KEY")
    task = {"type": "TurnstileTask", "websiteURL": REPORT_URL,
            "websiteKey": SITEKEY, "userAgent": UA,
            "proxyAddress": host, "proxyPort": port,
            "proxyType": "SOCKS5"}
    if action:
        task["pageAction"] = action
    if cdata:
        task["data"] = cdata
    async with aiohttp.ClientSession() as s:
        async with s.post("https://api.capmonster.cloud/createTask",
                          json={"clientKey": CAP_KEY, "task": task},
                          timeout=REQ_TIMEOUT) as r:
            d = await r.json(content_type=None)
        if d.get("errorId"):
            raise RuntimeError("capmonster: " + str(d.get("errorCode")))
        tid = d["taskId"]
        end = time.monotonic() + CAP_POLL
        while time.monotonic() < end:
            await asyncio.sleep(3)
            async with s.post(
                    "https://api.capmonster.cloud/getTaskResult",
                    json={"clientKey": CAP_KEY, "taskId": tid},
                    timeout=REQ_TIMEOUT) as r:
                res = await r.json(content_type=None)
            if res.get("status") == "ready":
                return (res.get("solution") or {}).get("token")
            if res.get("errorId"):
                raise RuntimeError("capmonster: "
                                   + str(res.get("errorCode")))
    return None


def _dbg(label: str, dec: dict) -> None:
    if not DEBUG:
        return
    form = _dialog_form(dec.get("messages_html") or "")
    print(f"[dsa] {label}: keys={sorted(dec)} replace={dec.get('replace')} "
          f"text={dec.get('need_text_reply')} file={dec.get('need_file_reply')} "
          f"restart={dec.get('need_restart')} cap={dec.get('need_captcha_reply')} "
          f"form={'None' if not form else (form['msg_id'], form['options'])}",
          flush=True)
    txt = _plain(dec.get("messages_html") or "")
    print(f"[dsa] text: {txt[:500]!r}", flush=True)


SCAM_KIND = ["fraudulent sales", "phishing", "other", "not applicable",
             "prefer not to answer", "decline to answer",
             "i'd rather not say"]
EXPLAIN = ["none of the above", "not applicable",
           "it's not illegal, but i want it removed"]
CONFIRM = ["yes, submit", "submit", "yes", "confirm", "send",
           "done", "report"]


def _wanted(reason: str, question: str,
            reason_picked: bool) -> list[str] | None:
    """Next option set. The menu order and even labels shuffle between
    renders, so navigation goes by the question text. Scam or spam asks a
    second-level 'kind of scam' submenu, then an EU-law explanation with
    the comment box, before the report goes out."""
    if not reason_picked:
        return REASON_LABELS.get(reason) or REASON_LABELS["other"]
    if any(w in question for w in ("kind of scam", "type of scam")):
        return SCAM_KIND
    if any(w in question for w in ("explain", "message box",
                                   "member state law")):
        return EXPLAIN
    if any(w in question for w in ("confirm", "submit", "are you sure",
                                   "send the report",
                                   "do you want to send")):
        return CONFIRM
    return None


def _text_first(question: str) -> bool:
    """The legal-ground step wants the explanation typed before its
    option is picked; other menus reject plain text ('use buttons')."""
    return ("explain" in question or "message box" in question
            or "member state law" in question)


async def _dialog(s: aiohttp.ClientSession, opts: dict, target: str,
                  reason: str, comment: str) -> tuple[bool, str]:
    dec = await _api(s, opts, "sendDialogMessage", {"text": target})
    sent_text = False
    reason_picked = False
    for step in range(8):
        _dbg("step %d" % step, dec)
        if dec.get("need_restart"):
            return True, "диалог завершён"
        if dec.get("error"):
            return False, f"dsa: {dec['error']}"
        frag = dec.get("messages_html") or ""
        question = _plain(frag).lower()
        form = _dialog_form(frag)
        if form:
            wanted = _wanted(reason, question, reason_picked)
            if wanted is None:
                # after a rejected input the bot re-renders the menu
                # without the question line — match by options only
                for fallback in (SCAM_KIND, EXPLAIN, CONFIRM):
                    if _pick(form, fallback):
                        wanted = fallback
                        break
            if wanted is None:
                return False, "неизв. шаг: " + question[:70]
            opt = _pick(form, wanted)
            if opt is None:
                return False, f"нет опции ({wanted[0]})"
            if _text_first(question) and reason_picked and not sent_text:
                dec = await _api(s, opts, "sendDialogMessage",
                                 {"text": comment[:190]})
                sent_text = True
                continue
            reason_picked = True
            dec = await _api(s, opts, "selectDialogOption",
                             {"msg_id": form["msg_id"], "opt": opt})
            continue
        if dec.get("need_text_reply"):
            if sent_text:
                return False, "бот повторно просит текст"
            dec = await _api(s, opts, "sendDialogMessage",
                             {"text": comment[:190]})
            sent_text = True
            continue
        if dec.get("need_captcha_reply"):
            return False, "капча внутри диалога"
        break
    text = _plain(dec.get("messages_html") or "").lower()
    if any(w in text for w in ("thank", "sent", "received", "review",
                               "submitted")):
        return True, "жалоба отправлена"
    return bool(dec.get("ok")), "диалог без подтверждения"


async def _attempt(proxy: str, target: str, reason: str,
                   comment: str) -> tuple[bool, str]:
    host, port = _hostport(proxy)
    connector = ProxyConnector.from_url(proxy, rdns=True)
    async with aiohttp.ClientSession(
            connector=connector,
            headers={"User-Agent": UA,
                     "Accept-Language": "en-US,en;q=0.9"},
            timeout=REQ_TIMEOUT) as s:
        async with s.get(REPORT_URL) as r:
            page = await r.text()
            status = r.status
        if status != 200 or FORM_MARK not in page:
            return False, f"страница {status} (нет формы)"
        mh = re.search(r"hash:\s*'([0-9a-f]+)'", page)
        wg = re.search(
            r'data-action="([^"]+)"[^>]*data-cdata="([^"]+)"', page)
        token = await _solve(host, port,
                             wg.group(1) if wg else "",
                             wg.group(2) if wg else "")
        if not token:
            return False, "капча не решена"
        for _ in range(8):
            async with s.post(REPORT_URL + "/captcha",
                              data={"token": token,
                                    "hash": mh.group(1) if mh else ""},
                              headers=XHR) as r:
                body = await r.text()
            if '"pending"' not in body:
                break
            await asyncio.sleep(0.6)
        async with s.post(REPORT_URL + "/auth", data={"unauth": "true"},
                          headers=XHR) as r:
            auth_body = await r.text()
        if '"ok"' not in auth_body:
            return False, "анонимный вход отклонён"
        async with s.get(REPORT_URL) as r:
            page = await r.text()
        mo = re.search(r"DSA\.init\((\{.*?\})\);", page, re.S)
        if not mo:
            return False, "нет DSA.options"
        opts = json.loads(mo.group(1))
        return await _dialog(s, opts, target, reason, comment)


async def dsa_report(target: str, reason: str, comment: str,
                     msg_id: int | None = None) -> dict:
    """One complaint, hard deadline. Returns the same shape as the other
    report methods so track_report counts it without special cases."""
    started = time.monotonic()
    details: list[dict] = []
    last = "нет живого прокси"
    pool = _proxies()
    try:
        pool = await asyncio.wait_for(_working_proxies(), timeout=12)
    except asyncio.TimeoutError:
        last = "префылайт прокси таймаут"
    for proxy in pool[:MAX_PROXIES]:
        left = DEADLINE - (time.monotonic() - started)
        if left < 20:
            last = f"дедлайн {int(DEADLINE)}с"
            break
        host, port = _hostport(proxy)
        px_label = f"{host}:{port}" if host else "-"
        try:
            ok, note = await asyncio.wait_for(
                _attempt(proxy, target, reason, comment), timeout=left)
        except asyncio.TimeoutError:
            ok, note = False, f"таймаут {int(left)}с"
        except Exception as e:
            ok, note = False, f"{type(e).__name__}: {e}"
        details.append({"name": "dsa", "proxy": px_label, "ok": ok,
                        "err": "" if ok else note})
        if ok:
            return {"ok": 1, "fail": 0, "total": 1, "details": details}
        last = note
    details.append({"name": "dsa", "proxy": "-", "ok": False, "err": last})
    return {"ok": 0, "fail": 1, "total": 1, "details": details}
