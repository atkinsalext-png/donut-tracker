#!/usr/bin/env python3
"""
DonutSMP price tracker - local server.

Run:   python server.py
Open:  http://localhost:8787

What it does
- Serves donut-tracker.html (keep it in the same folder as this file).
- Answers GET /api/prices?items=Elytra,Netherite Ingot,... with hourly per-item prices
  taken from the same feed as donut.auction's "Live Prices" page (https://api.donut.auction).
  That feed only covers a select list of items, and it is delayed by several hours.
- Needs no API key and no pip installs (Python 3.8+ standard library only).

donut.auction's API is unofficial and undocumented. If it changes, the only code that
needs updating is in the "UPSTREAM" section below. If an item comes back empty, open
http://localhost:8787/api/debug?item=Elytra to see what the server found.
"""
import json
import os
import re
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse
from urllib.request import Request, urlopen

BASE = os.environ.get("DONUT_API_BASE", "https://api.donut.auction")
PORT = int(os.environ.get("PORT", "8787"))
# Hosting services (like Render) set PORT themselves. When it is set we are online for everyone:
# listen on all addresses and switch off the /api/debug page. On your own computer neither applies.
PUBLIC = bool(os.environ.get("PORT"))
HOST = os.environ.get("HOST") or ("0.0.0.0" if PUBLIC else "127.0.0.1")
PRICE_TTL = 300       # seconds before an item's price is refreshed (the feed moves slowly)
HISTORY_TTL = 600     # seconds before an item's price history is refreshed
POINTS = 49           # hourly points per item (48 hours ago -> now), what the page expects
HERE = os.path.dirname(os.path.abspath(__file__))
PAGE = "donut-tracker.html"

REC_FILE = os.path.join(HERE, "history.json")
REC_EVERY = 600       # record at most one price per item every 10 minutes
REC_KEEP = 10 * 86400
try:
    with open(REC_FILE, encoding="utf-8") as f:
        recorded = json.load(f)
except Exception:
    recorded = {}     # item name -> [[unix time, price per item], ...]
cache = {}            # item name -> {"id", "cur", "cur_at", "hist", "hist_at"}
lock = threading.Lock()


# ---------- small helpers ----------
def norm(s):
    return re.sub(r"[^a-z0-9]+", "_", str(s).lower().replace("minecraft:", "")).strip("_")


def num(x):
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def as_list(data, keys=("items", "results", "data", "prices", "buckets", "history", "points", "dataPoints")):
    """Finds the list of records inside whatever wrapper the API uses."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in keys:
            if isinstance(data.get(k), list):
                return data[k]
        for v in data.values():
            if isinstance(v, dict):
                found = as_list(v, keys)
                if found:
                    return found
    return []


def find_number(obj, keys):
    """First numeric value under any of `keys`, looking into nested objects too."""
    if not isinstance(obj, dict):
        return None
    for k in keys:
        v = obj.get(k)
        n = num(v)
        if n is not None:
            return n
        if isinstance(v, dict):
            n = find_number(v, keys)
            if n is not None:
                return n
    for v in obj.values():
        if isinstance(v, dict):
            n = find_number(v, keys)
            if n is not None:
                return n
    return None


def parse_time(v):
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return v / 1000 if v > 1e12 else float(v)
    if isinstance(v, str):
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


# ---------- UPSTREAM (the only part that depends on donut.auction) ----------
CURRENT_KEYS = ("marketValue", "market_value", "value", "price", "unitPrice", "unit_price",
                "median", "avg", "average", "mean")
BUCKET_KEYS = ("price", "value", "avg", "average", "mean", "median", "close", "unitPrice",
               "unit_price", "avgPrice", "medianPrice")
TIME_KEYS = ("t", "time", "timestamp", "ts", "date", "bucket", "at", "start", "period")


def get_json(path):
    req = Request(BASE + path, headers={"User-Agent": "Mozilla/5.0 donut-tracker",
                                        "Accept": "application/json"})
    last = None
    for attempt in range(2):
        try:
            with urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            last = e
            time.sleep(1)
    raise last


def item_of(rec):
    """Each search result looks like {"item": {id, itemName, enchantments}, "price": {value, ...}}."""
    inner = rec.get("item")
    return inner if isinstance(inner, dict) else rec


def search_item(name):
    """Returns (search result, raw response). Prefers the plain, un-enchanted item."""
    raw = get_json("/v2/items/search?q=" + quote(name))
    results = [r for r in as_list(raw) if isinstance(r, dict)]
    want = norm(name)
    exact = [r for r in results
             if want in (norm(item_of(r).get("itemName", "")), norm(item_of(r).get("displayName", "")))]
    plain = [r for r in exact if not item_of(r).get("enchantments")]
    pick = (plain or exact or [None])[0]
    return pick, raw


def fetch_history(item_id):
    return get_json("/v2/auctions/items/%s/prices?period=7d" % quote(str(item_id)))


def resample(rows):
    """rows = [(unix time, value)] -> POINTS hourly values ending now (carries the last value forward)."""
    rows = sorted(rows, key=lambda r: r[0])
    now, out, j, last = time.time(), [], 0, rows[0][1]
    for i in range(POINTS):
        t = now - (POINTS - 1 - i) * 3600
        while j < len(rows) and rows[j][0] <= t:
            last = rows[j][1]
            j += 1
        out.append(last)
    return out


def to_hourly(raw):
    """Turns whatever bucket list the API returns into POINTS hourly values (per item)."""
    rows = []
    for b in as_list(raw):
        if isinstance(b, (int, float)) and not isinstance(b, bool):
            rows.append((None, float(b)))
        elif isinstance(b, (list, tuple)) and len(b) >= 2 and num(b[1]) is not None:
            rows.append((parse_time(b[0]), float(b[1])))
        elif isinstance(b, dict):
            val = find_number(b, BUCKET_KEYS)
            if val is None:
                continue
            t = next((parse_time(b[k]) for k in TIME_KEYS if k in b and parse_time(b[k]) is not None), None)
            rows.append((t, val))
    if not rows:
        return []
    if sum(1 for t, _ in rows if t is not None) >= len(rows) / 2:
        return resample([r for r in rows if r[0] is not None])
    vals = [v for _, v in rows][-POINTS:]
    return [vals[0]] * (POINTS - len(vals)) + vals


# ---------- per-item refresh + API ----------
# ---------- LIVE PRICES (what donut.auction's Live Prices page uses) ----------
FALLBACK_TO_SALES = False   # True = items missing from Live Prices use the old sales-based price instead.
                            # Careful: that price is often wrong for items that rarely sell (e.g. Elytra).
TICKER_TTL = 600
CANDLE_QS = "?interval=2h&period=30d"   # the same request the Live Prices page itself makes
CANDLE_SECS = 7200
tickers = {"at": 0, "map": {}, "raw": None, "items": []}


ROMAN = ["", "I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X"]
# The feed doesn't say how items stack or how to group them, so those two are decided here.
# If an item shows the wrong stack size or category, fix the rules below.
ONE_TOKENS = {"pickaxe", "sword", "axe", "shovel", "hoe", "helmet", "chestplate", "leggings", "boots",
              "elytra", "totem", "shulker", "trident", "mace", "bow", "crossbow", "shield", "bucket",
              "potion", "book"}                       # words that mean the item can't stack (stack of 1)
STACK_16 = {"ender_pearl", "snowball", "egg"}         # items that stack to 16
GEAR_TOKENS = {"pickaxe", "sword", "axe", "shovel", "hoe", "helmet", "chestplate", "leggings", "boots",
               "trident", "mace", "bow", "crossbow", "shield"}
VALUABLES = {"elytra", "totem_of_undying", "netherite_ingot", "enchanted_golden_apple", "enchanted_book",
             "shulker_box", "end_crystal", "respawn_anchor"}


def nice(s):
    words = [w for w in re.split(r"[_\s]+", str(s).replace("minecraft:", "")) if w]
    return " ".join(w.lower() if i and w.lower() in ("of", "the", "and") else w.capitalize() for i, w in enumerate(words))


def ench_text(ens):
    out = []
    for e in ens if isinstance(ens, list) else []:
        if isinstance(e, dict) and e.get("name"):
            lv = e.get("level")
            r = ROMAN[lv] if isinstance(lv, int) and 0 < lv < len(ROMAN) else (str(lv) if lv else "")
            out.append((nice(e["name"]) + " " + r).strip())
    return ", ".join(out)


def stack_of(name):
    n = norm(name)
    if n in STACK_16:
        return 16
    return 1 if set(n.split("_")) & ONE_TOKENS else 64


def category_of(name):
    n = norm(name)
    if n in VALUABLES or "shulker" in n.split("_"):
        return "Valuables"
    return "Gear" if set(n.split("_")) & GEAR_TOKENS else "Resources"


def ticker_ids():
    """label -> ticker id for every item on Live Prices (GET /v2/tickers/). Also builds the item list for the page."""
    now = time.time()
    if tickers["map"] and now - tickers["at"] < TICKER_TTL:
        return tickers["map"]
    raw = get_json("/v2/tickers/")
    recs = as_list(raw, ("tickers", "items", "results", "data"))
    if not recs and isinstance(raw, dict):
        recs = [dict(v, _key=k) for k, v in raw.items() if isinstance(v, dict)]
    entries = []
    for rec in recs:
        if not isinstance(rec, dict):
            continue
        inner = item_of(rec)
        tid = rec.get("itemId") or inner.get("itemId") or inner.get("id") or rec.get("id")
        base = None
        for k in ("itemName", "displayName", "name", "symbol", "_key"):
            base = inner.get(k) or rec.get(k)
            if base:
                break
        if tid and base:
            entries.append((str(tid), str(base), rec.get("enchantments") or inner.get("enchantments") or []))
    if not entries:
        raise ValueError("could not read the Live Prices list (open /api/debug?item=Elytra)")
    counts = {}
    for _, base, _ in entries:
        counts[norm(base)] = counts.get(norm(base), 0) + 1
    found, items = {}, []
    for tid, base, ens in entries:
        note = ench_text(ens)
        label = nice(base)
        if counts[norm(base)] > 1 and note:     # same item listed more than once: tell them apart by enchants
            label += " (" + note + ")"
        unique, n = label, 2
        while norm(unique) in found:
            unique = "%s #%d" % (label, n)
            n += 1
        found[norm(unique)] = tid
        items.append({"name": unique, "cat": category_of(base), "stack": stack_of(base), "note": note})
    order = {"Valuables": 0, "Gear": 1, "Resources": 2}
    items.sort(key=lambda i: (order.get(i["cat"], 9), i["name"]))
    tickers.update(at=now, map=found, raw=raw, items=items)
    return found


def fetch_candles(tid):
    return get_json("/v2/tickers/items/%s/candles%s" % (quote(str(tid)), CANDLE_QS))


def candles_to_hourly(raw):
    """Candles -> POINTS hourly prices ending now, using each candle's closing price."""
    rows = []
    for cd in as_list(raw, ("candles",)):
        if not isinstance(cd, dict):
            continue
        t, v = parse_time(cd.get("timestamp")), num(cd.get("close"))
        if t is not None and v is not None:
            rows.append((t + CANDLE_SECS, v))   # a candle closes at the end of its window
    return resample(rows) if rows else []


def refresh(name):
    now = time.time()
    with lock:
        c = cache.setdefault(name, {})
    if c.get("pts") and now - c.get("cur_at", 0) < PRICE_TTL:
        return c
    tid = ticker_ids().get(norm(name))
    if tid:
        pts = candles_to_hourly(fetch_candles(tid))
        if not pts:
            raise ValueError("Live Prices has no candles for this item")
        c["pts"] = [round(p, 2) for p in pts]
        c["cur_at"] = now
        return c
    if FALLBACK_TO_SALES:
        return refresh_from_sales(name, c, now)
    raise ValueError("not on donut.auction's Live Prices list")


def refresh_from_sales(name, c, now):
    """The old method: sales-based 'value' from /v2/items/search."""
    item, _ = search_item(name)
    if not item:
        raise ValueError("no matching item on donut.auction")
    item_id = item_of(item).get("id") or item_of(item).get("itemId")
    cur = find_number(item.get("price") if isinstance(item.get("price"), dict) else item, CURRENT_KEYS)
    if now - c.get("hist_at", 0) > HISTORY_TTL or "hist" not in c:
        try:
            c["hist"] = to_hourly(fetch_history(item_id)) if item_id else []
            c["hist_at"] = now
        except Exception as e:   # history is optional: keep the current price, retry history in a minute
            print("  [%s] price history unavailable (%s)" % (name, e))
            c.setdefault("hist", [])
            c["hist_at"] = now - HISTORY_TTL + 60
    if cur is not None:
        with lock:
            rec = recorded.setdefault(name, [])
            if not rec or now - rec[-1][0] >= REC_EVERY:
                rec.append([int(now), cur])
            del rec[:max(0, len(rec) - 2000)]
    pts = list(c["hist"])
    if not pts and len(recorded.get(name, [])) >= 2:   # upstream gave no history: use what we've recorded
        pts = resample([(t, v) for t, v in recorded[name]])
        c["own_history"] = True
    if cur is not None:
        pts = (pts[-(POINTS - 1):] if pts else [cur] * (POINTS - 1)) + [cur]
    if not pts:
        raise ValueError("found the item but could not read a price from the response")
    c["pts"] = [round(p, 2) for p in pts]
    c["cur_at"] = now
    return c


watch = set()       # item names the page has asked for
errors = {}          # item name -> last problem


def save_recorded():
    try:
        with lock:
            with open(REC_FILE, "w", encoding="utf-8") as f:
                json.dump(recorded, f)
    except OSError:
        pass


def background():
    """Keeps every watched item fresh, one at a time, so the page never waits on donut.auction."""
    while True:
        names = sorted(watch, key=lambda n: bool(cache.get(n, {}).get("pts")))   # unloaded items first
        did = False
        for n in names:
            c = cache.get(n, {})
            if c.get("pts") and time.time() - c.get("cur_at", 0) < PRICE_TTL:
                continue
            did = True
            try:
                refresh(n)
                errors.pop(n, None)
            except Exception as e:
                errors[n] = str(e)
                print("  [%s] %s" % (n, e))
            time.sleep(0.3)
        if did:
            save_recorded()
        time.sleep(1)


def prices_for(names):
    try:
        known = ticker_ids()
    except Exception:
        known = tickers["map"]
    names = [n for n in names if norm(n) in known][:100]   # only real Live Prices items, so visitors can't make up work
    watch.update(names)
    out = {n: {"pts": cache[n]["pts"]} for n in names if cache.get(n, {}).get("pts")}
    pending = [n for n in names if n not in out and n not in errors]
    return {"updated": int(time.time()), "items": out,
            "errors": {n: errors[n] for n in names if n in errors}, "pending": pending}


def debug_for(name):
    ids = ticker_ids()
    tid = ids.get(norm(name))
    info = {"looking_for": norm(name), "ticker_id": tid, "tickers_found": len(ids),
            "tickers_names": sorted(ids)[:80],
            "tickers_raw_preview": json.dumps(tickers["raw"])[:1500]}
    if tid:
        raw = fetch_candles(tid)
        rows = as_list(raw, ("candles",))
        pts = candles_to_hourly(raw)
        info.update(candle_rows=len(rows), last_candles=rows[-3:],
                    hourly_points=len(pts), latest_price=pts[-1] if pts else None)
    return info


# ---------- HTTP ----------
class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body, indent=2).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        try:
            if url.path in ("/", "/" + PAGE):
                with open(os.path.join(HERE, PAGE), "rb") as f:
                    return self._send(200, f.read(), "text/html")
            if url.path == "/api/prices":
                names = [n.strip() for n in (q.get("items", [""])[0]).split(",") if n.strip()]
                return self._send(200, prices_for(names))
            if url.path == "/api/items":
                ticker_ids()
                return self._send(200, {"items": tickers["items"]})
            if url.path == "/api/debug" and not PUBLIC:
                return self._send(200, debug_for(q.get("item", ["Elytra"])[0]))
            self._send(404, {"error": "not found"})
        except FileNotFoundError:
            self._send(500, {"error": PAGE + " must be in the same folder as server.py"})
        except Exception as e:
            self._send(502, {"error": str(e)})

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    print("Donut tracker running -> http://localhost:%d  (Ctrl+C to stop)" % PORT)
    threading.Thread(target=background, daemon=True).start()
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
