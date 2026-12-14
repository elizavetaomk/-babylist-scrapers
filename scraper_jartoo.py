from datetime import datetime, timezone
import html as html_lib
import re
import time
import os
import requests
import psycopg2
import psycopg2.extras
from scraper_specs import extract_age_min_months, extract_dimensions_cm, extract_material

STORE_URL = "https://jartoo.com"
PRODUCTS_API = f"{STORE_URL}/products.json"

DB_URL = os.environ.get("DB_URL", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")

HEADERS = {"User-Agent": "Mozilla/5.0"}

SOURCE_STORE = "Jartoo"
BRAND_DEFAULT = "Jartoo"

# Not baby-monitor products despite being sold on the same store: a general
# adult body-composition scale (out of scope for a baby/nursery catalogue)
# and two accessories for a heated blanket that isn't itself sold here.
SKIP_KEYWORDS = ("scale", "heated blanket")


def get_usd_to_gbp_rate():
    """Jartoo is a US store (Irvine, CA) — every price on the site is
    natively USD, with only a live currency-converter widget for display
    (Shopify.currency shows "active":"USD","rate":"1.0" — not a real
    merchant-set GBP price list like every other store in this catalogue).
    Converting at scrape time keeps prices roughly current even though,
    unlike every other store here, they're not the retailer's own £ price."""
    try:
        r = requests.get("https://api.frankfurter.app/latest?from=USD&to=GBP", timeout=15)
        r.raise_for_status()
        return r.json()["rates"]["GBP"]
    except Exception as e:
        print(f"Не удалось получить курс USD->GBP ({e}), используем запасной курс 0.75")
        return 0.75


def resize_shopify_image(url):
    """Requests a smaller rendition from Shopify's CDN instead of the
    full-size original — product cards only ever display these at a few
    hundred px wide, but the raw CDN URL can be 300-800KB+ per image."""
    if not url:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}width=600&format=pjpg"


# Jartoo's raw titles are Amazon-listing style keyword dumps (160-190
# characters — range, resolution, battery capacity, AI features all jammed
# into the name), which renders badly as a page <h1> or catalog card title.
# A generic "cut at the first spec-looking phrase" regex was tried and
# rejected — it silently dropped genuine differentiators like "2 Cameras"
# for SKUs where that phrase happens to sit after the cut point, making two
# distinct products display an identical shortened name. Hand-curated
# per-handle instead, since the catalogue is small and stable; new products
# without an override keep their (still long but truthful) raw title rather
# than risk this again.
NAME_OVERRIDES = {
    "baby-monitor-with-2-cameras-include-floor-stand-mount": "Jartoo 2K Video Baby Monitor with 2 Cameras & Floor Stand Mount",
    "jartoo-baby-monitor-with-floor-stand-mount": "Jartoo 2K Video Baby Monitor with Floor Stand Mount",
    "2k-video-baby-monitor-with-2-cameras-and-clip-mount": "Jartoo 2K Video Baby Monitor with 2 Cameras & Clip Mount",
    "jartoo-2k-video-baby-monitor-with-clip-mount": "Jartoo 2K Video Baby Monitor with Clip Mount",
    "dual-mode-smart-baby-monitor-2-cameras-with-mount-jbm550": "Jartoo Dual-Mode Smart Baby Monitor with 2 Cameras & Clip Mount",
    "dual-mode-smart-baby-monitor-with-mount-jbm550": "Jartoo Smart Baby Monitor with Camera & Mount (Hybrid Wi-Fi)",
    "best-safety-long-range-baby-video-audio-monitor-2-camera-split-2k-hd-screen-no-wifi": "Jartoo 2K Video Baby Monitor with 2 Cameras",
    "best-baby-monitor-without-wifi-video-camera-audio-hd-2k-screen-smart-cry-sensor-safety-sleep": "Jartoo 2K Video Baby Monitor",
    "camera-for-dual-mode-smart-baby-monitor-jbm550": "Jartoo Smart Camera with Clip Mount (for JBM550)",
    "jartoo-universal-baby-monitor-floor-stand-holder-mount": "Jartoo Universal Floor Stand Mount",
    "jartoo-2k-video-5-5-full-hd-screen-monitor-only": "Jartoo 2K Video Monitor — Screen Only",
    "jartoo-universal-baby-monitor-clip-mount": "Jartoo Universal Clip Mount",
    "jartoo-2k-video-baby-monitor-add-on-camera": "Jartoo 2K Video Monitor Add-On Camera",
}


def clean_name(title, handle):
    return NAME_OVERRIDES.get(handle, title)


def classify(title):
    t = title.lower()
    if any(k in t for k in SKIP_KEYWORDS):
        return None

    if "add-on camera" in t or "add on camera" in t or "for jbm" in t:
        return "Baby Monitors", "Add-on Cameras"

    # "...Baby Monitor Floor Stand Holder Mount..." / "...Monitor Clip
    # Mount..." — "Monitor" here is a modifier of the accessory ("a mount
    # for a baby monitor"), not the head noun. Checked as an adjacent
    # compound before the broader "monitor in core" check below, which
    # would otherwise treat these as the monitor unit itself.
    if re.search(r"monitor\s+(floor\s+stand|stand|holder|mount|clip)", t):
        return "Baby Monitors", "Mounts & Stands"

    # Everything else: "Monitor" as the head noun of the product name
    # (before any comma — the part after it is a features list, e.g.
    # "...Baby Monitor, Floor Stand Mount Included, 3000ft Long Range...")
    # means this IS the monitor unit, "Mount"/"Stand" mentioned later is
    # just a bundled inclusion.
    core = t.split(",")[0].strip()
    if "monitor" in core:
        return "Baby Monitors", "Video Monitors"
    if any(k in t for k in ("mount", "stand", "holder")):
        return "Baby Monitors", "Mounts & Stands"
    if "camera" in t:
        return "Baby Monitors", "Video Monitors"
    return "Baby Monitors", None


def clean_html(html):
    """Strip tags but keep the structure the frontend's own formatter looks
    for (product-details.html's formatDescriptionHtml): bullet points as
    "\\n• ..." lines and paragraph breaks as blank lines. Most Jartoo
    listings use standard (Amazon-style) <ul><li> markup, handled the same
    way as every other scraper; a couple of accessory listings instead use
    "【Label】text<br>" with no <li> at all — converted into the same "• "
    line format so those don't collapse into one unstructured paragraph."""
    if not html:
        return ""
    text = html

    def li_repl(m):
        inner = re.sub(r"<[^>]+>", " ", m.group(1))
        inner = re.sub(r"\s+", " ", inner).strip()
        return f"\n• {inner}" if inner else ""
    text = re.sub(r"<li[^>]*>(.*?)</li>", li_repl, text, flags=re.IGNORECASE | re.DOTALL)

    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<p[^>]*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"(?:^|\n)\s*(?=【)", "\n• ", text)

    text = re.sub(r"</p>", "\n\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_lib.unescape(html_lib.unescape(text))
    text = re.sub(r"[ \t]+", " ", text)
    lines = [ln.strip() for ln in text.split("\n")]

    # Jartoo's own bullets each open with a "[Label]"/"【Label】" mini-heading
    # (e.g. "[No Details is Spared with 360 Degree View] Equipped with a 2K
    # camera..."), which rendered as literal, ugly bracket characters on the
    # product page. Convert the label into "**Label.**" markdown instead —
    # formatDescriptionHtml on product-details.html bolds it — matching how
    # feature bullets read on the rest of the site.
    def bold_label(line):
        m = re.match(r"^(•\s*)[\[【]([^\]】]+)[\]】]\s*(.*)$", line)
        if not m:
            return line
        prefix, label, rest = m.groups()
        label = label.strip().rstrip(".")
        rest = rest.strip()
        return f"{prefix}**{label}.** {rest}" if rest else f"{prefix}**{label}.**"
    lines = [bold_label(ln) for ln in lines]

    cleaned = []
    for i, ln in enumerate(lines):
        if ln == "" and cleaned and cleaned[-1].startswith("• "):
            next_nonblank = next((l for l in lines[i + 1:] if l != ""), None)
            if next_nonblank is not None and next_nonblank.startswith("• "):
                continue
        cleaned.append(ln)

    text = "\n".join(cleaned)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:2000]


def get_all_products():
    products = []
    page = 1
    while True:
        for attempt in range(5):
            r = requests.get(
                f"{PRODUCTS_API}?limit=250&page={page}",
                headers=HEADERS,
                timeout=30,
            )
            if r.status_code == 429:
                wait = 30 * (attempt + 1)
                print(f"  Rate limit (429), ждём {wait}с...")
                time.sleep(wait)
                continue
            r.raise_for_status()
            break
        else:
            raise Exception("Rate limit не снялся после 5 попыток")
        batch = r.json().get("products", [])
        if not batch:
            break
        products.extend(batch)
        print(f"  Страница {page}: {len(batch)} товаров")
        # Termination relies solely on "if not batch: break" above now —
        # NOT "if len(batch) < limit: break". Shopify's page count can
        # legitimately come up one or two short of the requested limit on a
        # page that still isn't the last one (found 2026-10-20: Natural Baby
        # Shower and Samuel Johnston both returned exactly 249 on page 1,
        # one short of the 250 limit, while page 2 had 250 more — the old
        # check stopped there and the delete-logic then wiped out ~97% of
        # each store's real, still-live catalogue as "no longer valid").
        page += 1
        time.sleep(1)
    return products


def process_product(p, usd_to_gbp):
    handle = p.get("handle", "")
    title = p.get("title", "")

    classified = classify(title)
    if classified is None:
        return None
    category, subcategory = classified

    variants = p.get("variants", [])
    available_variants = [v for v in variants if v.get("available")]
    in_stock = len(available_variants) > 0
    availability = "in_stock" if in_stock else "out_of_stock"

    source_variants = available_variants if available_variants else variants
    prices_usd = [float(v["price"]) for v in source_variants if v.get("price")]
    if not prices_usd:
        return None
    price_current = f"£{min(prices_usd) * usd_to_gbp:.2f}"

    # Several listings have compare_at_price = "0.00" (not "no discount", a
    # literal zero) — only treat it as a real original price if it's above
    # the current price.
    compare_prices_usd = [
        float(v["compare_at_price"])
        for v in source_variants
        if v.get("compare_at_price") and v.get("price") and float(v["price"]) == min(prices_usd) and float(v["compare_at_price"]) > 0
    ]
    price_original = None
    discount_type = "none"
    if compare_prices_usd and max(compare_prices_usd) > min(prices_usd):
        price_original = f"£{max(compare_prices_usd) * usd_to_gbp:.2f}"
        discount_type = "sale"

    images = p.get("images", [])
    image_url = resize_shopify_image(images[0]["src"]) if images else ""
    all_images = [resize_shopify_image(img["src"]) for img in images if img.get("src")]

    description = clean_html(p.get("body_html", ""))
    search_text = f"{title} {description}"
    age_min_months = extract_age_min_months(search_text)
    dimensions_cm = extract_dimensions_cm(search_text)
    material = extract_material(search_text)

    return {
        "external_id":    f"jartoo-{handle}",
        "name":           clean_name(title, handle)[:250],
        "brand":          BRAND_DEFAULT,
        "source_store":   SOURCE_STORE,
        "image_url":      image_url,
        "images":         all_images[:10],
        "image_hover_url": all_images[1] if len(all_images) > 1 else None,
        "product_url":    f"{STORE_URL}/products/{handle}",
        "category_url":   f"{STORE_URL}/collections/all",
        "last_seen_at":   datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "category":       category,
        "subcategory":    subcategory,
        "product_type":   None,
        "discount_type":  discount_type,
        "price_current":  price_current,
        "price_original": price_original,
        "currency":       "GBP",
        "availability":   availability,
        "in_stock":       in_stock,
        "description":    description,
        "age_min_months":  age_min_months,
        "dimensions_cm":  dimensions_cm,
        "material":       material,
    }


def save_to_supabase(products):
    in_stock_list = [p for p in products if p.get("availability") == "in_stock"]
    valid_ids = [p["external_id"] for p in in_stock_list]

    print(f"Товаров для сохранения: {len(in_stock_list)}")

    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()

    # Защита от массового удаления при сбое скрапинга — если новых in_stock товаров 0,
    # а в БД сейчас есть товары этого магазина, это почти наверняка сбой скрапинга,
    # а не реальная распродажа всего ассортимента за ночь.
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
                image_url, images, product_url, category_url,
                last_seen_at, category, subcategory, product_type, discount_type,
                price_current, price_original, currency,
                availability, in_stock, description, image_hover_url,
                age_min_months, dimensions_cm, material, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(product_type)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s, %(image_hover_url)s,
                %(age_min_months)s, %(dimensions_cm)s, %(material)s, NOW()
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
    print("Парсим Jartoo")
    print("=" * 50)

    usd_to_gbp = get_usd_to_gbp_rate()
    print(f"Курс USD->GBP: {usd_to_gbp:.4f}")

    raw_products = get_all_products()
    print(f"Всего из API: {len(raw_products)}")

    products = []
    for p in raw_products:
        processed = process_product(p, usd_to_gbp)
        if processed:
            products.append(processed)

    print(f"После фильтрации: {len(products)} товаров")

    by_bucket = {}
    for p in products:
        key = f"{p['category']} / {p['subcategory'] or '(без подкатегории)'}"
        by_bucket.setdefault(key, 0)
        by_bucket[key] += 1
    for bucket, cnt in sorted(by_bucket.items()):
        print(f"  {bucket}: {cnt}")

    save_to_supabase(products)
    print("Готово!")


if __name__ == "__main__":
    main()
