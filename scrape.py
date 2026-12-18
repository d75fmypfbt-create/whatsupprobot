#!/usr/bin/env python3
"""whatsupp event robot.

Reads public event pages (no login), pulls out title / date / venue / price,
puts each venue on the map, merges duplicates across sites, and saves everything
to Supabase. Finished or vanished events are removed.

Env vars:
  SUPABASE_URL          https://xxxx.supabase.co
  SUPABASE_SECRET_KEY   sb_secret_...   (GitHub secret, never in the app)
  ANTHROPIC_API_KEY     optional: reads news articles and pages without structured data
  CONTACT_EMAIL         optional: shown to websites in the robot's User-Agent
  DRY_RUN=1             optional: don't write to Supabase, just print/log
"""
import datetime as dt
import hashlib
import json
import math
import os
import re
import sys
import time
import unicodedata
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib import robotparser
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

TZ = ZoneInfo("Europe/Bucharest")
TODAY = dt.datetime.now(TZ).date()
HORIZON_DAYS = 90                      # ignore events further away than this
CENTER = (44.4268, 26.1025)            # București
MAX_KM = 80                            # keep events within this distance (covers Ilfov, Ploiești)
DELAY = 1.5                            # seconds between requests to the same site
AI_MODEL = "claude-haiku-5-5"
AI_MAX_CALLS = 60                      # cost cap per run

HERE = os.path.dirname(os.path.abspath(__file__))
UA = "whatsupp-bot/1.0 (event map for Bucharest; " + (os.environ.get("CONTACT_EMAIL") or "no-contact") + ")"
S = requests.Session()
S.headers.update({"User-Agent": UA, "Accept-Language": "ro,en;q=0.8"})

LOG = []
def log(msg):
    print(msg, flush=True)
    LOG.append(msg)

# ---------------------------------------------------------------- polite fetching
_last_hit, _robots = {}, {}

def allowed(url):
    host = "{0.scheme}://{0.netloc}".format(urlsplit(url))
    if host not in _robots:
        rp = robotparser.RobotFileParser()
        try:
            r = S.get(host + "/robots.txt", timeout=15)
            rp.parse(r.text.splitlines() if r.status_code == 200 else [])
        except requests.RequestException:
            rp.parse([])
        _robots[host] = rp
    return _robots[host].can_fetch(UA, url)

def fetch(url):
    """Returns page HTML, or None if blocked by robots.txt / unreachable."""
    if not allowed(url):
        return "ROBOTS"
    host = urlsplit(url).netloc
    wait = DELAY - (time.time() - _last_hit.get(host, 0))
    if wait > 0:
        time.sleep(wait)
    for attempt in (1, 2):
        try:
            _last_hit[host] = time.time()
            r = S.get(url, timeout=25)
            if r.status_code == 200 and "html" in r.headers.get("content-type", "html"):
                return r.text
            if r.status_code in (403, 404, 410, 451):
                return None
        except requests.RequestException:
            pass
        time.sleep(3)
    return None

def clean_url(u):
    p = urlsplit(u)
    q = "&".join(x for x in p.query.split("&") if x and not x.startswith(("ica_", "utm_", "fbclid")))
    return urlunsplit((p.scheme, p.netloc, p.path, q, ""))

# ---------------------------------------------------------------- text helpers
def fold(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()

def tidy(s, n):
    s = re.sub(r"\s+", " ", (s or "")).strip()
    s = re.sub(r"^(bilete|tickets?)\s*[:\-–]?\s+", "", s, flags=re.I)
    return s if len(s) <= n else s[: n - 1].rstrip(" ,.-–") + "…"

def key_for(title, end_date):
    words = [w for w in fold(title).split() if w not in {"bilete", "concert", "live", "la", "in", "the", "si"}]
    base = " ".join(words)[:50] + "|" + str(end_date)
    return hashlib.sha1(base.encode()).hexdigest()[:20]

PARTY = re.compile(r"\b(party|petrecere|dj|club|techno|house|rave|revelion|nye|afterparty|disco|clubbing|night)\b", re.I)
FOOD = re.compile(r"\b(culinar|food|gastronom|degustare|tasting|vin|wine|bere|beer|brunch|street food|restaurant|cocktail)\w*", re.I)
FREE = re.compile(r"\b(gratuit|gratis|free|intrare libera)\b", re.I)

def classify(title, hint=None, venue=""):
    if hint:
        return hint
    t = title + " " + venue
    if PARTY.search(t):
        return "party"
    if FOOD.search(t):
        return "food"
    return "event"

DN = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
MN = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

def when_label(s, e, hhmm):
    if e == s:
        lab = f"{DN[s.weekday()]} {s.day} {MN[s.month-1]}"
    elif s < TODAY:
        lab = f"Until {e.day} {MN[e.month-1]}"
    elif s.month == e.month:
        lab = f"{s.day}–{e.day} {MN[e.month-1]}"
    else:
        lab = f"{s.day} {MN[s.month-1]}–{e.day} {MN[e.month-1]}"
    if hhmm and e == s:
        lab += ", " + hhmm
    return lab[:40]

def km(a, b):
    r = math.pi / 180
    x = math.sin((b[0] - a[0]) * r / 2) ** 2 + math.cos(a[0] * r) * math.cos(b[0] * r) * math.sin((b[1] - a[1]) * r / 2) ** 2
    return 12742 * math.asin(math.sqrt(x))

# ---------------------------------------------------------------- structured data (schema.org Event)
EVENT_TYPES = re.compile(r"Event$|^(Festival|Concert|TheaterEvent|MusicEvent|DanceEvent|ComedyEvent|FoodEvent|ExhibitionEvent|SocialEvent|ScreeningEvent|ChildrensEvent|SportsEvent)$")

def _walk(node):
    if isinstance(node, list):
        for x in node:
            yield from _walk(x)
    elif isinstance(node, dict):
        yield node
        for k in ("@graph", "itemListElement", "item", "subEvent", "event", "events"):
            if k in node:
                yield from _walk(node[k])

def _types(n):
    t = n.get("@type", "")
    return t if isinstance(t, list) else [t]

def jsonld_events(html):
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for tag in soup.find_all("script", type=re.compile("ld\\+json", re.I)):
        try:
            data = json.loads(tag.string or tag.get_text() or "")
        except ValueError:
            # some sites put several objects or trailing commas in one tag
            try:
                data = json.loads(re.sub(r",\s*([}\]])", r"\1", tag.get_text()))
            except ValueError:
                continue
        for n in _walk(data):
            if any(EVENT_TYPES.search(str(t)) for t in _types(n)) and n.get("startDate"):
                out.append(n)
    return out

def _txt(v):
    if isinstance(v, dict):
        return v.get("name") or v.get("streetAddress") or ""
    if isinstance(v, list):
        return _txt(v[0]) if v else ""
    return str(v or "")

def parse_dt(v):
    if not v:
        return None, None
    v = str(v).strip().replace("Z", "+00:00")
    try:
        d = dt.datetime.fromisoformat(v)
    except ValueError:
        m = re.match(r"(\d{4}-\d{2}-\d{2})", v)
        return (dt.date.fromisoformat(m.group(1)), None) if m else (None, None)
    if d.tzinfo:
        d = d.astimezone(TZ)
    has_time = "T" in v and not re.search(r"T00:00(:00)?", v)
    return d.date(), (d.strftime("%H:%M") if has_time else None)

def price_tag(n):
    offers = n.get("offers")
    offers = offers if isinstance(offers, list) else [offers] if offers else []
    prices = []
    for o in offers:
        if not isinstance(o, dict):
            continue
        for k in ("price", "lowPrice"):
            try:
                prices.append(float(str(o.get(k)).replace(",", ".")))
            except (TypeError, ValueError):
                pass
    if n.get("isAccessibleForFree") in (True, "true", "True"):
        return "Free"
    if prices:
        lo = min(prices)
        return "Free" if lo == 0 else f"From {lo:g} lei"
    return ""

def from_jsonld(n, url):
    loc = n.get("location") or {}
    if isinstance(loc, list):
        loc = loc[0] if loc else {}
    if isinstance(loc, str):
        loc = {"name": loc}
    addr = loc.get("address") or {}
    if isinstance(addr, str):
        addr = {"streetAddress": addr}
    geo = loc.get("geo") or {}
    s, hhmm = parse_dt(n.get("startDate"))
    e, etime = parse_dt(n.get("endDate"))
    # a party from 23:00 to 06:00 is one night, not two days
    if s and e == s + dt.timedelta(days=1) and (etime or "00:00") < "12:00":
        e = s
    lat = lng = None
    try:
        lat, lng = float(geo.get("latitude")), float(geo.get("longitude"))
    except (TypeError, ValueError, AttributeError):
        pass
    return {
        "title": _txt(n.get("name")),
        "venue": _txt(loc.get("name")) or _txt(addr.get("streetAddress")),
        "address": _txt(addr.get("streetAddress")),
        "town": _txt(addr.get("addressLocality")),
        "start": s, "end": e or s, "time": hhmm,
        "tag": price_tag(n), "lat": lat, "lng": lng,
        "url": clean_url(_txt(n.get("url")) if str(_txt(n.get("url"))).startswith("http") else url),
    }

# ---------------------------------------------------------------- AI reader (optional)
AI_CALLS = 0
def ai_events(html, url):
    global AI_CALLS
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key or AI_CALLS >= AI_MAX_CALLS:
        return []
    AI_CALLS += 1
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "nav", "footer", "header", "aside", "form"]):
        t.decompose()
    text = re.sub(r"\s+", " ", soup.get_text(" "))[:14000]
    prompt = (
        f"Today is {TODAY.isoformat()}. Below is the text of a web page ({url}). "
        "List every public event, party, fair, food event or free activity it announces that takes place in or near "
        "București, Romania, on or after today. Only include items with a clear date and a named place. "
        "Reply with JSON only: a list of objects with keys title (short, in the page's language), venue, address, "
        "town, start (YYYY-MM-DD), end (YYYY-MM-DD or null), time (HH:MM or null), price (short text like 'Free' or "
        "'From 50 lei' or ''), category (one of event, party, food). Reply [] if there are none.\n\nPAGE:\n" + text
    )
    try:
        r = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": AI_MODEL, "max_tokens": 4000, "messages": [{"role": "user", "content": prompt}]},
            timeout=90,
        )
        r.raise_for_status()
        raw = "".join(b.get("text", "") for b in r.json().get("content", []))
        raw = raw[raw.find("["): raw.rfind("]") + 1]
        items = json.loads(raw) if raw else []
    except Exception as ex:  # AI is best-effort; never stop the run for it
        log(f"  ai: failed on {url}: {ex}")
        return []
    out = []
    for it in items if isinstance(items, list) else []:
        try:
            s = dt.date.fromisoformat(str(it.get("start"))[:10])
        except ValueError:
            continue
        try:
            e = dt.date.fromisoformat(str(it.get("end"))[:10]) if it.get("end") else s
        except ValueError:
            e = s
        out.append({"title": it.get("title") or "", "venue": it.get("venue") or "", "address": it.get("address") or "",
                    "town": it.get("town") or "", "start": s, "end": max(e, s),
                    "time": it.get("time") if re.match(r"^\d{1,2}:\d{2}$", str(it.get("time") or "")) else None,
                    "tag": (it.get("price") or "")[:24], "lat": None, "lng": None, "url": url,
                    "type": it.get("category") if it.get("category") in ("event", "party", "food") else None})
    return out

# ---------------------------------------------------------------- venues → map position
class Venues:
    def __init__(self, db):
        self.db, self.cache, self.new = db, {}, {}
        self._last = 0
        if db:
            for row in db.get("venues", "select=name_key,lat,lng,town&limit=10000"):
                self.cache[row["name_key"]] = row

    def locate(self, ev):
        if ev.get("lat") is not None and ev.get("lng") is not None:
            return ev["lat"], ev["lng"], ev.get("town")
        nk = fold(ev["venue"])[:80]
        if not nk:
            return None
        if nk in self.cache:
            c = self.cache[nk]
            return (c["lat"], c["lng"], c.get("town")) if c.get("lat") is not None else None
        hit = None
        tries = [", ".join(x for x in (ev["venue"], ev.get("address"), ev.get("town") or "București") if x)]
        if ev.get("address"):
            tries.append(", ".join(x for x in (ev["address"], ev.get("town") or "București") if x))
        tries.append(ev["venue"] + ", București")
        for q in tries:
            hit = self._nominatim(q)
            if hit:
                break
        row = {"name_key": nk, "name": ev["venue"][:120], "lat": hit[0] if hit else None,
               "lng": hit[1] if hit else None, "town": hit[2] if hit else None}
        self.cache[nk] = self.new[nk] = row
        return hit

    def _nominatim(self, q):
        wait = 1.1 - (time.time() - self._last)        # Nominatim rule: max 1 request per second
        if wait > 0:
            time.sleep(wait)
        self._last = time.time()
        try:
            r = S.get("https://nominatim.openstreetmap.org/search",
                      params={"q": q, "format": "jsonv2", "limit": 1, "countrycodes": "ro", "addressdetails": 1},
                      timeout=20)
            j = r.json() if r.ok else []
        except (requests.RequestException, ValueError):
            return None
        if not j:
            return None
        a = j[0].get("address", {})
        town = a.get("city") or a.get("town") or a.get("village") or a.get("municipality")
        return float(j[0]["lat"]), float(j[0]["lon"]), town

# ---------------------------------------------------------------- Supabase
class DB:
    def __init__(self, url, key):
        self.base = url.rstrip("/") + "/rest/v1/"
        self.h = {"apikey": key, "Content-Type": "application/json"}

    def get(self, table, query):
        r = S.get(self.base + table + "?" + query, headers=self.h, timeout=30)
        r.raise_for_status()
        return r.json()

    def upsert(self, table, rows, on):
        for i in range(0, len(rows), 200):
            r = S.post(self.base + table + "?on_conflict=" + on, data=json.dumps(rows[i:i + 200], default=str),
                       headers={**self.h, "Prefer": "resolution=merge-duplicates,return=minimal"}, timeout=60)
            if not r.ok:
                raise RuntimeError(f"{table} upsert failed: {r.status_code} {r.text[:300]}")

    def delete(self, table, query):
        r = S.delete(self.base + table + "?" + query, headers={**self.h, "Prefer": "return=minimal"}, timeout=30)
        if not r.ok:
            raise RuntimeError(f"{table} delete failed: {r.status_code} {r.text[:300]}")

# ---------------------------------------------------------------- crawl
def expand(src):
    out = []
    for u in src["start"]:
        if "{p}" in u:
            out += [u.replace("{p}", str(p)) for p in range(1, src.get("pages", 1) + 1)]
        elif "{day}" in u:
            out += [u.replace("{day}", (TODAY + dt.timedelta(days=d)).isoformat()) for d in range(src.get("days", 1))]
        else:
            out.append(u)
    return out

def crawl(src):
    follow = re.compile(src["follow"])
    found, links, seen = [], [], set()
    blocked = 0
    for page in expand(src):
        html = fetch(page)
        if html == "ROBOTS":
            blocked += 1
            continue
        if not html:
            continue
        if not src.get("ai_only"):
            found += [from_jsonld(n, page) for n in jsonld_events(html)]
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.find_all("a", href=True):
            u = clean_url(urljoin(page, a["href"]))
            if follow.search(u) and u not in seen:
                seen.add(u)
                links.append(u)
    for u in links[: src.get("max_details", 50)]:
        html = fetch(u)
        if html == "ROBOTS":
            blocked += 1
            continue
        if not html:
            continue
        evs = [] if src.get("ai_only") else [from_jsonld(n, u) for n in jsonld_events(html)]
        if not evs:
            evs = ai_events(html, u)
        found += evs
    for e in found:
        e.setdefault("type", None)
    return found, len(links), blocked

def build_rows(raw, src_name, hint, venues):
    rows, skipped = {}, {"no date": 0, "past/far": 0, "no place": 0, "too far": 0}
    # the same show on several dates at the same venue → one pin with a date range
    series = {}
    for ev in raw:
        s0 = ev.get("start")
        if not s0:
            continue
        e0 = ev.get("end") or s0
        if e0 < TODAY:
            continue
        g = fold(tidy(ev.get("title"), 90))[:50] + "|" + fold(ev.get("venue"))[:40]
        if g in series:
            m = series[g]
            m["start"], m["end"] = min(m["start"], s0), max(m["end"], e0)
            if m["start"] != m["end"]:
                m["time"] = None
        else:
            series[g] = dict(ev, end=e0)
    skipped["past/far"] += sum(1 for ev in raw if ev.get("start") and (ev.get("end") or ev["start"]) < TODAY)
    skipped["no date"] += sum(1 for ev in raw if not ev.get("start"))
    raw = list(series.values())
    for ev in raw:
        title = tidy(ev.get("title"), 90)
        ev["venue"] = tidy(ev.get("venue"), 80)
        s, e = ev.get("start"), ev.get("end") or ev.get("start")
        if not s or len(title) < 3:
            skipped["no date"] += 1
            continue
        if e < TODAY or s > TODAY + dt.timedelta(days=HORIZON_DAYS):
            skipped["past/far"] += 1
            continue
        if len(ev["venue"]) < 2:
            skipped["no place"] += 1
            continue
        pos = venues.locate(ev)
        if not pos:
            skipped["no place"] += 1
            continue
        lat, lng, town = pos
        if km(CENTER, (lat, lng)) > MAX_KM or not (43.5 <= lat <= 48.5 and 20 <= lng <= 30):
            skipped["too far"] += 1
            continue
        k = key_for(title, e)
        tag = ev.get("tag") or ""
        if not tag and FREE.search(title):
            tag = "Free"
        if not tag and ev.get("time") and s == e:
            tag = ev["time"]
        row = {
            "type": ev.get("type") or classify(title, hint, ev["venue"]),
            "title": title, "place": ev["venue"], "tag": tag[:24],
            "when_label": when_label(s, e, ev.get("time")),
            "start_date": s.isoformat(), "end_date": e.isoformat(),
            "lat": round(lat, 6), "lng": round(lng, 6),
            "town": (town or ev.get("town") or "București")[:40],
            "url": ev["url"] if str(ev.get("url", "")).startswith(("http://", "https://")) else None,
            "source": src_name, "source_key": k, "last_seen": TODAY.isoformat(),
        }
        rows[k] = row
    return list(rows.values()), skipped

def main():
    cfg = json.load(open(os.path.join(HERE, "sources.json"), encoding="utf-8"))
    dry = os.environ.get("DRY_RUN") == "1"
    url, key = os.environ.get("SUPABASE_URL", ""), os.environ.get("SUPABASE_SECRET_KEY", "")
    if not dry and not (url.startswith("https://") and key):
        sys.exit("Set SUPABASE_URL and SUPABASE_SECRET_KEY (or DRY_RUN=1).")
    db = None if dry else DB(url, key)
    venues = Venues(db)
    log(f"# whatsupp robot run {dt.datetime.now(TZ):%Y-%m-%d %H:%M} ({'dry run' if dry else 'live'})")
    log(f"AI reader: {'on' if os.environ.get('ANTHROPIC_API_KEY') else 'off (no ANTHROPIC_API_KEY)'}\n")
    all_rows = {}
    for src in cfg["sources"]:
        if not src.get("enabled", True):
            continue
        if src.get("ai_only") and not os.environ.get("ANTHROPIC_API_KEY"):
            log(f"- **{src['name']}**: skipped (needs the AI reader)")
            continue
        t0 = time.time()
        try:
            raw, nlinks, blocked = crawl(src)
            rows, skipped = build_rows(raw, src["name"], src.get("type_hint"), venues)
        except Exception as ex:
            log(f"- **{src['name']}**: ERROR {ex}")
            continue
        new = 0
        for r in rows:
            if r["source_key"] not in all_rows:
                new += 1
                all_rows[r["source_key"]] = r
        sk = ", ".join(f"{v} {k}" for k, v in skipped.items() if v)
        log(f"- **{src['name']}**: {len(raw)} found on {nlinks} event pages → {len(rows)} usable, {new} new after "
            f"merging duplicates" + (f"; skipped {sk}" if sk else "") + (f"; {blocked} pages blocked by robots.txt" if blocked else "")
            + f" ({time.time()-t0:.0f}s)")
    rows = list(all_rows.values())
    log(f"\n**Total: {len(rows)} live events.** New venues looked up: {len(venues.new)} "
        f"({sum(1 for v in venues.new.values() if v['lat'] is None)} not found). AI calls: {AI_CALLS}.")
    if dry:
        json.dump(rows, open(os.path.join(HERE, "dry-run.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1, default=str)
    else:
        if venues.new:
            db.upsert("venues", list(venues.new.values()), "name_key")
        if rows:
            db.upsert("listings", rows, "source_key")
        # remove robot events that are over, or that no site has listed for a week (cancelled)
        db.delete("listings", f"source=not.is.null&end_date=lt.{(TODAY - dt.timedelta(days=1)).isoformat()}")
        db.delete("listings", f"source=not.is.null&last_seen=lt.{(TODAY - dt.timedelta(days=7)).isoformat()}")
        log("Saved to Supabase.")
    with open(os.path.join(HERE, "last-run.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(LOG) + "\n")
    if not rows and not dry:
        sys.exit("No events found at all — check last-run.md.")

if __name__ == "__main__":
    main()
