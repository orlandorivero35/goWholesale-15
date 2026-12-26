"""
GoWholesale Lowest-Ask Monitor — Pushover Edition (multi-price, hardened)
--------------------------------------------------------------------------
Monitors GoWholesale's new listings API and sends a Pushover push
notification when any item's lowest ask exactly matches one of
TARGET_PRICES (default $13, $14, $15).

Environment variables in Render:
  PUSHOVER_USER_KEY    - your Pushover User Key (required)
  PUSHOVER_API_TOKEN   - your Pushover Application API Token (required)
  TARGET_PRICES        - comma-separated prices to flag (default: 13,14,15)
  TARGET_PRICE         - old single-price setting, used only if TARGET_PRICES is not set
  CHECK_INTERVAL       - seconds between checks (default: 10, minimum 1)
  ALERT_ON_FIRST_RUN   - "0" (default) stays quiet about matching items already on
                         the page at startup, so restarts never re-send old alerts;
                         "1" alerts on them
  LOG_PRICES           - "1" logs every listing's price each check (for verifying)
  BACK_IN_STOCK_MINUTES - if a matching item disappears (sells out) for at least this
                         long and then shows up again, you get a "back in stock"
                         alert (default: 60). Shorter gaps are treated as the same
                         listing and never re-alert.
"""

import os
import sys
import time
import random
import signal
import logging
import json
import hashlib
import traceback
from collections import OrderedDict, deque

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger(__name__)


# ── Safe parsing helpers ──────────────────────────────────────────────────────
def to_money(value) -> float | None:
    """15, '15', '$15.00', '1,015.00' -> float. None if it can't be read."""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(str(value).replace("$", "").replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    if num != num or num < 0:  # NaN or negative
        return None
    return round(num, 2)


def parse_prices(raw: str) -> set[float]:
    prices = set()
    for part in raw.split(","):
        p = to_money(part)
        if p is not None:
            prices.add(p)
        elif part.strip():
            log.warning(f"Ignoring bad value {part!r} in TARGET_PRICES")
    return prices


def env_int(name: str, default: int, minimum: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        value = int(float(raw)) if raw else default
    except ValueError:
        log.warning(f"{name}={raw!r} isn't a number, using {default}")
        value = default
    return max(value, minimum)


def env_flag(name: str, default: str = "0") -> bool:
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "on")


# ── Config ────────────────────────────────────────────────────────────────────
PUSHOVER_USER  = os.environ.get("PUSHOVER_USER_KEY", "").strip()
PUSHOVER_TOKEN = os.environ.get("PUSHOVER_API_TOKEN", "").strip()

_prices_raw = os.environ.get("TARGET_PRICES") or os.environ.get("TARGET_PRICE") or "13,14,15"
TARGET_PRICES = parse_prices(_prices_raw)
if not TARGET_PRICES:
    log.warning("No valid target prices found, falling back to 13,14,15")
    TARGET_PRICES = {13.0, 14.0, 15.0}

CHECK_INTERVAL     = env_int("CHECK_INTERVAL", 10, 1)
ALERT_ON_FIRST_RUN = env_flag("ALERT_ON_FIRST_RUN", "0")
LOG_PRICES         = env_flag("LOG_PRICES")
BACK_IN_STOCK_GAP  = env_int("BACK_IN_STOCK_MINUTES", 60, 1) * 60

MAX_REMEMBERED       = 5000  # cap on remembered alerts so memory never grows forever
MAX_ALERTS_PER_CHECK = 5     # more than this at once = send one summary instead
MAX_SEND_ATTEMPTS    = 3     # give up on one alert after this many failed sends
HEALTH_WINDOW        = 300   # seconds: warn you after this long with no good check, or if half the checks in it fail
MAX_BACKOFF          = 300   # longest wait (seconds) while GoWholesale is failing

API_URL      = "https://gowholesale.com/api/catalog/product"
PUSHOVER_URL = "https://api.pushover.net/1/messages.json"
NEW_LISTINGS = "https://gowholesale.com/search?in-stock=0&sort=newestListings"

API_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json",
    "Origin": "https://gowholesale.com",
    "Referer": NEW_LISTINGS,
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
}

# GoWholesale's "Newest Listings" page groups every condition of an item
# (Brand New, Certified Refurbished, ...) into one card and shows the card's
# lowest in-stock price ("FROM $14"). The bot does the same in two quick steps:
#   1) the newest in-stock listings,
#   2) every in-stock condition of those same items,
# then prices each card at its cheapest condition.
IN_STOCK_FILTER = {
    "must": [
        {"nested": {"path": "offers", "query": {"bool": {"must": [
            {"terms": {"offers.facility_address.country.code": ["US", "CA"]}},
            {"range": {"offers.stock.qty": {"gte": 1}}},
        ]}}}},
        {"range": {"stock.qty": {"gte": 1}}},
    ],
    "must_not": [{"exists": {"field": "master_product_sku"}}],
}
LISTING_FIELDS = ["name", "sku", "stock", "created_at", "price", "msrp", "path",
                  "offers", "condition", "family"]

PAYLOAD = {  # step 1: newest listings
    "from": 0,
    "size": 48,
    "sort": [{"created_at": {"order": "desc"}}],
    "query": {"bool": {"filter": {"bool": IN_STOCK_FILTER}}},
    "_source": LISTING_FIELDS,
}


def siblings_payload(family_names: list[str]) -> dict:  # step 2
    return {
        "size": 500,
        "query": {"bool": {"filter": {"bool": {
            "must": IN_STOCK_FILTER["must"] + [{"terms": {"family.name": family_names}}],
            "must_not": IN_STOCK_FILTER["must_not"],
        }}}},
        "_source": LISTING_FIELDS,
    }


CONDITION_LABELS = {
    "New": "Brand New",
    "Refurbished": "Certified Refurbished",
    "NewDamagedBox": "New Damaged Box",
    "Used": "Used",
}


def condition_label(raw) -> str:
    raw = str(raw or "").strip()
    return CONDITION_LABELS.get(raw, raw)


# ── HTTP session with automatic retries ───────────────────────────────────────
def make_session() -> requests.Session:
    retry = Retry(
        total=2,
        backoff_factor=1,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET", "POST"],
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    s = requests.Session()
    adapter = HTTPAdapter(max_retries=retry)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


session = make_session()

# ── State ─────────────────────────────────────────────────────────────────────
# One record per product (name + price), whatever SKU it is listed under:
#   {"missing_since": None or the time it was first missing from a successful check}
# A product that stays listed never re-alerts. A product that is gone for at least
# BACK_IN_STOCK_GAP and then reappears gets a "back in stock" alert.
tracked: "OrderedDict[str, dict]" = OrderedDict()
send_attempts: dict[str, int] = {}
first_run = True
fail_streak = 0
running = True
recent_checks: deque = deque()     # (time, failed) for the last HEALTH_WINDOW seconds
last_good = time.time()
failing_since = None


def product_key(name: str, price: float) -> str:
    return f"{' '.join(name.lower().split())}|{price:.2f}"


def track(key: str) -> None:
    tracked[key] = {"missing_since": None}
    tracked.move_to_end(key)
    send_attempts.pop(key, None)
    while len(tracked) > MAX_REMEMBERED:
        tracked.popitem(last=False)


def country_amount(source: dict, field: str) -> float | None:
    """
    Extract a dollar amount from a country-keyed field.
    GoWholesale's API returns e.g. price={"US": 15} and msrp={"US": 29.99},
    sometimes with other countries like {"US": 119, "CA": 164.27}.
    Prefer the US value; fall back to the lowest of any country's value.
    """
    value = source.get(field)
    if value is None:
        return None
    if not isinstance(value, dict):
        return to_money(value)
    us = to_money(value.get("US"))
    if us is not None:
        return us
    candidates = [v for v in (to_money(x) for x in value.values()) if v is not None]
    return min(candidates) if candidates else None


COUNTRY_LABELS = {"US": "🇺🇸 USA", "CA": "🇨🇦 Canada"}


def parse_jsonish(value):
    """Some fields arrive as JSON text, others as real lists/dicts."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def item_locations(source: dict) -> list[dict]:
    """Where the item ships from, from each seller offer: country code, city, state."""
    offers = parse_jsonish(source.get("offers"))
    if not isinstance(offers, list):
        return []
    seen, out = set(), []
    for offer in offers:
        if not isinstance(offer, dict):
            continue
        fa = offer.get("facility_address")
        if not isinstance(fa, dict):
            continue
        country = fa.get("country") if isinstance(fa.get("country"), dict) else {}
        state = fa.get("state") if isinstance(fa.get("state"), dict) else {}
        code = str(country.get("code") or "").strip().upper()
        city = str(fa.get("city") or "").strip()
        st = str(state.get("code") or "").strip()
        key = (code, city, st)
        if code and key not in seen:
            seen.add(key)
            out.append({"country": code, "city": city, "state": st})
    return out


def country_text(locations: list[dict], price_obj) -> str:
    """'🇨🇦 Canada', '🇺🇸 USA', or both. Falls back to the price's countries."""
    codes = []
    for loc in locations:
        if loc["country"] not in codes:
            codes.append(loc["country"])
    if not codes and isinstance(price_obj, dict):
        # A Canadian listing carries both CA and US prices, so CA wins here
        codes = ["CA"] if "CA" in price_obj else [c for c in price_obj if c]
    return " & ".join(COUNTRY_LABELS.get(c, c) for c in codes) or "Unknown"


def item_url(source: dict) -> str:
    path = source.get("path")
    if isinstance(path, dict):
        for k in ("US", "CA"):
            if isinstance(path.get(k), str) and path[k].startswith("http"):
                return path[k]
        for v in path.values():
            if isinstance(v, str) and v.startswith("http"):
                return v
    if isinstance(path, str) and path.startswith("http"):
        return path
    return NEW_LISTINGS


def lowest_ask(source: dict) -> float | None:
    return country_amount(source, "price")


def is_target_price(price: float | None) -> bool:
    return price is not None and any(abs(price - t) < 0.005 for t in TARGET_PRICES)


# ── Pushover ──────────────────────────────────────────────────────────────────
def pushover(title: str, message: str, url: str | None = None,
             priority: int = 1, sound: str = "cashregister") -> bool:
    """Send a Pushover message. Returns True on success, never raises."""
    data = {
        "token": PUSHOVER_TOKEN,
        "user": PUSHOVER_USER,
        "title": title[:250],
        "message": message[:1000] or "(empty)",
        "priority": priority,
        "sound": sound,
    }
    if url:
        data["url"] = url[:512]
        data["url_title"] = "View on GoWholesale"
    try:
        resp = session.post(PUSHOVER_URL, data=data, timeout=(10, 15))
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code == 200 and body.get("status") == 1:
            return True
        log.error(f"Pushover rejected message ({resp.status_code}): {body or resp.text[:200]}")
    except Exception as e:
        log.error(f"Pushover send failed: {e}")
    return False


def send_notification(item: dict, back: bool = False) -> bool:
    price, msrp, qty = item["price"], item["msrp"], item["qty"]
    msg = f"{item['name']}\nLowest ask: ${price:.2f} USD"
    if item.get("cad_price") and "CA" in item.get("country_codes", []):
        msg += f" (CA${item['cad_price']:.2f})"
    if item.get("condition"):
        msg += f"\nCondition: {item['condition']}"
    msg += f"\nLocation: {item['country']}"
    places = [", ".join(x for x in (l["city"], l["state"]) if x) for l in item.get("locations", [])]
    places = [p for p in places if p]
    if places:
        msg += f" — {'; '.join(places[:3])}"
    if msrp:
        msg += f"\nMSRP: ${msrp:,.2f} ({price / msrp * 100:.0f}% of MSRP)"
    if qty not in (None, ""):
        msg += f"\nQty: {qty}"
    if item.get("other_options"):
        msg += f"\nOther options: {', '.join(item['other_options'][:3])}"
    if back:
        title = f"🔁 Back in stock at ${price:.2f} · {item['country']}"
    else:
        title = f"💲 ${price:.2f} Lowest Ask · {item['country']}"
    ok = pushover(title, msg, item["url"])
    if ok:
        log.info(f"Pushover sent{' (back in stock)' if back else ''}: {item['name']} @ ${price:.2f}")
    return ok


# ── GoWholesale fetch ─────────────────────────────────────────────────────────
def api_search(payload: dict) -> list[dict] | None:
    """One search against GoWholesale. Returns the product sources, or None on failure."""
    try:
        resp = session.post(API_URL, headers=API_HEADERS, json=payload, timeout=(10, 20))
    except requests.RequestException as e:
        log.warning(f"Network error: {e}")
        return None
    if resp.status_code != 200:
        log.warning(f"GoWholesale API returned status {resp.status_code}")
        return None
    try:
        data = resp.json()
    except ValueError:
        log.warning("GoWholesale returned something that isn't JSON (site down or blocking?)")
        return None
    hits = (data.get("hits") or {}).get("hits") if isinstance(data, dict) else None
    if not isinstance(hits, list):
        log.warning("GoWholesale response wasn't in the expected format")
        return None
    out = []
    for hit in hits:
        if not isinstance(hit, dict) or not isinstance(hit.get("_source"), dict):
            continue
        src = dict(hit["_source"])
        src.setdefault("sku", hit.get("_id"))
        out.append(src)
    return out


def family_name(source: dict) -> str:
    fam = parse_jsonish(source.get("family"))
    name = fam.get("name") if isinstance(fam, dict) else None
    return str(name or source.get("name") or "").strip()


def fetch_listings() -> list[dict] | None:
    """Returns one entry per card on the new-listings page, or None if this check failed."""
    newest = api_search(PAYLOAD)
    if newest is None:
        return None

    # Cards in newest-first order
    order: list[str] = []
    members: dict[str, dict[str, dict]] = {}
    for src in newest:
        fam = family_name(src)
        sku = str(src.get("sku") or "").strip()
        if not fam or not sku:
            continue
        if fam not in members:
            order.append(fam)
            members[fam] = {}
        members[fam][sku] = src

    # Other conditions of the same items (e.g. the $14 refurbished behind a new $17 listing).
    # If this lookup fails, carry on with what step 1 returned.
    if order:
        siblings = api_search(siblings_payload(order))
        if siblings is None:
            log.warning("Couldn't load other conditions this round; using newest listings only")
        else:
            for src in siblings:
                fam = family_name(src)
                sku = str(src.get("sku") or "").strip()
                if fam in members and sku:
                    members[fam].setdefault(sku, src)

    listings = []
    for fam in order:
        options = []
        for src in members[fam].values():
            p = lowest_ask(src)
            if p is not None:
                options.append((p, src))
        if not options:
            continue
        options.sort(key=lambda x: x[0])
        card_price, cheapest = options[0]
        stock = cheapest.get("stock")
        try:
            locations = item_locations(cheapest)
        except Exception:
            locations = []
        price_obj = cheapest.get("price")
        others = [f"{condition_label(src.get('condition'))} ${p:,.2f}" for p, src in options[1:]]
        listings.append({
            "sku": str(cheapest.get("sku")),
            "name": fam,
            "url": item_url(cheapest),
            "condition": condition_label(cheapest.get("condition")),
            "other_options": others,
            "locations": locations,
            "country": country_text(locations, price_obj),
            "country_codes": [l["country"] for l in locations] or (["CA"] if isinstance(price_obj, dict) and "CA" in price_obj else []),
            "cad_price": to_money(price_obj.get("CA")) if isinstance(price_obj, dict) else None,
            "qty": stock.get("qty", "") if isinstance(stock, dict) else "",
            "price": card_price,
            "msrp": country_amount(cheapest, "msrp"),
            "raw_price": price_obj,
        })
    return listings


# ── Health alert ──────────────────────────────────────────────────────────────
def note_health(error: str | None) -> None:
    """One Pushover alert when checks keep failing, one more when they recover."""
    global last_good, failing_since
    now = time.time()
    recent_checks.append((now, bool(error)))
    while now - recent_checks[0][0] > HEALTH_WINDOW:
        recent_checks.popleft()
    total, failed = len(recent_checks), sum(f for _, f in recent_checks)
    if not error:
        last_good = now
    if failing_since is None and error:
        if now - last_good >= HEALTH_WINDOW or (total >= 10 and failed * 2 >= total):
            failing_since = now
            pushover("⚠️ $15 bot is failing",
                     f"{failed} of the last {total} checks failed in 5 minutes.\nReason: {error}",
                     priority=0, sound="falling")
    elif failing_since is not None and not error and failed * 10 < total:
        mins = round((now - failing_since) / 60)
        failing_since = None
        pushover("✅ $15 bot is working again", f"It was failing for about {mins} minutes.",
                 priority=0, sound="magic")


# ── One check ─────────────────────────────────────────────────────────────────
def check_once() -> None:
    global first_run, fail_streak

    listings = fetch_listings()

    if listings is None:
        fail_streak += 1
        note_health("GoWholesale isn't answering properly (blocked, slowed down or offline)")
        return

    fail_streak = 0
    note_health(None)

    if LOG_PRICES:
        for item in listings:
            log.info(f"PRICE {item['price']} | {item['country']} | raw={item['raw_price']} | {item['name'][:60]}")

    if not listings:
        log.info("Got 0 listings this round")
        return

    seeding_quietly = first_run and not ALERT_ON_FIRST_RUN
    first_run = False
    now = time.time()

    # Matching products in this check, one per product (duplicates collapse)
    present: "OrderedDict[str, dict]" = OrderedDict()
    for item in listings:
        if is_target_price(item["price"]):
            present.setdefault(product_key(item["name"], item["price"]), item)

    # Anything we track that isn't listed right now: start its "gone" clock
    for key, rec in tracked.items():
        if key not in present and rec["missing_since"] is None:
            rec["missing_since"] = now

    to_send = []  # (key, item, is_back_in_stock)
    for key, item in present.items():
        rec = tracked.get(key)
        if rec is None:
            if seeding_quietly:
                track(key)
                log.info(f"Seeded (no alert): {item['name']} @ ${item['price']:.2f}")
            else:
                to_send.append((key, item, False))
        elif rec["missing_since"] is not None:
            gone_for = now - rec["missing_since"]
            if gone_for >= BACK_IN_STOCK_GAP:
                to_send.append((key, item, True))
            else:
                rec["missing_since"] = None  # brief blip, same listing: no alert
        # else: still listed since last alert -> never repeat

    if not to_send:
        return

    if len(to_send) > MAX_ALERTS_PER_CHECK:
        lines = [f"${i['price']:.2f} | {i['country']} | {'(back) ' if b else ''}{i['name'][:50]}" for _, i, b in to_send[:10]]
        if pushover(f"💲 {len(to_send)} price matches on GoWholesale", "\n".join(lines), NEW_LISTINGS):
            for key, _, _ in to_send:
                track(key)
            log.info(f"Sent summary alert for {len(to_send)} matches")
        return

    for key, item, back in to_send:
        if send_notification(item, back):
            track(key)
        else:
            tries = send_attempts.get(key, 0) + 1
            send_attempts[key] = tries
            if tries >= MAX_SEND_ATTEMPTS:
                log.error(f"Giving up on alert after {tries} tries: {item['name'][:80]}")
                track(key)


# ── Main loop ─────────────────────────────────────────────────────────────────
def handle_stop(signum, frame) -> None:
    global running
    log.info("Stop signal received, shutting down cleanly...")
    running = False


def main() -> None:
    if not PUSHOVER_USER or not PUSHOVER_TOKEN:
        log.error("PUSHOVER_USER_KEY and PUSHOVER_API_TOKEN must be set in Render's Environment tab.")
        sys.exit(1)

    signal.signal(signal.SIGTERM, handle_stop)
    signal.signal(signal.SIGINT, handle_stop)

    prices_text = ", ".join(f"${p:.2f}" for p in sorted(TARGET_PRICES))
    log.info("GoWholesale Lowest-Ask Monitor started (Pushover, hardened).")
    log.info(f"Target prices: {prices_text}")
    log.info(f"Checking every {CHECK_INTERVAL}s | Alert on first run: {ALERT_ON_FIRST_RUN}")

    while running:
        try:
            check_once()
        except Exception as e:
            log.error("Unexpected error (bot keeps running):\n" + traceback.format_exc())
            note_health(f"Bot error: {type(e).__name__}: {e}")

        if fail_streak:
            wait = min(CHECK_INTERVAL * (2 ** min(fail_streak, 6)), MAX_BACKOFF)
        else:
            wait = CHECK_INTERVAL
        wait += random.uniform(0.1, 0.3) * CHECK_INTERVAL

        end = time.time() + wait
        while running and time.time() < end:
            time.sleep(min(0.25, max(end - time.time(), 0)))

    log.info("Bot stopped.")


if __name__ == "__main__":
    main()
