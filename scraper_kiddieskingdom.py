"""
Kiddies Kingdom (kiddies-kingdom.com) — UK independent nursery retailer
(PrestaShop). Joie, Maxi-Cosi, Britax, Silver Cross, Bugaboo, Cybex, Obaby…
Has an Awin programme (application pending — catalogue first, 2026-12-17).

How it scrapes (no product-page fetches — ~150 requests instead of ~7,500):
  1. sitemap.xml lists every product as /<category-slug>/<id>-<slug>.html and
     every category page as /<cat-id>-<category-slug>.
  2. Each category page accepts ?n=<big> and then returns ALL its products in
     one HTML page; each card carries id, name, brand, image, price, RRP and an
     "Out of Stock" marker.
  3. A product's own URL slug (its primary category) decides our category;
     the name rules are shared with scraper_nurserystore.map_category so both
     UK multi-brand stores classify the same way.
"""
from datetime import datetime, timezone
import html as htmllib
import re
import os
import sys
import time

import requests
import psycopg2
import psycopg2.extras

from scraper_nurserystore import (
    map_category, extract_age_min_months, extract_car_seat_specs,
    extract_pushchair_flags,
)

BASE = "https://www.kiddies-kingdom.com"
SITEMAP_URL = f"{BASE}/sitemap.xml"
SOURCE_STORE = "Kiddies Kingdom"
DB_URL = os.environ.get("DB_URL", "")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept-Language": "en-GB,en;q=0.9",
}

# KK category slug → the site-category vocabulary map_category() understands
# (it then refines by product name: carrycots, footmuffs, cots, bouncers…).
# Anything not listed here is skipped (accessories, clothing, toys, gifts).
SLUG_TO_SITE_CAT = {}
for _cat, _slugs in {
    "Pushchairs": """strollers 2-in-1-travel-systems 3-in-1-travel-system all-in-one-travel-systems
        carry-cots twins tandems pushchair-bundles compact-fold cabin-approved
        extra-lightweight-under-6kg footmuffs maclaren-clearance mountain-buggy-clearanceoffers
        phil-teds-clearance""",
    "Car Seats": """birth-15m toddler-car-seats-15m-7yrs child-car-seats-4yrs-12yrs every-stage-car-seat
        isofix-bases i-size-car-seats i-size-bases lie-flat-car-seats extended-rear-facing-car-seats
        car-seats car-seats-from-6-to-11-years-old group-0-1-2- birth-4yrs 4-11yrs 9m-4yrs 9m-11yrs 9m-6yrs
        bases belted-bases car-seat-bases axkid-one-car-seats britax-discovery-plus-
        britax-dualfix-pro-m-car-seats britax-hi-liner-booster-seats diono-clearance""",
    "Nursery": """baby-furniture-sets cribs cots-cotbeds cotbeds cots dressingchanging-units wardrobes
        nursing-glider-chairs cot-bed-mattress cot-mattress crib-mattress custom-mattress
        ventalux-custom-non-allergengic-mattresses travel-cots moses-baskets stands-and-moses-baskets
        kinder-valley-moses-baskets baby-nests toddler-beds bunk-beds cot-top-changer
        sleeping-bags-for-babies stairs-safety-gates storage-under-drawers toy-boxes
        little-acorns-burlington-roomset toddler-furniture children-table-and-chairs-sets
        children-s-desks-and-chairs""",
    "Baby Play & Toys": """baby-bouncers baby-swing-chairs-rockers playgyms-activity-centres
        walkers-entertainers balance-bikes tricycles kids-scooters electric-ride-ons
        children-bikes-tricycles doona-liki-trike-bike""",
    "Bathtime & Changing": """baby-changing-bags changing-stations baby-bath-sets-tubs bath-seats-supports
        nappy-bins-refillers potty-training""",
    "Highchairs & Feeding": """highchairs folding-and-multi-position-highchairs highchair-boosters
        highchairs-booster-seats breast-feeding sterilisers-and-warmers milk-prep-machines
        bottles-kits food-processors nursing-pillows""",
}.items():
    for _s in _slugs.split():
        SLUG_TO_SITE_CAT[_s] = _cat

# Baby monitors aren't one of map_category's site categories — direct.
DIRECT = {"monitors": ("Baby Monitors", None, None)}

# Accessory-only names that slip into product categories (seen in KK data):
SKIP_NAME_RE = re.compile(
    r"\b(raincover|rain cover|parasol|sunshade|cup ?holder|adaptors?|adapters?|"
    r"replacement|spare|hood only|wheels?\b(?! ?(stroller|pushchair))|bumper bar|"
    r"seat liner|insect net|mosquito net|summer cover|travel bag|organiser|"
    r"gift card|voucher)\b",
    re.I,
)

CARD_SPLIT = re.compile(r'<li class="ajax_block_product')
ID_RE = re.compile(r'data-id-product=(\d+)')
NAME_RE = re.compile(r'class="product-name" href="([^"]+)" title="([^"]*)"')
BRAND_RE = re.compile(r'<span class="brand-name">([^<]*)</span>')
IMG_RE = re.compile(r'<img[^>]+src="(https://www\.kiddies-kingdom\.com/[^"]+large_default[^"]+)"')
PRICE_RE = re.compile(r'<span class="price">\s*(?:<span></span>)?\s*£\s?([\d,]+\.\d{2})')
RRP_RE = re.compile(r'RRP:\s*£\s?([\d,]+\.\d{2})')


def get(url, **kw):
    for attempt in range(4):
        try:
            r = requests.get(url, headers=HEADERS, timeout=60, **kw)
            if r.status_code == 200:
                return r
            if r.status_code == 202 or r.headers.get("x-amzn-waf-action"):
                # AWS WAF bot challenge — we never try to get past it. Stop the
                # whole run (no DB writes) instead of saving a partial catalogue.
                raise SystemExit(f"Kiddies Kingdom: AWS WAF challenge on {url} — останавливаемся, в базу не пишем.")
            if r.status_code in (429, 503):
                time.sleep(10 * (attempt + 1))
                continue
            return r
        except requests.RequestException as e:
            print(f"  retry {url}: {e}")
            time.sleep(5 * (attempt + 1))
    return None


def get_sitemap():
    r = get(SITEMAP_URL)
    r.raise_for_status()
    locs = re.findall(r"<loc><!\[CDATA\[([^\]]+)\]\]></loc>", r.text)
    product_urls = [u for u in locs if re.match(rf"{re.escape(BASE)}/[^/]+/\d+-[^/]+\.html$", u)]
    cat_pages = {}
    for u in locs:
        m = re.match(rf"{re.escape(BASE)}/(\d+)-([^/?]+)$", u)
        if m:
            cat_pages.setdefault(m.group(2), u)
    return product_urls, cat_pages


def parse_cards(page_html):
    out = []
    for blk in CARD_SPLIT.split(page_html)[1:]:
        m_id, m_name = ID_RE.search(blk), NAME_RE.search(blk)
        m_price = PRICE_RE.search(blk)
        if not (m_id and m_name and m_price):
            continue
        img = IMG_RE.search(blk)
        rrp = RRP_RE.search(blk)
        brand = BRAND_RE.search(blk)
        out.append({
            "id": m_id.group(1),
            "url": m_name.group(1),
            "name": htmllib.unescape(m_name.group(2)).strip(),
            "brand": htmllib.unescape(brand.group(1)).strip() if brand else "",
            "image": img.group(1) if img else "",
            "price": float(m_price.group(1).replace(",", "")),
            "rrp": float(rrp.group(1).replace(",", "")) if rrp else None,
            "in_stock": "Out of Stock" not in blk and "out_of_stock" not in blk,
        })
    return out


def fetch_category(url):
    cards, page = [], 1
    while True:
        r = get(f"{url}?n=2000&p={page}")
        if not r or r.status_code != 200:
            break
        got = parse_cards(r.text)
        cards += got
        # ?n=2000 returns everything on page 1 for every KK category seen
        # (largest: strollers ~540); only page on if a page came back full.
        if len(got) < 2000:
            break
        page += 1
    return cards


def build_product(c):
    slug = c["url"].split("/")[3] if c["url"].count("/") >= 4 else ""
    name = c["name"][:250]
    if slug in DIRECT:
        category, subcategory, product_type = DIRECT[slug]
    else:
        site_cat = SLUG_TO_SITE_CAT.get(slug)
        if not site_cat:
            return None
        if SKIP_NAME_RE.search(name) and not re.search(r"travel system|pushchair with|stroller with", name, re.I):
            return None
        category, subcategory, product_type = map_category(site_cat, name)
        if category is None or category == "other":
            return None
        if slug in ("isofix-bases", "i-size-bases", "bases", "belted-bases", "car-seat-bases") and category == "Car Seats":
            subcategory = "Base"

    price_original = f"£{c['rrp']:.2f}" if c["rrp"] and c["rrp"] > c["price"] + 0.009 else None
    text = name
    seat_group, is_isofix, is_isize = extract_car_seat_specs(text) if category == "Car Seats" else (None, None, None)
    if category == "Pushchairs":
        is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved = extract_pushchair_flags(text, subcategory)
    else:
        is_from_birth = is_one_hand_fold = is_travel_system = is_cabin_approved = None
    images = [c["image"]] if c["image"] else []
    return {
        "external_id": f"kiddieskingdom-{c['id']}",
        "name": name,
        "brand": c["brand"],
        "source_store": SOURCE_STORE,
        "image_url": c["image"],
        "images": images,
        "product_url": c["url"],
        "category_url": c["url"],
        "last_seen_at": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "category": category,
        "subcategory": subcategory,
        "product_type": product_type,
        "discount_type": "sale" if price_original else "none",
        "price_current": f"£{c['price']:.2f}",
        "price_original": price_original,
        "currency": "GBP",
        "availability": "in_stock" if c["in_stock"] else "out_of_stock",
        "in_stock": c["in_stock"],
        "description": "",  # filled from same-product siblings by backfill_descriptions.py
        "age_min_months": extract_age_min_months(text),
        "weight_kg": None, "dimensions_cm": None, "material": None, "bundle_items": None,
        "seat_group": seat_group, "is_isofix": is_isofix, "is_isize": is_isize,
        "is_from_birth": is_from_birth, "is_one_hand_fold": is_one_hand_fold,
        "is_travel_system": is_travel_system, "is_cabin_approved": is_cabin_approved,
    }


def save_to_supabase(products):
    in_stock_list = [p for p in products if p["in_stock"] and p.get("image_url")]
    valid_ids = [p["external_id"] for p in in_stock_list]
    print(f"Товаров для сохранения: {len(in_stock_list)}")

    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM products WHERE source_store = %s", (SOURCE_STORE,))
    existing = cur.fetchone()[0]
    # Shrink guard: a blocked/partial crawl must never wipe the catalogue.
    if existing and len(in_stock_list) < existing * 0.5:
        print(f"ВНИМАНИЕ: сейчас {len(in_stock_list)} in-stock против {existing} в БД — "
              f"похоже на сбой скрапинга, пропускаем удаление и обновление.")
        conn.close()
        sys.exit(1)

    if valid_ids:
        cur.execute(
            "DELETE FROM products WHERE source_store = %s AND external_id != ALL(%s)",
            (SOURCE_STORE, valid_ids),
        )
        print(f"Удалено устаревших: {cur.rowcount} записей")

    upsert = """
        INSERT INTO products (
            external_id, name, brand, source_store, image_url, images, product_url, category_url,
            last_seen_at, category, subcategory, product_type, discount_type,
            price_current, price_original, currency, availability, in_stock, description,
            age_min_months, weight_kg, dimensions_cm, material, bundle_items,
            seat_group, is_isofix, is_isize, is_from_birth, is_one_hand_fold, is_travel_system,
            is_cabin_approved, updated_at
        ) VALUES (
            %(external_id)s, %(name)s, %(brand)s, %(source_store)s, %(image_url)s, %(images)s,
            %(product_url)s, %(category_url)s, %(last_seen_at)s, %(category)s, %(subcategory)s,
            %(product_type)s, %(discount_type)s, %(price_current)s, %(price_original)s, %(currency)s,
            %(availability)s, %(in_stock)s, %(description)s, %(age_min_months)s, %(weight_kg)s,
            %(dimensions_cm)s, %(material)s, %(bundle_items)s, %(seat_group)s, %(is_isofix)s,
            %(is_isize)s, %(is_from_birth)s, %(is_one_hand_fold)s, %(is_travel_system)s,
            %(is_cabin_approved)s, NOW()
        )
        ON CONFLICT (external_id) DO UPDATE SET
            name = EXCLUDED.name, brand = EXCLUDED.brand, source_store = EXCLUDED.source_store,
            image_url = CASE WHEN products.image_url_override THEN products.image_url ELSE EXCLUDED.image_url END,
            images = CASE WHEN products.image_url_override THEN products.images ELSE EXCLUDED.images END,
            product_url = EXCLUDED.product_url, category_url = EXCLUDED.category_url,
            last_seen_at = EXCLUDED.last_seen_at,
            category = CASE WHEN products.category_override THEN products.category ELSE EXCLUDED.category END,
            subcategory = CASE WHEN products.category_override THEN products.subcategory ELSE EXCLUDED.subcategory END,
            product_type = CASE WHEN products.category_override THEN products.product_type ELSE EXCLUDED.product_type END,
            discount_type = EXCLUDED.discount_type, price_current = EXCLUDED.price_current,
            price_original = EXCLUDED.price_original, currency = EXCLUDED.currency,
            availability = EXCLUDED.availability, in_stock = EXCLUDED.in_stock,
            description = COALESCE(NULLIF(products.description, ''), EXCLUDED.description),
            age_min_months = COALESCE(EXCLUDED.age_min_months, products.age_min_months),
            seat_group = COALESCE(EXCLUDED.seat_group, products.seat_group),
            is_isofix = COALESCE(EXCLUDED.is_isofix, products.is_isofix),
            is_isize = COALESCE(EXCLUDED.is_isize, products.is_isize),
            is_from_birth = COALESCE(EXCLUDED.is_from_birth, products.is_from_birth),
            is_one_hand_fold = COALESCE(EXCLUDED.is_one_hand_fold, products.is_one_hand_fold),
            is_travel_system = COALESCE(EXCLUDED.is_travel_system, products.is_travel_system),
            is_cabin_approved = COALESCE(EXCLUDED.is_cabin_approved, products.is_cabin_approved),
            updated_at = NOW()
    """
    psycopg2.extras.execute_batch(cur, upsert, in_stock_list, page_size=100)
    print(f"Сохранено/обновлено: {len(in_stock_list)} записей")
    conn.commit()
    conn.close()


def main():
    print("=" * 50)
    print("Парсим Kiddies Kingdom (kiddies-kingdom.com)")
    print("=" * 50)
    product_urls, cat_pages = get_sitemap()
    wanted_slugs = {u.split("/")[3] for u in product_urls}
    wanted_slugs &= set(SLUG_TO_SITE_CAT) | set(DIRECT)
    pages = sorted(cat_pages[s] for s in wanted_slugs if s in cat_pages)
    print(f"Товаров в sitemap: {len(product_urls)}; категорий к обходу: {len(pages)}")

    cards = {}
    for i, url in enumerate(pages, 1):
        got = fetch_category(url)
        for c in got:
            cards.setdefault(c["id"], c)
        print(f"  [{i}/{len(pages)}] {url.rsplit('/', 1)[-1]}: {len(got)}")
        # Site sits behind an AWS WAF rate rule: ~30 quick big pages tripped it
        # (2026-12-17). Stay well under it — ~65 pages × 12s ≈ 13 min.
        time.sleep(12)
    print(f"Уникальных карточек: {len(cards)}")

    products = [p for p in (build_product(c) for c in cards.values()) if p]
    by_cat = {}
    for p in products:
        k = f"{p['category']} / {p['subcategory'] or '—'}"
        by_cat[k] = by_cat.get(k, 0) + 1
    for k, v in sorted(by_cat.items(), key=lambda x: -x[1]):
        print(f"  {k}: {v}")
    print(f"В наличии: {sum(p['in_stock'] for p in products)} из {len(products)}")

    if not DB_URL:
        print("DB_URL не задан — сухой прогон, в базу ничего не пишем.")
        return
    save_to_supabase(products)
    print("Готово!")


if __name__ == "__main__":
    main()
