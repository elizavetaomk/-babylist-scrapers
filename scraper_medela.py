from datetime import datetime, timezone
import hashlib
import io
import re
import time
import os
import requests
import psycopg2
import psycopg2.extras
from concurrent.futures import ThreadPoolExecutor, as_completed
from scraper_specs import extract_age_min_months, extract_dimensions_cm, extract_material

STORE_URL = "https://shop.medela.co.uk"
SITEMAP_URL = f"{STORE_URL}/product-sitemap.xml"

DB_URL = os.environ.get("DB_URL", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")

# Medela's images are raw WordPress media-library uploads (avg ~300KB, some
# over 1MB — checked 2026-09-16) with no CDN resize query param available
# (unlike Shopify's ?width=). Same fix as Bugaboo: download once, downscale
# ourselves, re-host the result in Supabase Storage's public "assets" bucket.
SUPABASE_URL = "https://khhjsjiltmtrrrkaghif.supabase.co"
SUPABASE_SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")
IMAGE_MAX_DIMENSION = 600
IMAGE_BUCKET_PATH = "medela-products"

HEADERS = {"User-Agent": "Mozilla/5.0"}

SOURCE_STORE = "Medela UK"
BRAND = "Medela"


_image_rehost_cache = {}


def resize_and_rehost_image(url):
    """Download a Medela product photo, downscale it to IMAGE_MAX_DIMENSION
    on its longest side and re-upload it to Supabase Storage's public
    "assets" bucket, returning the hosted URL. Falls back to the original
    URL on any failure so one broken image never breaks the whole scrape."""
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
    """Resize + re-host every unique image URL across the given products
    (in parallel, deduplicated), then rewrite each product's image_url and
    images list to point at the hosted copies."""
    if not SUPABASE_SERVICE_KEY:
        print("SUPABASE_SERVICE_KEY не задан — пропускаем ресайз картинок Medela, оставляем оригиналы.")
        return

    unique_urls = set()
    for p in products:
        if p.get("image_url"):
            unique_urls.add(p["image_url"])
        for u in (p.get("images") or []):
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
            if done % 10 == 0:
                print(f"  {done}/{total}...")

    for p in products:
        if p.get("image_url"):
            p["image_url"] = _image_rehost_cache.get(p["image_url"], p["image_url"])
        if p.get("images"):
            p["images"] = [_image_rehost_cache.get(u, u) for u in p["images"]]

CATEGORY = "Nursing & Feeding"

SKIP_URL_KEYWORDS = [
    "spare-parts", "spare_parts", "rental", "gift-voucher", "gift-card",
    "breast-shells", "contact-nipple-shields", "ultra-breathable-nursing-pads",
    "hydrogel-pads", "nipple-formers",
]

MARKETING_PHRASES = [
    "shop now", "buy now", "order now", "available at", "visit our",
    "discover our", "explore our", "find out more", "click here",
    "add to cart", "add to bag", "add to basket", "purchase",
    "free delivery", "free shipping",
]


def clean_text(value):
    if not value:
        return ""
    import html as html_module
    value = html_module.unescape(str(value))
    return re.sub(r"\s+", " ", value).strip()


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


def get_product_urls():
    r = requests.get(SITEMAP_URL, headers=HEADERS, timeout=30)
    r.raise_for_status()
    urls = re.findall(r"<loc>(https://shop\.medela\.co\.uk/products/[^<]+)</loc>", r.text)

    filtered = []
    for url in urls:
        if any(kw in url for kw in SKIP_URL_KEYWORDS):
            continue
        filtered.append(url.strip())

    return filtered


def detect_category(url):
    return CATEGORY


def detect_subcategory(name, url=""):
    n = (name or "").lower()
    slug = (url or "").rstrip("/").split("/")[-1].replace("-", " ")
    combined = f"{n} {slug}"

    # Breast Pumps — check first so "InBra pump" doesn't match "bra" below
    if any(x in combined for x in ("breast pump", "breast pumping", "freestyle", "sonata", "harmony", "swing maxi", "swing flex", "swing solo", "swing plus", "manual pump")):
        return "Breast Pumps"

    # Storage & Cooling
    if any(x in combined for x in ("storage bag", "breast milk bag", "breastmilk bag", "cooler bag", "freezer bag", "storage set", "milk bottle")):
        return "Storage & Cooling"
    if "cooler" in combined:
        return "Storage & Cooling"

    # Milk Collection — collectors and cups (before Nursing Bras and Pump Accessories)
    if any(x in combined for x in ("milk collector", "collection cup", "in-bra", "in bra")):
        return "Milk Collection"

    # Nursing Bras
    if "bra" in combined:
        return "Nursing Bras"

    # Pump Accessories — parts and add-ons for the pump
    if any(x in combined for x in ("membrane", "valve", "connector", "tubing", "breast shield", "personalfit", "cushion insert", "funnel", "adaptor", "adapter", "bottle cap", "teat", "pumping kit", "bustier", "microwave bag", "steam bag")):
        return "Pump Accessories"

    # Breastfeeding Care — nipple items, pads, shells, creams, soothing
    if any(x in combined for x in ("purelan", "lanolin", "nipple shield", "nipple cream", "nipple former", "breast pad", "nursing pad", "breast shell", "soother", "gel pad", "hydrogel", "breast care", "massage oil", "breast mask", "cooling mask")):
        return "Breastfeeding Skin Care"

    # Breast Pumps fallback
    if "pump" in combined:
        return "Breast Pumps"

    return None


def fetch_product(url):
    try:
        r = requests.get(url, headers=HEADERS, timeout=20)
        if r.status_code != 200:
            return None
        r.encoding = "utf-8"
        html = r.text

        # Название
        name = ""
        og_title = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']', html, re.IGNORECASE)
        if og_title:
            name = clean_text(og_title.group(1))
            # Убираем всё после первого | (например "| Medela UK" или "| Breastfeeding")
            name = name.split("|")[0].strip()
        else:
            h1 = re.search(r'<h1[^>]*class=[^>]*product[^>]*>([^<]+)</h1>', html, re.IGNORECASE)
            if h1:
                name = clean_text(h1.group(1))

        # Изображения
        image_url = ""
        og_img = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', html, re.IGNORECASE)
        if og_img:
            image_url = og_img.group(1).strip()

        # Только картинки из блока галереи product-photos
        gallery_section = re.search(r'class="product-photos">(.*?)</div>\s*</div>\s*</div>', html, re.DOTALL)
        all_images = []
        if gallery_section:
            all_images = re.findall(r'data-large_image="([^"]+)"', gallery_section.group(1))
        if not all_images and image_url:
            all_images = [image_url]

        # Описание — берём полный текст из блока WooCommerce
        description = ""
        woo_desc = re.search(
            r'class="woocommerce-product-details__short-description"[^>]*>(.*?)</div>',
            html, re.DOTALL | re.IGNORECASE
        )
        if woo_desc:
            description = clean_text(re.sub(r'<[^>]+>', ' ', woo_desc.group(1)))
        if not description:
            og_desc = re.search(r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']+)["\']', html, re.IGNORECASE)
            if og_desc:
                description = clean_text(og_desc.group(1))

        # Цена — берём из twitter:data1 мета-тега (самый надёжный источник WooCommerce)
        price_current = None
        price_original = None

        twitter_price = re.search(
            r'<meta name="twitter:data1" content="(?:&pound;|£)([\d,]+\.?\d*)"',
            html, re.IGNORECASE
        )
        if twitter_price:
            price_current = f"£{float(twitter_price.group(1).replace(',', '')):.2f}"

        # Если мета-тега нет — первая цена в теле страницы
        if not price_current:
            any_price = re.search(r'(?:&pound;|£)\s*([\d,]+\.?\d*)', html)
            if any_price:
                price_current = f"£{float(any_price.group(1).replace(',', '')):.2f}"

        # Старая цена: WooCommerce добавляет screen-reader-text с явными ценами
        # Ищем пары "Original price was: £X" / "Current price is: £Y"
        reader_currents = re.findall(r'Current price is:\s*(?:&pound;|£)([\d,]+\.?\d*)', html, re.IGNORECASE)
        reader_originals = re.findall(r'Original price was:\s*(?:&pound;|£)([\d,]+\.?\d*)', html, re.IGNORECASE)
        if reader_currents and reader_originals and price_current:
            twitter_val = float(price_current[1:].replace(',', ''))
            for i, curr in enumerate(reader_currents):
                if abs(float(curr.replace(',', '')) - twitter_val) < 0.01 and i < len(reader_originals):
                    price_original = f"£{float(reader_originals[i].replace(',', '')):.2f}"
                    break

        # Наличие
        html_lower = html.lower()
        if "out of stock" in html_lower or "outofstock" in html_lower:
            availability = "out_of_stock"
        elif "in stock" in html_lower or "instock" in html_lower or "add to basket" in html_lower:
            availability = "in_stock"
        else:
            availability = "unknown"

        # Скидка
        discount_type = "none"
        if price_original and price_current:
            discount_type = "sale"
        if "clearance" in url.lower() or "/outlet/" in url.lower():
            discount_type = "outlet"

        # external_id из URL
        slug = url.rstrip("/").split("/")[-1]
        external_id = f"medela-{slug}"
        search_text = f"{name} {description}"
        age_min_months = extract_age_min_months(search_text)
        dimensions_cm = extract_dimensions_cm(search_text)
        material = extract_material(search_text)

        return {
            "external_id":    external_id,
            "name":           name[:250],
            "brand":          BRAND,
            "source_store":   SOURCE_STORE,
            "image_url":      image_url,
            "product_url":    url,
            "category_url":   url,
            "last_seen_at":   datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "category":       detect_category(url),
            "subcategory":    detect_subcategory(name, url),
            "discount_type":  discount_type,
            "price_current":  price_current,
            "price_original": price_original,
            "currency":       "GBP",
            "availability":   availability,
            "in_stock":       availability == "in_stock",
            "description":    description,
            "images":         all_images,
            "age_min_months": age_min_months,
            "dimensions_cm":  dimensions_cm,
            "material":       material,
        }
    except Exception as e:
        print(f"  Ошибка {url}: {e}")
        return None


def fetch_all_products(urls, max_workers=8):
    products = []
    done = 0
    total = len(urls)
    print(f"Парсим {total} страниц товаров...")
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(fetch_product, url): url for url in urls}
        for future in as_completed(futures):
            result = future.result()
            if result:
                products.append(result)
            done += 1
            if done % 10 == 0:
                print(f"  {done}/{total}...")
    return products


KEEP_SUBCATEGORIES = {"Breast Pumps", "Breastfeeding Skin Care", "Storage & Cooling"}

def save_to_supabase(products):
    products = [p for p in products if p.get("subcategory") in KEEP_SUBCATEGORIES]
    products = [p for p in products if p.get("discount_type") != "outlet"]
    products = [p for p in products if p.get("image_url") or p.get("description")]
    in_stock_list = [p for p in products if p.get("availability") == "in_stock"]
    valid_ids = [p["external_id"] for p in in_stock_list]

    print(f"Товаров для сохранения: {len(in_stock_list)}")

    rehost_all_images(in_stock_list)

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
                image_url, product_url, category_url,
                last_seen_at, category, subcategory, discount_type,
                price_current, price_original, currency,
                availability, in_stock, description, images,
                age_min_months, dimensions_cm, material, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s, %(images)s,
                %(age_min_months)s, %(dimensions_cm)s, %(material)s, NOW()
            )
            ON CONFLICT (external_id) DO UPDATE SET
                name            = EXCLUDED.name,
                brand           = EXCLUDED.brand,
                source_store    = EXCLUDED.source_store,
                image_url       = EXCLUDED.image_url,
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
                images          = EXCLUDED.images,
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
    print("Парсим Medela UK")
    print("=" * 50)

    urls = get_product_urls()
    print(f"Найдено URL в sitemap (без запчастей): {len(urls)}")

    products = fetch_all_products(urls)
    products = [p for p in products if p]
    print(f"Успешно спарсено: {len(products)} товаров")

    products = enrich_descriptions(products)
    save_to_supabase(products)
    print("Готово!")


if __name__ == "__main__":
    main()
