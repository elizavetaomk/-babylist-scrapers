from datetime import datetime, timezone
from urllib.parse import urlparse
import hashlib
import io
import re
import time
import json
import os
import requests
import psycopg2
import psycopg2.extras
from concurrent.futures import ThreadPoolExecutor, as_completed

SITEMAP_INDEX_URL = "https://www.bugaboo.com/gb-en/sitemap_index.xml"
PRODUCTS_CACHE = "products_cache.json"

DB_URL = os.environ.get("DB_URL", "")

# Получить ключ можно на console.anthropic.com
# Можно задать через переменную окружения: export ANTHROPIC_API_KEY="sk-ant-..."
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")

# Bugaboo's own CDN (Salesforce Commerce Cloud "demandware.static") ignores
# every standard resize query param (?sw=, ?w=, ?dw=...) — it only ever
# serves the full original (seen up to ~4.8MB per image). Every other
# scraper resizes via a CDN URL trick; Bugaboo has none available, so we
# download the original once, downscale it ourselves and re-host the result
# in Supabase Storage's public "assets" bucket. Needs elevated access
# (bucket write is blocked for the anon key by RLS), hence the service key.
SUPABASE_URL = "https://khhjsjiltmtrrrkaghif.supabase.co"
SUPABASE_SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")
IMAGE_MAX_DIMENSION = 600
IMAGE_BUCKET_PATH = "bugaboo-products"

HEADERS = {"User-Agent": "Mozilla/5.0"}
SKIP_CATEGORIES = {"Parts"}

MARKETING_PHRASES = [
    "shop now", "buy now", "order now", "available at", "visit our", "visit us",
    "discover our", "discover all", "explore our", "find out more", "click here", "learn more at",
    "bugaboo store", "bugaboo.com", "our website", "our range", "our collection",
    "add to cart", "add to bag", "purchase", "free delivery", "free shipping",
]


def is_marketing_copy(text):
    if not text or len(text.strip()) < 30:
        return True
    text_lower = text.lower()
    return any(phrase in text_lower for phrase in MARKETING_PHRASES)


def generate_description(name, raw_description, category):
    try:
        import anthropic
    except ImportError:
        raise RuntimeError("Установи библиотеку: pip install anthropic")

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


def enrich_descriptions(products):
    if not ANTHROPIC_API_KEY:
        print("ANTHROPIC_API_KEY не задан — пропускаем генерацию описаний.")
        return products

    needs_gen = [p for p in products if is_marketing_copy(p.get("description", ""))]
    if not needs_gen:
        print("Все описания выглядят нормально, генерация не нужна.")
        return products

    print(f"Генерируем описания через Claude API для {len(needs_gen)} товаров...")
    for i, p in enumerate(needs_gen, 1):
        try:
            p["description"] = generate_description(
                p.get("name", ""),
                p.get("description", ""),
                p.get("category", ""),
            )
        except Exception as e:
            print(f"  Ошибка для «{p.get('name', '')}»: {e}")
        if i % 20 == 0:
            print(f"  {i}/{len(needs_gen)}...")
        time.sleep(0.3)

    print("Генерация описаний завершена.")
    return products


def clean_text(value):
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


# Pushchair feature extraction for the "Pushchair features" catalog filter
# (Suitable from birth / Travel system compatible / One-hand fold), added
# 2026-10-15. Standalone carrycots/footmuffs are excluded — a claim like
# "this pushchair is suitable from birth" doesn't apply to an accessory
# sold on its own. Same patterns used across every other store's scraper.
PUSHCHAIR_FROM_BIRTH_RE = re.compile(
    r'lie[\s-]?flat|lay[\s-]?flat|suitable from birth|from birth|newborn|180\s*°?\s*(?:lie\s*flat|recline)',
    re.IGNORECASE
)
PUSHCHAIR_ONE_HAND_FOLD_RE = re.compile(r'one[\s-]?hand(?:ed)?\s*fold', re.IGNORECASE)
PUSHCHAIR_TRAVEL_SYSTEM_RE = re.compile(
    r'car seat adapt|click[\s-]?in|compatible with (?:most |)car seats?|travel system compatible',
    re.IGNORECASE
)
# Cabin-approved used to be its own Pushchairs subcategory, but it's an
# orthogonal feature (a cabin-approved pushchair is still a single
# pushchair, not a distinct form factor the way three-wheeled/jogging/
# twin are) — moved to a Pushchair-features flag 2026-10-15.
PUSHCHAIR_CABIN_APPROVED_RE = re.compile(
    r'\bcompact\b|\bcabin[\s-]?approved\b|\btravel stroller\b',
    re.IGNORECASE
)
PUSHCHAIR_ACCESSORY_SUBCATS = {"Carrycots", "Footmuffs"}


def extract_pushchair_flags(text, subcategory):
    if not text or subcategory in PUSHCHAIR_ACCESSORY_SUBCATS:
        return None, None, None, None
    is_from_birth = bool(PUSHCHAIR_FROM_BIRTH_RE.search(text)) or None
    is_one_hand_fold = bool(PUSHCHAIR_ONE_HAND_FOLD_RE.search(text)) or None
    is_travel_system = bool(PUSHCHAIR_TRAVEL_SYSTEM_RE.search(text)) or None
    is_cabin_approved = bool(PUSHCHAIR_CABIN_APPROVED_RE.search(text)) or None
    return is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved


def extract_full_description(html):
    """og:description on Bugaboo's site is frequently just the generic
    site-wide tagline ("Discover all Bugaboo products...") rather than
    anything product-specific — confirmed on 12/45 live products sharing
    that exact same string 2026-09-20. The Product JSON-LD block carries
    real per-product copy; prefer it, falling back to og:description (or
    the name="description" meta tag) only when no JSON-LD is present."""
    for block in re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if isinstance(item, dict) and item.get("@type") in ("Product", "ProductGroup") and item.get("description"):
                return clean_text(item["description"])
    og_desc = re.search(
        r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']+)["\']',
        html, re.IGNORECASE)
    if not og_desc:
        og_desc = re.search(
            r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']+)["\']',
            html, re.IGNORECASE)
    return clean_text(og_desc.group(1)) if og_desc else ""


def dedupe_repeated_prefix(name):
    """Bugaboo's own og:title is malformed on collab products (checked on
    all 4 "Bugaboo x Stella McCartney" items 2026-09-16): the collection
    name is repeated a second time mid-string, e.g. "Bugaboo x Stella
    McCartney Fox 5 Renew 2-in-1 pushchair Bugaboo x Stella McCartney
    tobacco brown sun canopy...". Detects a repeated leading phrase (4-8
    words) reappearing later in the name and removes the second occurrence,
    keeping the surrounding text on both sides intact. A no-op for every
    other product — verified against the full live Bugaboo GB catalogue
    (45 products) with zero false positives."""
    words = name.split()
    n = len(words)
    for prefix_len in range(min(8, n // 2), 1, -1):
        prefix_str = " ".join(words[:prefix_len])
        rest = " ".join(words[prefix_len:])
        idx = rest.find(prefix_str)
        if idx != -1:
            before = rest[:idx].strip()
            after = rest[idx + len(prefix_str):].strip()
            return re.sub(r"\s{2,}", " ", f"{prefix_str} {before} {after}").strip()
    return name


COLOR_RE = r"[A-Za-z&]+(?:\s+[A-Za-z&]+)?"
COLORWAY_RE = re.compile(
    rf"^(.*?)\s+({COLOR_RE})\s+sun canopy,\s*({COLOR_RE})\s+fabrics,\s*({COLOR_RE})\s+base\s*$",
    re.IGNORECASE,
)


def split_name_and_colourway(name):
    """Most Bugaboo pushchair/pram titles glue the model name straight onto
    a raw colourway breakdown with no separator — "Fox 5 Renew 2-in-1
    pushchair deep indigo sun canopy, deep indigo fabrics, black base" —
    which reads as an unformatted spec dump rather than a product name.
    Splits it into a clean model name and a separate Title Cased colourway
    string (canopy/fabrics/base are often the same colour, sometimes not —
    kept distinct only when they actually differ, matching the real spec),
    for the "Colour" row in Specifications instead of jamming it into the
    name. Returns (name, colourway_or_None) — colourway is None when the
    title doesn't match this pattern (bundles, bags, high chairs etc.)."""
    m = COLORWAY_RE.match(name)
    if not m:
        return name, None
    model, canopy, fabric, base = m.groups()
    model = model.strip()
    canopy, fabric, base = canopy.strip().title(), fabric.strip().title(), base.strip().title()
    if canopy == fabric == base:
        colourway = canopy
    elif canopy == fabric:
        colourway = f"{canopy} (fabrics), {base} (base)"
    else:
        colourway = f"{canopy} (canopy), {fabric} (fabrics), {base} (base)"
    return model, colourway


def parse_age_min_months(text):
    """Return minimum suitable age in months, or None if not found."""
    if not text:
        return None
    t = text.lower()
    if re.search(r'\bfrom\s+(newborn|birth)\b', t) or re.search(r'\bsuitable\s+from\s+(newborn|birth)\b', t):
        return 0
    m = re.search(r'\bfrom\s+(\d+)\s+months?\b', t)
    if m:
        return int(m.group(1))
    m = re.search(r'\bfrom\s+(\d+)\s+years?\b', t)
    if m:
        return int(m.group(1)) * 12
    m = re.search(r'\b(\d+)\s+months?\s*\+', t)
    if m:
        return int(m.group(1))
    return None


def extract_external_id(product_url):
    m = re.search(r"/([A-Z]{2}\d{6}|PM\d{6}|S\d{3,}|RBLU\d+|PV\d+|\d+[A-Z]{2})\b", product_url or "")
    if m:
        return m.group(1)
    slug = (product_url or "").rstrip("/").split("/")[-1]
    return slug[:100] if slug else None


PUSHCHAIR_ACC_SUBCATEGORY = {
    "adapters":      "Adapters",
    "car-seat-parts":"Adapters",
    "rain-covers":   "Rain & Weather",
    "mosquito-nets": "Rain & Weather",
    "sun-canopies":  "Fabrics & Comfort",
    "inlay":         "Fabrics & Comfort",
    "baby-cocoons":  "Fabrics & Comfort",
    "footmuffs":     "Fabrics & Comfort",
    "blankets":      "Fabrics & Comfort",
    "holders-and-trays": "Trays & Holders",
}


def detect_category_and_discount(product_url, title=""):
    url = (product_url or "").lower()
    title_l = (title or "").lower()

    discount_type = "outlet" if ("/outlet/" in url or "/refurbished/" in url or "refurbished" in url or "refurbished" in title_l) else "none"

    parts = [p for p in urlparse(url).path.split("/") if p]
    seg1 = parts[1] if len(parts) > 1 else ""
    seg2 = parts[2] if len(parts) > 2 else ""

    if seg1 == "pushchairs":
        return "Pushchairs", discount_type, None

    if seg1 == "car-seat":
        if seg2 == "car-seat-parts":
            return "Pushchair Accessories", discount_type, "Adapters"
        return "Car Seats", discount_type, None

    if seg1 == "accessories":
        if seg2 == "bags":
            return "Bags & Storage", discount_type, None
        subcategory = PUSHCHAIR_ACC_SUBCATEGORY.get(seg2)
        return "Pushchair Accessories", discount_type, subcategory

    if seg1 == "high-chair":
        if seg2 == "parts":
            return "Parts", discount_type, None
        if seg2 == "accessories":
            return "High Chair Accessories", discount_type, None
        return "High Chairs", discount_type, None

    if seg1 == "travel-cot":
        return "Travel Cots", discount_type, None

    if seg1 == "bikes":
        return "Outdoor & Active", discount_type, None

    if seg1 == "bundles":
        # /bundles/ covers pushchair AND high-chair bundles (e.g. Giraffe
        # high-chair bundles live at /bundles/high-chair/...) — url segment
        # alone doesn't distinguish them, so check the title too rather than
        # defaulting everything under /bundles/ to Pushchairs.
        if "high chair" in title_l:
            return "High Chairs", discount_type, "Bundle"
        return "Pushchairs", discount_type, "Bundle"

    if seg1 == "parts":
        return "Parts", discount_type, None

    if seg1 == "refurbished":
        if seg2 == "refurbished-parts":
            return "Parts", discount_type, None
        if seg2 == "refurbished-accessories":
            return "Pushchair Accessories", discount_type, None
        if seg2 == "refurbished-car-seats":
            return "Car Seats", discount_type, None
        if seg2 == "refurbished-high-chair":
            return "High Chairs", discount_type, None
        if seg2 == "refurbished-travel-cot":
            return "Travel Cots", discount_type, None
        if "pushchair" in title_l or "pram" in title_l or "stroller" in title_l:
            return "Pushchairs", discount_type, None
        if "car seat" in title_l:
            return "Car Seats", discount_type, None
        if "high chair" in title_l:
            return "High Chairs", discount_type, None
        if "travel cot" in title_l:
            return "Travel Cots", discount_type, None
        return "Pushchair Accessories", discount_type, None

    url_slug = url.replace("-", " ").replace("/", " ").replace(".", " ")
    if "pushchair" in title_l or "pram" in title_l or "stroller" in title_l:
        return "Pushchairs", discount_type, None
    if "car seat" in title_l and not any(kw in title_l or kw in url_slug for kw in ("adapter", "insert", "wedge", "cover", "pad", "footmuff")):
        return "Car Seats", discount_type, None
    if "high chair" in title_l:
        return "High Chairs", discount_type, None
    if "travel cot" in title_l:
        return "Travel Cots", discount_type, None

    return "other", discount_type, None


def get_xml(url):
    r = requests.get(url, headers=HEADERS, timeout=60)
    r.raise_for_status()
    return r.text


def get_sitemap_urls():
    xml = get_xml(SITEMAP_INDEX_URL)
    return re.findall(r"oc>(.*?)</loc>", xml)


def get_products_from_sitemap(sitemap_url):
    xml = get_xml(sitemap_url)
    blocks = re.findall(r"<url>(.*?)</url>", xml, re.DOTALL)
    products = []
    seen_ids = set()
    for block in blocks:
        loc = re.search(r"oc>(.*?)</loc>", block)
        if not loc:
            continue
        url = loc.group(1).strip()
        u = url.lower()
        if "/gb-en/" not in u:
            continue
        if not any(x in u for x in [
            "/accessories/", "/parts/", "/car-seat/", "/pushchairs/",
            "/outlet/", "/refurbished/", "/high-chair/", "/travel-cot/", "/bundles/"
        ]):
            continue
        title = ""
        img_title = re.search(r"<image:title>(.*?)</image:title>", block)
        if img_title:
            title = clean_text(img_title.group(1))
        last_seen = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        image_url = ""
        img_loc = re.search(r"<image:loc>(.*?)</image:loc>", block)
        if img_loc:
            image_url = img_loc.group(1).strip()
        external_id = extract_external_id(url)
        if not external_id or external_id in seen_ids:
            continue
        seen_ids.add(external_id)
        category, discount_type, subcategory = detect_category_and_discount(url, title)
        if category in SKIP_CATEGORIES:
            continue
        products.append({
            "external_id": external_id,
            "name": title[:250],
            "brand": "Bugaboo",
            "source_store": "Bugaboo GB",
            "image_url": image_url,
            "product_url": url,
            "category_url": url,
            "last_seen_at": last_seen,
            "category": category,
            "discount_type": discount_type,
            "subcategory": subcategory,
        })
    return products


def detect_availability(html):
    if not html:
        return "unknown"
    html_lower = html.lower()
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"\s+", " ", text).strip().lower()

    # NOTE (2026-09-16): a prior version of this function treated "Out of
    # stock - Notify me" text as overriding a lone schema.org/InStock block
    # on bundle/single-SKU pages, on the theory that Bugaboo's own
    # structured data was stale there. That was wrong — checked out with
    # the user: those bundles show "Out of stock - Notify me" for one
    # specific default colour, but going through checkout for the product
    # itself succeeds with "Shipping within 10 weeks" (a genuine backorder/
    # pre-order, not unavailable). schema.org/InStock was the accurate
    # signal all along; removed the override. If a future case turns up
    # where schema.org is genuinely wrong, distinguish real
    # unavailability from backorder by checking for "available to ship
    # within" / "shipping within" phrasing near the "out of stock" text
    # before trusting it over schema.org.
    if "schema.org/outofstock" in html_lower:
        return "out_of_stock"
    if "schema.org/instock" in html_lower:
        return "in_stock"
    if re.search(r'"availability"\s*:\s*"outofstock"', html_lower):
        return "out_of_stock"
    if re.search(r'"availability"\s*:\s*"instock"', html_lower):
        return "in_stock"
    if re.search(r'itemprop=["\']availability["\'][^>]+content=["\']outofstock["\']', html_lower):
        return "out_of_stock"
    if re.search(r'itemprop=["\']availability["\'][^>]+content=["\']instock["\']', html_lower):
        return "in_stock"
    if "no longer available" in text:
        return "out_of_stock"
    if "out of stock - notify me" in text:
        return "out_of_stock"
    if "out of stock" in text and "notify me" in text:
        return "out_of_stock"
    if "sold out" in text:
        return "out_of_stock"
    if "limited stock" in text:
        return "in_stock"
    if "in stock" in text:
        return "in_stock"
    return "unknown"


def parse_price_fields(html):
    if not html:
        return None, None, ""
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"\s+", " ", text).strip()
    currency = "GBP"
    original_price = None
    current_price = None

    def extract_with_label(keyword):
        idx = text.lower().find(keyword.lower())
        if idx == -1:
            return None
        fragment = text[idx:idx + 150]
        m = re.search(r"(&pound;\s*[\d.,]+|£\s*[\d.,]+)", fragment, re.IGNORECASE)
        if not m:
            return None
        return m.group(1).strip().replace("&pound;", "£").strip()

    original_price = extract_with_label("Original price:")
    current_price = extract_with_label("Current price:")
    if current_price is None and original_price is None:
        m_any = re.search(r"(&pound;\s*[\d.,]+|£\s*[\d.,]+)", text, re.IGNORECASE)
        if m_any:
            current_price = m_any.group(1).strip().replace("&pound;", "£").strip()
    return current_price, original_price, currency


def parse_bundle_items(page_text, product_url):
    """Extract what's included in a bundle from the 'What's included' section."""
    if '/bundles/' not in product_url:
        return None
    m = re.search(
        r"[Ww]hat[’\']?s\s+included\s+(.+?)(?=\s+(?:[Oo]ut\s+of\s+stock|[Ii]n\s+stock|[Ll]imited\s+stock|[Ss]elect\s+your|[Aa]ctivating|[Ff]ree\s+delivery|[Dd]ownload))",
        page_text
    )
    if not m:
        return None
    items = [i.strip() for i in m.group(1).split(',')]
    items = [i for i in items if len(i) > 3]
    return items if items else None


def fetch_availability(product_url):
    try:
        r = requests.get(product_url, headers=HEADERS, timeout=20)
        if r.status_code != 200:
            return product_url, "unknown", "", [], None, None, "", "", "", None, None
        html = r.text
        if "bugaboo-x-artipoppe" in product_url.lower():
            availability = "out_of_stock"
        else:
            availability = detect_availability(html)
        image_url = ""
        og_img = re.search(
            r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
            html, re.IGNORECASE)
        if og_img:
            image_url = og_img.group(1).strip()
        else:
            img = re.search(r'"image"\s*:\s*"([^"]+)"', html)
            if img:
                image_url = img.group(1).strip()
        # Extract full image gallery from JSON-LD "image" array
        images = []
        ld_arr = re.search(r'"image"\s*:\s*\[([^\]]+)\]', html, re.DOTALL)
        if ld_arr:
            raw_urls = re.findall(r'"(https?://[^"]+)"', ld_arr.group(1))
            images = [u for u in raw_urls if re.search(r'\.(png|jpg|jpeg|webp|avif)', u, re.IGNORECASE)]

        if not images and image_url:
            images = [image_url]
        name = ""
        og_title = re.search(
            r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
            html, re.IGNORECASE)
        subtitle = None
        if og_title:
            name = clean_text(og_title.group(1))
            name = re.sub(r"\s*\|\s*Bugaboo.*$", "", name).strip()
            name = dedupe_repeated_prefix(name)
            name, subtitle = split_name_and_colourway(name)
        else:
            title_tag = re.search(r"<title>([^<]+)</title>", html, re.IGNORECASE)
            if title_tag:
                name = clean_text(title_tag.group(1))
                name = dedupe_repeated_prefix(name)
                name, subtitle = split_name_and_colourway(name)
                name = re.sub(r"\s*\|\s*Bugaboo.*$", "", name).strip()
        description = extract_full_description(html)
        price_current, price_original, currency = parse_price_fields(html)
        page_text = re.sub(r"<[^>]+>", " ", html)
        page_text = re.sub(r"\s+", " ", page_text).strip()
        age_min_months = parse_age_min_months(page_text)
        bundle_items = parse_bundle_items(page_text, product_url)
        return product_url, availability, image_url, images, name, price_current, price_original, currency, description, age_min_months, bundle_items
    except Exception:
        return product_url, "unknown", "", [], None, None, "", "", "", None, None


_image_rehost_cache = {}


def resize_and_rehost_image(url):
    """Download a Bugaboo product photo, downscale it to IMAGE_MAX_DIMENSION
    on its longest side and re-upload it to Supabase Storage's public
    "assets" bucket, returning the hosted URL of the smaller copy. Falls
    back to the original URL on any failure (missing key, network error,
    bad image) so one broken image never breaks the whole scrape. Cached
    per-URL within a run since the same photo is often reused across colour
    variants/bundles."""
    if not url or not SUPABASE_SERVICE_KEY:
        return url
    if url in _image_rehost_cache:
        return _image_rehost_cache[url]

    try:
        from PIL import Image
    except ImportError:
        return url

    try:
        r = requests.get(url, headers=HEADERS, timeout=30)
        r.raise_for_status()
        img = Image.open(io.BytesIO(r.content))
        img.load()

        if img.mode in ("RGBA", "LA", "P"):
            background = Image.new("RGB", img.size, (255, 255, 255))
            rgba = img.convert("RGBA")
            background.paste(rgba, mask=rgba.split()[-1])
            img = background
        else:
            img = img.convert("RGB")

        w, h = img.size
        longest = max(w, h)
        if longest > IMAGE_MAX_DIMENSION:
            scale = IMAGE_MAX_DIMENSION / longest
            img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=82, optimize=True)
        buf.seek(0)

        filename = hashlib.md5(url.encode("utf-8")).hexdigest() + ".jpg"
        path = f"{IMAGE_BUCKET_PATH}/{filename}"
        upload_resp = requests.post(
            f"{SUPABASE_URL}/storage/v1/object/assets/{path}",
            headers={
                "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
                "apikey": SUPABASE_SERVICE_KEY,
                "Content-Type": "image/jpeg",
                "x-upsert": "true",
            },
            data=buf.getvalue(),
            timeout=30,
        )
        if upload_resp.status_code not in (200, 201):
            print(f"  Не удалось залить картинку ({upload_resp.status_code}): {url}")
            _image_rehost_cache[url] = url
            return url

        hosted_url = f"{SUPABASE_URL}/storage/v1/object/public/assets/{path}"
        _image_rehost_cache[url] = hosted_url
        return hosted_url
    except Exception as e:
        print(f"  Ошибка ресайза картинки {url}: {e}")
        _image_rehost_cache[url] = url
        return url


def rehost_all_images(products, max_workers=6):
    """Resize + re-host every unique image URL collected across all products
    (in parallel, deduplicated — several colour variants/bundles often reuse
    the same photo), then rewrite each product's image_url/images to point
    at the hosted copies."""
    if not SUPABASE_SERVICE_KEY:
        print("SUPABASE_SERVICE_KEY не задан — пропускаем ресайз картинок Bugaboo, оставляем оригиналы.")
        return

    unique_urls = set()
    for p in products:
        if p.get("image_url"):
            unique_urls.add(p["image_url"])
        for u in p.get("images", []):
            unique_urls.add(u)

    total = len(unique_urls)
    if not total:
        return
    print(f"Ресайзим и заливаем {total} уникальных картинок в Supabase Storage...")
    done = 0
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(resize_and_rehost_image, u): u for u in unique_urls}
        for future in as_completed(futures):
            future.result()
            done += 1
            if done % 20 == 0:
                print(f"  {done}/{total}...")

    for p in products:
        if p.get("image_url"):
            p["image_url"] = _image_rehost_cache.get(p["image_url"], p["image_url"])
        if p.get("images"):
            p["images"] = [_image_rehost_cache.get(u, u) for u in p["images"]]


def enrich_availability(products, max_workers=10):
    url_to_product = {p["product_url"]: p for p in products}
    urls = list(url_to_product.keys())
    total = len(urls)
    done = 0
    print(f"Парсим availability, картинки, названия, цены и описания для {total} товаров...")
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(fetch_availability, url): url for url in urls}
        for future in as_completed(futures):
            url, availability, image_url, images, name, price_current, price_original, currency, description, age_min_months, bundle_items = future.result()
            p = url_to_product[url]
            p["availability"] = availability
            if image_url:
                p["image_url"] = image_url
            if images:
                p["images"] = images[:10]
            if name:
                p["name"] = name[:250]
            if price_current is not None:
                p["price_current"] = price_current
            if price_original is not None:
                p["price_original"] = price_original
            if currency:
                p["currency"] = currency
            if description:
                p["description"] = description
            if bundle_items:
                p["bundle_items"] = bundle_items
            if age_min_months is not None:
                p["age_min_months"] = age_min_months
            elif p.get("category") not in ("Bags & Storage",):
                name_l = p.get("name", "").lower()
                # Seat-only pushchairs without bassinet
                if "dragonfly" in name_l and "seat pushchair" in name_l:
                    p["age_min_months"] = 6
                else:
                    for keyword, age in BUGABOO_MODEL_AGE.items():
                        if keyword in name_l:
                            p["age_min_months"] = age
                            break
            done += 1
            if done % 100 == 0:
                print(f"  {done}/{total}...")

    print("Готово.")
    return products


# Fallback age (months) by model keyword — used when page parsing finds nothing.
# Values confirmed from actual Bugaboo product pages.
BUGABOO_MODEL_AGE = {
    'fox':        0,
    'donkey':     0,
    'dragonfly':  0,
    'butterfly':  6,
    'cub':        0,
    'giraffe':    0,
}

HIDDEN_CATEGORIES = {"Pushchair Accessories", "High Chair Accessories"}

def save_to_supabase(products):
    products = [p for p in products if p.get("category") not in HIDDEN_CATEGORIES]
    products = [p for p in products if p.get("discount_type") != "outlet"]
    products = [p for p in products if p.get("image_url") or p.get("description")]
    in_stock = [p for p in products if p.get("availability") not in ("out_of_stock", "unknown")]
    out_of_stock = [p["external_id"] for p in products if p.get("availability") in ("out_of_stock", "unknown")]

    print(f"Товаров для сохранения: {len(in_stock)}")
    print(f"Товаров для удаления (нет в наличии или unknown): {len(out_of_stock)}")

    # Защита от массового удаления при сбое скрапинга (например, сайт заблокировал
    # запросы с IP раннера и все товары ошибочно получили availability=unknown).
    # Если новых in_stock товаров 0, а в БД сейчас есть товары Bugaboo — это почти
    # наверняка сбой скрапинга, а не реальная распродажа всего ассортимента за ночь.
    # Short-lived connection just for this check — closed immediately after,
    # not held open across the slow image-resize phase below.
    guard_conn = psycopg2.connect(DB_URL)
    guard_cur = guard_conn.cursor()
    guard_cur.execute("SELECT COUNT(*) FROM products WHERE source_store = 'Bugaboo GB'")
    existing_count = guard_cur.fetchone()[0]
    guard_cur.close()
    guard_conn.close()
    if len(in_stock) == 0 and existing_count > 0:
        print(
            f"ВНИМАНИЕ: 0 товаров помечены как in_stock, но в БД сейчас "
            f"{existing_count} товаров Bugaboo. Похоже на сбой скрапинга "
            f"(например, блокировка сайта) — пропускаем удаление и обновление, "
            f"чтобы не стереть каталог."
        )
        return

    # Ресайз/заливка картинок — только для товаров, которые реально будут
    # сохранены (in_stock). Раньше вызывалось на полном списке из sitemap
    # (1018 товаров, из которых в наличии обычно ~40) ещё до этой фильтрации,
    # из-за чего скрапер обрабатывал картинки сотен товаров, которые всё
    # равно не попадут в БД — это и было причиной ~50-минутного прогона.
    #
    # This phase can itself take many minutes when Bugaboo's own image CDN is
    # slow (seen 2026-09-16: dozens of read-timeouts fetching demandware.static
    # images) — a DB connection opened before this point goes stale and gets
    # dropped by Supabase's pooler mid-phase. Open the real write connection
    # fresh, right after, instead of holding one across the whole thing.
    rehost_all_images(in_stock)

    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()

    if out_of_stock:
        cur.execute(
            "DELETE FROM products WHERE external_id = ANY(%s)",
            (out_of_stock,)
        )
        print(f"Удалено (out of stock): {cur.rowcount} записей")

    # Удаляем товары Bugaboo которых больше нет в sitemap
    valid_ids = [p["external_id"] for p in in_stock]
    if valid_ids:
        cur.execute(
            "DELETE FROM products WHERE source_store = 'Bugaboo GB' AND external_id != ALL(%s)",
            (valid_ids,),
        )
        print(f"Удалено исчезнувших из sitemap: {cur.rowcount} записей")

    if in_stock:
        upsert_query = """
            INSERT INTO products (
                external_id, name, subtitle, brand, source_store,
                image_url, images, product_url, category_url,
                last_seen_at, category, subcategory, discount_type,
                price_current, price_original, currency,
                availability, in_stock, description, image_hover_url, age_min_months, bundle_items,
                is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(subtitle)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s, %(image_hover_url)s, %(age_min_months)s, %(bundle_items)s,
                %(is_from_birth)s, %(is_one_hand_fold)s, %(is_travel_system)s, %(is_cabin_approved)s, NOW()
            )
            ON CONFLICT (external_id) DO UPDATE SET
                name            = EXCLUDED.name,
                subtitle        = EXCLUDED.subtitle,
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
                discount_type   = EXCLUDED.discount_type,
                price_current   = EXCLUDED.price_current,
                price_original  = EXCLUDED.price_original,
                currency        = EXCLUDED.currency,
                availability    = EXCLUDED.availability,
                in_stock        = EXCLUDED.in_stock,
                description     = EXCLUDED.description,
                age_min_months  = EXCLUDED.age_min_months,
                bundle_items    = COALESCE(EXCLUDED.bundle_items, products.bundle_items),
                is_from_birth    = COALESCE(EXCLUDED.is_from_birth, products.is_from_birth),
                is_one_hand_fold = COALESCE(EXCLUDED.is_one_hand_fold, products.is_one_hand_fold),
                is_travel_system = COALESCE(EXCLUDED.is_travel_system, products.is_travel_system),
                is_cabin_approved = COALESCE(EXCLUDED.is_cabin_approved, products.is_cabin_approved),
                updated_at      = NOW()
        """

        rows = []
        for p in in_stock:
            is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved = (
                extract_pushchair_flags(f"{p.get('name', '')} {p.get('description', '')}", p.get("subcategory"))
                if p.get("category") == "Pushchairs" else (None, None, None, None)
            )
            rows.append({
                "external_id":    p.get("external_id", ""),
                "name":           p.get("name", ""),
                "subtitle":       p.get("subtitle"),
                "brand":          p.get("brand", ""),
                "source_store":   p.get("source_store", ""),
                "image_url":      p.get("image_url", ""),
                "images":         p.get("images", []),
                "product_url":    p.get("product_url", ""),
                "category_url":   p.get("category_url", ""),
                "last_seen_at":   p.get("last_seen_at"),
                "category":       p.get("category", ""),
                "subcategory":    p.get("subcategory"),
                "discount_type":  p.get("discount_type", "none"),
                "price_current":  p.get("price_current"),
                "price_original": p.get("price_original"),
                "currency":       p.get("currency", "GBP"),
                "availability":   p.get("availability", "unknown"),
                "in_stock":       p.get("availability") in ("in_stock", "limited"),
                "description":    p.get("description", ""),
                "image_hover_url": p.get("images")[1] if p.get("images") and len(p.get("images")) > 1 else None,
                "age_min_months": p.get("age_min_months") if p.get("category") != "Bags & Storage" else None,
                "bundle_items":   p.get("bundle_items"),
                "is_from_birth":    is_from_birth,
                "is_one_hand_fold": is_one_hand_fold,
                "is_travel_system": is_travel_system,
                "is_cabin_approved": is_cabin_approved,
            })

        psycopg2.extras.execute_batch(cur, upsert_query, rows, page_size=100)
        print(f"Сохранено/обновлено: {len(rows)} записей")

    conn.commit()
    cur.close()
    conn.close()
    print("Supabase: готово.")


def step1_parse():
    print("=" * 50)
    print("ШАГ 1: Парсинг сайта")
    print("=" * 50)

    sitemap_urls = get_sitemap_urls()
    all_products = []
    seen_ids = set()

    for sitemap_url in sitemap_urls:
        try:
            products = get_products_from_sitemap(sitemap_url)
            for p in products:
                if p["external_id"] not in seen_ids:
                    seen_ids.add(p["external_id"])
                    all_products.append(p)
        except Exception as e:
            print(f"Ошибка sitemap {sitemap_url}: {e}")

    print(f"Найдено уникальных товаров (без Parts): {len(all_products)}")
    all_products = enrich_availability(all_products, max_workers=10)
    all_products = enrich_descriptions(all_products)

    with open(PRODUCTS_CACHE, "w", encoding="utf-8") as f:
        json.dump(all_products, f, ensure_ascii=False, indent=2)

    print(f"Товары сохранены в файл: {PRODUCTS_CACHE}")
    return all_products


def step2_upload():
    print("=" * 50)
    print("ШАГ 2: Загрузка в Supabase")
    print("=" * 50)

    with open(PRODUCTS_CACHE, "r", encoding="utf-8") as f:
        all_products = json.load(f)

    print(f"Загружено из файла: {len(all_products)} товаров")
    save_to_supabase(all_products)


def main():
    step1_parse()
    step2_upload()


if __name__ == "__main__":
    main()