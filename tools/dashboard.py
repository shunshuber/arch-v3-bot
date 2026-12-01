# language: Python 3.11, file: tools/dashboard.py, target: GitHub Actions (static site)
# Builds a self-contained dashboard from the bot's state files.
#   python tools/dashboard.py            -> dashboard/index.html + stats.json
# Env: BOT_TOKEN (live probe), GITHUB_TOKEN + GITHUB_REPOSITORY (run history),
#      DASH_TITLE (header), DASH_PUBLIC=1 (allow indexing)
import json
import os
import re
import time
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "dashboard"
API = "https://api.github.com"
TG = "https://api.telegram.org"

NOW = time.time()
UTC = timezone.utc
BULK_DAY_MIN = 100          # a day with more new users than this is an import, not growth
SUSPICIOUS_SUB_YEARS = 5    # until beyond this is almost certainly a bad grant


# ---------------------------------------------------------------- io helpers

def load_json(name, default):
    p = ROOT / name
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def load_jsonl(name):
    p = ROOT / name
    out = []
    if not p.exists():
        return out
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    return out


def http_json(url, headers=None, timeout=12):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def mask(value, keep_head=2, keep_tail=4, dots=3):
    """89•3•5539 style — enough to recognise, not enough to target."""
    s = str(value)
    if len(s) <= keep_head + keep_tail:
        return s[:1] + "•" * max(1, len(s) - 2) + s[-1:]
    return s[:keep_head] + "•" * dots + s[-keep_tail:]


def mask_handle(value):
    s = str(value).lstrip("@")
    if not s:
        return "—"
    return s[:2] + "•" * min(6, max(2, len(s) - 3)) + s[-1]


def mask_session(name):
    """274387152_telethon_new -> 27•…152. Cycling suffixes carry no meaning
    for a reader and eat the whole visible tail."""
    base = str(name)
    for _ in range(3):
        nxt = re.sub(r"(_new|_telethon|_t|_\d{10,})$", "", base)
        if nxt == base:
            break
        base = nxt
    return mask(base)


def day_of(ts):
    return datetime.fromtimestamp(float(ts), UTC).strftime("%Y-%m-%d")


def iso(ts):
    return datetime.fromtimestamp(float(ts), UTC).strftime("%Y-%m-%d %H:%M UTC")


def days_span(days):
    a = datetime.strptime(days[0], "%Y-%m-%d")
    b = datetime.strptime(days[-1], "%Y-%m-%d")
    out = []
    while a <= b:
        out.append(a.strftime("%Y-%m-%d"))
        a += timedelta(days=1)
    return out


# ---------------------------------------------------------------- collectors

def collect_users():
    users = load_json("users.json", {})
    first, last = Counter(), Counter()
    refs_by = Counter()
    for v in users.values():
        if not isinstance(v, dict):
            continue
        fs, ls = v.get("first_seen") or "", v.get("last_seen") or ""
        if len(fs) >= 10:
            first[fs[:10]] += 1
        if len(ls) >= 10:
            last[ls[:10]] += 1
        r = v.get("ref_by")
        if r:
            refs_by[str(r)] += 1

    days = sorted(set(first) | set(last))
    if not days:
        days = [day_of(NOW)]
    filled = days_span(days)

    new_series = [first.get(d, 0) for d in filled]
    dau_series = [last.get(d, 0) for d in filled]
    cum, run = [], 0
    for n in new_series:
        run += n
        cum.append(run)

    today = day_of(NOW)
    week_ago = day_of(NOW - 7 * 86400)
    today_users = set()
    week_users = set()
    for uid, v in users.items():
        if not isinstance(v, dict):
            continue
        ls = (v.get("last_seen") or "")[:10]
        if ls == today:
            today_users.add(uid)
        if ls >= week_ago:
            week_users.add(uid)

    # days that are imports, not growth
    positive = [n for n in new_series if n > 0]
    median = sorted(positive)[len(positive) // 2] if positive else 0
    bulk = [{"day": d, "count": n} for d, n in zip(filled, new_series)
            if n >= BULK_DAY_MIN and n > median * 5]

    return {
        "total": len(users),
        "new_today": first.get(today, 0),
        "dau": len(today_users),
        "wau": len(week_users),
        "refs": sum(1 for v in users.values() if isinstance(v, dict) and v.get("ref_by")),
        "top_refs": [{"id": mask(k), "refs": c} for k, c in refs_by.most_common(10)],
        "series": {"days": filled, "new": new_series, "dau": dau_series, "cum": cum},
        "bulk": bulk,
        "range": [filled[0], filled[-1]],
    }


def collect_payments():
    recs = [r for r in load_json("pay_stats.json", []) if isinstance(r, dict)]
    recs += [r for r in load_jsonl("payments.jsonl") if isinstance(r, dict)]

    # union of two ledgers, same charge recorded twice must not double count
    seen, merged = set(), []
    for r in sorted(recs, key=lambda x: float(x.get("ts") or 0)):
        key = (round(float(r.get("ts") or 0)), r.get("uid"), r.get("amount"),
               r.get("method"), r.get("plan"))
        if key in seen:
            continue
        seen.add(key)
        merged.append(r)

    by_day_xtr, by_day_cnt, by_method = defaultdict(float), defaultdict(int), Counter()
    total_xtr = total_other = 0.0
    for r in merged:
        d = day_of(r.get("ts") or NOW)
        amt = float(r.get("amount") or 0)
        by_day_cnt[d] += 1
        by_method[str(r.get("method") or "?")] += 1
        if str(r.get("cur")) == "XTR":
            by_day_xtr[d] += amt
            total_xtr += amt
        else:
            total_other += amt

    paid_ids = load_json("star_paid.json", {}).get("ids", [])
    orders = load_json("star_orders.json", {}).get("orders", [])
    since30 = NOW - 30 * 86400
    last30 = [r for r in merged if float(r.get("ts") or 0) >= since30]

    return {
        "count": len(merged),
        "count_30d": len(last30),
        "xtr": round(total_xtr, 2),
        "rub": round(total_other, 2),
        "by_method": dict(by_method),
        "by_day_xtr": dict(by_day_xtr),
        "by_day_cnt": dict(by_day_cnt),
        "stars_charges": len(paid_ids),
        "orders_open": sum(1 for o in orders if not o.get("done")),
        "recent": [{
            "uid": mask(r.get("uid")),
            "plan": str(r.get("plan") or "?"),
            "method": str(r.get("method") or "?"),
            "amount": r.get("amount"),
            "cur": r.get("cur"),
            "at": iso(r.get("ts") or NOW),
        } for r in merged[-12:][::-1]],
    }


def collect_subs():
    subs = load_json("subs.json", {})
    now = NOW
    live, forever, premium, expired = [], 0, 0, 0
    anomalies = []
    for uid, v in subs.items():
        if not isinstance(v, dict):
            continue
        until = float(v.get("until") or 0)
        is_forever = bool(v.get("forever"))
        is_premium = bool(v.get("premium"))
        is_live = is_forever or until > now
        if is_forever:
            forever += 1
        if is_premium:
            premium += 1
        if is_live:
            if until > now + SUSPICIOUS_SUB_YEARS * 365 * 86400 and not is_forever:
                anomalies.append({"what": "подписка дальше %d лет" % SUSPICIOUS_SUB_YEARS,
                                  "id": mask(uid), "detail": iso(until)})
            live.append({
                "id": mask(uid),
                "state": "premium" if is_premium else ("forever" if is_forever else "active"),
                "until": "бессрочно" if is_forever else iso(until),
                "sort": until if not is_forever else 9e12,
            })
        else:
            expired += 1
    live.sort(key=lambda x: x["sort"], reverse=True)
    for row in live:
        row.pop("sort", None)
    return {"records": len(subs), "live": len(live), "forever": forever,
            "premium": premium, "expired": expired,
            "list": live[:40], "anomalies": anomalies[:6]}


def collect_pool():
    sess_dir = ROOT / "sessions"
    files = []
    if sess_dir.exists():
        files = [p.name for p in sess_dir.glob("*.session")]
    status = load_json("session_status.json", {})
    dead = set(status.get("dead") or [])
    alive = [f for f in files if f[:-8] not in dead]
    ledger = load_json("report_ledger.json", {})
    today = day_of(NOW)
    quota = Counter()
    for k, v in ledger.items():
        if isinstance(v, dict):
            quota["total"] += int(v.get("total") or 0)
            if (v.get("day") or "") == today:
                quota["today"] += int(v.get("day_count") or 0)
    rows = []
    for k, v in ledger.items():
        if not isinstance(v, dict):
            continue
        rest_min = max(0, int((float(v.get("rest_until") or 0) - NOW) / 60))
        rows.append({"session": mask_session(k),
                     "today": int(v.get("day_count") or 0),
                     "total": int(v.get("total") or 0),
                     "day": v.get("day") or "—",
                     "rest": f"{rest_min} мин" if rest_min else "—"})
    rows.sort(key=lambda r: r["total"], reverse=True)
    return {
        "files": len(files), "alive": len(alive), "dead": len(dead),
        "pct": round(100 * len(alive) / len(files)) if files else 0,
        "reports_today": quota["today"], "reports_total": quota["total"],
        "ledger_sessions": len(ledger), "rows": rows[:12],
        "dead_samples": [mask_session(x) for x in list(dead)[:8]],
    }


def collect_watchdog():
    w = load_json("watchdog.json", {})
    items = w.get("items") or []
    if isinstance(items, dict):
        items = list(items.values())
    alive = sum(1 for i in items if str(i.get("status")) == "alive")
    dead = sum(1 for i in items if str(i.get("status")) == "dead")
    rows = []
    for i in items[:14]:
        rows.append({
            "id": i.get("id"),
            "kind": str(i.get("kind") or "?"),
            "status": str(i.get("status") or "?"),
            "since": iso(i.get("until") or NOW) if i.get("until") else "—",
            "by": mask(i.get("uid")) if i.get("uid") else "—",
        })
    return {"total": len(items), "alive": alive, "dead": dead,
            "ledger_dead": len(w.get("dead") or {}), "rows": rows}


def collect_promo():
    codes = (load_json("promo.json", {}) or {}).get("codes") or {}
    rows = []
    for code, v in codes.items():
        if not isinstance(v, dict):
            continue
        uses, mx = int(v.get("uses") or 0), int(v.get("max_uses") or 0)
        left = max(0, mx - uses) if mx else 0
        rows.append({
            # an unused code is still redeemable — never hand it to the internet
            "code": code if (mx and uses >= mx) else code[:3] + "•" * 4,
            "kind": str(v.get("kind") or "?"),
            "value": v.get("value"),
            "uses": uses,
            "max": mx,
            "left": max(0, mx - uses) if mx else "∞",
            "state": "активен" if v.get("active") else "выкл",
        })
    rows.sort(key=lambda r: (r["uses"] > 0, r["uses"]), reverse=True)
    used = sum(1 for r in rows if r["uses"] > 0)
    return {"total": len(rows), "used": used,
            "activations": sum(r["uses"] for r in rows), "rows": rows[:15]}


def collect_mirrors():
    data = load_json("mirrors.json", {})
    recs = []
    if isinstance(data, dict):
        if data.get("version") == 2:
            recs = list((data.get("mirrors") or {}).values())
        else:
            recs = list(data.values())
    recs = [r for r in recs if isinstance(r, dict)]
    owners = Counter(str(r.get("owner")) for r in recs)
    rows = [{
        "name": r.get("username") or "?",
        "owner": mask(r.get("owner")) if r.get("owner") else "—",
        "created": iso(r.get("created") or NOW)[:10],
        "state": "включено" if r.get("enabled", True) else "выключено",
        "restarts": int(r.get("restarts") or 0),
    } for r in recs]
    return {"total": len(recs), "owners": len(owners), "rows": rows}


def collect_methods():
    cool = load_json("method_cooldown.json", {})
    methods = Counter()
    for v in cool.values():
        if isinstance(v, dict):
            for m in v:
                methods[m] += 1
    names = {"channel": "канал", "message": "сообщение", "account": "аккаунт",
             "bot": "бот", "mail": "почта", "web": "сайт", "telegraph": "телеграф",
             "auto": "авто", "comment": "комментарий", "story": "сторис"}
    rows = [{"method": names.get(m, m), "users": c}
            for m, c in methods.most_common()]
    return {"users": len(cool), "rows": rows}


def probe_bot():
    token = os.getenv("BOT_TOKEN", "").strip()
    out = {"ok": False, "checked_at": iso(NOW), "username": "—",
           "pending": None, "webhook": None, "error": None}
    if not token:
        out["error"] = "BOT_TOKEN не задан"
        return out
    try:
        me = http_json(f"{TG}/bot{token}/getMe", timeout=10)
        if me.get("ok"):
            out["ok"] = True
            out["username"] = mask_handle(me["result"].get("username", "?"))
        else:
            out["error"] = str(me.get("description"))[:80]
    except Exception as e:
        out["error"] = str(e)[:80]
    try:
        wi = http_json(f"{TG}/bot{token}/getWebhookInfo", timeout=10)
        r = wi.get("result") or {}
        out["pending"] = int(r.get("pending_updates_count") or 0)
        out["webhook"] = bool(r.get("url"))
    except Exception:
        pass
    return out


def gh_runs(workflow, limit=3):
    token = os.getenv("GITHUB_TOKEN", "").strip()
    repo = os.getenv("GITHUB_REPOSITORY", "").strip()
    if not token or not repo:
        return []
    url = (f"{API}/repos/{repo}/actions/workflows/{workflow}/runs"
           f"?per_page={limit}&exclude_pull_requests=true")
    try:
        data = http_json(url, headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }, timeout=12)
    except Exception:
        return []
    rows = []
    for r in data.get("workflow_runs", [])[:limit]:
        started = r.get("run_started_at") or r.get("created_at") or ""
        age = None
        try:
            age = int((NOW - datetime.strptime(started, "%Y-%m-%dT%H:%M:%SZ")
                       .replace(tzinfo=UTC).timestamp()) / 60)
        except Exception:
            pass
        rows.append({
            "status": r.get("status"),
            "conclusion": r.get("conclusion"),
            "age_min": age,
            "event": r.get("event"),
            "url": r.get("html_url"),
            "started": started.replace("T", " ").replace("Z", " UTC"),
        })
    return rows


# ---------------------------------------------------------------- render

CSS = """
:root{
  --bg:#06080b; --panel:#0c1015; --panel2:#0f151c; --line:#1a222c; --line2:#243040;
  --fg:#dfe7ef; --dim:#7d8b9c; --dim2:#55636f;
  --ok:#3ee08f; --warn:#f2c14e; --bad:#ff5f6d; --accent:#54b6ff; --violet:#a882ff;
}
*{box-sizing:border-box}
html,body{margin:0;padding:0;background:var(--bg);color:var(--fg);
  font:14px/1.45 ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
  -webkit-font-smoothing:antialiased}
body{background-image:radial-gradient(1200px 600px at 15% -10%,#0d1a24 0%,transparent 60%),
  radial-gradient(900px 500px at 100% 0%,#151326 0%,transparent 55%);background-attachment:fixed}
.mono{font-family:ui-monospace,SFMono-Regular,"JetBrains Mono",Menlo,Consolas,monospace;
  font-variant-numeric:tabular-nums}
.wrap{max-width:1280px;margin:0 auto;padding:26px 20px 70px}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}

header{display:flex;align-items:flex-start;justify-content:space-between;gap:20px;
  flex-wrap:wrap;margin-bottom:26px}
.brand{display:flex;align-items:center;gap:12px}
.logo{width:38px;height:38px;border-radius:11px;flex:0 0 auto;
  background:linear-gradient(145deg,#12212e,#0a0f14);border:1px solid var(--line2);
  display:grid;place-items:center;font-weight:700;color:var(--accent);font-size:17px}
h1{font-size:19px;margin:0;letter-spacing:.2px;font-weight:600}
.sub{color:var(--dim);font-size:12px;margin-top:2px}
.pill{display:inline-flex;align-items:center;gap:7px;padding:7px 13px;border-radius:999px;
  border:1px solid var(--line2);background:var(--panel);font-size:12.5px;font-weight:500}
.dot{width:8px;height:8px;border-radius:50%;background:var(--dim);flex:0 0 auto}
.dot.ok{background:var(--ok);box-shadow:0 0 10px var(--ok)}
.dot.warn{background:var(--warn);box-shadow:0 0 10px var(--warn)}
.dot.bad{background:var(--bad);box-shadow:0 0 10px var(--bad)}

.kpis{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:10px;margin:0 0 22px}
@media(max-width:1100px){.kpis{grid-template-columns:repeat(3,minmax(0,1fr))}}
@media(max-width:620px){.kpis{grid-template-columns:repeat(2,minmax(0,1fr))}}
.kpi{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:13px 14px}
.kpi .k{color:var(--dim);font-size:11px;text-transform:uppercase;letter-spacing:.07em}
.kpi .v{font-size:24px;font-weight:600;margin-top:6px;letter-spacing:-.5px}
.kpi .n{color:var(--dim2);font-size:11.5px;margin-top:3px}
.kpi.good .v{color:var(--ok)} .kpi.bad .v{color:var(--bad)} .kpi.warn .v{color:var(--warn)}

section{margin:0 0 24px}
.sh{display:flex;align-items:baseline;justify-content:space-between;gap:12px;margin:0 0 10px}
.sh h2{font-size:13px;margin:0;text-transform:uppercase;letter-spacing:.1em;color:var(--dim)}
.sh .note{color:var(--dim2);font-size:11.5px}

.grid2{display:grid;grid-template-columns:1fr 1fr;gap:14px}
@media(max-width:900px){.grid2{grid-template-columns:1fr}}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px}
.card h3{margin:0 0 2px;font-size:12.5px;font-weight:600}
.card .cap{color:var(--dim2);font-size:11.5px;margin-bottom:10px}

.chart{position:relative;width:100%}
.chart svg{display:block;width:100%;height:auto;overflow:visible}
.tip{position:absolute;pointer-events:none;background:#131a23;border:1px solid var(--line2);
  border-radius:8px;padding:7px 9px;font-size:11.5px;color:var(--fg);opacity:0;
  transition:opacity .08s;white-space:nowrap;z-index:5;box-shadow:0 8px 24px #0008}
.tip .t{color:var(--dim);font-size:10.5px;margin-bottom:3px;letter-spacing:.04em}

table{width:100%;border-collapse:collapse;font-size:12.5px}
th{text-align:left;color:var(--dim);font-weight:500;font-size:10.5px;text-transform:uppercase;
  letter-spacing:.07em;padding:0 10px 7px 0;border-bottom:1px solid var(--line)}
td{padding:7px 10px 7px 0;border-bottom:1px solid #121820;color:var(--fg)}
tr:last-child td{border-bottom:none}
td.r,th.r{text-align:right;padding-right:0}
tbody tr:hover td{background:#0e141b}
.tag{display:inline-block;padding:1px 7px;border-radius:6px;font-size:11px;
  border:1px solid var(--line2);color:var(--dim);background:#0b1015}
.tag.ok{color:var(--ok);border-color:#1c4a34;background:#0a1a13}
.tag.bad{color:var(--bad);border-color:#4a2026;background:#1a0c0f}
.tag.warn{color:var(--warn);border-color:#4a3d1c;background:#191408}
.tag.acc{color:var(--accent);border-color:#1c3a4a;background:#0a151a}
.tag.vio{color:var(--violet);border-color:#33264a;background:#110c1a}

.bar{height:6px;border-radius:999px;background:#141b23;overflow:hidden;min-width:70px}
.bar > i{display:block;height:100%;border-radius:999px;background:var(--ok)}
.empty{color:var(--dim2);font-size:12.5px;padding:10px 0}
.split{display:flex;height:9px;border-radius:999px;overflow:hidden;background:#141b23}
.split > i{display:block;height:100%}
.legend{display:flex;gap:14px;flex-wrap:wrap;margin-top:9px;color:var(--dim);font-size:11.5px}
.legend b{display:inline-block;width:8px;height:8px;border-radius:2px;margin-right:6px}
.anom{display:flex;gap:8px;align-items:flex-start;font-size:12px;color:var(--dim);
  padding:6px 0;border-bottom:1px solid #121820}
.anom:last-child{border-bottom:none}
.anom b{color:var(--fg);font-weight:500}
footer{margin-top:34px;padding-top:16px;border-top:1px solid var(--line);color:var(--dim2);
  font-size:11.5px;display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap}
"""

JS = r"""
const S = JSON.parse(document.getElementById('stats').textContent);
const $ = (s, r) => (r || document).querySelector(s);
const NS = 'http://www.w3.org/2000/svg';
const fmt = n => (n == null ? '—' : Number(n).toLocaleString('ru-RU'));
const short = n => n >= 1e6 ? (n/1e6).toFixed(1)+'M' : n >= 1e4 ? Math.round(n/1e3)+'k'
                 : n >= 1e3 ? (n/1e3).toFixed(1)+'k' : String(n);
const dayLabel = d => d.slice(8) + '.' + d.slice(5, 7);
const COL = {accent:'#54b6ff', ok:'#3ee08f', violet:'#a882ff', warn:'#f2c14e', dim:'#2a3644'};

function el(tag, attrs) {
  const n = document.createElementNS(NS, tag);
  for (const k in attrs) n.setAttribute(k, attrs[k]);
  return n;
}
function niceMax(v) {
  if (v <= 0) return 1;
  const p = Math.pow(10, Math.floor(Math.log10(v)));
  const m = v / p;
  return (m <= 1 ? 1 : m <= 2 ? 2 : m <= 2.5 ? 2.5 : m <= 5 ? 5 : 10) * p;
}
function quantile(arr, q) {
  const a = arr.filter(v => v > 0).sort((x, y) => x - y);
  if (!a.length) return 0;
  return a[Math.min(a.length - 1, Math.floor(a.length * q))];
}

// series: [{name, color, values, kind:'bar'|'line'|'area'}]
function chart(host, series, labels, opts) {
  opts = opts || {};
  const W = 800, H = opts.height || 230;
  const pad = {t: 20, r: 12, b: 24, l: 44};
  const iw = W - pad.l - pad.r, ih = H - pad.t - pad.b;
  const n = labels.length;
  const all = series.filter(s => s.draw !== false).flatMap(s => s.values);
  // one bulk import can flatten a month of real traffic into a single pixel:
  // cap the axis at p90 and mark the overflow bar instead of hiding it
  const logScale = !!opts.log;
  let max = niceMax(Math.max(1, ...all));
  if (!logScale) {
    const ceiling = quantile(all, 0.9) * 1.6;
    if (ceiling > 0 && Math.max(...all) > ceiling * 1.25) max = niceMax(ceiling);
  }
  const top = logScale ? Math.pow(10, Math.ceil(Math.log10(Math.max(2, ...all)))) : max;
  const x = i => pad.l + (n <= 1 ? iw / 2 : (i / (n - 1)) * iw);
  const bw = Math.max(1, Math.min(26, (iw / Math.max(n, 1)) * 0.62));
  const y = v => logScale
    ? pad.t + ih - (Math.log10(Math.max(1, v)) / Math.log10(top)) * ih
    : pad.t + ih - (Math.min(v, max) / max) * ih;

  host.innerHTML = '';
  const svg = el('svg', {viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: 'xMidYMid meet',
                         role: 'img'});
  // grid + y labels
  const ticks = [];
  if (logScale) {
    for (let p = 1; p <= top; p *= 10) ticks.push(p);
  } else {
    for (let i = 0; i <= 4; i++) ticks.push((max / 4) * i);
  }
  ticks.forEach(v => {
    const yy = y(v);
    svg.appendChild(el('line', {x1: pad.l, x2: W - pad.r, y1: yy, y2: yy,
                                stroke: '#161f29', 'stroke-width': 1}));
    const t = el('text', {x: pad.l - 9, y: yy + 3.5, fill: '#55636f', 'font-size': 10,
                          'text-anchor': 'end'});
    t.textContent = short(Math.round(v));
    svg.appendChild(t);
  });
  // x labels, thinned out
  const step = Math.max(1, Math.ceil(n / 9));
  labels.forEach((d, i) => {
    if (i % step && i !== n - 1) return;
    const t = el('text', {x: x(i), y: H - 6, fill: '#55636f', 'font-size': 10,
                          'text-anchor': 'middle'});
    t.textContent = dayLabel(d);
    svg.appendChild(t);
  });

  series.filter(s => s.draw !== false).forEach(s => {
    if (s.kind === 'bar') {
      s.values.forEach((v, i) => {
        if (!v) return;
        const over = v > max;
        const h = Math.max(1.5, (Math.min(v, max) / max) * ih);
        svg.appendChild(el('rect', {x: x(i) - bw / 2, y: pad.t + ih - h, width: bw, height: h,
                                    rx: Math.min(3, bw / 3), fill: s.color,
                                    opacity: over ? 1 : .85}));
        if (over) {
          const tri = el('path', {d: `M${x(i) - 4},${pad.t + ih - h - 7}L${x(i) + 4},` +
                                    `${pad.t + ih - h - 7}L${x(i)},${pad.t + ih - h - 13}Z`,
                                  fill: s.color});
          svg.appendChild(tri);
          const t = el('text', {x: x(i), y: pad.t + ih - h - 16, fill: s.color,
                                'font-size': 9.5, 'text-anchor': 'middle'});
          t.textContent = short(v);
          svg.appendChild(t);
        }
      });
      return;
    }
    const d = s.values.map((v, i) => `${i ? 'L' : 'M'}${x(i).toFixed(1)},${y(v).toFixed(1)}`)
                      .join('');
    if (s.kind === 'area') {
      const gid = 'g' + Math.random().toString(36).slice(2, 8);
      const defs = el('defs', {});
      const lg = el('linearGradient', {id: gid, x1: 0, y1: 0, x2: 0, y2: 1});
      lg.appendChild(el('stop', {offset: '0%', 'stop-color': s.color, 'stop-opacity': .28}));
      lg.appendChild(el('stop', {offset: '100%', 'stop-color': s.color, 'stop-opacity': 0}));
      defs.appendChild(lg);
      svg.appendChild(defs);
      svg.appendChild(el('path', {d: `${d}L${x(n - 1)},${pad.t + ih}L${x(0)},${pad.t + ih}Z`,
                                  fill: `url(#${gid})`}));
    }
    svg.appendChild(el('path', {d, fill: 'none', stroke: s.color, 'stroke-width': 2,
                                'stroke-linejoin': 'round', 'stroke-linecap': 'round'}));
  });

  // hover guide + tooltip
  const guide = el('line', {y1: pad.t, y2: pad.t + ih, stroke: '#3a4a5c',
                            'stroke-width': 1, 'stroke-dasharray': '3 3', opacity: 0});
  svg.appendChild(guide);
  const hit = el('rect', {x: pad.l, y: pad.t, width: iw, height: ih, fill: 'transparent'});
  svg.appendChild(hit);
  host.appendChild(svg);

  const tip = document.createElement('div');
  tip.className = 'tip';
  host.appendChild(tip);

  hit.addEventListener('mousemove', ev => {
    const box = svg.getBoundingClientRect();
    const px = ((ev.clientX - box.left) / box.width) * W;
    let i = Math.round(((px - pad.l) / iw) * (n - 1));
    i = Math.max(0, Math.min(n - 1, i));
    guide.setAttribute('x1', x(i));
    guide.setAttribute('x2', x(i));
    guide.setAttribute('opacity', 1);
    tip.innerHTML = `<div class="t">${labels[i]}</div>` +
      series.map(s => `<div><span style="color:${s.color}">■</span> ${s.name}: ` +
                      `<b class="mono">${fmt(s.values[i])}</b></div>`).join('');
    tip.style.opacity = 1;
    const relX = (x(i) / W) * box.width;
    const flip = relX > box.width * 0.6;
    tip.style.left = flip ? 'auto' : (relX + 12) + 'px';
    tip.style.right = flip ? Math.max(0, box.width - relX + 12) + 'px' : 'auto';
    tip.style.top = '6px';
  });
  hit.addEventListener('mouseleave', () => {
    guide.setAttribute('opacity', 0);
    tip.style.opacity = 0;
  });
}

// ---- draw
const s = S.series, labs = s.days;
chart($('#c-new'), [{name: 'новые', color: COL.accent, kind: 'bar', values: s.new}], labs);
chart($('#c-cum'), [{name: 'всего', color: COL.ok, kind: 'area', values: s.cum}], labs,
      {log: true});
chart($('#c-dau'), [{name: 'активные', color: COL.violet, kind: 'bar', values: s.dau}], labs);
chart($('#c-pay'), [
  {name: 'XTR', color: COL.warn, kind: 'bar', values: s.pay_xtr},
  {name: 'платежей за день', color: COL.accent, draw: false, values: s.pay_cnt},
], labs, {height: 230});

// auto refresh when the file under us changes
let stamp = S.generated_ts;
setInterval(async () => {
  try {
    const r = await fetch('stats.json?t=' + Date.now(), {cache: 'no-store'});
    const j = await r.json();
    if (j.generated_ts && j.generated_ts !== stamp) location.reload();
  } catch (e) {}
}, 60000);
"""


def esc(text):
    return (str(text).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def fmt(n):
    try:
        return f"{int(n):,}".replace(",", "\u2009")
    except Exception:
        return str(n)


def kpi(label, value, note="", cls=""):
    return (f'<div class="kpi {cls}"><div class="k">{esc(label)}</div>'
            f'<div class="v mono">{esc(value)}</div>'
            f'<div class="n">{esc(note)}</div></div>')


def table(headers, rows, right_from=None):
    if not rows:
        return '<div class="empty">данных нет</div>'
    th = "".join(
        f'<th class="{"r" if right_from is not None and i >= right_from else ""}">{esc(h)}</th>'
        for i, h in enumerate(headers))
    body = []
    for row in rows:
        tds = "".join(
            f'<td class="{"r" if right_from is not None and i >= right_from else ""}">{c}</td>'
            for i, c in enumerate(row))
        body.append(f"<tr>{tds}</tr>")
    return f"<table><thead><tr>{th}</tr></thead><tbody>{''.join(body)}</tbody></table>"


def human_age(minutes):
    if minutes is None:
        return "—"
    if minutes < 60:
        return f"{minutes} мин назад"
    if minutes < 1440:
        return f"{minutes // 60} ч {minutes % 60} мин назад"
    return f"{minutes // 1440} дн назад"


def run_tag(run):
    if not run:
        return '<span class="tag">нет данных</span>'
    st, cc = run.get("status"), run.get("conclusion")
    if st == "in_progress":
        return '<span class="tag acc">идёт</span>'
    if st == "queued":
        return '<span class="tag">в очереди</span>'
    if cc == "success":
        return '<span class="tag ok">успех</span>'
    if cc == "cancelled":
        return '<span class="tag warn">отменён</span>'
    if cc:
        return f'<span class="tag bad">{esc(cc)}</span>'
    return f'<span class="tag">{esc(st)}</span>'


def build_html(stats):
    h = stats["health"]
    u = stats["users"]
    p = stats["payments"]
    sub = stats["subs"]
    pool = stats["pool"]
    wd = stats["watchdog"]
    promo = stats["promo"]
    meth = stats["methods"]
    mirrors = stats["mirrors"]

    bot, refresh, watch = h["bot"], h["refresh"], h["watch"]
    live_ok = bot["ok"] and not (bot["pending"] or 0) > 50 and not bot["webhook"]

    pills = []
    if bot["ok"]:
        pills.append('<span class="pill"><i class="dot ok"></i>Bot API отвечает</span>')
    elif bot["error"] == "BOT_TOKEN не задан":
        pills.append('<span class="pill"><i class="dot"></i>бот не проверялся</span>')
    else:
        pills.append('<span class="pill"><i class="dot bad"></i>Bot API молчит</span>')
    if refresh and refresh.get("status") == "in_progress":
        pills.append('<span class="pill"><i class="dot ok"></i>Ран идёт</span>')
    elif refresh and refresh.get("conclusion") not in ("success", None):
        pills.append(f'<span class="pill"><i class="dot warn"></i>Ран: '
                     f'{esc(refresh.get("conclusion"))}</span>')
    if (bot["pending"] or 0) > 50:
        pills.append(f'<span class="pill"><i class="dot bad"></i>'
                     f'Очередь: {bot["pending"]}</span>')
    if pool["pct"] < 40:
        pills.append(f'<span class="pill"><i class="dot warn"></i>'
                     f'Пул {pool["pct"]}%</span>')

    kpis = "".join([
        kpi("Юзеров", fmt(u["total"]), f'новых сегодня: {fmt(u["new_today"])}'),
        kpi("Активных сегодня", fmt(u["dau"]), f'за 7 дней: {fmt(u["wau"])}',
            "good" if u["dau"] else "bad"),
        kpi("Подписки", fmt(sub["live"]), f'из {fmt(sub["records"])} записей',
            "good" if sub["live"] else ""),
        kpi("Пул сессий", f'{pool["alive"]}/{pool["files"]}', f'dead: {pool["dead"]}',
            "good" if pool["pct"] >= 50 else ("warn" if pool["pct"] >= 25 else "bad")),
        kpi("Отчётов сегодня", fmt(pool["reports_today"]), f'всего: {fmt(pool["reports_total"])}'),
        kpi("Платежи 30д", fmt(p["count_30d"]), f'{fmt(round(p["xtr"]))} XTR всего',
            "good" if p["count_30d"] else "warn"),
    ])

    users_note = f'{u["range"][0]} — {u["range"][1]}'
    if u["bulk"]:
        users_note += " · " + ", ".join(f'{b["day"]}: импорт {fmt(b["count"])}'
                                        for b in u["bulk"][:2])

    pay_rows = [[esc(r["at"]), f'<span class="mono">{esc(r["uid"])}</span>',
                 f'<span class="tag vio">{esc(r["plan"])}</span>', esc(r["method"]),
                 f'<span class="mono">{fmt(r["amount"])} {esc(r["cur"])}</span>']
                for r in p["recent"]]
    pay_methods = ", ".join(f'{esc(m)}: {fmt(c)}' for m, c in
                            sorted(p["by_method"].items(), key=lambda x: -x[1])) or "—"

    sub_rows = [[f'<span class="mono">{esc(r["id"])}</span>',
                 f'<span class="tag {"vio" if r["state"] == "premium" else ("ok" if r["state"] == "forever" else "acc")}">{esc(r["state"])}</span>',
                 esc(r["until"])] for r in sub["list"]]

    pool_rows = [[f'<span class="mono">{esc(r["session"])}</span>',
                  f'<span class="mono">{fmt(r["today"])}</span>',
                  f'<span class="mono">{fmt(r["total"])}</span>',
                  esc(r["day"]), esc(r["rest"])] for r in pool["rows"]]

    wd_rows = [[f'<span class="mono">{esc(r["id"])}</span>', esc(r["kind"]),
                f'<span class="tag {"ok" if r["status"] == "alive" else "bad"}">{esc(r["status"])}</span>',
                esc(r["since"]), f'<span class="mono">{esc(r["by"])}</span>']
               for r in wd["rows"]]

    promo_rows = [[f'<span class="mono">{esc(r["code"])}</span>', esc(r["kind"]),
                   f'{fmt(r["uses"])}/{r["max"] if r["max"] else "∞"}',
                   f'{r["left"]}',
                   f'<span class="tag {"ok" if r["state"] == "активен" else ""}">'
                   f'{esc(r["state"])}</span>'] for r in promo["rows"]]

    meth_rows = [[esc(r["method"]),
                  f'<div class="bar"><i style="width:'
                  f'{round(100 * r["users"] / max(1, meth["rows"][0]["users"]))}%"></i></div>',
                  f'<span class="mono">{fmt(r["users"])}</span>'] for r in meth["rows"]]

    ref_rows = [[f'<span class="mono">{esc(r["id"])}</span>',
                 f'<span class="mono">{fmt(r["refs"])}</span>'] for r in u["top_refs"]]

    mirror_rows = [[f'<span class="mono">@{esc(r["name"])}</span>',
                    f'<span class="mono">{esc(r["owner"])}</span>',
                    esc(r["created"]),
                    f'<span class="tag {"ok" if r["state"] == "включено" else ""}">'
                    f'{esc(r["state"])}</span>',
                    f'<span class="mono">{fmt(r["restarts"])}</span>']
                   for r in mirrors["rows"]]

    runs_rows = [[esc((r["started"] or "")[:16]), run_tag(r),
                  esc(r["event"] or ""), human_age(r["age_min"]),
                  f'<a href="{esc(r["url"])}" target="_blank" rel="noopener">лог</a>']
                 for r in h["runs"]]

    anomalies = []
    if p["stars_charges"] > p["count"]:
        anomalies.append(("Расхождение платёжного леджера",
                          f'Telegram подтвердил {p["stars_charges"]} чарджей звёзд, '
                          f'в pay_stats.json записано {p["count"]} — часть записей '
                          f'потеряна при записи файла из параллельных ранов'))
    for a in sub["anomalies"]:
        anomalies.append((f'{a["what"]} — {a["id"]}', a["detail"]))
    if pool["dead"]:
        anomalies.append(("Мёртвые сессии",
                          f'{pool["dead"]} из {pool["files"]} не авторизованы: '
                          + ", ".join(pool["dead_samples"][:4])))
    if wd["dead"]:
        anomalies.append(("Цели вотчдога снесены", f'{wd["dead"]} из {wd["total"]}'))

    anom_html = "".join(
        f'<div class="anom"><b>{esc(t)}</b><span>{esc(d)}</span></div>'
        for t, d in anomalies) or '<div class="empty">аномалий не найдено</div>'

    title = os.getenv("DASH_TITLE", "arch v3 · статус")

    head = f"""<!doctype html>
<html lang="ru"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="{'all' if os.getenv('DASH_PUBLIC') == '1' else 'noindex,nofollow'}">
<meta http-equiv="refresh" content="300">
<title>{esc(title)}</title>
<style>{CSS}</style>
</head><body><div class="wrap">
<header>
  <div class="brand">
    <div class="logo">A3</div>
    <div><h1>{esc(title)}</h1>
      <div class="sub mono">обновлено {esc(stats["generated_at"])} · пересборка каждые 30 мин</div>
    </div>
  </div>
  <div style="display:flex;gap:8px;flex-wrap:wrap">{''.join(pills)}</div>
</header>
<div class="kpis">{kpis}</div>
"""

    body = f"""
<section>
  <div class="sh"><h2>Здоровье</h2>
    <span class="note">проверка Bot API: {esc(bot["checked_at"])}</span></div>
  <div class="grid2">
    <div class="card">
      <h3>Бот</h3><div class="cap">getMe / getWebhookInfo</div>
      {table(["Параметр", "Значение"], [
          ["API", '<span class="tag ok">ok</span>' if bot["ok"]
           else (f'<span class="tag">{esc(bot["error"])}</span>' if bot["error"]
                 else '<span class="tag bad">fail</span>')],
          ["username", f'<span class="mono">{esc(bot["username"])}</span>'],
          ["pending_updates", f'<span class="mono">{fmt(bot["pending"])}</span>'],
          ["webhook", '<span class="tag warn">включён</span>' if bot["webhook"]
           else '<span class="tag ok">нет</span>'],
      ])}
      <div class="cap" style="margin:12px 0 6px">Последние раны</div>
      {table(["старт", "итог", "триггер", "возраст", ""], runs_rows, right_from=3)}
    </div>
    <div class="card">
      <h3>Пул и отчёты</h3><div class="cap">сессии, квоты, дневной лимит</div>
      <div class="split">
        <i style="width:{pool["pct"]}%;background:var(--ok)"></i>
        <i style="width:{100 - pool["pct"]}%;background:var(--bad);opacity:.65"></i>
      </div>
      <div class="legend">
        <span><b style="background:var(--ok)"></b>живых {pool["alive"]}</span>
        <span><b style="background:var(--bad)"></b>dead {pool["dead"]}</span>
        <span>в леджере {pool["ledger_sessions"]}</span>
      </div>
      <div style="margin-top:12px">
      {table(["сессия", "сегодня", "всего", "день", "отдых"], pool_rows, right_from=1)}
      </div>
    </div>
  </div>
</section>

<section>
  <div class="sh"><h2>Юзеры</h2><span class="note">{esc(users_note)}</span></div>
  <div class="grid2">
    <div class="card"><h3>Новые по дням</h3>
      <div class="cap">первый визит, по first_seen</div>
      <div class="chart" id="c-new"></div></div>
    <div class="card"><h3>Всего юзеров</h3>
      <div class="cap">накопительно</div>
      <div class="chart" id="c-cum"></div></div>
    <div class="card"><h3>Активные по дням</h3>
      <div class="cap">уникальные last_seen за день</div>
      <div class="chart" id="c-dau"></div></div>
    <div class="card"><h3>Топ рефереров</h3>
      <div class="cap">кто привёл больше всего</div>
      {table(["юзер", "привёл"], ref_rows, right_from=1)}</div>
  </div>
</section>

<section>
  <div class="sh"><h2>Платежи</h2>
    <span class="note">{esc(pay_methods)} · звёзд подтверждено: {fmt(p["stars_charges"])}
    · открытых счетов: {fmt(p["orders_open"])}</span></div>
  <div class="grid2">
    <div class="card" style="grid-column:1/-1"><h3>Выручка по дням</h3>
      <div class="cap">столбцы — XTR, линия — число платежей</div>
      <div class="chart" id="c-pay"></div></div>
    <div class="card"><h3>Последние платежи</h3>
      <div class="cap">{fmt(p["count"])} записей всего · {fmt(p["rub"])} RUB</div>
      {table(["когда", "юзер", "план", "метод", "сумма"], pay_rows, right_from=4)}</div>
    <div class="card"><h3>Аномалии</h3>
      <div class="cap">то, что стоит проверить руками</div>
      {anom_html}</div>
  </div>
</section>

<section>
  <div class="sh"><h2>Подписки</h2>
    <span class="note">active {sub["live"] - sub["forever"] - sub["premium"]}
    · forever {sub["forever"]} · premium {sub["premium"]} · истекло {sub["expired"]}</span></div>
  <div class="card">
    {table(["юзер", "статус", "до"], sub_rows)}
  </div>
</section>

<section>
  <div class="sh"><h2>Мониторинг</h2>
    <span class="note">целей {wd["total"]} · живых {wd["alive"]} · снесено {wd["dead"]}
    · в леджере {wd["ledger_dead"]}</span></div>
  <div class="card">{table(["цель", "тип", "статус", "до", "заказал"], wd_rows)}</div>
</section>

<section>
  <div class="sh"><h2>Промокоды</h2>
    <span class="note">кодов {promo["total"]} · активаций {promo["activations"]}</span></div>
  <div class="grid2">
    <div class="card">{table(["код", "тип", "исп.", "осталось", "сост."], promo_rows, right_from=2)}</div>
    <div class="card"><h3>Методы</h3>
      <div class="cap">сколько юзеров пользовались</div>
      {table(["метод", "", "юзеров"], meth_rows, right_from=2)}</div>
  </div>
</section>

<section>
  <div class="sh"><h2>Зеркала</h2>
    <span class="note">всего {mirrors["total"]} · владельцев {mirrors["owners"]}
    · процесс живёт в боте, здесь только реестр</span></div>
  <div class="card">
    {table(["бот", "владелец", "создано", "реестр", "стартов"], mirror_rows, right_from=4)}
  </div>
</section>

<footer>
  <span>снимок {esc(stats["generated_at"])} · {esc(str(stats["build_ms"]))} ms сборки</span>
  <span>данные обезличены · id и ники замаскированы</span>
</footer>
</div>
<script id="stats" type="application/json">{json.dumps(stats, ensure_ascii=False)}</script>
<script>{JS}</script>
</body></html>
"""
    return head + body


# ---------------------------------------------------------------- main

def build():
    t0 = time.time()
    refresh_runs = gh_runs("bot-refresh.yml")
    watch_runs = gh_runs("bot-watch.yml", limit=1)
    users = collect_users()
    payments = collect_payments()
    pool = collect_pool()

    days = users["series"]["days"]
    pay_xtr = [payments["by_day_xtr"].get(d, 0) for d in days]
    pay_cnt = [payments["by_day_cnt"].get(d, 0) for d in days]

    stats = {
        "generated_at": iso(NOW),
        "generated_ts": int(NOW),
        "health": {
            "bot": probe_bot(),
            "refresh": refresh_runs[0] if refresh_runs else None,
            "watch": watch_runs[0] if watch_runs else None,
            "runs": refresh_runs,
        },
        "users": users,
        "payments": payments,
        "subs": collect_subs(),
        "pool": pool,
        "watchdog": collect_watchdog(),
        "promo": collect_promo(),
        "methods": collect_methods(),
        "mirrors": collect_mirrors(),
        "series": {
            "days": days,
            "new": users["series"]["new"],
            "dau": users["series"]["dau"],
            "cum": users["series"]["cum"],
            "pay_xtr": pay_xtr,
            "pay_cnt": pay_cnt,
        },
    }
    stats["build_ms"] = int((time.time() - t0) * 1000)

    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=1),
                                    encoding="utf-8")
    public = os.getenv("DASH_PUBLIC") == "1"
    (OUT / "robots.txt").write_text(
        "User-agent: *\n" + ("Allow: /\n" if public else "Disallow: /\n"), encoding="utf-8")
    (OUT / ".nojekyll").write_text("", encoding="utf-8")
    (OUT / "index.html").write_text(build_html(stats), encoding="utf-8")

    print(f"[DASH] users={users['total']} subs={stats['subs']['live']} "
          f"pool={pool['alive']}/{pool['files']} pay={payments['count']} "
          f"bot_ok={stats['health']['bot']['ok']} in {stats['build_ms']}ms")
    print(f"[DASH] wrote {OUT / 'index.html'}")


if __name__ == "__main__":
    build()
