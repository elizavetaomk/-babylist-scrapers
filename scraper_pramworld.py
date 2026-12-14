from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
import html
import re
import time
import os
import requests
import psycopg2
import psycopg2.extras

# Shared with retag_bundles.py (same repo, same "is this listing actually
# two products sold together" question) — importing keeps the two checks
# from drifting apart instead of maintaining the pattern twice.
from retag_bundles import BUNDLE_NAME_RE

STORE_URL = "https://www.pramworld.co.uk"

DB_URL = os.environ.get("DB_URL", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"}

SOURCE_STORE = "Winstanleys Pramworld"

# Pramworld is BigCommerce, not Shopify — there's no public products.json.
# It carries ~7,500 products across every baby category (clothing, toys,
# monitors...); rather than crawl the whole site we target the specific
# category listing pages that matter for BabyList (pushchairs, car seats,
# carriers, travel cots, high chairs) and paginate each one. Category
# listing pages render product cards as plain HTML (no JSON-LD per
# product), so cards are parsed with regex straight off the page — see
# parse_card().
# Pramworld's own site already splits plain pushchairs into real form-factor
# categories (three-wheeled, jogging, cabin-approved travel strollers, twin/
# triple, birth-from prams) — ground truth from the store, not a guess from
# the product name the way it'd have to be for every other scraper (checked
# 2026-10-08: only ~19% of other stores' plain-pushchair names even mention
# a type word). The specific paths are listed before the generic catch-all
# so a product the store lists under both gets the specific subcategory —
# fetch_category()'s seen_ids dedup keeps whichever path it hits first.
CATEGORY_PATHS = [
    ("/prams-and-pushchairs/three-wheeled-pushchairs/",    "Pushchairs", "Three-Wheeled"),
    ("/prams-and-pushchairs/baby-prams-from-birth/",       "Pushchairs", "Prams"),
    # Subcategory here is the pushchair's actual form factor, same as every
    # other path — "cabin-approved" used to double as a subcategory value
    # of its own, but it's an orthogonal feature (a cabin-approved
    # pushchair is still a single pushchair), not a distinct type the way
    # three-wheeled/jogging/twin are. Flagged via is_cabin_approved in
    # process_card() below, using this URL as ground truth from the store
    # itself rather than a text guess.
    ("/prams-and-pushchairs/cabin-approved-pushchairs/",   "Pushchairs", "Single Pushchairs"),
    ("/prams-and-pushchairs/jogging-strollers/",           "Pushchairs", "Jogging Strollers"),
    ("/prams-and-pushchairs/twin-triple-pushchairs/",      "Pushchairs", "Double Pushchairs"),
    ("/prams-and-pushchairs/pushchairs/",                  "Pushchairs", "Single Pushchairs"),
    ("/prams-and-pushchairs/carrycots/",                   "Pushchairs", "Carrycots"),
    # "/prams-and-pushchairs/accessories/" deliberately excluded — cheap
    # add-ons (raincovers, cup holders, buggyboards, footmuffs mixed in
    # together), nobody price-compares them, and it was 796 products alone.
    ("/car-seats/birth-4-years/",                          "Car Seats", None),
    ("/car-seats/9-months-11-years/",                      "Car Seats", None),
    ("/car-seats/infant-carriers-birth-12-months/",        "Car Seats", None),
    ("/car-seats/rear-facing-car-seats/",                  "Car Seats", None),
    ("/car-seats/rotating-swivel-car-seats/",               "Car Seats", None),
    ("/car-seats/swedish-plus-tested-car-seats/",          "Car Seats", None),
    ("/car-seats/adac-car-seat-winners/",                  "Car Seats", None),
    ("/car-seats/4-11-years-booster-seats/",                "Car Seats", "Booster Seats"),
    # Unlike the pushchair accessories path above, this one isn't pure
    # clutter — it also carries the only Pramworld listing for ISOFIX/
    # rotating bases (people buy these standalone and do price-compare
    # them). process_card() splits it: base-named items keep this
    # placeholder subcategory (overwritten to "Base"), everything else
    # (raincovers, cup holders, bags, mirrors — found 2026-10-07/08, 141
    # of 180) is dropped rather than scraped and hidden, same call as the
    # pushchair path above just name-filtered instead of path-excluded.
    ("/car-seats/accessories/",                             "Car Seats", "Accessories"),
    ("/carriers-harnesses-and-lugagge/backpack-carriers/", "Baby Carriers", None),
    ("/carriers-harnesses-and-lugagge/front-carriers/",    "Baby Carriers", None),
    ("/carriers-harnesses-and-lugagge/wraps/",              "Baby Carriers", None),
    ("/home-safety-and-feeding/travel-cots-and-playpens/", "Travel Cots", None),
    ("/home-safety-and-feeding/highchairs/",                "High Chairs", None),
]

MARKETING_PHRASES = [
    "shop now", "buy now", "order now", "available at", "visit our", "visit us",
    "discover our", "explore our", "find out more", "click here", "learn more at",
    "add to cart", "add to bag", "complete your purchase", "free delivery", "free shipping",
    "pramworld.co.uk", "pramworld",
]


def is_marketing_copy(text):
    if not text or len(text.strip()) < 30:
        return True
    return any(phrase in text.lower() for phrase in MARKETING_PHRASES)


def generate_description(name, raw_description, category):
    import anthropic
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    prompt = (
        f"You are writing product descriptions for a UK baby product comparison website.\n\n"
        f"Product: {name}\n"
        f"Category: {category}\n"
        f"Original text from the retailer: {raw_description}\n\n"
        f"Write a factual, neutral product description (2-3 sentences) that:\n"
        f"- Describes what the product is and its key features\n"
        f"- Does NOT mention the store, buying, shopping, or prices\n"
        f"- Is useful for a parent comparing products\n"
        f"- Is written in British English\n\n"
        f"Return ONLY the description text, nothing else."
    )
    message = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=300,
        messages=[{"role": "user", "content": prompt}],
    )
    return message.content[0].text.strip()


def fetch_existing_descriptions():
    """Pramworld's card scrape never has a real description of its own
    (process_card always sets ""), so every product would otherwise look
    like it "needs generating" every single night — found 2026-10-06,
    this was silently re-spending Claude calls on products that already
    have a perfectly good description sitting in the DB (either AI-written
    before, or backfilled for free from a matched listing at another store
    by backfill_descriptions.py). Checked here first so those are reused
    instead of regenerated."""
    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()
    cur.execute("SELECT external_id, description FROM products WHERE source_store = %s", (SOURCE_STORE,))
    existing = dict(cur.fetchall())
    cur.close()
    conn.close()
    return existing


def enrich_descriptions(products):
    if not ANTHROPIC_API_KEY:
        print("ANTHROPIC_API_KEY не задан — пропускаем генерацию описаний.")
        return products

    existing = fetch_existing_descriptions()
    needs_gen = []
    reused = 0
    for p in products:
        if not is_marketing_copy(p.get("description", "")):
            continue
        old = existing.get(p["external_id"])
        if old and not is_marketing_copy(old):
            p["description"] = old
            reused += 1
            continue
        needs_gen.append(p)
    if reused:
        print(f"Переиспользовано {reused} уже хороших описаний из базы (без обращения к Claude).")

    if not needs_gen:
        print("Все описания выглядят нормально, генерация не нужна.")
        return products
    print(f"Генерируем описания для {len(needs_gen)} товаров...")
    # Found 2026-10-29: ANTHROPIC_API_KEY had been invalid for weeks, so
    # every single one of these calls was failing with a 401 — but the
    # loop kept retrying the same dead credential for all ~2900 products
    # every single night anyway, burning ~37 minutes of GitHub Actions
    # time (around 40% of the account's entire daily minutes budget) on
    # guaranteed failures. backfill_descriptions.py already covers the
    # same gap for free via cross-store matching, so there's nothing lost
    # by stopping immediately instead of ploughing through the rest of
    # the batch — an auth failure on attempt 1 means every later attempt
    # will fail identically, it's not a per-product, retry-worthy error.
    import anthropic
    for i, p in enumerate(needs_gen, 1):
        try:
            p["description"] = generate_description(
                p.get("name", ""), p.get("description", ""), p.get("category", ""),
            )
        except anthropic.AuthenticationError as e:
            print(f"  ANTHROPIC_API_KEY недействителен ({e}) — прекращаем генерацию, "
                  f"backfill_descriptions.py позже заполнит что сможет из совпадающих товаров.")
            break
        except Exception as e:
            print(f"  Ошибка для «{p.get('name', '')}»: {e}")
        if i % 10 == 0:
            print(f"  {i}/{len(needs_gen)}...")
        time.sleep(0.3)
    print("Генерация описаний завершена.")
    return products


CARD_SPLIT_RE = re.compile(r'(?=<article\s*\n?\s*class="card)')
RE_ID = re.compile(r'data-entity-id="(\d+)"')
RE_NAME = re.compile(r'data-name="([^"]*)"')
RE_BRAND = re.compile(r'data-product-brand="([^"]*)"')
RE_URL_A = re.compile(r'href="(https://www\.pramworld\.co\.uk/[^"]+)"\s*\n?\s*class="card-figure__link"')
RE_IMG = re.compile(r'card-img-container">\s*<img src="([^"]+)"')
RE_AVAIL = re.compile(r'product-availability">\s*([^<]+?)\s*</p>')
RE_PRICE = re.compile(r'data-product-price-with-tax[^>]*>\s*£?([\d.,]+)')
RE_RRP = re.compile(r'data-product-rrp-price-with-tax[^>]*>\s*£?([\d.,]+)')


def parse_card(chunk):
    eid = RE_ID.search(chunk)
    name = RE_NAME.search(chunk)
    if not eid or not name:
        return None
    brand = RE_BRAND.search(chunk)
    url = RE_URL_A.search(chunk)
    img = RE_IMG.search(chunk)
    avail = RE_AVAIL.search(chunk)
    price = RE_PRICE.search(chunk)
    rrp = RE_RRP.search(chunk)
    return {
        "id": eid.group(1),
        "name": name.group(1).strip(),
        "brand": brand.group(1).strip() if brand else "",
        "url": url.group(1) if url else None,
        "img": img.group(1) if img else None,
        "avail": avail.group(1).strip() if avail else "",
        "price": price.group(1).replace(",", "") if price else None,
        "rrp": rrp.group(1).replace(",", "") if rrp else None,
    }


# Pramworld's category-card scrape (parse_card, above) never visits a
# product's own page, so it has no way to know what's actually inside a
# bundle — "Cybex e-Gazelle S Taupe Essentials Bundle" doesn't say. Some
# (not all — checked a sample of 4, 2 had it) individual product pages
# spell it out in the meta description: "The Essentials Bundle includes a
# Pushchair, Carrycot, Adaptors and Cup Holder." Only fetched for listings
# whose name already looks like a bundle (BUNDLE_NAME_RE), not all ~2,350
# Pushchairs/Car Seats products — found 2026-09-25, ~812 of those.
BUNDLE_INCLUDES_RE = re.compile(
    r"includes?\s+(?:a\s+|an\s+)?(.+?)(?:\.(?:\s|$)|$)",
    re.IGNORECASE,
)


def _cap_first(s):
    s = s.strip().rstrip(".").strip()
    return s[0].upper() + s[1:] if s else s


def fetch_bundle_items(product_url):
    try:
        r = requests.get(product_url, headers=HEADERS, timeout=20)
        if r.status_code != 200:
            return None
        m = re.search(r'<meta name="description" content="([^"]*)"', r.text)
        if not m:
            return None
        desc = html.unescape(m.group(1))
        inc = BUNDLE_INCLUDES_RE.search(desc)
        if not inc:
            return None
        parts = re.split(r",\s*|\s+and\s+", inc.group(1))
        items = [_cap_first(p) for p in parts]
        items = [i for i in items if len(i) > 2]
        return items if items else None
    except Exception:
        return None


def enrich_bundle_items(products, max_workers=10):
    """Only for in-stock listings whose name matches BUNDLE_NAME_RE — fetching
    all ~2,350 Pushchairs/Car Seats product pages just for this would be a
    large, mostly-wasted increase in Pramworld's scrape time."""
    targets = [p for p in products if p["availability"] == "in_stock" and BUNDLE_NAME_RE.search(p["name"])]
    if not targets:
        return
    print(f"Тянем состав для {len(targets)} бандлов...")
    url_to_product = {p["product_url"]: p for p in targets if p.get("product_url")}
    found = 0
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(fetch_bundle_items, url): url for url in url_to_product}
        for future in as_completed(futures):
            url = futures[future]
            items = future.result()
            if items:
                url_to_product[url]["bundle_items"] = items
                found += 1
    print(f"Состав найден для {found} из {len(targets)} бандлов (у остальных страница товара не содержит перечисления)")


# Car Seats: the category-card scrape has no Group/i-Size/ISOFIX info at
# all (confirmed 2026-10-07 — regex over name+description only matched
# 44.5% of in-stock car seats), but the actual product page's #prodDesc
# block reliably states it in plain English ("Approved with i-Size
# standard ECE R129/03", "Group 0+/1", "Isofix Base"). Fetched only for
# Car Seats, same one-extra-page-per-product cost as enrich_bundle_items
# above, just for a different category and a different reason.
PRODDESC_START_RE = re.compile(r'<div id="prodDesc">')
PRODDESC_TAG_RE = re.compile(r'<div\b|</div\s*>')


def extract_proddesc(page_html):
    """A plain "<div id="prodDesc">(.*?)</div>\\s*</div>" regex (what this
    used to be) silently stops at whichever nested <div>...</div> pair
    happens to close first — found 2026-10-20: on a real product page that
    landed 820 characters in (just the opening blurb), while the actual
    "Suitable from birth to 22kg" spec list sat another ~7000 characters
    further down, still inside the same #prodDesc block. This store's
    description markup nests divs too deeply for a fixed-depth regex to
    get right, so walk the tags and track open/close depth to find the
    real matching close instead of guessing a depth of 2."""
    m = PRODDESC_START_RE.search(page_html)
    if not m:
        return None
    pos = m.end()
    depth = 1
    for tm in PRODDESC_TAG_RE.finditer(page_html, pos):
        depth += 1 if tm.group(0).startswith('<div') else -1
        if depth == 0:
            return page_html[pos:tm.start()]
    return None
GROUP_RE = re.compile(r'group\s*([0-3]\+?(?:\s*[/\-]\s*[0-3]\+?)*)', re.IGNORECASE)
ISIZE_RE = re.compile(r'i-?\s?size|r\s?129', re.IGNORECASE)
ISOFIX_RE = re.compile(r'isofix', re.IGNORECASE)
HEIGHT_RANGE_RE = re.compile(r'\b(\d{2,3})\s*(?:to|-|–)\s*(\d{2,3})\s*cm\b', re.IGNORECASE)
WEIGHT_RE = re.compile(r'(?:up to|max\.?|maximum)\s*(\d{1,2})\s*kg', re.IGNORECASE)

# Age (months) — applies across every category, not just Car Seats. Kept
# narrow (requires "from", a "+", or parentheses around the number) so it
# never matches an unrelated "12 months warranty"/"2 year guarantee" mention.
AGE_BIRTH_RE = re.compile(
    r'\bfrom\s+(?:newborn|birth)\b|\bsuitable\s+from\s+(?:newborn|birth)\b|\bbirth\s+to\b|\(\s*from\s+birth'
    r'|\bage\s*suitability:?\s*(?:birth|newborn)\b|\bnewborns?\b',
    re.IGNORECASE)
AGE_FROM_MONTHS_RE = re.compile(r'\bfrom\s+(\d{1,2})\s+months?\b', re.IGNORECASE)
# Structured "Age Suitability: X months" spec rows (Mamas & Papas product
# pages, found 2026-10-15) state an explicit non-birth age where the old
# prose-only regexes above had nothing to match — a real negative signal
# (this product is NOT from birth), not just an unknown.
AGE_SUITABILITY_MONTHS_RE = re.compile(r'age\s*suitability:?\s*(\d{1,2})\s*months?', re.IGNORECASE)
AGE_FROM_YEARS_RE = re.compile(r'\bfrom\s+(\d{1,2})\s+years?\b', re.IGNORECASE)
AGE_PAREN_MONTHS_RANGE_RE = re.compile(r'\((\d{1,2})\s*months?\s*-\s*\d+\s*years?\)', re.IGNORECASE)
AGE_PAREN_MONTHS_RE = re.compile(r'\((\d{1,2})\s*\+?\s*months?\)', re.IGNORECASE)
AGE_PAREN_YEARS_RANGE_RE = re.compile(r'\((\d{1,2})\s*-\s*\d+\s*years?\)', re.IGNORECASE)
AGE_PAREN_YEARS_RE = re.compile(r'\((\d{1,2})\s*\+?\s*years?\)', re.IGNORECASE)
AGE_PLUS_MONTHS_RE = re.compile(r'\b(\d{1,2})\s*\+\s*months?\b', re.IGNORECASE)
AGE_PLUS_YEARS_RE = re.compile(r'\b(\d{1,2})\s*\+\s*years?\b', re.IGNORECASE)
# "5 years+"/"10 months+" — the + sits after the unit word here, not
# after the number the way AGE_PLUS_MONTHS_RE/AGE_PLUS_YEARS_RE above
# expect ("5+ years"). Found 2026-10-20 checking Play & Development/
# Outdoor & Active coverage: toy and scooter listings consistently use
# this word order ("ideal companion for children aged 5 years+").
AGE_NUM_UNIT_PLUS_RE = re.compile(r'\b(\d{1,2})\s*(months?|years?)\s*\+', re.IGNORECASE)
# "suitable for children aged 3-12 years" / "aged 6 to 36 months" / "aged 4
# years" — none of the patterns above catch bare "aged X[-Y] <unit>" with no
# "from", no parentheses, no "+" (found 2026-10-30 on a Cybex Solution X
# i-Fix: age_min_months stayed null despite the description stating this
# plainly). Range variants checked first so e.g. "aged 3-12 years" takes the
# lower bound rather than the single-age pattern matching some other number.
AGE_AGED_MONTHS_RANGE_RE = re.compile(r'\baged\s+(\d{1,3})\s*(?:-|to)\s*\d{1,3}\s*months?\b', re.IGNORECASE)
AGE_AGED_YEARS_RANGE_RE = re.compile(r'\baged\s+(\d{1,2})\s*(?:-|to)\s*\d{1,2}\s*years?\b', re.IGNORECASE)
AGE_AGED_MONTHS_RE = re.compile(r'\baged\s+(\d{1,3})\s*months?\b', re.IGNORECASE)
AGE_FOR_AGES_YEARS_RE = re.compile(r'\bfor\s+ages?\s+(\d{1,2})\b|\bages?\s+(\d{1,2})\s+(?:and\s+up|&\s+up)', re.IGNORECASE)
AGE_FOR_AGES_MONTHS_RE = re.compile(r'\bfor\s+ages?\s+(\d{1,3})\s+months?\b|\bages?\s+(\d{1,3})\s+months?\s+(?:and\s+up|&\s+up|\+)', re.IGNORECASE)
AGE_AGED_YEARS_RE = re.compile(r'\baged\s+(\d{1,2})\s*years?\b', re.IGNORECASE)


def extract_age_min_months(text):
    if not text:
        return None
    t = text.lower()
    if AGE_BIRTH_RE.search(t):
        return 0
    m = AGE_NUM_UNIT_PLUS_RE.search(t)
    if m:
        return int(m.group(1)) * (12 if m.group(2).lower().startswith('year') else 1)
    for rx, mult in (
        (AGE_SUITABILITY_MONTHS_RE, 1),
        (AGE_FROM_MONTHS_RE, 1), (AGE_PAREN_MONTHS_RANGE_RE, 1), (AGE_PAREN_MONTHS_RE, 1),
        (AGE_PLUS_MONTHS_RE, 1),
        (AGE_AGED_MONTHS_RANGE_RE, 1), (AGE_AGED_MONTHS_RE, 1),
        (AGE_FROM_YEARS_RE, 12), (AGE_PAREN_YEARS_RANGE_RE, 12), (AGE_PAREN_YEARS_RE, 12),
        (AGE_PLUS_YEARS_RE, 12),
        (AGE_AGED_YEARS_RANGE_RE, 12), (AGE_AGED_YEARS_RE, 12),
    ):
        m = rx.search(t)
        if m:
            return int(m.group(1)) * mult
    # US-style "for ages X" / "ages X and up"
    for rx, mult in ((AGE_FOR_AGES_MONTHS_RE, 1), (AGE_FOR_AGES_YEARS_RE, 12)):
        m = rx.search(t)
        if m:
            return int(next(g for g in m.groups() if g is not None)) * mult
    return None


def fetch_car_seat_specs(product_url):
    try:
        r = requests.get(product_url, headers=HEADERS, timeout=20)
        if r.status_code != 200:
            return None
        desc_html = extract_proddesc(r.text)
        if not desc_html:
            return None
        text = re.sub(r'<[^>]+>', ' ', desc_html)
        text = html.unescape(text)
        text = re.sub(r'\s+', ' ', text).strip()

        is_isize = bool(ISIZE_RE.search(text))
        is_isofix = bool(ISOFIX_RE.search(text))

        group_match = GROUP_RE.search(text)
        if group_match:
            seat_group = f"Group {group_match.group(1)}"
        else:
            height_match = HEIGHT_RANGE_RE.search(text)
            weight_match = WEIGHT_RE.search(text)
            parts = []
            if height_match:
                parts.append(f"{height_match.group(1)}-{height_match.group(2)}cm")
            if weight_match:
                parts.append(f"up to {weight_match.group(1)}kg")
            seat_group = ", ".join(parts) if parts else None

        age_min_months = extract_age_min_months(text)
        dimensions_cm = extract_dimensions_cm(text)
        material = extract_material(text)

        if seat_group is None and not is_isize and not is_isofix and age_min_months is None and dimensions_cm is None and material is None:
            return None
        return {"seat_group": seat_group, "is_isofix": is_isofix, "is_isize": is_isize,
                "age_min_months": age_min_months, "dimensions_cm": dimensions_cm, "material": material}
    except Exception:
        return None


def enrich_car_seat_specs(products, max_workers=10):
    targets = [p for p in products if p["availability"] == "in_stock" and p["category"] == "Car Seats"]
    if not targets:
        return
    print(f"Тянем Group/i-Size/ISOFIX для {len(targets)} автокресел...")
    url_to_product = {p["product_url"]: p for p in targets if p.get("product_url")}
    found = 0
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(fetch_car_seat_specs, url): url for url in url_to_product}
        for future in as_completed(futures):
            url = futures[future]
            specs = future.result()
            if specs:
                p = url_to_product[url]
                p.update(specs)
                # Refine subcategory with seat_group if name-based detection was inconclusive
                if p.get("subcategory") is None and specs.get("seat_group"):
                    sg = specs["seat_group"].lower()
                    if re.search(r'group\s+0\+?/1/2/3', sg):
                        p["subcategory"] = "All-in-One"
                    elif re.search(r'group\s+[12]/[23]', sg):
                        p["subcategory"] = "Booster Seats"
                    elif re.search(r'group\s+0\+?/1$', sg):
                        p["subcategory"] = "Convertible"
                    elif re.search(r'group\s+0', sg):
                        p["subcategory"] = "Infant Car Seats"
                    elif re.search(r'group\s+[12][-–][23]|group\s+2[-–]3', sg):
                        p["subcategory"] = "Booster Seats"
                    elif re.search(r'^1[0-9][0-9]-|^7[0-9]-', sg):
                        p["subcategory"] = "Booster Seats"
                    elif re.search(r'^4[0-5]-[1-9][0-9][0-9]', sg):
                        p["subcategory"] = "All-in-One"
                    elif re.search(r'^4[0-5]-[6-8][0-9]cm', sg):
                        p["subcategory"] = "Infant Car Seats"
                    elif re.search(r'^6[0-9]-', sg):
                        p["subcategory"] = "Convertible"
                found += 1
    print(f"Спеки найдены для {found} из {len(targets)} автокресел")


# Pushchair feature extraction for the "Pushchair features" catalog filter
# (Suitable from birth / Travel system compatible / One-hand fold), added
# 2026-10-15. Same reasoning as fetch_car_seat_specs() just above: this
# store's own `description` field in the DB is either reused or
# Claude-paraphrased (see enrich_descriptions()), not the retailer's own
# wording, so the exact marketing phrases these regexes look for
# ("lie-flat", "one-hand fold", "car seat adapters"...) would mostly be
# missed if matched against it. Fetching the real #prodDesc block — same
# page, same extra-request cost as the car-seat specs above — is reliable.
PUSHCHAIR_FROM_BIRTH_RE = re.compile(
    r'lie[\s-]?flat|lay[\s-]?flat|suitable from birth|from birth|newborn|180\s*°?\s*(?:lie\s*flat|recline)',
    re.IGNORECASE
)
PUSHCHAIR_ONE_HAND_FOLD_RE = re.compile(r'one[\s-]?hand(?:ed)?\s*fold', re.IGNORECASE)
PUSHCHAIR_TRAVEL_SYSTEM_RE = re.compile(
    r'car seat adapt|click[\s-]?in|compatible with (?:most |)car seats?|travel system compatible',
    re.IGNORECASE
)
# Cabin-approved is normally ground-truthed from this store's own
# cabin-approved-pushchairs URL section (see process_card() below) — this
# regex only exists to catch a compact/travel pushchair the store didn't
# happen to list under that specific section.
PUSHCHAIR_CABIN_APPROVED_RE = re.compile(
    r'\bcompact\b|\bcabin[\s-]?approved\b|\btravel stroller\b',
    re.IGNORECASE
)
PUSHCHAIR_ACCESSORY_SUBCATS = {"Carrycots", "Footmuffs"}

# The PRODUCT's own weight (chassis), never a child weight limit — see
# product-details.html's normalizeSpecs on the site for the full
# reasoning/validation. Same #prodDesc text already fetched for the
# flags above, so this is free (no extra request).
WEIGHT_PRODUCT_RE = re.compile(r'\bproduct\s*weight\s*:?\s*(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_WEIGHS_RE = re.compile(r'\bweigh(?:s|ing)?\s+(?:just\s+|only\s+)?(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_LIGHT_AT_RE = re.compile(r'\b(?:ultra-?light|lightweight)\s+at\s+(?:just\s+|only\s+)?(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_CHASSIS_RE = re.compile(r'\bchassis\s*weight\s*:?\s*(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_FRAME_RE = re.compile(r'\bframe\s*weight\s*:?\s*(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_UNIT_RE = re.compile(r'\bunit\s*weight\s*:?\s*(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_BARE_RE = re.compile(r'\bweight\s*:\s*(\d{1,2}(?:\.\d+)?)\s*kg\b', re.IGNORECASE)
WEIGHT_BARE_EXCLUDE_RE = re.compile(r'(suitab|\bmax|\bchild)', re.IGNORECASE)


def extract_weight_kg(text):
    if not text:
        return None
    for rx in (WEIGHT_PRODUCT_RE, WEIGHT_WEIGHS_RE, WEIGHT_LIGHT_AT_RE,
               WEIGHT_CHASSIS_RE, WEIGHT_FRAME_RE, WEIGHT_UNIT_RE):
        m = rx.search(text)
        if m:
            return float(m.group(1))
    m = WEIGHT_BARE_RE.search(text)
    if m:
        before = text[max(0, m.start() - 25):m.start()]
        if not WEIGHT_BARE_EXCLUDE_RE.search(before):
            return float(m.group(1))
    return None


# The PRODUCT's own physical size (L x W (x H), in cm) — already-formatted
# display string, same reasoning/pattern as extract_weight_kg above.
DIM3_RE = re.compile(
    r'(?:[LW]\s*)?(\d{2,3}(?:\.\d+)?)\s*(?:cm)?\s*(?:x|by|×)\s*(?:[WD]\s*)?(\d{2,3}(?:\.\d+)?)\s*(?:cm)?\s*(?:x|by|×)\s*(?:H\s*)?(\d{2,3}(?:\.\d+)?)\s*cm\b',
    re.IGNORECASE)
DIM2_RE = re.compile(
    r'(\d{2,3}(?:\.\d+)?)\s*(?:cm)?\s*(?:x|by|×)\s*(\d{2,3}(?:\.\d+)?)\s*cm\b',
    re.IGNORECASE)


def extract_dimensions_cm(text):
    if not text:
        return None
    m = DIM3_RE.search(text)
    if m:
        return f"{m.group(1)} x {m.group(2)} x {m.group(3)} cm"
    m = DIM2_RE.search(text)
    if m:
        return f"{m.group(1)} x {m.group(2)} cm"
    return None

# The PRODUCT's own primary material — shared priority chain across every
# category (not just textiles), same reasoning/validation as the site's
# extractMaterialExtended (product-details.html). A word preceded by a
# negation ("plastic-free", "0% plastic", "avoiding plastic") describes
# what the product is NOT — found on a stainless-steel feeding spoon whose
# copy said "avoiding plastic means no risk for BPA...", which a naive
# word-match wrongly labelled "Plastic". "cotton wool" is a set phrase
# (absorbent cotton balls) almost always used as a comparison baseline
# ("more effective than cotton wool"), not a claim about this product's
# own material — handled as a special case so it falls through to Cotton
# instead of matching Wool.
MATERIAL_PATTERNS = [
    (re.compile(r'organic cotton', re.IGNORECASE), 'Organic Cotton'),
    (re.compile(r'faux leather', re.IGNORECASE), 'Faux Leather'),
    (re.compile(r'stainless steel', re.IGNORECASE), 'Stainless Steel'),
    (re.compile(r'leather', re.IGNORECASE), 'Leather'),
    (re.compile(r'bamboo', re.IGNORECASE), 'Bamboo'),
    (re.compile(r'terry', re.IGNORECASE), 'Terry Cotton'),
    (re.compile(r'muslin', re.IGNORECASE), 'Muslin'),
    (re.compile(r'corduroy', re.IGNORECASE), 'Corduroy'),
    (re.compile(r'velvet', re.IGNORECASE), 'Velvet'),
    (re.compile(r'fleece', re.IGNORECASE), 'Fleece'),
    (re.compile(r'canvas', re.IGNORECASE), 'Canvas'),
    (re.compile(r'linen', re.IGNORECASE), 'Linen'),
    (re.compile(r'jersey', re.IGNORECASE), 'Jersey Cotton'),
    (re.compile(r'wool', re.IGNORECASE), 'Wool'),
    (re.compile(r'cotton', re.IGNORECASE), 'Cotton'),
    (re.compile(r'silicone', re.IGNORECASE), 'Silicone'),
    (re.compile(r'\bwood(en)?\b', re.IGNORECASE), 'Wood'),
    (re.compile(r'plush', re.IGNORECASE), 'Plush'),
    (re.compile(r'polyester', re.IGNORECASE), 'Polyester'),
    (re.compile(r'plastic', re.IGNORECASE), 'Plastic'),
]
MATERIAL_NEGATION_RE = re.compile(
    r'(no|not|non[- ]|without|free\s+from|free\s+of|avoid(?:ing|s)?|excludes?|0\s*%|zero)\s*$',
    re.IGNORECASE)


def extract_material(text):
    if not text:
        return None
    for rx, label in MATERIAL_PATTERNS:
        m = rx.search(text)
        if not m:
            continue
        if label == 'Wool' and re.search(r'cotton\s*$', text[max(0, m.start() - 10):m.start()], re.IGNORECASE):
            continue
        before = text[max(0, m.start() - 25):m.start()]
        if MATERIAL_NEGATION_RE.search(before):
            continue
        after_start = m.end()
        if re.match(r'^[- ]free\b', text[after_start:after_start + 6], re.IGNORECASE):
            continue
        return label
    return None


def fetch_pushchair_flags(product_url):
    try:
        r = requests.get(product_url, headers=HEADERS, timeout=20)
        if r.status_code != 200:
            return None
        desc_html = extract_proddesc(r.text)
        if not desc_html:
            return None
        text = re.sub(r'<[^>]+>', ' ', desc_html)
        text = html.unescape(text)
        text = re.sub(r'\s+', ' ', text).strip()
        if not text:
            return None
        is_from_birth = bool(PUSHCHAIR_FROM_BIRTH_RE.search(text)) or None
        is_one_hand_fold = bool(PUSHCHAIR_ONE_HAND_FOLD_RE.search(text)) or None
        is_travel_system = bool(PUSHCHAIR_TRAVEL_SYSTEM_RE.search(text)) or None
        is_cabin_approved = bool(PUSHCHAIR_CABIN_APPROVED_RE.search(text)) or None
        age_min_months = extract_age_min_months(text)
        weight_kg = extract_weight_kg(text)
        dimensions_cm = extract_dimensions_cm(text)
        material = extract_material(text)
        if is_from_birth is None and is_one_hand_fold is None and is_travel_system is None and is_cabin_approved is None and age_min_months is None and weight_kg is None and dimensions_cm is None and material is None:
            return None
        return {
            "is_from_birth": is_from_birth, "is_one_hand_fold": is_one_hand_fold,
            "is_travel_system": is_travel_system, "is_cabin_approved": is_cabin_approved,
            "age_min_months": age_min_months, "weight_kg": weight_kg,
            "dimensions_cm": dimensions_cm, "material": material,
        }
    except Exception:
        return None


def enrich_pushchair_flags(products, max_workers=10):
    targets = [
        p for p in products
        if p["availability"] == "in_stock" and p["category"] == "Pushchairs"
        and p.get("subcategory") not in PUSHCHAIR_ACCESSORY_SUBCATS
    ]
    if not targets:
        return
    print(f"Тянем Suitable-from-birth/Travel-system/One-hand-fold для {len(targets)} колясок...")
    url_to_product = {p["product_url"]: p for p in targets if p.get("product_url")}
    found = 0
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(fetch_pushchair_flags, url): url for url in url_to_product}
        for future in as_completed(futures):
            url = futures[future]
            flags = future.result()
            if flags:
                p = url_to_product[url]
                # Don't let a text-based None clobber a True already
                # ground-truthed from the store's own cabin-approved-
                # pushchairs URL section in process_card().
                if p.get("is_cabin_approved") is True:
                    flags["is_cabin_approved"] = True
                p.update(flags)
                found += 1
    print(f"Признаки найдены для {found} из {len(targets)} колясок")


# High Chairs: same #prodDesc page already fetched for Car Seats above, but
# High Chairs have no spec extraction of their own, so this fetches each
# High Chair's own page purely for age (same one-extra-page-per-product
# cost as enrich_bundle_items/enrich_car_seat_specs, just for a 3rd category).
def fetch_product_age(product_url):
    try:
        r = requests.get(product_url, headers=HEADERS, timeout=20)
        if r.status_code != 200:
            return None
        desc_html = extract_proddesc(r.text)
        if not desc_html:
            return None
        text = re.sub(r'<[^>]+>', ' ', desc_html)
        text = html.unescape(text)
        text = re.sub(r'\s+', ' ', text).strip()
        age = extract_age_min_months(text)
        dimensions_cm = extract_dimensions_cm(text)
        material = extract_material(text)
        if age is None and dimensions_cm is None and material is None:
            return None
        return {"age_min_months": age, "dimensions_cm": dimensions_cm, "material": material}
    except Exception:
        return None


def enrich_high_chair_age(products, max_workers=10):
    targets = [p for p in products if p["availability"] == "in_stock" and p["category"] == "High Chairs"]
    if not targets:
        return
    print(f"Тянем Age/Dimensions/Material для {len(targets)} стульчиков...")
    url_to_product = {p["product_url"]: p for p in targets if p.get("product_url")}
    found = 0
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(fetch_product_age, url): url for url in url_to_product}
        for future in as_completed(futures):
            url = futures[future]
            result = future.result()
            if result:
                p = url_to_product[url]
                if result["age_min_months"] is not None:
                    p["age_min_months"] = result["age_min_months"]
                if result["dimensions_cm"] is not None:
                    p["dimensions_cm"] = result["dimensions_cm"]
                if result["material"] is not None:
                    p["material"] = result["material"]
                found += 1
    print(f"Age/Dimensions/Material найдены для {found} из {len(targets)} стульчиков")


def fetch_category(path, category, subcategory, seen_ids, out):
    page = 1
    added = 0
    while True:
        url = f"{STORE_URL}{path}?page={page}"
        for attempt in range(5):
            r = requests.get(url, headers=HEADERS, timeout=30)
            if r.status_code == 429:
                wait = 20 * (attempt + 1)
                print(f"    Rate limit, ждём {wait}с...")
                time.sleep(wait)
                continue
            r.raise_for_status()
            break
        else:
            raise Exception("Rate limit не снялся после 5 попыток")

        parts = CARD_SPLIT_RE.split(r.text)
        cards = [parse_card(p) for p in parts if "data-entity-id=" in p]
        cards = [c for c in cards if c]
        if not cards:
            break

        for c in cards:
            if c["id"] in seen_ids:
                continue
            seen_ids.add(c["id"])
            c["category"] = category
            c["subcategory"] = subcategory
            c["category_url"] = f"{STORE_URL}{path}"
            out.append(c)
            added += 1

        if len(cards) < 12:
            break
        page += 1
        time.sleep(0.5)
    return added


def get_all_products():
    seen_ids = set()
    out = []
    for path, category, subcategory in CATEGORY_PATHS:
        added = fetch_category(path, category, subcategory, seen_ids, out)
        print(f"  {path}: +{added} новых товаров")
    return out


# Splits the mixed /car-seats/accessories/ listing (see CATEGORY_PATHS
# comment above): real ISOFIX/rotating bases keep this card, reclassified
# into their own subcategory; raincovers/cup holders/bags/mirrors etc. are
# dropped (return None) rather than stored under a subcategory nothing
# shows. "familyfix" is Maxi-Cosi's base product line and doesn't contain
# the word "base" in every listing name, so it's matched explicitly.
CAR_SEAT_BASE_RE = re.compile(r'\bbase\b|familyfix', re.IGNORECASE)

# The /home-safety-and-feeding/highchairs/ listing (CATEGORY_PATHS above)
# mixes real highchairs/bouncers/booster seats in with loose parts —
# trays, cushions, seat pads, comfort inlays, adaptor sets, bouncer
# stands — nobody price-compares these, same call as the car-seat/
# pushchair accessory paths above (found 2026-11-15: 84 of 183 live
# listings, user-reported via one example — a standalone Cybex adaptor
# set). Two tiers rather than one keyword list, because several of these
# nouns are genuinely ambiguous — "Highchair + Baby Set" is a real
# complete-chair bundle worth keeping, while a bare "{Model} Baby Set" on
# its own is just the insert sold separately:
#   - OVERRIDE: nouns that are ALWAYS the accessory alone, even when a
#     highchair/bouncer/seat word appears earlier in the same name (e.g.
#     "Highchair Pad", "Bouncer Stand", "Highchair Seat Cushion" all name
#     a replacement part FOR that product, not the product itself).
#   - AMBIGUOUS: nouns that mean "accessory alone" UNLESS the name also
#     signals a real complete unit ("+", "Bundle", "Highchair"/"Chair"/
#     "Booster"/"Seat" as their own word) — dropped only when no such
#     signal is present.
# Checked against the live listing before shipping; not claiming
# perfect precision (a few low-priced fabric-liner-style names like
# "Hauck Alpha Cosy Comfort" are left alone either way since no keyword
# here matches them confidently).
HIGHCHAIR_ACCESSORY_OVERRIDE_RE = re.compile(
    r'\binlay\b|\bpad\b|\bstand\b|adaptor set|adapter set|\bclick tray\b|'
    r'\bstorage\b|\bmeal kit\b|junior pillow|seat cushion',
    re.IGNORECASE,
)
HIGHCHAIR_ACCESSORY_AMBIGUOUS_RE = re.compile(
    r'\btray\b|\bcushion\b|baby set|newborn set|newborn bundle|newborn pod|accessory set',
    re.IGNORECASE,
)
HIGHCHAIR_BUNDLE_SIGNAL_RE = re.compile(
    r'\+|\bbundle\b|\bhighchair\b|\bhigh chair\b|\bbooster\b|\bseat\b',
    re.IGNORECASE,
)


def process_card(c):
    if not c.get("price"):
        return None

    if c["category"] == "Car Seats" and c["subcategory"] == "Accessories":
        if CAR_SEAT_BASE_RE.search(c["name"]):
            c["subcategory"] = "Base"
        else:
            return None

    if c["category"] == "Car Seats" and c["subcategory"] is None:
        t = c["name"].lower()
        if re.search(r'\binfant\b|\bgroup 0\b|\bnewborn.*carrier\b|\b0\+', t):
            c["subcategory"] = "Infant Car Seats"
        elif re.search(r'\bbooster\b|\bgroup [12][-–][23]\b|\bgroup 2[-–][23]\b'
                       r'|\bgroup\s+1/2/3\b|\bgroup\s+2/3\b|\bgroup\s+123\b', t):
            c["subcategory"] = "Booster Seats"
        elif re.search(r'\ball[\s-]in[\s-]all\b|\ball\s+stages\b|\bgroup\s+0\+?/1/2/3\b'
                       r'|\ball[\s-]in[\s-]one\b|\b360\b', t):
            c["subcategory"] = "All-in-One"
        elif re.search(r'\bconvertible\b|\bextended rear\b|\berf\b|\bminikid\b', t):
            c["subcategory"] = "Convertible"

    if c["category"] == "High Chairs" and c["subcategory"] is None:
        t = c["name"].lower()
        if re.search(r'\bbooster\b', t):
            c["subcategory"] = "Booster Seats"
        elif re.search(r'\bhook[\s-]on\b|\bclip[\s-]on\b', t):
            c["subcategory"] = "Hook-On Chairs"
        elif re.search(r'\bportable\b', t):
            c["subcategory"] = "Portable High Chairs"
        else:
            c["subcategory"] = "Standard High Chairs"

    if c["category"] == "Baby Carriers" and c["subcategory"] is None:
        t = c["name"].lower()
        if re.search(r'\bring\s+sling\b', t):
            c["subcategory"] = "Ring Slings"
        elif re.search(r'\bwrap\b|\bstretchy\b', t):
            c["subcategory"] = "Wraps & Slings"
        elif re.search(r'\bhip\b', t):
            c["subcategory"] = "Hip Carriers"
        else:
            c["subcategory"] = "Structured Carriers"

    if c["category"] == "High Chairs":
        # "+" always means "this plus that" in this feed (e.g. "Nuna Bryn
        # Highchair - Sanderson + FREE Seat Pad") — a real, often
        # high-priced complete chair with a bonus thrown in, not the
        # bonus part alone, so it overrides even the "always drop" tier.
        if "+" not in c["name"] and HIGHCHAIR_ACCESSORY_OVERRIDE_RE.search(c["name"]):
            return None
        if (HIGHCHAIR_ACCESSORY_AMBIGUOUS_RE.search(c["name"])
                and not HIGHCHAIR_BUNDLE_SIGNAL_RE.search(c["name"])):
            return None

    price_val = float(c["price"])
    price_current = f"£{price_val:.2f}"

    price_original = None
    discount_type = "none"
    if c.get("rrp"):
        rrp_val = float(c["rrp"])
        if rrp_val > price_val:
            price_original = f"£{rrp_val:.2f}"
            discount_type = "sale"

    avail_l = (c.get("avail") or "").lower()
    in_stock = "in stock" in avail_l or "available" in avail_l
    availability = "in_stock" if in_stock else "out_of_stock"

    image_url = c.get("img") or ""

    # Ground truth from the store's own URL structure — see the comment on
    # CATEGORY_PATHS above.
    is_cabin_approved = (
        True if c["category"] == "Pushchairs" and "cabin-approved-pushchairs" in c.get("category_url", "")
        else None
    )

    return {
        "external_id":    f"pramworld-{c['id']}",
        "name":           c["name"][:250],
        "brand":          (c.get("brand") or "")[:100] or "Unknown",
        "source_store":   SOURCE_STORE,
        "image_url":      image_url,
        "images":         [image_url] if image_url else [],
        "product_url":    c.get("url") or f"{STORE_URL}/",
        "category_url":   c["category_url"],
        "last_seen_at":   datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "category":       c["category"],
        "subcategory":    c["subcategory"],
        "discount_type":  discount_type,
        "price_current":  price_current,
        "price_original": price_original,
        "currency":       "GBP",
        "availability":   availability,
        "in_stock":       in_stock,
        "description":    "",
        "bundle_items":   None,
        "seat_group":     None,
        "is_isofix":      None,
        "is_isize":       None,
        "age_min_months": None,
        "weight_kg":      None,
        "dimensions_cm":  None,
        "material":       None,
        "is_from_birth":    None,
        "is_one_hand_fold": None,
        "is_travel_system": None,
        "is_cabin_approved": is_cabin_approved,
    }


def save_to_supabase(products):
    in_stock_list = [p for p in products if p.get("availability") == "in_stock"]
    valid_ids = [p["external_id"] for p in in_stock_list]

    print(f"Товаров для сохранения: {len(in_stock_list)}")

    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()

    if valid_ids:
        cur.execute(
            "DELETE FROM products WHERE source_store = %s AND external_id != ALL(%s)",
            (SOURCE_STORE, valid_ids),
        )
    else:
        cur.execute("DELETE FROM products WHERE source_store = %s", (SOURCE_STORE,))
    print(f"Удалено устаревших: {cur.rowcount} записей")

    if in_stock_list:
        upsert_query = """
            INSERT INTO products (
                external_id, name, brand, source_store,
                image_url, images, product_url, category_url,
                last_seen_at, category, subcategory, discount_type,
                price_current, price_original, currency,
                availability, in_stock, description, bundle_items,
                seat_group, is_isofix, is_isize,
                is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved, age_min_months, weight_kg, dimensions_cm, material, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s, %(bundle_items)s,
                %(seat_group)s, %(is_isofix)s, %(is_isize)s,
                %(is_from_birth)s, %(is_one_hand_fold)s, %(is_travel_system)s, %(is_cabin_approved)s, %(age_min_months)s, %(weight_kg)s, %(dimensions_cm)s, %(material)s, NOW()
            )
            ON CONFLICT (external_id) DO UPDATE SET
                name            = EXCLUDED.name,
                brand           = EXCLUDED.brand,
                source_store    = EXCLUDED.source_store,
                image_url       = EXCLUDED.image_url,
                images          = EXCLUDED.images,
                product_url     = EXCLUDED.product_url,
                category_url    = EXCLUDED.category_url,
                last_seen_at    = EXCLUDED.last_seen_at,
                category        = CASE WHEN products.category_override THEN products.category ELSE EXCLUDED.category END,
                subcategory     = CASE WHEN products.category_override THEN products.subcategory ELSE EXCLUDED.subcategory END,
                discount_type   = EXCLUDED.discount_type,
                price_current   = EXCLUDED.price_current,
                price_original  = EXCLUDED.price_original,
                currency        = EXCLUDED.currency,
                availability    = EXCLUDED.availability,
                in_stock        = EXCLUDED.in_stock,
                description     = EXCLUDED.description,
                bundle_items    = COALESCE(EXCLUDED.bundle_items, products.bundle_items),
                seat_group      = COALESCE(EXCLUDED.seat_group, products.seat_group),
                is_isofix       = COALESCE(EXCLUDED.is_isofix, products.is_isofix),
                is_isize        = COALESCE(EXCLUDED.is_isize, products.is_isize),
                is_from_birth    = COALESCE(EXCLUDED.is_from_birth, products.is_from_birth),
                is_one_hand_fold = COALESCE(EXCLUDED.is_one_hand_fold, products.is_one_hand_fold),
                is_travel_system = COALESCE(EXCLUDED.is_travel_system, products.is_travel_system),
                is_cabin_approved = COALESCE(EXCLUDED.is_cabin_approved, products.is_cabin_approved),
                age_min_months  = COALESCE(EXCLUDED.age_min_months, products.age_min_months),
                weight_kg       = COALESCE(EXCLUDED.weight_kg, products.weight_kg),
                dimensions_cm   = COALESCE(EXCLUDED.dimensions_cm, products.dimensions_cm),
                material        = COALESCE(EXCLUDED.material, products.material),
                updated_at      = NOW()
        """
        psycopg2.extras.execute_batch(cur, upsert_query, in_stock_list, page_size=100)
        print(f"Сохранено/обновлено: {len(in_stock_list)} записей")

    conn.commit()
    cur.close()
    conn.close()
    print("Supabase: готово.")


def main():
    print("=" * 50)
    print("Парсим Winstanleys Pramworld")
    print("=" * 50)

    raw_cards = get_all_products()
    print(f"Всего уникальных карточек: {len(raw_cards)}")

    products = []
    skipped = 0
    for c in raw_cards:
        processed = process_card(c)
        if processed:
            products.append(processed)
        else:
            skipped += 1

    print(f"После фильтрации: {len(products)} товаров (пропущено: {skipped})")

    by_cat = {}
    for p in products:
        by_cat.setdefault(p["category"], 0)
        by_cat[p["category"]] += 1
    for cat, cnt in sorted(by_cat.items()):
        print(f"  {cat}: {cnt}")

    products = enrich_descriptions(products)
    enrich_bundle_items(products)
    enrich_car_seat_specs(products)
    enrich_high_chair_age(products)
    enrich_pushchair_flags(products)
    save_to_supabase(products)
    print("Готово!")


if __name__ == "__main__":
    main()
