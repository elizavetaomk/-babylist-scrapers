from datetime import datetime, timezone
import json
import re
import time
import os
import requests
import psycopg2
import psycopg2.extras

STORE_URL = "https://www.chicco.co.uk"
DB_URL = os.environ.get("DB_URL", "")

HEADERS = {"User-Agent": "Mozilla/5.0"}

SOURCE_STORE = "Chicco UK"
BRAND_DEFAULT = "Chicco"

# Chicco's site (Shopblocks platform, not Shopify) has no bulk products.json
# or sitemap of real SKUs — the sitemap only lists ~28 curated landing pages
# (bundles/collections), which themselves link out to the real per-product
# pages under varying category-name path prefixes (e.g. /cribs/..., /sleeping/...).
# So we crawl: seed pages from sitemap -> collect real product links from each
# -> scrape each product page individually using its twitter:data1 price meta tag
# (the only clean single-value price source found on this platform).

NON_PRODUCT_PREFIXES = {
    "products", "pages", "collections", "blogs", "cdn", "policies",
    "account", "cart", "checkout", "search", "rss", "sitemap.xml",
    "_panel", "apps",
}

CATEGORY_MAP = {
    "cribs":                    ("Kids Furniture", "Cribs & Cots"),
    "sleeping":                 ("Kids Furniture", "Cribs & Cots"),
    "crib-sheets":              ("Kids Furniture", "Crib Bedding"),
    "mattress-covers":          ("Kids Furniture", "Crib Bedding"),
    "mattresses":               ("Kids Furniture", "Crib Bedding"),
    "spares":                   ("Kids Furniture", "Crib Accessories"),
    "high-chairs":              ("High Chairs", None),
    "booster-seats":            ("High Chairs", "Booster Seats"),
    "rockers-and-bouncers":     ("Play & Development", "Rockers & Bouncers"),
    "tummy-pods":               ("Play & Development", "Tummy Time"),
    "new-born-projectors-o31z8n": ("Play & Development", "Projectors"),
    "bikes":                    ("Outdoor & Active", "Balance Bikes"),
    "meal-kits":                ("Nursing & Feeding", "Feeding Sets"),
    "skincare":                 ("Bathtime & Changing", "Skincare"),
}


def get(url):
    for attempt in range(3):
        try:
            r = requests.get(url, headers=HEADERS, timeout=25)
            if r.status_code == 200:
                return r.text
            if r.status_code == 429:
                time.sleep(5 * (attempt + 1))
                continue
            return ""
        except requests.RequestException:
            time.sleep(3)
    return ""


def strip_style_script(html):
    html = re.sub(r"<style.*?</style>", "", html, flags=re.S)
    html = re.sub(r"<script.*?</script>", "", html, flags=re.S)
    return html


def discover_product_urls():
    sitemap = get(f"{STORE_URL}/sitemap.xml")
    seed_urls = sorted(set(re.findall(r"https://www\.chicco\.co\.uk/products/[a-z0-9-]+", sitemap)))
    print(f"Стартовых витринных страниц из sitemap: {len(seed_urls)}")

    product_paths = set()
    for i, url in enumerate(seed_urls, 1):
        html = get(url)
        if not html:
            continue
        html_clean = strip_style_script(html)
        hrefs = re.findall(r'href="(/[a-z0-9-]+/[a-z0-9-]+)"', html_clean, re.I)
        for h in hrefs:
            prefix, slug = h.strip("/").split("/")
            if prefix in NON_PRODUCT_PREFIXES:
                continue
            product_paths.add(h.strip("/"))
        time.sleep(0.4)

    print(f"Найдено уникальных товарных страниц: {len(product_paths)}")
    return sorted(product_paths)


def unescape_entities(text):
    if not text:
        return text
    return (
        text.replace("&amp;", "&")
        .replace("&#39;", "'")
        .replace("&quot;", '"')
        .replace("&lt;", "<")
        .replace("&gt;", ">")
    )


def clean_html(html):
    """Strip tags but keep the structure the frontend's own formatter looks
    for (product-details.html's formatDescriptionHtml): bullet points as
    "\\n• ..." lines and paragraph breaks as blank lines — collapsing
    everything to one flat space-joined string loses list/paragraph
    structure the source HTML actually had."""
    if not html:
        return ""
    text = html

    def li_repl(m):
        inner = re.sub(r"<[^>]+>", " ", m.group(1))
        inner = re.sub(r"\s+", " ", inner).strip()
        return f"\n• {inner}" if inner else ""
    text = re.sub(r"<li[^>]*>(.*?)</li>", li_repl, text, flags=re.IGNORECASE | re.DOTALL)

    text = re.sub(r"</p>", "\n\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"[ \t]+", " ", text)
    lines = [ln.strip() for ln in text.split("\n")]

    cleaned = []
    for i, ln in enumerate(lines):
        if ln == "" and cleaned and cleaned[-1].startswith("• "):
            next_nonblank = next((l for l in lines[i + 1:] if l != ""), None)
            if next_nonblank is not None and next_nonblank.startswith("• "):
                continue
        cleaned.append(ln)

    text = "\n".join(cleaned)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return unescape_entities(text)[:2000]


def extract_full_description(html):
    """og:description is capped by Chicco's own site to ~160 chars (it's meant
    for social-share previews, not the full product copy) and cuts off
    mid-word. The complete text lives in the page's Product JSON-LD block —
    use that when present, fall back to og:description otherwise."""
    for block in re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("@type") == "Product" and data.get("description"):
            return clean_html(data["description"])
    desc_m = re.search(r'<meta property="og:description"[^>]*content="([^"]*)"', html)
    return clean_html(desc_m.group(1)) if desc_m else ""


# Every product page embeds a fixed-id gallery block (same id site-wide,
# it's a reused theme block, not per-page) that holds every real product
# photo — thumbnails for the full gallery, not just the single og:image.
GALLERY_BLOCK_ID = "product-images-dynamic_1661867588704"


def extract_gallery_images(html, main_image_url):
    main_hash = None
    m = re.search(r"images\.shopcdn\.co\.uk/([a-f0-9]{2}/[a-f0-9]{2}/[a-f0-9]{32})", main_image_url or "")
    if m:
        main_hash = m.group(1)

    start = html.find(f'id="{GALLERY_BLOCK_ID}"')
    chunk = html[start:start + 8000] if start != -1 else ""
    hashes = []
    for h in re.findall(r"images\.shopcdn\.co\.uk/([a-f0-9]{2}/[a-f0-9]{2}/[a-f0-9]{32})", chunk):
        if h not in hashes:
            hashes.append(h)

    if main_hash and main_hash in hashes:
        hashes.remove(main_hash)
    if main_hash:
        hashes.insert(0, main_hash)
    elif not hashes and main_image_url:
        return [main_image_url]

    return [
        f"https://images.shopcdn.co.uk/{h}/700x700/webp/fit?quality=80&compression=80"
        for h in hashes
    ]


AGE_BIRTH_RE = re.compile(
    r'\bfrom\s+(?:newborn|birth)\b|\bsuitable\s+from\s+(?:newborn|birth)\b|\bbirth\s+to\b|\(\s*from\s+birth'
    r'|\bnewborns?\b',
    re.IGNORECASE)
AGE_FROM_MONTHS_RE = re.compile(r'\bfrom\s+(\d{1,2})\s+months?\b', re.IGNORECASE)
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


DIM3_RE = re.compile(r'(\d+(?:\.\d+)?)\s*(?:cm)?\s*[x×]\s*(\d+(?:\.\d+)?)\s*(?:cm)?\s*[x×]\s*(\d+(?:\.\d+)?)\s*cm\b', re.IGNORECASE)
DIM2_RE = re.compile(r'(\d+(?:\.\d+)?)\s*(?:cm)?\s*[x×]\s*(\d+(?:\.\d+)?)\s*cm\b', re.IGNORECASE)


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


MATERIAL_NEGATION_RE = re.compile(r'\b(no|not|non[- ]|without|free\s+from|free\s+of|avoid(?:ing|s)?|excludes?|0\s*%|zero)\s*$', re.IGNORECASE)

MATERIAL_PATTERNS = [
    ('Organic Cotton', re.compile(r'\borganic\s+cotton\b', re.IGNORECASE)),
    ('Faux Leather', re.compile(r'\bfaux\s+leather\b', re.IGNORECASE)),
    ('Stainless Steel', re.compile(r'\bstainless\s+steel\b', re.IGNORECASE)),
    ('Leather', re.compile(r'\bleather\b', re.IGNORECASE)),
    ('Bamboo', re.compile(r'\bbamboo\b', re.IGNORECASE)),
    ('Terry Cotton', re.compile(r'\bterry\s+cotton\b', re.IGNORECASE)),
    ('Muslin', re.compile(r'\bmuslin\b', re.IGNORECASE)),
    ('Corduroy', re.compile(r'\bcorduroy\b', re.IGNORECASE)),
    ('Velvet', re.compile(r'\bvelvet\b', re.IGNORECASE)),
    ('Fleece', re.compile(r'\bfleece\b', re.IGNORECASE)),
    ('Canvas', re.compile(r'\bcanvas\b', re.IGNORECASE)),
    ('Linen', re.compile(r'\blinen\b', re.IGNORECASE)),
    ('Jersey Cotton', re.compile(r'\bjersey\s+cotton\b', re.IGNORECASE)),
    ('Wool', re.compile(r'\bwool\b', re.IGNORECASE)),
    ('Cotton', re.compile(r'\bcotton\b', re.IGNORECASE)),
    ('Silicone', re.compile(r'\bsilicone\b', re.IGNORECASE)),
    ('Wood', re.compile(r'\bwood(?:en)?\b', re.IGNORECASE)),
    ('Plush', re.compile(r'\bplush\b', re.IGNORECASE)),
    ('Polyester', re.compile(r'\bpolyester\b', re.IGNORECASE)),
    ('Plastic', re.compile(r'\bplastic\b', re.IGNORECASE)),
]


def extract_material(text):
    if not text:
        return None
    for label, pattern in MATERIAL_PATTERNS:
        m = pattern.search(text)
        if not m:
            continue
        start = max(0, m.start() - 25)
        preceding = text[start:m.start()]
        if MATERIAL_NEGATION_RE.search(preceding):
            continue
        after = text[m.end():m.end() + 10]
        if re.match(r'^[\s-]*free\b', after, re.IGNORECASE):
            continue
        if label == 'Wool' and re.search(r'cotton\s+$', text[max(0, m.start() - 8):m.start()], re.IGNORECASE):
            continue
        return label
    return None


def process_product(path):
    url = f"{STORE_URL}/{path}"
    html = get(url)
    if not html:
        return None

    title_m = re.search(r'<meta property="og:title"[^>]*content="([^"]*)"', html)
    if not title_m:
        return None
    # og:title is "Product Name | Chicco" or sometimes "Product Name | Category | Chicco" —
    # the product name is always everything before the first "|".
    title = unescape_entities(title_m.group(1).split("|")[0]).strip()

    image_m = re.search(r'<meta property="og:image"[^>]*content="([^"]*)"', html)
    image_url = image_m.group(1).replace("&amp;", "&") if image_m else ""
    all_images = extract_gallery_images(html, image_url)

    description = extract_full_description(html)
    age_min_months = extract_age_min_months(f"{title} {description}")
    dimensions_cm = extract_dimensions_cm(f"{title} {description}")
    material = extract_material(f"{title} {description}")

    price_m = re.search(r'<meta name="twitter:data1"[^>]*content="([^"]*)"', html)
    if not price_m or "£" not in price_m.group(1):
        return None
    price_current = price_m.group(1).strip()

    in_stock = "<p>Out of stock.</p>" not in html
    availability = "in_stock" if in_stock else "out_of_stock"

    prefix = path.split("/")[0]
    category, subcategory = CATEGORY_MAP.get(prefix, ("Kids Furniture", None))
    # The Tummy Pod is also listed under the generic "/toys/" path (not just
    # its own "/tummy-pods/" path, which is already mapped above), where it
    # falls through to the "Kids Furniture" default — it's a playmat, not
    # furniture.
    if prefix not in CATEGORY_MAP and "tummy pod" in title.lower():
        category, subcategory = "Play & Development", "Tummy Time"

    product_type = None
    if subcategory == "Crib Bedding":
        # Crib Bedding mixes fitted sheets, bedding sets, bedspreads,
        # pillowcases, mattress covers and standalone mattresses — genuinely
        # different product types that "similar products" shouldn't
        # cross-match. Most specific check first.
        # "Crib Set"/"Cot Set (N Pieces)" sounds like a coordinated multi-item
        # set but Chicco's own product text (and URL slugs —
        # "chicco-crib-sheets-...") confirm these are just N identical
        # fitted sheets, not a sheet+pillowcase/duvet set like Avery Row's
        # actual "Bedding Set" — check "sheet" first.
        title_l = title.lower()
        if "mattress cover" in title_l:
            product_type = "Mattress Cover"
        elif "sheet" in title_l:
            product_type = "Fitted Sheet"
        elif "bedding set" in title_l:
            product_type = "Bedding Set"
        elif "bedspread" in title_l:
            product_type = "Bedspread"
        elif "pillowcase" in title_l:
            product_type = "Pillowcase"
        elif "crib set" in title_l or "cot set" in title_l:
            product_type = "Fitted Sheet"
        elif "mattress" in title_l:
            product_type = "Mattress"

    return {
        "external_id":    f"chicco-{path.replace('/', '-')}",
        "name":           title[:250],
        "brand":          BRAND_DEFAULT,
        "source_store":   SOURCE_STORE,
        "image_url":      image_url,
        "images":         all_images,
        "image_hover_url": all_images[1] if len(all_images) > 1 else None,
        "product_url":    url,
        "category_url":   f"{STORE_URL}/{prefix}",
        "last_seen_at":   datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "category":       category,
        "subcategory":    subcategory,
        "product_type":   product_type,
        "discount_type":  "none",
        "price_current":  price_current,
        "price_original": None,
        "currency":       "GBP",
        "availability":   availability,
        "in_stock":       in_stock,
        "description":    description,
        "age_min_months": age_min_months,
        "dimensions_cm":  dimensions_cm,
        "material":       material,
    }


def save_to_supabase(products):
    in_stock_list = [p for p in products if p.get("availability") == "in_stock"]
    valid_ids = [p["external_id"] for p in in_stock_list]

    print(f"Товаров для сохранения: {len(in_stock_list)}")

    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()

    cur.execute("SELECT COUNT(*) FROM products WHERE source_store = %s", (SOURCE_STORE,))
    existing_count = cur.fetchone()[0]
    if len(in_stock_list) == 0 and existing_count > 0:
        print(
            f"ВНИМАНИЕ: 0 товаров помечены как in_stock, но в БД сейчас "
            f"{existing_count} товаров {SOURCE_STORE}. Похоже на сбой скрапинга — "
            f"пропускаем удаление и обновление, чтобы не стереть каталог."
        )
        cur.close()
        conn.close()
        return

    if valid_ids:
        cur.execute(
            "DELETE FROM products WHERE source_store = %s AND external_id != ALL(%s)",
            (SOURCE_STORE, valid_ids),
        )
        print(f"Удалено устаревших: {cur.rowcount} записей")

    if in_stock_list:
        upsert_query = """
            INSERT INTO products (
                external_id, name, brand, source_store,
                image_url, images, image_hover_url, product_url, category_url,
                last_seen_at, category, subcategory, product_type, discount_type,
                price_current, price_original, currency,
                availability, in_stock, description, age_min_months,
                dimensions_cm, material, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(image_hover_url)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(product_type)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s, %(age_min_months)s,
                %(dimensions_cm)s, %(material)s, NOW()
            )
            ON CONFLICT (external_id) DO UPDATE SET
                name            = EXCLUDED.name,
                brand           = EXCLUDED.brand,
                source_store    = EXCLUDED.source_store,
                image_url       = CASE WHEN products.image_url_override THEN products.image_url ELSE EXCLUDED.image_url END,
                images          = CASE WHEN products.image_url_override THEN products.images ELSE EXCLUDED.images END,
                image_hover_url = CASE WHEN products.image_url_override THEN products.image_hover_url ELSE EXCLUDED.image_hover_url END,
                product_url     = EXCLUDED.product_url,
                category_url    = EXCLUDED.category_url,
                last_seen_at    = EXCLUDED.last_seen_at,
                category        = CASE WHEN products.category_override THEN products.category ELSE EXCLUDED.category END,
                subcategory     = CASE WHEN products.category_override THEN products.subcategory ELSE EXCLUDED.subcategory END,
                product_type    = CASE WHEN products.category_override THEN products.product_type ELSE EXCLUDED.product_type END,
                discount_type   = EXCLUDED.discount_type,
                price_current   = EXCLUDED.price_current,
                price_original  = EXCLUDED.price_original,
                currency        = EXCLUDED.currency,
                availability    = EXCLUDED.availability,
                in_stock        = EXCLUDED.in_stock,
                description     = EXCLUDED.description,
                age_min_months  = COALESCE(EXCLUDED.age_min_months, products.age_min_months),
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
    print("Парсим Chicco UK")
    print("=" * 50)

    product_paths = discover_product_urls()

    products = []
    for i, path in enumerate(product_paths, 1):
        p = process_product(path)
        if p:
            products.append(p)
        if i % 10 == 0:
            print(f"  {i}/{len(product_paths)}...")
        time.sleep(0.4)

    print(f"Успешно обработано: {len(products)} товаров")

    by_cat = {}
    for p in products:
        by_cat.setdefault(p["category"], 0)
        by_cat[p["category"]] += 1
    for cat, cnt in sorted(by_cat.items()):
        print(f"  {cat}: {cnt}")

    save_to_supabase(products)
    print("Готово!")


if __name__ == "__main__":
    main()
