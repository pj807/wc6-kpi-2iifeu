"""WC6 KPI dashboard: pull GHL data (read-only), compute totals, write data.json, summary.json and report.txt.

Token: env GHL_TOKEN (GitHub Action) or macOS Keychain item "ghl-wuw-kpi" (your Mac).
Only totals are written. Per-contact data stays in memory or in data/raw/ on your Mac (never committed).

Two modes:
- Full (your Mac): reads every message since campaign start (uses a private cache in data/raw/).
- Daily (GitHub Action): re-reads only the last few days and keeps older days from the
  previous data.json, which holds per-day totals only. Set FULL=1 to force a full pull.
"""
import collections, gzip, hashlib, json, os, re, subprocess, sys, time, threading
import urllib.request, urllib.parse, urllib.error
from datetime import date as Date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW = os.path.join(ROOT, "data", "raw")
CFG = json.load(open(os.path.join(ROOT, "config.json")))
TZ = ZoneInfo(CFG["timezone"])                       # "yesterday" = midnight to midnight Pacific
SHOW_TZ = ZoneInfo(CFG["display_timezone"])          # "Last updated" shown in Eastern
LOC = CFG["location_id"]
BASE = "https://services.leadconnectorhq.com"
WINDOW = timedelta(hours=CFG["attribution_window_hours"])
RULE, UPS, TH, SR = CFG["ticket_holder_rule"], CFG["upsells"], CFG["thresholds"], CFG["summary_rules"]
BYB = CFG.get("bring_your_brother") or {}            # free friend tickets (v1.6)
SAFE = CFG.get("safety") or {"texts_drop_ok_count": 10, "texts_drop_ok_pct": 0.1}   # texts-sent margin (v1.4.1)
STOP_WORDS = {"stop", "stopall", "stop all", "unsubscribe", "cancel", "end", "quit", "optout", "opt out", "revoke"}
ON_ACTIONS = bool(os.environ.get("GITHUB_ACTIONS"))
FLAGS = []


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def norm(s):
    return re.sub(r"\s+", " ", (s or "")).strip().lower()


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def pt_day(s):
    return ts(s).astimezone(TZ).date().isoformat()


def pt_midnight_utc(day):
    """ISO UTC timestamp of midnight Pacific at the start of `day` (YYYY-MM-DD)."""
    d = datetime.fromisoformat(day).replace(tzinfo=TZ)
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def pct(a, b):
    return round(100.0 * a / b, 1) if b else None


def fmt(n):
    return f"{int(round(n)):,}"


def money(n):
    return f"${int(round(n)):,}"


def short_day(day):
    d = Date.fromisoformat(day)
    return f"{d.strftime('%b')} {d.day}"


# ---------------------------------------------------------------- API (read-only GETs + one contact search)
def token():
    if os.environ.get("GHL_TOKEN"):
        return os.environ["GHL_TOKEN"].strip()
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", "ghl-wuw-kpi", "-w"], capture_output=True, text=True)
        return r.stdout.strip() or None
    except FileNotFoundError:
        return None


KEEP = "Nothing published; the page keeps the last good numbers."


def where(path):   # "/payments/orders/<id>" -> "/payments/orders/…" (no IDs in the public run log)
    return re.sub(r"/[A-Za-z0-9]{16,}", "/…", path.split("?")[0])


def safety_check(prev, data, Y, yday, morning):
    """Compare this run with the last good data. Returns (reason to stop or None, notes for the log)."""
    notes = []
    if not prev or not prev.get("todate"):
        return None, notes
    names = CAMP_NAMES
    # 1. Emails sent to date never go down. Texts sent may shift by a few when GHL re-counts: allow the larger of
    #    10 texts or 0.1%, note it, and stop on anything bigger.
    for c in CAMPS:
        for ch, word in (("email", "emails"), ("sms", "texts")):
            old = ((prev["todate"].get(c) or {}).get(ch) or {}).get("sent", 0) or 0
            new = data["todate"][c][ch].get("sent", 0) or 0
            if new >= old:
                continue
            if ch == "sms" and old - new <= max(SAFE["texts_drop_ok_count"], SAFE["texts_drop_ok_pct"] / 100 * old):
                notes.append(f"{names[c]} texts count shifted by {old - new:,} ({old:,} → {new:,}, GHL rounding). Published as normal.")
                continue
            return (f"Stopped: {names[c]} {word} sent dropped from {old:,} to {new:,} — GHL may have returned "
                    f"partial data. {KEEP}"), notes
    # 2. Deliveries and failures: allow GHL's small re-count wobble, stop on a real drop.
    for c in CAMPS:
        for k in ("delivered", "failed"):
            old = ((prev["todate"].get(c) or {}).get("sms") or {}).get(k, 0) or 0
            new = data["todate"][c]["sms"].get(k, 0) or 0
            if new < old - max(5, 0.002 * old):
                return (f"Stopped: {names[c]} texts {k} dropped from {old:,} to {new:,} — GHL may have returned "
                        f"partial data. {KEEP}"), notes
    # 3. Ticket holders and total sales: a drop over 5% means broken data; a smaller one is normal refunds.
    oh, nh = (prev.get("holders") or {}).get("total", 0) or 0, data["holders"]["total"]
    os_, ns = (prev.get("sales") or {}).get("total", 0) or 0, data["sales"]["total"]
    for label, old, new, fmt_ in (("Ticket holders", oh, nh, lambda v: f"{v:,}"), ("Total sales", os_, ns, lambda v: f"${v:,.0f}")):
        if old and new < old * 0.95:
            return (f"Stopped: {label.lower()} dropped from {fmt_(old)} to {fmt_(new)} (more than 5%) — GHL may have "
                    f"returned partial order data. {KEEP}"), notes
    if nh < oh or ns < os_ - 0.5:
        n = max(oh - nh, 1)
        notes.append(f"{n} refund{'s' if n != 1 else ''} since last run (ticket holders {oh:,} → {nh:,}, "
                     f"total sales ${os_:,.0f} → ${ns:,.0f}). Published as normal.")
    # 4. The 7am run: zero emails and zero texts yesterday while the campaign is running means missing data.
    if morning and CFG["campaign_start"] <= yday <= CFG["event_end"]:
        sent = sum(Y[c][ch].get("sent", 0) or 0 for c in Y for ch in ("email", "sms"))
        if sent == 0:
            return (f"Stopped: the 7am run found 0 emails and 0 texts sent yesterday ({short_day(yday)}) while the "
                    f"campaign is running — GHL may have returned partial data. {KEEP}"), notes
    return None, notes


class API:
    def __init__(self, tok):
        self.tok = tok

    def req(self, method, path, params=None, body=None, version="2021-07-28"):
        url = BASE + path + ("?" + urllib.parse.urlencode(params) if params else "")
        data = json.dumps(body).encode() if body is not None else None
        for i in range(6):
            r = urllib.request.Request(url, data=data, method=method, headers={
                "Authorization": "Bearer " + self.tok, "Version": version, "Accept": "application/json",
                "Content-Type": "application/json", "User-Agent": "wc6-kpi/1.0"})
            try:
                with urllib.request.urlopen(r, timeout=180) as resp:
                    return json.loads(resp.read() or b"{}")
            except urllib.error.HTTPError as e:
                if e.code == 429 or e.code >= 500:
                    time.sleep(3 * (i + 1)); continue
                if e.code in (401, 403):
                    raise SystemExit(f"Stopped: GoHighLevel refused the key (HTTP {e.code}) when reading {where(path)}. "
                                     f"The GHL_TOKEN secret may be expired or invalid. {KEEP}")
                raise SystemExit(f"Stopped: GoHighLevel returned an error (HTTP {e.code}) when reading {where(path)}. {KEEP}")
            except urllib.error.URLError:
                time.sleep(3 * (i + 1))
        raise SystemExit(f"Stopped: couldn't get an answer from GoHighLevel for {where(path)} after 6 tries. {KEEP}")

    def workflows(self):
        return self.req("GET", "/workflows/", {"locationId": LOC}).get("workflows", [])

    def orders(self):
        out, off, start = [], 0, CFG["campaign_start"]
        while True:
            rows = self.req("GET", "/payments/orders", {"altId": LOC, "altType": "location", "limit": 100, "offset": off}).get("data", [])
            if not rows:
                break
            for o in rows:
                if o.get("createdAt", "") < start:
                    continue
                det = self.req("GET", f"/payments/orders/{o['_id']}", {"altId": LOC, "altType": "location"})
                items = det.get("items", [])
                # GHL keeps a refunded order "completed/paid"; the refund only shows in paymentSummary.refundedAmount.
                # GHL gives no refund date, so the order's last update stands in for it (set once, when first seen).
                out.append({"id": o["_id"], "contact": o.get("contactId"), "created": o.get("createdAt"), "amount": o.get("amount") or 0,
                            "paid": o.get("status") == "completed" and o.get("paymentStatus") == "paid",
                            "refunded": float((det.get("paymentSummary") or {}).get("refundedAmount") or 0),
                            "updated": det.get("updatedAt") or o.get("updatedAt") or o.get("createdAt"),
                            "ref": hashlib.sha256(o["_id"].encode()).hexdigest()[:12],   # order key for refund dates; not contact data
                            # where the order came from (v1.6: Bring Your Brother = funnel + step, or the FREEMAN coupon)
                            "src": o.get("sourceId") or (det.get("source") or {}).get("id"),
                            "step": (o.get("sourceMeta") or {}).get("stepId") or ((det.get("source") or {}).get("meta") or {}).get("stepId"),
                            "coupon": (o.get("couponCode") or (det.get("coupon") or {}).get("code") or "").upper(),
                            "items": [(i.get("name") or "", item_amount(i)) for i in items]})
            if rows[-1].get("createdAt", "") < start:
                break
            off += 100
        return out

    def comps(self, tag=None):
        ids, page = set(), 1
        while True:
            cs = self.req("POST", "/contacts/search", body={"locationId": LOC, "pageLimit": 500, "page": page,
                          "filters": [{"field": "tags", "operator": "eq", "value": tag or RULE["comp_tag"]}]}).get("contacts", [])
            ids.update(c["id"] for c in cs)
            if len(cs) < 500:
                return ids
            page += 1

    def step_stats(self, wf_id, step_id):
        for attempt in range(3):   # GHL sometimes returns a one-off 404 here
            try:
                s = self.req("GET", f"/emails/locations/{LOC}/campaigns/stats/workflow-campaigns/{wf_id}",
                             {"subSourceId": step_id}, version="v3").get("stats", {})
                return {k: s.get(k) or 0 for k in ("sent", "delivered", "opened", "clicked", "unsubscribed", "complained", "permanentFail")}
            except SystemExit as e:
                log(f"  retrying email stats ({e})")
                time.sleep(5 * (attempt + 1))
        return None

    def messages(self, channel, since, matcher, contact=None, until=None):
        """Compact records: [id, contact, date, direction, status, key, is_stop]. Outbound kept only if matched.
        With `contact`, reads only that one contact's messages (used to credit new purchases)."""
        out, cur, n, total = [], None, 0, None
        while True:
            p = {"locationId": LOC, "channel": channel, "limit": 1000, "startDate": since, "sortOrder": "asc"}
            if contact:
                p["contactId"] = contact
            if until:
                p["endDate"] = until
            if cur:
                p["cursor"] = cur
            r = self.req("GET", "/conversations/messages/export", p)
            ms = r.get("messages", [])
            if total is None and isinstance(r.get("total"), int):
                total = r["total"]
            n += len(ms)
            for m in ms:
                d = m.get("direction")
                if d == "outbound":
                    k = matcher(channel, m.get("subject") if channel == "Email" else m.get("body"))
                    if k:
                        st_ = m.get("status")
                        if st_ in ("failed", "undelivered") and "texas" in (m.get("error") or "").lower():
                            st_ += "|tx"   # blocked by GHL's Texas SMS safeguard (kept apart from carrier failures)
                        out.append([m["id"], m.get("contactId"), m.get("dateAdded"), d, st_, k, False])
                    elif not contact and m.get("source") == "workflow":
                        body = m.get("body") or ""
                        if channel == "SMS" and CODE_RE.search(body):
                            code = CODE_RE.search(body).group(0)
                            UNMATCHED[("sms", code or body[:50])] += 1
                        elif channel == "Email" and re.search(r"warriorcon|\bwc6\b", (m.get("subject") or "") + " " + body, re.I):
                            UNMATCHED[("email", (m.get("subject") or "")[:80])] += 1
                elif d == "inbound" and channel == "SMS":
                    out.append([m["id"], m.get("contactId"), m.get("dateAdded"), d, m.get("status"), None,
                                norm(m.get("body")) in STOP_WORDS])
            if n and n % 20000 < 1000:
                log(f"  {channel}: {n:,} records read")
            cur = r.get("nextCursor")
            if not cur or not ms:
                if not contact and not until:
                    log(f"  {channel}: {n:,} records read in total, {len(out):,} kept")
                # GHL sometimes returns an empty or short export; the count must match the total GHL reports
                # (GHL's total can include a handful of records the export never returns, so allow a small gap)
                if total is not None and n < total - max(10, 0.005 * total):
                    raise ShortRead(f"{channel} export returned {n:,} of {total:,} records")
                return [r for r in out if not until or r[2] < until]


def et_label(t):   # "Thu Nov 12, 6:00am ET"
    t = t.astimezone(SHOW_TZ)
    return f"{t.strftime('%a %b')} {t.day}, {t.strftime('%-I:%M%p').lower()} ET"


def compute_left(plan, messages, now):
    """What's left to send, from the plan read once from GHL. A step counts as sent once 10+ sends show up.
    Only steps planned up to plan['until'] count. Returns the data for the page, report lines and plain notes."""
    by_key = {m["key"]: m for m in messages}
    until = datetime.fromisoformat(plan["until"] + "T23:59:59").replace(tzinfo=SHOW_TZ)
    rows, notes = [], []
    order = collections.OrderedDict()
    for s in plan["steps"]:
        order.setdefault((s["workflow"], s["branch"]), []).append(s)
    for steps in order.values():
        prev_t = None
        for s in sorted(steps, key=lambda x: x["num"]):
            m = by_key.get(STEP_KEY.get(s["step_id"]), {})
            sends = m.get("sent", 0) or 0
            sent = sends >= 10
            actual = datetime.fromisoformat(m["main_at"].replace("Z", "+00:00")) if sent and m.get("main_at") else None
            w, t, exact = s["when"], None, True
            if w["type"] == "date":
                t = datetime.fromisoformat(f"{w['date']}T{w['time_et']}").replace(tzinfo=SHOW_TZ) + timedelta(hours=w.get("plus_hours", 0))
            elif w["type"] == "after_previous" and prev_t:
                t, exact = prev_t + timedelta(hours=w["hours"]), False
            elif w["type"] == "with_previous" and prev_t:
                t, exact = prev_t, False
            elif w["type"] == "on_enrollment":
                t, exact = actual, False
            rolling = w["type"] == "relative_to_purchase" or (t is None and not sent)
            prev_t = actual or t
            day = m.get("day")
            if t is None and sent and day:
                t = datetime.fromisoformat(day + "T12:00").replace(tzinfo=SHOW_TZ)
            rows.append(dict(step=s, sends=sends, sent=sent, t=t, exact=exact, rolling=rolling,
                             in_window=rolling or (t is not None and t <= until)))
    out = {"until": plan["until"], "plan_read_at": plan.get("read_at"), "audiences": {}, "workflows": [], "notes": []}
    for r in rows:   # a planned step whose time passed with no sends: say so, don't guess
        if r["in_window"] and not r["sent"] and r["t"] and now > r["t"] + timedelta(hours=3 if r["exact"] else 6):
            notes.append(f"{r['step']['wf']} {r['step']['name']} was due {et_label(r['t'])} but no sends showed up")
    for (ch, text), n in sorted(UNMATCHED.items(), key=lambda x: -x[1]):
        if n >= 25:
            notes.append(f"a WC6 text with link {text} was sent {n:,} times but isn't in the plan" if ch == "sms"
                         else f"an email \"{text}\" was sent {n:,} times but isn't in the plan")
    report = []
    for aud, label in (("promote", "Promote"), ("post_ticket", "Ticket holders"), ("byb", "Bring Your Brother")):
        if not any(s["audience"] == aud for s in plan["steps"]):
            continue
        A = {}
        for ch in ("email", "sms"):
            rs = [r for r in rows if r["step"]["audience"] == aud and r["step"]["channel"] == ch and r["in_window"]]
            done = [r for r in rs if r["sent"]]
            last = max((r["t"] for r in rs if r["t"]), default=None)
            A[ch] = {"planned": len(rs), "sent": len(done), "left": len(rs) - len(done),
                     "rolling": sum(1 for r in rs if r["rolling"]), "last": last.astimezone(SHOW_TZ).date().isoformat() if last else None}
        up = sorted((r for r in rows if r["step"]["audience"] == aud and r["in_window"] and not r["sent"] and r["t"]
                     and now <= r["t"] + timedelta(hours=3 if r["exact"] else 6)), key=lambda r: r["t"])
        up += [r for r in rows if r["step"]["audience"] == aud and r["rolling"] and not r["sent"]]   # relative to purchase
        item = lambda r: {"at": r["t"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if r["t"] else None,
                          "label": et_label(r["t"]) if r["t"] else "rolling",
                          "approx": not r["exact"], "ch": r["step"]["channel"], "step": f"{r['step']['wf']} · {r['step']['name']}",
                          "text": r["step"]["text"]}
        A["next"] = item(up[0]) if up else None
        A["upcoming_emails"] = [item(r) for r in up if r["step"]["channel"] == "email"][:8]
        out["audiences"][aud] = A
        e, t = A["email"]["left"], A["sms"]["left"]
        nxt = (("about " if A["next"]["approx"] and A["next"]["at"] else "") + A["next"]["label"]) if A["next"] else "nothing planned"
        report.append(f"{label}: {e} email{'s' if e != 1 else ''} · {t} text{'s' if t != 1 else ''} — next: {nxt}")
    for wid in dict.fromkeys(s["workflow"] for s in plan["steps"]):
        rs = [r for r in rows if r["step"]["workflow"] == wid]
        inw = [r for r in rs if r["in_window"]]
        out["workflows"].append({"wf": rs[0]["step"]["wf"], "steps": len(rs), "planned": len(inw),
                                 "sent": sum(r["sent"] for r in inw), "left": sum(not r["sent"] for r in inw),
                                 "after_until": len(rs) - len(inw)})
    out["notes"] = notes
    return out, report, notes


class ShortRead(Exception):
    pass


def item_amount(i):
    """Line total for an order item (price can be a number or {amount})."""
    p = i.get("price")
    amt = p.get("amount") if isinstance(p, dict) else p
    if amt is None:
        amt = i.get("amount") or 0
    return float(amt or 0) * (i.get("qty") or 1)


# ---------------------------------------------------------------- message matching
# Audiences (labels in config.json / plan.json). byb = Bring Your Brother invites, sent to ticket holders (v1.7).
CAMPS = ("promote", "post_ticket", "byb")
CAMP_NAMES = {"promote": "Promote", "post_ticket": "Post-ticket", "byb": "Bring Your Brother"}
HOLDER_CAMPS = {"post_ticket", "byb"}          # right audience = ticket holders


def right_aud(lab, holder):
    return (lab in HOLDER_CAMPS) == bool(holder)


EMAIL_KEYS, SMS_KEYS, STEPS, STEP_KEY = {}, [], {}, {}   # STEP_KEY: GHL step id -> message key
SMS_CODES = collections.defaultdict(set)                 # tracked link code (wc-day7, wc-pm23) -> message keys
CODE_RE = re.compile(r"\bwc-(?:day|pm|byb)\d+\b", re.I)


def add_step(wf, s):
    key = ("e:" if wf["channel"] == "email" else "s:") + norm(s["text"])[:40]
    code = (CODE_RE.search(s.get("name") or "") or [None])[0]
    # Two different texts can start with the same 40 characters (Nov 23 SMS 20 vs the Oct 24 "Day 7" text).
    # A step from another workflow with its own link code then gets its own key, so the sends never merge.
    if wf["channel"] == "sms" and key in STEPS and code and all(not n.startswith(wf["name"].split(" - ")[0] + " ") for n in STEPS[key]["names"]):
        key = f"{key}#{code.lower()}"
    if wf["channel"] == "sms" and code:
        SMS_CODES[code.lower()].add(key)
    STEPS.setdefault(key, {"label": wf["label"], "channel": wf["channel"], "text": s["text"], "names": [], "steps": [],
                           "no_links": bool(wf.get("no_links"))})
    short = wf["name"].split(" - ")[0]
    if not any(n.startswith(short + " ") for n in STEPS[key]["names"]):
        STEPS[key]["names"].append(f"{short} {s['name']}")
    STEPS[key]["steps"].append((wf["id"], s["id"]))
    STEP_KEY[s["id"]] = key
    add_alias(wf["channel"], s["text"], key)


def add_alias(channel, text, key):
    if channel == "email":
        EMAIL_KEYS.setdefault(norm(text), key)
    elif (norm(text)[:40], key) not in SMS_KEYS:
        SMS_KEYS.append((norm(text)[:40], key))


for wf in CFG["workflows"]:
    for s in wf["steps"]:
        add_step(wf, s)

# The send plan (plan.json) was read once from GHL. Its steps are tracked too; a step whose wording changed in GHL
# keeps its message and is matched under both wordings. Runs never change plan.json.
try:
    PLAN = json.load(open(os.path.join(ROOT, "plan.json"), encoding="utf-8"))
except FileNotFoundError:
    PLAN = None
if PLAN:
    _wf_by_id = {w["id"]: w for w in CFG["workflows"]}
    for ps in PLAN["steps"]:
        wf = _wf_by_id.get(ps["workflow"])
        if not wf:
            continue
        if ps["step_id"] in STEP_KEY:
            key = STEP_KEY[ps["step_id"]]
            if norm(ps["text"])[:40] != norm(STEPS[key]["text"])[:40]:
                add_alias(wf["channel"], ps["text"], key)
                if wf["channel"] == "email":      # emails are counted by step, so show the subject GHL has now
                    STEPS[key]["text"] = ps["text"]
        else:
            add_step(wf, {"id": ps["step_id"], "name": ps["name"], "text": ps["text"]})
UNMATCHED = collections.Counter()   # campaign-looking sends that match no known step (possible new step)


def mid(key):
    return hashlib.sha1(key.encode()).hexdigest()[:8]


def matcher(channel, text):
    t = norm(text)
    if channel == "Email":
        return EMAIL_KEYS.get(t)
    m = CODE_RE.search(t)          # the text's own tracked link (go.wakeupwarrior.com/wc-pm23) decides first
    if m and len(SMS_CODES.get(m.group(0).lower(), ())) == 1:
        return next(iter(SMS_CODES[m.group(0).lower()]))
    for prefix, key in SMS_KEYS:
        if t.startswith(prefix) and "#" not in key:
            return key
    return None


def fetch_messages(api, channel, since):
    """On your Mac: private cache in data/raw/ so only recent messages are re-read. On GitHub: no cache."""
    path = os.path.join(RAW, f"cache_{channel.lower()}.json.gz")
    old = []
    if not ON_ACTIONS and os.path.exists(path):
        try:
            old = json.load(gzip.open(path, "rt"))
        except Exception:
            old = []
    frm = since
    if old:
        frm = max(since, (ts(max(r[2] for r in old)) - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%S.000Z"))
    log(f"{channel}: reading since {frm[:10]}" + (" (plus local cache)" if old else ""))
    for attempt in range(5):
        try:
            new = api.messages(channel, frm, matcher)
            break
        except ShortRead as e:
            log(f"  {e}; retrying")
            time.sleep(15 * (attempt + 1))
    else:
        raise SystemExit(f"{channel} export never read completely. Nothing written; the page keeps the last good numbers.")
    merged = {r[0]: r for r in old}
    merged.update({r[0]: r for r in new})
    rows = sorted(merged.values(), key=lambda r: r[2])
    if not ON_ACTIONS:
        os.makedirs(RAW, exist_ok=True)
        json.dump(rows, gzip.open(path, "wt"))
    return [r for r in rows if r[2] >= since]


def fetch_sms_by_day(api, first_day, last_day, known=None):
    """Quick mode: read texts one Pacific day at a time. GHL's export sometimes skips a page, so each day
    must return as many records as the total GHL reports, or it's read again (up to 5 tries); otherwise the run
    stops and nothing is published."""
    out, d = [], Date.fromisoformat(first_day)
    while d.isoformat() <= last_day:
        a, b = pt_midnight_utc(d.isoformat()), pt_midnight_utc((d + timedelta(days=1)).isoformat())
        rows = None
        for attempt in range(5):
            try:
                rows = api.messages("SMS", a, matcher, until=b)
                # GHL sometimes returns an empty export (total 0) for days that had texts. Read it again a few
                # times if it's a finished day, a day the last run already saw texts on, or today after 9am Pacific
                # during the campaign (texts go out at 8:30am PT or later). Nov 16's 7pm run failed on exactly this.
                late = d.isoformat() == last_day and datetime.now(TZ).hour >= 9 and CFG["campaign_start"] <= last_day <= CFG["event_end"]
                if not rows and (d.isoformat() < last_day or d.isoformat() in (known or ()) or late) and attempt < 4:
                    raise ShortRead("export came back empty")
                break
            except ShortRead as e:
                log(f"  SMS {d.isoformat()}: {e}; retrying")
                time.sleep(15 * (attempt + 1))
        if rows is None:
            raise SystemExit(f"Texts for {d.isoformat()} never read completely. Nothing written; the page keeps the last good numbers.")
        log(f"  SMS {d.isoformat()}: {len(rows):,} records kept")
        out += rows
        d += timedelta(days=1)
    return out


def et_day_time(iso):   # "Nov 16, 10:32am ET"
    t = ts(iso).astimezone(SHOW_TZ)
    return f"{t.strftime('%b')} {t.day}, {t.strftime('%-I:%M%p').lower()} ET"


def check_workflows(api):
    """Every run: list workflows (official API: id, name, status, version, createdAt, updatedAt) and compare with
    the plan. Returns plan_check for the page: a WC6 workflow not in config.json, or a planned workflow whose
    version / last-updated time is newer than when the plan was read. Never fails the run."""
    known = {w["id"] for w in CFG["workflows"]}
    rules = CFG["workflow_name_rules"]
    excluded = set(rules["excluded"])
    wfs = api.workflows()
    if not wfs:
        raise SystemExit(f"Stopped: GoHighLevel returned no workflows at all — the key may be wrong or GHL had a problem. {KEEP}")
    items = []
    for w in wfs:
        name = w.get("name", "")
        if w["id"] in known or w["id"] in excluded or not re.search(rules["wc6_any"], name, re.I):
            continue
        if re.search(r"^(TEST|BACKUP|Copy)\b", name, re.I):
            continue
        items.append({"kind": "new", "id": w["id"], "name": name, "status": w.get("status"),
                      "text": f"Found a new WC6 workflow not in the plan: {name}"})
        if re.search(rules["promote"], name, re.I):
            FLAGS.append(f"New Promote workflow not in config yet (needs step IDs): {name}")
        elif re.search(rules["post_ticket"], name, re.I):
            FLAGS.append(f"New Post-ticket workflow not in config yet (needs step IDs): {name}")
        elif rules.get("byb") and re.search(rules["byb"], name, re.I):
            FLAGS.append(f"New Bring Your Brother workflow not in config yet (needs step IDs): {name}")
        else:
            FLAGS.append(f"WC6 workflow that doesn't fit the naming rules, not counted: {name}")
    by_id = {w["id"]: w for w in wfs}
    for pw in (PLAN or {}).get("workflows", []):
        w = by_id.get(pw["id"])
        if not w:
            items.append({"kind": "missing", "id": pw["id"], "name": pw["name"],
                          "text": f"{pw['name']} is no longer in GoHighLevel (deleted or moved)"})
            continue
        base_v, base_u = pw.get("version"), pw.get("updated_at")
        newer_v = isinstance(w.get("version"), int) and isinstance(base_v, int) and w["version"] > base_v
        newer_u = bool(w.get("updatedAt") and base_u and ts(w["updatedAt"]) > ts(base_u))
        if newer_v or newer_u:
            items.append({"kind": "edited", "id": pw["id"], "name": w.get("name") or pw["name"],
                          "version": w.get("version"), "updated_at": w.get("updatedAt"),
                          "text": f"{w.get('name') or pw['name']} was edited on {et_day_time(w['updatedAt'])} after the plan was read"})
    read_utc = (PLAN or {}).get("read_at_utc")
    return {"stale": bool(items), "items": items, "read_at_utc": read_utc,
            "read_label": et_day_time(read_utc) if read_utc else None,
            "fields": sorted(set().union(*(set(w) for w in wfs)))}


# ---------------------------------------------------------------- main
def main():
    tok = token()
    if not tok:
        raise SystemExit(f"Stopped: no GoHighLevel key found (the GHL_TOKEN secret is missing or empty). {KEEP}")
    api = API(tok)
    now = datetime.now(timezone.utc)
    today = now.astimezone(TZ).date()
    yday = (today - timedelta(days=1)).isoformat()

    # Baseline: previous data.json (per-day totals only). Daily runs re-read the last few days on top of it.
    prev = None
    try:
        prev = json.load(open(os.path.join(ROOT, "data.json")))
        if prev.get("schema") != 2:
            prev = None
    except Exception:
        prev = None
    # Quick mode (GitHub runs): emails only since the last run; texts re-read for the last few days because
    # their delivery status changes after sending. Full mode (your Mac, or FULL=1): everything since campaign start.
    incremental = ON_ACTIONS and bool(prev and prev.get("email_watermark")) and not os.environ.get("FULL")
    cutoff = (today - timedelta(days=CFG["refresh_days"] - 1)).isoformat() if incremental else CFG["campaign_start"]
    sms_since = pt_midnight_utc((Date.fromisoformat(cutoff) - timedelta(days=1)).isoformat())   # +1 day for STOP replies
    email_since = prev["email_watermark"] if incremental else pt_midnight_utc(CFG["campaign_start"])
    log(f"Quick refresh: emails since the last run ({email_since[:16]}Z), texts from {cutoff}" if incremental
        else "Full pull from campaign start")
    # Backfill (v1.7): an email step added to the plan after it started sending (e.g. 1.05 Bring a Brother, added
    # Nov 25 after its Nov 24 send) has nothing in data.json yet. Quick mode then also reads emails from the day
    # before its first planned date, but keeps the older records for those new steps only (no double counting).
    new_email_keys, read_email_from = set(), email_since
    if incremental and PLAN:
        seen_keys = {m["key"] for m in prev.get("messages", [])}
        new_email_keys = {k for k, st in STEPS.items() if st["channel"] == "email" and k not in seen_keys}
        firsts = [ps["when"]["date"] for ps in PLAN["steps"] if STEP_KEY.get(ps["step_id"]) in new_email_keys
                  and ps["when"].get("type") == "date" and ps["when"].get("date")]
        if firsts:
            back = pt_midnight_utc((Date.fromisoformat(min(firsts)) - timedelta(days=1)).isoformat())
            if back < email_since:
                read_email_from = back
                log(f"Backfill: {len(new_email_keys)} email step(s) new to the plan; emails also read from {back[:10]} for those steps only")

    plan_check = check_workflows(api)
    res = {}
    since_by = {"Email": read_email_from, "SMS": sms_since}
    def _get(c):
        if c == "SMS" and incremental:
            first = (Date.fromisoformat(cutoff) - timedelta(days=1)).isoformat()
            known = {d for m in prev.get("messages", []) if m["ch"] == "sms" for d, v in m["days"].items() if v[0] + v[1] > 0}
            if (prev.get("today_so_far") or {}).get("texts"):
                known.add(prev["today_so_far"]["date"])
            res[c] = fetch_sms_by_day(api, first, today.isoformat(), known)
        else:
            res[c] = fetch_messages(api, c, since_by[c])
    # One export at a time: GHL returns empty or missing pages when two message exports run at once.
    for c in ("Email", "SMS"):
        _get(c)
    log("orders + comps…")
    orders, comps = api.orders(), api.comps()
    br_tagged = api.comps(BYB["tag"]) if BYB.get("tag") else set()   # cross-check only (v1.6)
    if not orders:
        raise SystemExit(f"Stopped: GoHighLevel returned no orders at all (there were {(prev or {}).get('sales', {}).get('tickets', 0)} paid before). {KEEP}")
    log("email step stats…")
    stats = {}
    for key, st in STEPS.items():
        if st["channel"] == "email":
            for wid, sid in st["steps"]:
                v = api.step_stats(wid, sid)
                if v is not None:
                    stats[sid] = v
    if set(res) != {"Email", "SMS"}:
        raise SystemExit("Message pull failed. Nothing written.")
    msgs = res
    if incremental:   # the export's start time can be inclusive: keep only emails after the last one already counted
        msgs["Email"] = [r for r in msgs["Email"] if r[2] > email_since or (r[5] in new_email_keys and r[3] == "outbound")]
    marks = [r[2] for r in msgs["Email"]]
    email_watermark = max(marks) if marks else (email_since if incremental else now.strftime("%Y-%m-%dT%H:%M:%S.000Z"))

    # ---- ticket holders, upsells (orders are always read in full: they're small)
    has = lambda o, prefix: any(n.startswith(prefix) for n, _ in o["items"])

    def tick_amt(o):   # ticket line items only; order totals also include Business Bible bumps
        return sum(a for n, a in o["items"] if n.startswith(RULE["ticket_product_name_prefix"]))

    # Refunded ticket = refund covers the ticket line. Refunded buyers drop out of ticket holders, sales, credit and
    # upsells, but stay ticket holders for messages sent before (they held a ticket then), so sent counts don't move.
    is_refunded = lambda o: o.get("refunded", 0) > 0 and o["refunded"] >= tick_amt(o) - 0.005
    team_tests = {t["order_id"] for t in RULE.get("team_test_orders", [])}   # team test buys (config.json): never counted
    first_buy, ticket_orders, ever_buy, refund_orders = {}, [], {}, []
    for o in orders:
        if o["paid"] and has(o, RULE["ticket_product_name_prefix"]) and o["amount"] >= RULE["min_paid_amount"]:
            if o["contact"] not in ever_buy or o["created"] < ever_buy[o["contact"]]["created"]:
                ever_buy[o["contact"]] = o
            if o["id"] in team_tests:
                continue
            if is_refunded(o):
                refund_orders.append(o)
                continue
            ticket_orders.append(o)
            if o["contact"] not in first_buy or o["created"] < first_buy[o["contact"]]["created"]:
                first_buy[o["contact"]] = o
    comps_only = comps - set(first_buy)
    holder_since = {c: o["created"] for c, o in ever_buy.items()}
    all_holders = set(first_buy) | comps_only     # paid + comps: the base for Warrior App / Business Bible upsells

    # Bring Your Brother (v1.6): a free ($0) ticket from the BYB funnel or with a BYB coupon. If GHL ever leaves out the
    # funnel and coupon on an order, a $0 ticket order on/after BYB "since" on a contact with the BYB tag counts too.
    def is_brother_order(o):
        if not BYB or not o["paid"] or not has(o, RULE["ticket_product_name_prefix"]) or (o["amount"] or 0) > 0.005:
            return False
        if o.get("src") == BYB["funnel_id"] or (o.get("coupon") and o["coupon"] in BYB["coupon_codes"]):
            return True
        return not o.get("src") and not o.get("coupon") and o["contact"] in br_tagged and pt_day(o["created"]) >= BYB["since"]

    br_ever, br_first, br_test = {}, {}, set()     # br_ever includes team tests (message audience only, like ever_buy)
    br_orders = [o for o in orders if is_brother_order(o)]
    for o in br_orders:
        c = o["contact"]
        if c not in br_ever or o["created"] < br_ever[c]:
            br_ever[c] = o["created"]
        if o["id"] in team_tests:
            br_test.add(c)
            continue
        if c not in br_first or o["created"] < br_first[c]["created"]:
            br_first[c] = o
    brothers = {c: o for c, o in br_first.items() if c not in first_buy and c not in comps}   # paid or comp wins
    br_test_only = br_test - set(br_first)

    def is_holder(contact, when):   # brothers hold a ticket for messages sent after their claim, same as buyers
        return (contact in comps_only or (contact in holder_since and holder_since[contact] <= when)
                or (contact in br_ever and br_ever[contact] <= when))

    # Refunds: counts and amounts only. The refund day is fixed the first time a refund is seen (order's last update).
    seen_before = ((prev or {}).get("refunds") or {}).get("seen") or {}
    ref_seen = {o["ref"]: seen_before.get(o["ref"]) or pt_day(o["updated"]) for o in refund_orders}
    ref_amt = {o["ref"]: min(o["refunded"], o["amount"]) for o in refund_orders}
    refunds = {"count": len(refund_orders), "amount": round(sum(ref_amt.values()), 2),
               "yesterday": sum(1 for r, d in ref_seen.items() if d == yday),
               "yesterday_amount": round(sum(ref_amt[r] for r, d in ref_seen.items() if d == yday), 2),
               "seen": ref_seen}

    days = collections.defaultdict(lambda: {"tk": 0, "tkr": 0.0, "pp": 0, "bb": 0, "bbr": 0.0, "br": 0, "bpp": 0, "cp": 0, "cpn": 0})
    for c, o in first_buy.items():
        d = days[pt_day(o["created"])]
        d["tk"] += 1; d["tkr"] += tick_amt(o)
    for c, o in brothers.items():
        days[pt_day(o["created"])]["br"] += 1

    full_refund = lambda o: (o.get("refunded", 0) > 0 and o["refunded"] >= (o["amount"] or 0) - 0.005) or o["id"] in team_tests

    # Power Plan: first sign-up per contact. Paid + comp ticket holders -> Upsells. Brothers (or a sign-up from the
    # BYB Warrior AI step) -> Bring Your Brother only (v1.6). Team test brothers are left out.
    # v1.8: the standalone Warrior App checkout page (a funnel step). An order is "from the checkout page" when its
    # step is checkout_page_step_id, on/after checkout_page_live_since. Ticket holders stay in the Warrior App total
    # (the page is a breakdown of it); buyers without a ticket are counted for the page row only (pp_none).
    PPC = UPS["power_plan"]
    cp_step, cp_since = PPC.get("checkout_page_step_id"), PPC.get("checkout_page_live_since") or "9999"
    from_cp = lambda o: bool(cp_step) and o.get("step") == cp_step and pt_day(o["created"]) >= cp_since
    pp_first, pp_non_holders, br_pp, pp_none, pp_orders = {}, set(), {}, {}, {}
    for o in orders:
        if o["paid"] and not full_refund(o) and has(o, PPC["name_prefix"]):
            c = o["contact"]
            if c not in pp_orders or o["created"] < pp_orders[c]["created"]:
                pp_orders[c] = o            # first Power Plan order per person (where they signed up)
            if c in all_holders:
                if c not in pp_first or o["created"] < pp_first[c]:
                    pp_first[c] = o["created"]
            elif BYB and c not in br_test_only and (c in brothers or (o.get("src") == BYB["funnel_id"] and o.get("step") == BYB["app_step_id"])):
                if c not in br_pp or o["created"] < br_pp[c]:
                    br_pp[c] = o["created"]
            else:
                pp_non_holders.add(c)
    cp_holders = {c: pp_orders[c]["created"] for c in pp_first if from_cp(pp_orders[c])}
    pp_none = {c: pp_orders[c]["created"] for c in pp_non_holders if from_cp(pp_orders[c])}
    cp_brothers = sum(1 for c in br_pp if from_cp(pp_orders[c]))   # stay in Bring Your Brother (logged only)
    for c, when in pp_first.items():
        days[pt_day(when)]["pp"] += 1
    for c, when in br_pp.items():
        days[pt_day(when)]["bpp"] += 1
    for c, when in cp_holders.items():
        days[pt_day(when)]["cp"] += 1
    for c, when in pp_none.items():
        days[pt_day(when)]["cpn"] += 1

    # Business Bible: every paid sale, whether added at ticket checkout (bump) or bought on its own
    bb = {"count": 0, "bump": 0, "standalone": 0, "revenue": 0.0}
    bb_people = set()
    for o in orders:
        if o["paid"] and not full_refund(o) and has(o, UPS["business_bible"]["name_prefix"]):
            amt = sum(a for n, a in o["items"] if n.startswith(UPS["business_bible"]["name_prefix"]))
            bb["count"] += 1; bb["revenue"] += amt
            bb_people.add(o["contact"])
            bb["bump" if has(o, RULE["ticket_product_name_prefix"]) else "standalone"] += 1
            d = days[pt_day(o["created"])]
            d["bb"] += 1; d["bbr"] += amt

    # ---- per-message, per-day counts (right audience only; wrong-audience sends counted separately)
    fresh = collections.defaultdict(lambda: collections.defaultdict(lambda: [0] * 7))   # key -> day -> counts
    #   email: [sent, wrong_audience, 0, 0, 0, 0]
    #   sms:   [sent, wrong_audience, delivered, not delivered (failed + undelivered), optouts, replies, Texas-blocked]
    sends_by_contact = collections.defaultdict(list)
    first_at = {}   # (key, day) -> earliest right-audience send time
    for ch in ("Email", "SMS"):
        for _id, contact, when, direction, status, key, stop in msgs[ch]:
            if direction != "outbound" or not key:
                continue
            lab = STEPS[key]["label"]
            holder = is_holder(contact, when)
            right = right_aud(lab, holder)
            day = pt_day(when)
            sends_by_contact[contact].append((when, key, ch, right))
            if ch == "SMS" and day < cutoff:
                continue
            c = fresh[key][day]
            if right and (key, day) not in first_at or (right and when < first_at[(key, day)]):
                first_at[(key, day)] = when
            if not right:
                c[1] += 1
                continue
            c[0] += 1
            if ch == "SMS":
                base_st = (status or "").split("|")[0]
                if base_st == "delivered":
                    c[2] += 1
                elif base_st in ("failed", "undelivered"):
                    c[3] += 1
                    if (status or "").endswith("|tx"):
                        c[6] += 1

    # SMS replies / STOP: inbound within 24h after the contact's latest campaign text; counted on that text's day
    for _id, contact, when, direction, status, key, stop in msgs["SMS"]:
        if direction != "inbound":
            continue
        prior = [(d, k) for d, k, ch, right in sends_by_contact.get(contact, [])
                 if ch == "SMS" and right and d <= when and ts(when) - ts(d) <= timedelta(hours=24)]
        if prior:
            d, k = max(prior)
            if pt_day(d) >= cutoff:
                fresh[k][pt_day(d)][4 if stop else 5] += 1

    # Purchase credit: each first ticket purchase goes to the last Promote email/text within the window before it
    credit = collections.defaultdict(lambda: collections.defaultdict(lambda: [0, 0.0]))   # key -> purchase day -> [n, $]
    for c, o in first_buy.items():
        bday = pt_day(o["created"])
        if bday < cutoff:
            continue
        bt = o["created"]
        if incremental:   # quick mode: read just this buyer's messages from the window before the purchase
            frm = (ts(bt) - WINDOW - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            sends = []
            for ch in ("Email", "SMS"):
                for _id, contact, when, direction, status, key, stop in api.messages(ch, frm, matcher, contact=c):
                    if direction == "outbound" and key and when < bt:
                        lab = STEPS[key]["label"]
                        holder = is_holder(c, when)
                        sends.append((when, key, ch, right_aud(lab, holder)))
        else:
            sends = sends_by_contact.get(c, [])
        cands = [(d, k) for d, k, ch, right in sends
                 if right and d < bt and ts(bt) - ts(d) <= WINDOW and STEPS[k]["label"] == "promote"]
        if cands:
            k = max(cands)[1]
            credit[k][bday][0] += 1; credit[k][bday][1] += tick_amt(o)

    # ---- merge with baseline (older days kept from the previous data.json)
    base_days, base_credit = {}, {}
    if incremental:
        for m in prev["messages"]:
            if m["ch"] == "email":   # emails: new sends are added on top of everything counted before
                base_days[m["key"]] = {d: list(v) for d, v in m["days"].items()}
            else:                    # texts: days from the cutoff are re-counted from scratch
                base_days[m["key"]] = {d: v for d, v in m["days"].items() if d < cutoff}
            base_credit[m["key"]] = {d: v for d, v in m.get("credit", {}).items() if d < cutoff}

    messages = []
    prev_msgs = {m["key"]: m for m in (prev or {}).get("messages", [])}
    for key, st in STEPS.items():
        dd = dict(base_days.get(key, {}))
        for d, v in fresh[key].items():
            if st["channel"] == "email" and d in dd:
                dd[d] = [a + b for a, b in zip(dd[d], v)]
            else:
                dd[d] = list(v)
        cr = dict(base_credit.get(key, {}))
        cr.update({d: [v[0], round(v[1], 2)] for d, v in credit[key].items()})
        dd = {d: dd[d] for d in sorted(dd)}
        sent = sum(v[0] for v in dd.values())
        wrong = sum(v[1] for v in dd.values())
        main_day = max(dd, key=lambda d: dd[d][0] + dd[d][1]) if dd else None
        m = {"id": mid(key), "key": key, "ch": st["channel"], "camp": st["label"], "text": st["text"], "steps": st["names"],
             "day": main_day, "sent": sent, "wrong_audience": wrong, "days": dd, "credit": cr,
             "tickets": sum(v[0] for v in cr.values()), "ticket_revenue": round(sum(v[1] for v in cr.values()), 2), "no_links": st["no_links"]}
        prev_m = prev_msgs.get(key, {})
        m["main_at"] = first_at.get((key, main_day)) or (prev_m.get("main_at") if prev_m.get("day") == main_day else None)
        if st["channel"] == "email":
            s = collections.Counter()
            for wid, sid in st["steps"]:
                s.update(stats.get(sid, {}))
                if sid not in stats:
                    FLAGS.append(f"Email step missing stats (re-read step IDs): {st['text'][:50]}")
            m.update(ghl_sent=s["sent"], delivered=s["delivered"], opened=s["opened"], clicked=s["clicked"],
                     unsub=s["unsubscribed"], bounced=s["permanentFail"], complaints=s["complained"])
            # GHL's own count is the source of truth for sends; the export can miss some (e.g. an older subject line)
            if s["sent"] - wrong > sent:
                if s["sent"] - wrong - sent > 0.05 * s["sent"]:
                    m["flag"] = "Check subject"
                    FLAGS.append(f"Email matched only {sent + wrong:,} of {s['sent']:,} GHL sends (subject may have changed): {st['text'][:50]}")
                m["sent"] = s["sent"] - wrong
            m["share_main"] = round((dd[main_day][0] / sent), 3) if main_day and sent else None
        else:
            m.update(delivered=sum(v[2] for v in dd.values()), failed=sum(v[3] for v in dd.values()),
                     blocked_tx=sum(v[6] if len(v) > 6 else 0 for v in dd.values()),
                     optouts=sum(v[4] for v in dd.values()), replies=sum(v[5] for v in dd.values()))
        messages.append(m)

    # ---- campaign totals: to date + any day range (same rules the page uses)
    def totals(camp, ch, frm=None, to=None):
        t = collections.Counter()
        for m in messages:
            if m["camp"] != camp or m["ch"] != ch:
                continue
            if frm is None:                       # campaign to date
                in_r = m["sent"]; whole = True
            else:
                in_r = sum(v[0] for d, v in m["days"].items() if frm <= d <= to)
                tot = sum(v[0] for v in m["days"].values())
                whole = bool(tot) and in_r / tot >= SR["email_whole_send_share"]
            if not in_r:
                continue
            t["sent"] += in_r
            if ch == "email":
                t["emails"] += 1
                if whole:   # GHL gives opens/clicks/unsubs/bounces per email, not per day
                    t["whole"] += 1
                    t["rated"] += in_r
                    for k in ("delivered", "opened", "clicked", "unsub", "bounced", "ghl_sent"):
                        t[k] += m[k]
            else:
                for d, v in m["days"].items():
                    if frm is None or frm <= d <= to:
                        t["delivered"] += v[2]; t["failed"] += v[3]; t["optouts"] += v[4]
                        t["blocked_tx"] += v[6] if len(v) > 6 else 0
        return t

    T = {c: {ch: totals(c, ch) for ch in ("email", "sms")} for c in CAMPS}
    Y = {c: {ch: totals(c, ch, yday, yday) for ch in ("email", "sms")} for c in CAMPS}

    # ---- headline numbers
    n_paid, n_comps, n_br = len(first_buy), len(comps_only), len(brothers)
    n_pc = n_paid + n_comps                                     # paid + comps: base for the Warrior App %
    n_holders = n_pc + n_br                                     # ticket holders = paid + comps + brothers (v1.6)
    revenue = sum(tick_amt(o) for o in ticket_orders)          # ticket line items only
    bb["people"] = len(bb_people)
    total_sales = revenue + bb["revenue"]
    credited_n = sum(m["tickets"] for m in messages)
    credited_rev = sum(m["ticket_revenue"] for m in messages)
    new_y = days[yday]["tk"]                                    # paid tickets yesterday
    br_y_live, br_app_y_live = days[yday]["br"], days[yday]["bpp"]
    event = Date.fromisoformat(CFG["event_start"])
    days_to_go = max((event - today).days, 0)
    pp_n = len(pp_first)
    pp_cfg = UPS["power_plan"]
    shown_at = now.astimezone(SHOW_TZ)
    as_of = f"{shown_at.strftime('%b')} {shown_at.day}, {shown_at.strftime('%-I:%M%p').lower()} ET"
    sales_line = f"{money(total_sales)} total sales ({money(revenue)} tickets + {money(bb['revenue'])} Business Bible)"
    pp_rate = 100 * pp_n / n_pc if n_pc else 0                  # of paid + comp ticket holders (brothers apart)
    bb_rate = 100 * bb["people"] / n_paid if n_paid else 0     # people, not sales

    # ---- yesterday + summary picks: set by the first run after midnight Pacific (the 7am ET run), kept by later runs.
    # Numbers in the summary and report are always filled from this run, so every number on the page agrees.
    frozen = prev.get("frozen") if prev else None
    keep = bool(frozen and frozen.get("yesterday") == yday and frozen.get("picks") and not os.environ.get("REBUILD_SUMMARY"))
    Yd = frozen["Y"] if keep else {c: {ch: dict(Y[c][ch]) for ch in Y[c]} for c in Y}
    for c in Y:   # a 7am snapshot from before an audience existed (byb, v1.7): fill it from this run
        if c not in Yd:
            Yd[c] = {ch: dict(Y[c][ch]) for ch in Y[c]}
    # Yesterday frozen by a 7am run that predates v1.5.4 has no Texas count: fill it in from the per-text reasons
    # for that day (never more than the frozen "not delivered"), so the Yesterday split always adds up.
    # Brothers yesterday: same 7am snapshot rule as the rest (an older snapshot without them is filled in once)
    byb_y = (frozen.get("byb") if keep else None) or {"claimed": br_y_live, "app": br_app_y_live,
                                                       "to_date": n_br, "to_date_app": len(br_pp)}
    br_y, br_app_y = byb_y["claimed"], byb_y["app"]
    # Checkout page yesterday (v1.8): same 7am snapshot rule (a snapshot from before v1.8 is filled in once)
    cp_y = (frozen.get("checkout_page") if keep else None) or {"holders": days[yday]["cp"], "no_ticket": days[yday]["cpn"]}
    new_total = new_y + br_y
    for c in Yd:
        ys = Yd[c].get("sms") or {}
        if ys and "blocked_tx" not in ys:
            ys["blocked_tx"] = min(Y[c]["sms"].get("blocked_tx", 0), ys.get("failed", 0))

    cp_n_h, cp_n_none = len(cp_holders), len(pp_none)
    cp_label = f"Warrior App checkout page (live since {short_day(cp_since)})" if cp_step else ""
    cp_y_n = cp_y["holders"] + cp_y["no_ticket"]
    cp_line = ("  " + cp_label + ": " + (f"{cp_n_h + cp_n_none} sign-up{'s' if cp_n_h + cp_n_none != 1 else ''} ({cp_y_n} yesterday)"
               + (f" · {cp_n_none} without a ticket" if cp_n_none else "") if cp_n_h + cp_n_none else "none yet"))

    wr = SR["win"]
    avg_click = {c: pct(T[c]["email"]["clicked"], T[c]["email"]["delivered"]) for c in T}
    msg_by_key = {m["key"]: m for m in messages}

    def pick_summary():
        rules = {}
        cands = []
        for m in messages:
            if m["ch"] != "email" or m["day"] != yday or m["sent"] < wr["min_sends"] or not m["delivered"] or m["no_links"]:
                continue
            if (m["share_main"] or 0) < SR["email_whole_send_share"]:
                continue
            cr = 100 * m["clicked"] / m["delivered"]
            a = avg_click[m["camp"]] or 0
            if a and cr >= wr["click_multiple"] * a:
                cands.append((cr / a, m["key"]))
        if cands:
            win = {"rule": 1, "key": max(cands)[1]}
            rules["win"] = f"Win: rule 1, a send from {short_day(yday)} clicked at {wr['click_multiple']}x or more its campaign average."
        elif pp_n or bb["count"]:
            win = {"rule": 2, "which": "pp" if pp_rate >= bb_rate else "bb"}
            rules["win"] = (f"Win: rule 2, the upsell with the highest take rate (Power Plan {pp_rate:.1f}% vs Business Bible "
                            f"{bb_rate:.1f}%). Rule 1 didn't apply: no send from {short_day(yday)} clicked at {wr['click_multiple']}x its campaign average.")
        else:
            best = max((m for m in messages if m["ch"] == "email" and m["sent"] >= wr["min_sends"] and m["delivered"]),
                       key=lambda m: m["opened"] / m["delivered"], default=None)
            win = {"rule": 3, "key": best["key"]} if best else {"rule": 0}
            rules["win"] = "Win: rule 3, best open rate among sends with 100+ recipients." if best else "Win: no rule applied."
        over = [x for x in watch_checks() if x["v"] > x["lim"]]
        if over:
            w = max(over, key=lambda x: x["v"] / x["lim"])
            watch = {"camp": w["camp"], "name": w["name"]}
            rules["watch"] = (f"Watch: {w['cname']} {w['name']} {w['v']:.1f}% is the furthest past its red line ({w['lim']:g}%). Also over: "
                              + (", ".join(f"{x['cname']} {x['name']} {x['v']:.1f}%" for x in over if x is not w) or "nothing else") + ".")
        else:
            watch = None
            rules["watch"] = "Watch: no metric is past its red line."
        return {"win": win, "watch": watch}, rules

    def watch_checks():
        out = []
        for c, cname in CAMP_NAMES.items():
            e, s_ = T[c]["email"], T[c]["sms"]
            if e["delivered"]:
                out.append(dict(camp=c, cname=cname, name="email unsubscribes", v=100 * e["unsub"] / e["delivered"], lim=TH["email_unsub_pct"], n=e["unsub"], what="emails unsubscribed", base=e["delivered"]))
            if e["ghl_sent"]:
                out.append(dict(camp=c, cname=cname, name="email bounces", v=100 * e["bounced"] / e["ghl_sent"], lim=TH["email_bounce_pct"], n=e["bounced"], what="emails bounced", base=e["ghl_sent"]))
            if s_["delivered"]:
                out.append(dict(camp=c, cname=cname, name="text opt-outs", v=100 * s_["optouts"] / s_["delivered"], lim=TH["sms_optout_pct"], n=s_["optouts"], what="delivered texts got a STOP reply", base=s_["delivered"]))
            if s_["sent"]:
                out.append(dict(camp=c, cname=cname, name="text failures", v=100 * s_["failed"] / s_["sent"], lim=TH["sms_failed_pct"], n=s_["failed"], what="texts not delivered", base=s_["sent"],
                                tx=s_.get("blocked_tx", 0)))
        return out

    if keep:
        picks = frozen["picks"]
        rules_used = {k: v + " (picked at the first run today)" for k, v in frozen["rules"].items()}
        if not frozen.get("at"):   # older data: work out the run time from its "Nov 11, 6:31am ET" label
            try:
                t = datetime.strptime(f"{frozen['as_of'][:-3]} {today.year}", "%b %d, %I:%M%p %Y").replace(tzinfo=SHOW_TZ)
                frozen["at"] = t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            except (KeyError, ValueError):
                pass
    else:
        picks, rules_used = pick_summary()
        # "at" = when the morning run set yesterday's report. Later runs keep it, so the page's
        # "Ready to send" status only ever follows the 7am ET run.
        frozen = {"yesterday": yday, "as_of": as_of, "at": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                  "Y": Yd, "picks": picks, "rules": rules_used}
    frozen.setdefault("byb", byb_y)
    frozen.setdefault("checkout_page", cp_y)

    hr = SR["headline"]
    prior = [(today - timedelta(days=i)).isoformat() for i in range(2, 2 + hr["compare_days"])]
    avg = sum(days[d]["tk"] for d in prior) / hr["compare_days"]
    tol = hr["in_line_tolerance_pct"] / 100
    word = ("above" if new_y > 0 else "in line") if avg == 0 else \
        "above" if new_y > avg * (1 + tol) else "below" if new_y < avg * (1 - tol) else "in line"
    tickets_word = f"{new_total} new ticket{'s' if new_total != 1 else ''} yesterday"
    split = f"{new_y} paid + {br_y} brother{'s' if br_y != 1 else ''}" if br_y else ""   # hidden at 0 brothers
    headline = {"big": tickets_word + (f" ({split})" if split else ""),
                "sub": f"{n_holders} ticket holders · {sales_line} · {days_to_go} days to go",
                "cmp": f"{'paid ' if split else ''}vs {hr['compare_days']}-day average of {avg:.1f}/day: {word}",
                "line": f"{tickets_word} ({split + '; ' if split else ''}{n_holders} total, {days_to_go} days to go)"}
    rules_used["headline"] = (f"Headline: {new_y} new paid tickets on {short_day(yday)} vs {avg:.1f}/day over the "
                              f"{hr['compare_days']} days before it ({word}; 'in line' = within {hr['in_line_tolerance_pct']}%).")

    wp = picks["win"]
    billing = short_day(pp_cfg["billing_start"])
    if wp["rule"] == 1 and wp["key"] in msg_by_key:
        m = msg_by_key[wp["key"]]
        cr = 100 * m["clicked"] / m["delivered"] if m["delivered"] else 0
        a = avg_click[m["camp"]] or 0
        mult = cr / a if a else 0
        win = {"big": f"{mult:.1f}x the usual click rate",
               "sub": f"\u201c{m['text']}\u201d got {cr:.1f}% clicks ({fmt(m['clicked'])} of {fmt(m['delivered'])} delivered) vs the {a:.1f}% campaign average.",
               "line": f"\u201c{m['text']}\u201d clicked at {cr:.1f}%, {mult:.1f}x the campaign average"}
    elif wp["rule"] == 2 and wp["which"] == "pp":
        win = {"big": f"{fraction_word(pp_rate)} of paid + comp ticket holders signed up for the app",
               "sub": f"{pp_n} of {n_pc} ({pp_rate:.1f}%) signed up for the Power Plan. It's free until {billing}, then ${pp_cfg['price_per_month']}/month: {money(pp_n * pp_cfg['price_per_month'])}/month if they all stay.",
               "line": f"{pp_n} of {n_pc} paid + comp ticket holders ({pp_rate:.1f}%) signed up for the Warrior App (free until {billing})"}
    elif wp["rule"] == 2:
        win = {"big": f"{fraction_word(bb_rate)} of paid buyers added the Business Bible",
               "sub": f"{bb['people']} of {n_paid} paid buyers ({bb_rate:.1f}%) · {bb['count']} sales · {money(bb['revenue'])}.",
               "line": f"{bb['people']} of {n_paid} paid buyers ({bb_rate:.1f}%) added the Business Bible"}
    elif wp["rule"] == 3 and wp["key"] in msg_by_key:
        m = msg_by_key[wp["key"]]
        o = 100 * m["opened"] / m["delivered"] if m["delivered"] else 0
        win = {"big": f"Best open rate: {o:.1f}%", "sub": f"\u201c{m['text']}\u201d · {fmt(m['opened'])} of {fmt(m['delivered'])} opened.",
               "line": f"best open rate {o:.1f}% on \u201c{m['text']}\u201d"}
    else:
        win = {"big": "No standout yet", "sub": "Nothing met a win rule today.", "line": "no standout yet"}

    wpk = picks["watch"]
    w = next((x for x in watch_checks() if wpk and x["camp"] == wpk["camp"] and x["name"] == wpk["name"]), None)
    if w:
        extra, cause, label = "", "", w["name"]
        if w["name"] == "text failures":
            label = "texts not delivered"
            ys = Yd[w["camp"]]["sms"]
            if ys.get("sent"):
                extra = f" Yesterday: {100 * ys['failed'] / ys['sent']:.1f}%."
            tx = w.get("tx", 0)
            if w["n"] and tx / w["n"] >= SAFE.get("main_cause_share", 0.5):   # one reason is most of them: name it
                cause = f"Main cause: {fmt(tx)} of {fmt(w['n'])} ({100 * tx / w['n']:.0f}%) blocked by GHL's Texas SMS safeguard."
            elif w["n"] and (w["n"] - tx) / w["n"] >= SAFE.get("main_cause_share", 0.5):
                cause = f"Main cause: carrier / other ({fmt(w['n'] - tx)} of {fmt(w['n'])})."
        watch = {"big": f"{w['cname']} {label}: {w['v']:.1f}%",
                 "sub": f"Above the {w['lim']:g}% limit: {fmt(w['n'])} of {fmt(w['base'])} {w['what']} to date.{extra}" + (f" {cause}" if cause else ""),
                 "line": f"{w['cname'].lower()} {label} {w['v']:.1f}% to date ({fmt(w['n'])} of {fmt(w['base'])} {w['what']}), above {w['lim']:g}%"
                         + (f". {cause}" if cause else "")}
    else:
        watch = {"big": "All clear", "sub": "Nothing needs attention today.", "line": "Nothing needs attention today."}

    # ---- report text: rebuilt every run (report.txt matches "Last updated"); yesterday lines stay from the 7am run
    def e_line(t, click=True):
        if not t.get("sent"):
            return "none sent"
        parts = [f"{fmt(t['sent'])} sent"]
        if t.get("rated"):
            parts.append(f"{pct(t['opened'], t['delivered'])}% open")
            if click:
                parts.append(f"{pct(t['clicked'], t['delivered'])}% click")
        return " · ".join(parts)

    def s_line(t):
        if not t.get("sent"):
            return "none sent"
        return f"{fmt(t['sent'])} sent · {pct(t['delivered'], t['sent'])}% delivered"

    left, left_lines, left_notes = compute_left(PLAN, messages, now) if PLAN else (None, [], [])
    for n in left_notes:
        FLAGS.append("Plan may be out of date — " + n)
    def byb_part(n, app, pct_=False):
        if not n and not app:
            return "none yet" if not n_br else "none"
        return (f"{n} claimed · {app} added the Warrior App"
                + (f" ({100 * app / n:.0f}%)" if pct_ and n else ""))
    byb_lines = (["BRING YOUR BROTHER (free friend tickets)",
                  f"Yesterday: {byb_part(br_y, br_app_y)}",
                  f"To date: {byb_part(n_br, len(br_pp), True)}", ""] if BYB else [])
    report = "\n".join([
        # first line = the 7am ET run that built this report; later runs keep it until the next 7am run
        f"WarriorCon 6 — report for {short_day(yday)} (updated {frozen['as_of']})",
        "",
        "SUMMARY",
        f"• {headline['line']}",
        f"• Win: {win['line']}",
        f"• Watch: {watch['line']}",
        "",
        *([f"LEFT TO SEND (until {short_day(left['until'])})", *left_lines, ""] if left else []),
        f"TICKET HOLDERS: {n_holders} ({n_paid} paid + {n_comps} comps{f' + {n_br} brothers' if n_br else ''}) · {new_total} new yesterday",
        (f"Refunds: {refunds['count']} ({money(refunds['amount'])}) to date · {refunds['yesterday']} yesterday" if refunds["count"] else "Refunds: 0 to date"),
        sales_line,
        f"{credited_n} of {n_paid} tickets were bought within {CFG['attribution_window_hours']} hrs of an email/text",
        "",
        *byb_lines,
        "PROMOTE (non-ticket holders)",
        f"Yesterday — Email: {e_line(Yd['promote']['email'])}",
        f"Yesterday — SMS: {s_line(Yd['promote']['sms'])}",
        f"To date — Email: {e_line(T['promote']['email'])}",
        f"To date — SMS: {s_line(T['promote']['sms'])}",
        "",
        "POST-TICKET SEDUCTION (ticket holders)",
        f"Yesterday — Email: {e_line(Yd['post_ticket']['email'], click=False)}",
        f"Yesterday — SMS: {s_line(Yd['post_ticket']['sms'])}",
        f"To date — Email: {e_line(T['post_ticket']['email'], click=False)}",
        f"To date — SMS: {s_line(T['post_ticket']['sms'])}",
        "",
        *(["BRING YOUR BROTHER INVITES (ticket holders)",
           f"Yesterday — Email: {e_line(Yd['byb']['email'], click=False)}",
           f"Yesterday — SMS: {s_line(Yd['byb']['sms'])}",
           f"To date — Email: {e_line(T['byb']['email'], click=False)}",
           f"To date — SMS: {s_line(T['byb']['sms'])}",
           ""] if T["byb"]["email"]["sent"] or T["byb"]["sms"]["sent"] else []),
        "UPSELLS",
        f"Warrior App (Power Plan): {pp_n} · {pp_rate:.1f}% of paid + comp ticket holders",
        cp_line,
        f"Business Bible: {bb['count']} sales · {money(bb['revenue'])} · bought by {bb['people']} of {n_paid} paid buyers ({bb_rate:.1f}%)",
        "(Texts have no open rate.)",
    ])

    # ---- daily series
    day_list = []
    d = Date.fromisoformat(CFG["campaign_start"])
    while d <= today:
        x = days.get(d.isoformat(), {"tk": 0, "tkr": 0, "pp": 0, "bb": 0, "bbr": 0, "br": 0, "bpp": 0, "cp": 0, "cpn": 0})
        day_list.append({"d": d.isoformat(), "tk": x["tk"], "tkr": round(x["tkr"], 2), "pp": x["pp"], "bb": x["bb"], "bbr": round(x["bbr"], 2),
                         "br": x["br"], "bpp": x["bpp"], "cp": x["cp"], "cpn": x["cpn"]})
        d += timedelta(days=1)

    # Fixed GHL links (from config.json; never created or changed by this script)
    GL = CFG.get("ghl_links", {})
    names = {w["id"]: w["name"].split(" - ")[0] + " " + ("Emails" if w["channel"] == "email" else "Texts") for w in CFG["workflows"]}
    ghl_links = {}
    for camp in CAMPS:
        g = GL.get(camp, {})
        wl = lambda ids: [{"label": names.get(i, "Workflow"), "url": f"{GL['base']}/automation/workflow/{i}"} for i in ids]
        ghl_links[camp] = {"email": wl(g.get("email_workflows", [])), "sms": wl(g.get("sms_workflows", [])),
                           "optout": [{"label": "Smart List", "url": g["sms_optout_smart_list"]}] if g.get("sms_optout_smart_list") else []}
    linked = {i for camp in CAMPS for k in ("email_workflows", "sms_workflows") for i in GL.get(camp, {}).get(k, [])}
    for w in CFG["workflows"]:
        if w["id"] not in linked:
            FLAGS.append(f"No GHL link set up yet for {w['name']} (add it to ghl_links in config.json by hand)")

    # Today so far (Pacific day), as of this run
    t_day = today.isoformat()
    today_so_far = {"date": t_day, "tickets": days[t_day]["tk"] + days[t_day]["br"], "brothers": days[t_day]["br"],
                    "emails": sum(m["days"].get(t_day, [0])[0] for m in messages if m["ch"] == "email"),
                    "texts": sum(m["days"].get(t_day, [0])[0] for m in messages if m["ch"] == "sms")}

    data = {
        "schema": 2,
        "email_watermark": email_watermark,
        "update_times_et": CFG["update_times_et"],
        "today_so_far": today_so_far,
        "ghl_links": ghl_links,
        "yesterday_totals": Yd,
        "generated_at": now.isoformat(timespec="minutes"), "as_of": as_of,
        "today": today.isoformat(), "yesterday": yday, "campaign_start": CFG["campaign_start"],
        "event_start": CFG["event_start"], "days_to_go": days_to_go,
        "attribution_window_hours": CFG["attribution_window_hours"],
        "thresholds": TH, "email_whole_send_share": SR["email_whole_send_share"],
        "holders": {"total": n_holders, "paid": n_paid, "comps": n_comps, "brothers": n_br,
                    "new_yesterday": new_total, "new_paid_yesterday": new_y, "new_brothers_yesterday": br_y},
        "byb": {"to_date": n_br, "app": len(br_pp), "yesterday": br_y, "app_yesterday": br_app_y,
                "first_claim": min((pt_day(o["created"]) for o in brothers.values()), default=None),
                "app_free_until": pp_cfg["billing_start"], "price_per_month": pp_cfg["price_per_month"]},
        "refunds": refunds,
        "sales": {"tickets": n_paid, "revenue": round(revenue, 2), "total": round(total_sales, 2),
                  "credited": credited_n, "credited_revenue": round(credited_rev, 2)},
        "upsells": {"power_plan": {"count": pp_n, "base": n_pc, "price_per_month": pp_cfg["price_per_month"], "billing_start": pp_cfg["billing_start"],
                                   "checkout_page": {"live_since": cp_since if cp_step else None, "url": PPC.get("checkout_page_url"),
                                                     "holders": cp_n_h, "no_ticket": cp_n_none, "total": cp_n_h + cp_n_none,
                                                     "yesterday_holders": cp_y["holders"], "yesterday_no_ticket": cp_y["no_ticket"]}},
                    "business_bible": {"count": bb["count"], "people": bb["people"], "bump": bb["bump"], "standalone": bb["standalone"],
                                       "revenue": round(bb["revenue"], 2)}},
        "todate": {c: {ch: dict(T[c][ch]) for ch in T[c]} for c in T},
        "summary": {"headline": headline, "win": win, "watch": watch},
        "report": report, "report_as_of": as_of, "left": left, "plan_check": plan_check,
        "frozen": frozen,
        "days": day_list,
        "messages": sorted(messages, key=lambda m: (m["day"] or "9", m["ch"])),
        "flags": sorted(set(FLAGS)),
    }
    summary = {"date": today.isoformat(), "as_of": as_of, "yesterday": yday, "ticket_holders": data["holders"],
               "summary": {k: v["line"] for k, v in data["summary"].items()},
               "promote": {"yesterday": Yd["promote"], "to_date": data["todate"]["promote"]},
               "post_ticket": {"yesterday": Yd["post_ticket"], "to_date": data["todate"]["post_ticket"]},
               "byb_invites": {"yesterday": Yd["byb"], "to_date": data["todate"]["byb"]},
               "upsells": data["upsells"], "bring_your_brother": data["byb"]}

    # Safety check against the last good data (see safety_check). On a stop the run fails (red X + GitHub email).
    stop, notes = safety_check(prev, data, Y, yday, morning=not keep)
    for n in notes:
        log("Note: " + n)
        if ON_ACTIONS:
            print("::notice title=Note::" + n, flush=True)
    if stop:
        if ON_ACTIONS:
            print("::error title=Safety check::" + stop, flush=True)
        raise SystemExit(stop)

    # write to temp files first, then swap in, so a failed run never leaves half-written data
    for name, content in (("data.json", json.dumps(data, indent=1, ensure_ascii=False)),
                          ("summary.json", json.dumps(summary, indent=1, ensure_ascii=False)),
                          ("report.txt", report + "\n")):
        tmp = os.path.join(ROOT, name + ".tmp")
        open(tmp, "w", encoding="utf-8").write(content)
        os.replace(tmp, os.path.join(ROOT, name))

    log(f"Wrote data.json, summary.json, report.txt. Ticket holders {n_holders}.")
    log(f"Refunds: {refunds['count']} customer ticket(s), {money(refunds['amount'])}, not counted ({refunds['yesterday']} yesterday). "
        f"Team test orders left out: {len(team_tests)}.")
    log("Which rule picked each summary line:")
    for k in ("headline", "win", "watch"):
        log("  " + rules_used[k])
    if pp_non_holders:
        log(f"Power Plan: {len(pp_non_holders)} sign-up(s) are not ticket holders and were left out of the Warrior App total "
            f"({len(pp_none)} of them came from the checkout page and show in its row).")
    if cp_step:   # counts only
        log(f"Warrior App checkout page (live since {cp_since}): {cp_n_h + cp_n_none} first sign-up(s) = {cp_n_h} ticket holder(s) "
            f"(inside the Warrior App total) + {cp_n_none} without a ticket (kept out of the total); {cp_brothers} brother(s) counted in "
            f"Bring Your Brother. Orders on the step: {sum(1 for o in orders if from_cp(o))} (incl. team tests/refunds/repeats).")
    if BYB:   # counts only; names stay in GHL
        tag_br = {c for c in br_tagged if c not in br_test}
        log(f"Bring Your Brother: {len(br_orders)} free ticket order(s) found (funnel {sum(o.get('src') == BYB['funnel_id'] for o in br_orders)}, "
            f"coupon {sum(o.get('coupon') in BYB['coupon_codes'] for o in br_orders)}); team tests left out: {len(br_test)} contact(s). "
            f"Brothers counted {n_br} ({len(br_first) - n_br} also paid/comp, counted there). Tag '{BYB['tag']}' (minus team tests): {len(tag_br)}. "
            f"Order method vs tag: {'agree' if tag_br == set(br_first) else f'{len(set(br_first) - tag_br)} order-only, {len(tag_br - set(br_first))} tag-only'}. "
            f"Warrior App: {len(br_pp)} brother sign-up(s), counted only in Bring Your Brother.")
    log(f"Business Bible: {bb['count']} paid ({bb['bump']} at ticket checkout, {bb['standalone']} on their own).")
    if left:
        log(f"What's left (plan read {left['plan_read_at']}, until {left['until']}):")
        for w in left["workflows"]:
            log(f"  {w['wf']}: {w['steps']} steps, {w['sent']} sent, {w['left']} left" + (f", {w['after_until']} planned after {left['until']}" if w["after_until"] else ""))
        for aud in left["audiences"]:
            n = left["audiences"][aud]["next"]
            log(f"  Next {aud}: " + (f"{n['label']} · {n['step']} · {n['text'][:60]}" if n else "nothing planned"))
        for n in left["notes"]:
            log("  Plan may be out of date — " + n)
            if ON_ACTIONS:
                print("::notice title=Plan may be out of date::" + n, flush=True)
    # Plan check (every run): a new WC6 workflow, or a planned one edited after the plan was read. Shown on the page
    # and here; the GitHub step "Plan check notice" emails PJ. Not part of Garrett's report. Never fails the run.
    log(f"Plan check: workflows API returns {', '.join(plan_check['fields'])}. Plan last read {plan_check['read_label']}.")
    if plan_check["stale"]:
        for it in plan_check["items"]:
            log("  ! Plan out of date — " + it["text"])
            if ON_ACTIONS:
                print("::warning title=Plan out of date::" + it["text"], flush=True)
    else:
        log("  Plan is up to date (no new WC6 workflows, none edited since the read).")
    for f in data["flags"]:
        log("FLAG:", f)


def fraction_word(p):
    for target, word in ((25, "A quarter"), (33.3, "A third"), (50, "Half"), (66.7, "Two-thirds"), (75, "Three-quarters")):
        if abs(p - target) <= 3:
            return word
    return f"{p:.0f}%"


if __name__ == "__main__":
    main()
