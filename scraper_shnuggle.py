from datetime import datetime, timezone
import re
import time
import os
import requests
import psycopg2
import psycopg2.extras
from scraper_specs import extract_age_min_months, extract_dimensions_cm, extract_material

STORE_URL = "https://www.shnuggle.com"
PRODUCTS_API = f"{STORE_URL}/products.json"

DB_URL = os.environ.get("DB_URL", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")

HEADERS = {"User-Agent": "Mozilla/5.0"}

SOURCE_STORE = "Shnuggle"
BRAND_DEFAULT = "Shnuggle"

# Placeholder/non-comparable listings: generic "email us for spare parts" SKUs,
# a gift voucher (not a physical product) and a free, long-expired promo item
# ("order before 7th February 2022").
SKIP_HANDLES = {
    "spare-part", "spare-part-2", "shnuggle-e-gift-voucher",
    "safety-strap-for-shnuggle-bath-stand",
}

BATH_ACCESSORY_KW = (
    "jug", "brush", "sponge", "thermometer", "backrest", "strap",
    "caddy", "plug", "stand", "support", "bath feet",
)


def resize_shopify_image(url):
    """Requests a smaller rendition from Shopify's CDN instead of the
    full-size original — product cards only ever display these at a few
    hundred px wide, but the raw CDN URL can be 300-800KB+ per image."""
    if not url:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}width=600&format=pjpg"


def classify(title, tags, vendor):
    """Shnuggle's own site organises everything under three loose buckets
    (Bath, Sleep, Change) that don't map 1:1 onto the catalogue's categories,
    and product titles mix the real product name with marketing subtitles
    after a "|" separator (e.g. "Eco Baby Bath | ... Built In ... Backrest" —
    the tub itself, not a backrest accessory). Keyword checks that need to
    tell "the tub" from "an accessory for the tub" only look at the text
    before the first "|" (the actual product name) for that distinction;
    broader checks (is this sleep/bath-related at all) also look at tags,
    since several accessory listings don't repeat "bath"/"crib" in the title
    itself (tags carry it instead)."""
    t = title.lower()
    tags_l = [g.lower() for g in (tags or [])]
    hay = t + " " + " ".join(tags_l)
    core = t.split("|")[0].strip()
    is_bundle = vendor == "Fast Bundle" or "bundle" in t or "bundle" in tags_l

    if is_bundle:
        if any(k in hay for k in ("crib", "cot", "moses")):
            return "Kids Furniture", "Bundle", None
        return "Bathtime & Changing", "Bundle", None

    # Sleep — bedside crib / Air Lite family.
    if "bedside crib" in hay or "air lite" in hay:
        if "mattress board" in hay or ("board" in t and "mattress" in t):
            return "Kids Furniture", "Bedside Cribs", None
        if "fitted sheet" in t or "waterproof sheet" in t:
            return "Kids Furniture", "Crib Bedding", "Fitted Sheet"
        if "mattress" in t:
            return "Kids Furniture", "Crib Bedding", "Mattress"
        return "Kids Furniture", "Bedside Cribs", None

    # Sleep — Moses baskets.
    if "moses" in hay:
        if "mattress" in t:
            return "Kids Furniture", "Crib Bedding", "Mattress"
        if "waterproof sheet" in t:
            return "Kids Furniture", "Crib Bedding", "Fitted Sheet"
        return "Kids Furniture", "Moses Baskets", None

    # Sleep — Air Cot / general cots.
    if "air cot" in t or re.search(r"\bcot\b", hay):
        if "mattress board" in hay or ("board" in t and "mattress" in t):
            return "Kids Furniture", "Cribs & Cots", None
        if "mattress" in t:
            return "Kids Furniture", "Crib Bedding", "Mattress"
        if "waterproof sheet" in t:
            return "Kids Furniture", "Crib Bedding", "Fitted Sheet"
        return "Kids Furniture", "Cribs & Cots", None

    if "nightlight" in hay:
        return "Kids Furniture", "Crib Accessories", None

    # Change.
    if "changing" in t and "mat" in t:
        return "Bathtime & Changing", "Changing Mats", None
    if "towel" in t:
        return "Bathtime & Changing", "Hooded Towels", None
    if "potty" in t:
        return "Bathtime & Changing", "Potty Training", None
    if "nappy bin" in hay:
        return "Bathtime & Changing", "Nappy Bins", None

    # Bath — toys before accessories, since a "Bath Toy Drying Caddy" would
    # otherwise match the accessory "caddy" keyword first.
    if any(k in t for k in ("bath toy", "boat", "wishy", "stick 'n' play", "stick n play")):
        return "Bathtime & Changing", "Bath Toys", None

    # Bath — accessory vs. the tub itself. Checked against `core` (text
    # before the first "|") so a tub's marketing subtitle mentioning
    # "Backrest"/"Support" as a built-in feature doesn't get it misfiled
    # as the accessory sold separately.
    if any(k in core for k in BATH_ACCESSORY_KW):
        return "Bathtime & Changing", "Bath Accessories", None
    if "baby bath" in core or "toddler bath" in core or "bathtub" in core:
        return "Bathtime & Changing", "Baby Baths", None
    if "bath" in hay:
        return "Bathtime & Changing", "Bath Accessories", None

    return "Bathtime & Changing", None, None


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
    return text[:2000]


MARKETING_PHRASES = [
    "shop now", "buy now", "order now", "available at", "visit our", "visit us",
    "discover our", "explore our", "find out more", "click here", "learn more at",
    "add to cart", "add to bag", "purchase", "free delivery", "free shipping",
    "shnuggle.com", "shnuggle.co.uk",
]


def is_marketing_copy(text):
    if not text or len(text.strip()) < 30:
        return True
    return any(phrase in text.lower() for phrase in MARKETING_PHRASES)


def generate_description(name, raw_description, category):
    import anthropic
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    prompt = (
        f"You are writing product descriptions for a UK baby gear comparison website.\n\n"
        f"Product: {name}\n"
        f"Category: {category}\n"
        f"Original text from the retailer: {raw_description}\n\n"
        f"Write a factual, neutral product description (2-3 sentences) that:\n"
        f"- Describes what the product is, its materials and key features\n"
        f"- Does NOT mention the store, buying, shopping, gifting occasions, or prices\n"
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


def enrich_descriptions(products):
    if not ANTHROPIC_API_KEY:
        print("ANTHROPIC_API_KEY не задан — пропускаем генерацию описаний.")
        return products
    needs_gen = [p for p in products if is_marketing_copy(p.get("description", ""))]
    if not needs_gen:
        print("Все описания выглядят нормально, генерация не нужна.")
        return products
    print(f"Генерируем описания для {len(needs_gen)} товаров...")
    for i, p in enumerate(needs_gen, 1):
        try:
            p["description"] = generate_description(
                p.get("name", ""), p.get("description", ""), p.get("category", ""),
            )
        except Exception as e:
            print(f"  Ошибка для «{p.get('name', '')}»: {e}")
        if i % 10 == 0:
            print(f"  {i}/{len(needs_gen)}...")
        time.sleep(0.3)
    print("Генерация описаний завершена.")
    return products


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


# Options whose variants are different amounts of the same thing (e.g. wipes:
# "Single Pack - 60 Wipes" at £2.59 vs "12 Pack - 720 Wipes" at £29.99). Those
# are different products to a shopper, so each variant becomes its own
# product — merged, the card showed the single pack's price against the
# 12-pack's price as a fake "91% off" (2026-12-14). Colour options stay merged.
PACK_OPTION_RE = re.compile(r"quantity|pack|count", re.I)


def slugify(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def split_pack_variants(p):
    """One raw product per pack-size variant; anything else is returned as is.
    The cheapest variant keeps the original external_id so existing links
    and favourites keep working."""
    variants = p.get("variants", [])
    options = p.get("options", [])
    if len(variants) < 2 or len(options) != 1 or not PACK_OPTION_RE.search(options[0].get("name", "")):
        return [p]
    if len({v.get("price") for v in variants}) < 2:  # e.g. "3 Pack Design" = prints, same price
        return [p]
    cheapest = min(variants, key=lambda v: float(v.get("price") or 1e9))
    out = []
    for v in variants:
        q = dict(p)
        q["variants"] = [v]
        q["title"] = f"{p.get('title', '')} - {v.get('title', '')}"
        q["_id_suffix"] = "" if v is cheapest else "--" + slugify(v.get("title", ""))
        q["_variant_id"] = v.get("id")
        img = (v.get("featured_image") or {}).get("src")
        if img:
            q["images"] = [{"src": img}] + [i for i in p.get("images", []) if i.get("src") != img]
        out.append(q)
    return out


# Standalone carrycot / Moses basket stands are accessories, not products
# worth comparing (user, 2026-12-15: "такие товары нам не нужны" about a
# Noordi Carrycot Stand filed under Pushchairs > Carrycots). Sets that
# include the basket/carrycot ("Moses Basket & Stand", "... with Rocking
# Stand", "Stand Set/Bundle") are real products and stay.
STAND_ONLY_RE = re.compile(r"\b(?:carry\s*cot|bassinet|moses(?:\s+basket)?)\s+(?:rocking\s+|folding\s+)?stand\b|\bmistand\b|\bcar\s*seat\s+stand\b", re.IGNORECASE)
STAND_COMBO_RE = re.compile(
    r"\b(?:basket|carry\s*cot|bassinet|crib)\s*(?:&|\+|and)\s*(?:\w+\s+)?stand\b"
    r"|\bstand\s+(?:set|bundle)\b|\bwith\s+(?:a\s+|rocking\s+|folding\s+)?stand\b",
    re.IGNORECASE,
)


def is_stand_only(title):
    return bool(STAND_ONLY_RE.search(title or "")) and not STAND_COMBO_RE.search(title or "")


def process_product(p):
    handle = p.get("handle", "")
    if handle in SKIP_HANDLES:
        return None

    title = p.get("title", "")
    if is_stand_only(title):
        return None
    vendor = p.get("vendor", "")
    tags = p.get("tags", [])

    variants = p.get("variants", [])
    available_variants = [v for v in variants if v.get("available")]
    in_stock = len(available_variants) > 0
    availability = "in_stock" if in_stock else "out_of_stock"

    source_variants = available_variants if available_variants else variants
    prices = [float(v["price"]) for v in source_variants if v.get("price")]
    price_current = f"£{min(prices):.2f}" if prices else None

    if not price_current:
        return None

    compare_prices = [
        float(v["compare_at_price"])
        for v in source_variants
        if v.get("compare_at_price") and v.get("price") and float(v["price"]) == min(prices)
    ]
    price_original = f"£{max(compare_prices):.2f}" if compare_prices and max(compare_prices) > min(prices) else None
    discount_type = "sale" if price_original and max(compare_prices) > min(prices) else "none"

    images = p.get("images", [])
    image_url = resize_shopify_image(images[0]["src"]) if images else ""
    all_images = [resize_shopify_image(img["src"]) for img in images if img.get("src")]

    description = clean_html(p.get("body_html", ""))
    category, subcategory, product_type = classify(title, tags, vendor)
    search_text = f"{title} {description}"
    age_min_months = extract_age_min_months(search_text)
    dimensions_cm = extract_dimensions_cm(search_text)
    material = extract_material(search_text)

    return {
        "external_id":    f"shnuggle-{handle}{p.get('_id_suffix', '')}",
        "name":           title[:250],
        # The site sells third-party bundle SKUs under a "Fast Bundle" app
        # vendor — every product here is still a Shnuggle product/bundle.
        "brand":          BRAND_DEFAULT,
        "source_store":   SOURCE_STORE,
        "image_url":      image_url,
        "images":         all_images[:10],
        "image_hover_url": all_images[1] if len(all_images) > 1 else None,
        "product_url":    f"{STORE_URL}/products/{handle}" + (f"?variant={p['_variant_id']}" if p.get("_variant_id") else ""),
        "category_url":   f"{STORE_URL}/collections/all",
        "last_seen_at":   datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "category":       category,
        "subcategory":    subcategory,
        "product_type":   product_type,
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
    print("Парсим Shnuggle")
    print("=" * 50)

    raw_products = get_all_products()
    print(f"Всего из API: {len(raw_products)}")

    products = []
    for raw in raw_products:
        for p in split_pack_variants(raw):
            processed = process_product(p)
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

    products = enrich_descriptions(products)
    save_to_supabase(products)
    print("Готово!")


if __name__ == "__main__":
    main()
