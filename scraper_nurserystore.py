from datetime import datetime, timezone
import re
import time
import os
import json
import requests
import psycopg2
import psycopg2.extras
from concurrent.futures import ThreadPoolExecutor, as_completed

SITEMAP_URL = "https://www.thenurserystore.com/sitemap.xml"

DB_URL = os.environ.get("DB_URL", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")

HEADERS = {"User-Agent": "Mozilla/5.0"}

SOURCE_STORE = "The Nursery Store"

MARKETING_PHRASES = [
    "shop now", "buy now", "order now", "available at", "visit our", "visit us",
    "discover our", "explore our", "find out more", "click here", "learn more at",
    "add to cart", "add to bag", "complete your purchase", "free delivery", "free shipping",
    "thenurserystore.com",
]

def resize_ctfassets_image(url):
    """Contentful's Images API serves the raw original (390-500KB+ seen on
    real samples) unless asked to resize — ?w=600 cuts that to ~85KB while
    staying plenty sharp for a product card that only ever renders at a few
    hundred px wide."""
    if not url or "images.ctfassets.net" not in url:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}w=600"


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
                p.get("name", ""), p.get("description", ""), p.get("category", ""),
            )
        except Exception as e:
            print(f"  Ошибка для «{p.get('name', '')}»: {e}")
        if i % 10 == 0:
            print(f"  {i}/{len(needs_gen)}...")
        time.sleep(0.3)
    print("Генерация описаний завершена.")
    return products


# Категория сайта (schema.org) -> наша категория/подкатегория.
# "Highchairs & Feeding" и общая "bag" разбираются отдельно по названию товара.
CATEGORY_MAP = {
    "Pushchairs":           ("Pushchairs", None),
    "Car Seats":            ("Car Seats", None),
    "Nursery":              ("Kids Furniture", None),
    "Baby Play & Toys":     ("Play & Development", None),
    "Bathtime & Changing":  ("Bathtime & Changing", None),
    "Highchairs & Feeding": ("Nursing & Feeding", None),
}


def _map_category_raw(site_category, name_l):
    # Сумки/органайзеры для коляски встречаются во всех исходных категориях сайта —
    # выносим их в Bags & Storage независимо от того, что стоит в schema.org category.
    # Подкатегория по типу: транспортировочные сумки для самой коляски (в сложенном
    # виде), сумки для мамы (на коляску/плечо) и органайзеры — три разных предмета.
    if any(kw in name_l for kw in ("transport bag", "wheel bag", "travel bag", "xl bag")):
        return "Bags & Storage", "Stroller Transport Bags"
    # A changing bag bundled INTO a travel system/pushchair/car seat
    # ("Travel System with Footmuff & Changing Bag") is still primarily
    # that travel system, not a bag — found 2026-11-06 (user-forwarded
    # review caught it live): 17 Puggle Monaco XT travel-system bundles
    # were miscategorized into Bags & Storage > Changing Bags purely
    # because "changing bag" appeared as a bonus-item mention in the name.
    # Standalone changing bags ("Universal Monaco Changing Bag with Mat")
    # never mention these bundle keywords, so excluding them here doesn't
    # misfire the other direction.
    if any(kw in name_l for kw in ("changing bag", "changing clutch", "changing backpack", "nappy bag", "backpack")):
        bundle_kw = ("travel system", "pushchair", "stroller", "pram", "buggy", "car seat")
        if not any(kw in name_l for kw in bundle_kw):
            return "Bags & Storage", "Changing Bags"
    if "organiser" in name_l or "organizer" in name_l:
        # A toy organiser bundled INTO a toddler-bed/furniture bundle
        # ("Toddler Bed with Toy Organiser, Toy and Chair Set & Mattress
        # 4-Piece Bundle") is still primarily that bed, not an organiser —
        # found 2026-11-11 (user-reported): this exact product landed in
        # Bags & Storage > Organisers purely because "Toy Organiser"
        # appeared as one bundled component in the name, short-circuiting
        # before the dedicated "toddler bed" rule further down ever ran.
        # Same shape of bug as the changing-bag fix above. Standalone
        # organisers never mention "bed", so excluding it here doesn't
        # misfire the other direction.
        if "bed" not in name_l:
            return "Bags & Storage", "Organisers"

    # "Highchair"/"high chair" в названии однозначно указывает на стульчик для
    # кормления независимо от исходной категории сайта — товар иногда падает в
    # "Baby Play & Toys", а не в "Highchairs & Feeding". Комбо-товары (качели/
    # переноска + стульчик) — не "чистый" стульчик, оставляем в Play & Development.
    if "highchair" in name_l or "high chair" in name_l:
        if any(kw in name_l for kw in ("rocker", "swing", "carrier")):
            return "Play & Development", "Bundle"
        return "High Chairs", None

    # Sterilisers land in the same "Nursing & Feeding" bucket as bottles, bibs
    # and breast pumps with no subcategory, which makes the "similar products"
    # matching on product-details.html fall back to that whole grab-bag
    # category instead of just other sterilisers. Tag them explicitly so they
    # group with each other, matching what bebello's scraper already sets.
    if "steriliser" in name_l or "sterilizer" in name_l:
        return "Nursing & Feeding", "Sterilisers"

    # Стоят отдельно (не входят в комплект) car seat adapters — сайт относит их к своей
    # категории "Car Seats", хотя это переходник для установки автокресла на шасси
    # коляски, а не само автокресло/коляска. "with Adaptors" (входят в комплект
    # к самой коляске) — не трогаем, это легитимный товар в своей категории.
    if ("adapter" in name_l or "adaptor" in name_l) and "with adapt" not in name_l:
        return None

    # Отдельно продающееся ISOFIX-основание ("Safety Base") — аксессуар к
    # автокреслу, а не само кресло. Кресло+база в одном товаре ("Car Seat &
    # ISOFIX Base") — это по-прежнему кресло в первую очередь, не трогаем.
    if "safety base" in name_l and "car seat" in name_l:
        return "Car Seats", "Base"

    # Переноска-кенгуру (baby carrier) — самостоятельный тип товара, не
    # коляска и не аксессуар к ней, но сайт заводит их под "Pushchairs".
    if "baby carrier" in name_l:
        return "Baby Carriers", None

    # Отдельно продающиеся аксессуары к коляске (парасоль, накидка на ноги,
    # дождевик, сиденье для второго ребёнка) сайт тоже относит к "Pushchairs",
    # хотя это не сама коляска. "Parasol"/"Sibling Seat" никогда не входят в
    # название самой коляски (проверено по всему каталогу 2026-09-08), а вот
    # "footmuff"/"rain cover" иногда упоминаются в названии коляски как
    # входящая в комплект деталь — для них дополнительно исключаем реальные
    # признаки того, что это сама коляска (модельные слова "duo"/"twin"/
    # "double", "pushchair"/"stroller"/"pram"/"buggy"/"travel system").
    if "parasol" in name_l:
        return None
    if "sibling seat" in name_l:
        return None
    if "footmuff" in name_l or "rain cover" in name_l or "raincover" in name_l:
        # "Universal Pushchair Footmuff" / "Universal Travel System Rain
        # Cover" — the pushchair-word sits directly against "footmuff"/"rain
        # cover" as a compound noun ("a footmuff that fits pushchairs"), so
        # the footmuff/cover IS the product, not a bundled inclusion. That's
        # different from "...Pushchair with Footmuff" or "...Pushchair &
        # Rain Cover", where a connector ("with"/"&") sits between the
        # pushchair name and the accessory — checked via pushchair_kw below.
        head_noun = re.search(
            r"\b(pushchair|stroller|pram|buggy|travel system)\s+(footmuff|rain\s?cover|raincover)",
            name_l,
        )
        pushchair_kw = ("pushchair", "stroller", "pram", "buggy", "travel system", "duo", "twin", "double")
        if head_noun or not any(kw in name_l for kw in pushchair_kw):
            if "footmuff" in name_l:
                return "Pushchairs", "Footmuffs"
            return None

    # Отдельно продающаяся люлька (carrycot) для коляски — самостоятельный
    # аксессуар, если рядом нет слов, указывающих, что это сама коляска в
    # комплекте с люлькой ("Pushchair with Carrycot", "Travel System with
    # Carrycot" и т.п. остаются в Pushchairs без этой подкатегории).
    if "carrycot" in name_l:
        carrycot_bundle_kw = (
            "pushchair", "stroller", "travel system", "pram", "buggy",
            "duo", "twin", "double", "bundle", "car seat",
        )
        if not any(kw in name_l for kw in carrycot_bundle_kw):
            return "Pushchairs", "Carrycots"

    # Игрушечная "понарошку" мебель/техника для кукол (коляска, автокресло,
    # кроватка) называется теми же словами, что настоящие товары ("Pushchair",
    # "Car Seat", "Cot") — сайт сваливает их в общую "Baby Play & Toys" без
    # подкатегории. Выделяем отдельно, до маппинга через CATEGORY_MAP.
    if "doll" in name_l:
        return "Play & Development", "Dolls & Pretend Play"

    # Бампер/качели/кресло-качалка — тоже падают в общую "Baby Play & Toys"
    # без подкатегории. Исключаем составные бандлы (бампер + стульчик/кроватка/
    # переноска/дорожная кроватка в одном товаре) — они не "чистые" бамперы,
    # оставляем их в общей Play & Development без подкатегории, как и раньше.
    if any(kw in name_l for kw in ("bouncer", "rocker", "swing")) and not any(
        kw in name_l for kw in ("highchair", "high chair", "crib", "cot", "carrier", "bundle")
    ):
        return "Play & Development", "Rockers & Bouncers"

    # Отдельно продающийся дождевик для трайка ("Trike Rain Cover") — это
    # аксессуар, а не сам трайк. Отличается от "Trike with Rain Cover"
    # (сам трайк, дождевик просто входит в комплект) тем, что "trike" и
    # "rain cover" идут вплотную, без связки "with"/"and" между ними.
    if "trike rain cover" in name_l:
        return "Outdoor & Active Accessories", None

    # Трайки/беговелы/самокаты/ride-on-игрушки сайт относит к своей общей
    # категории "Baby Play & Toys" (индивидуальные игры дома), но по смыслу
    # это уличный транспорт — переносим в Outdoor & Active независимо от
    # исходной категории сайта, до маппинга через CATEGORY_MAP.
    # Беговел (balance bike) едет без педалей и рассчитан на возраст младше,
    # чем трайк/велосипед с педалями — отдельная подкатегория, но только
    # для "чистых" беговелов: гибриды "Trike & Balance Bike" (2-in-1/3-in-1/
    # 6-in-1 folding trikes that convert into a balance bike) по факту
    # трайки в первую очередь, остаются в общей "Bikes & Trikes".
    if "balance bike" in name_l and "trike" not in name_l:
        return "Outdoor & Active", "Balance Bikes"
    if any(kw in name_l for kw in ("trike", "tricycle", "scooter")) or re.search(r"\bbike\b", name_l):
        return "Outdoor & Active", "Bikes & Trikes"
    if "ride-on" in name_l or "ride on" in name_l:
        return "Outdoor & Active", "Ride-on Toys"

    # Спальники/свэддлы/пледы (включая пледы из муслина) — текстиль для сна,
    # родственный Crib Bedding по смыслу (не мебель, но и не про кормление),
    # так что сидит в Kids Furniture рядом с ним, а не в Nursing & Feeding.
    # Настоящие муслиновые пелёнки-квадраты (не пледы) — реально используются
    # при кормлении/срыгивании, остаются в Nursing & Feeding.
    if "sleeping bag" in name_l or "sleepsack" in name_l or "swaddle" in name_l or "pram blanket" in name_l:
        return "Kids Furniture", "Sleep & Bedding"
    if "muslin blanket" in name_l:
        return "Kids Furniture", "Sleep & Bedding"
    if "muslin" in name_l:
        return "Nursing & Feeding", "Muslin Squares"
    if re.search(r"\bblankets?\b", name_l) and "bedspread" not in name_l:
        return "Kids Furniture", "Sleep & Bedding"
    if "hooded towel" in name_l:
        return "Bathtime & Changing", "Hooded Towels"
    if re.search(r"\bbibs?\b", name_l):
        return "Nursing & Feeding", "Bibs"

    # Кроватки/манежи/люльки — сайт сваливает все виды в общую "Nursery" без
    # подкатегории, из-за чего "Similar products" на карточке товара не находит
    # соседей по типу и добирает случайные товары из всей Kids Furniture.
    if "safety gate" in name_l:
        return "Kids Furniture", "Safety Gates"
    if "travel cot" in name_l or "playpen" in name_l:
        return "Kids Furniture", "Travel Cots & Playpens"
    if "bedside crib" in name_l or "side crib" in name_l or "beside crib" in name_l:
        return "Kids Furniture", "Bedside Cribs"
    if "moses basket" in name_l:
        return "Kids Furniture", "Moses Baskets"
    # Same "Kids Furniture"/"Bassinets" bucket already used by the US
    # scrapers (silvercrossus, evenflo, babytrend, joovy, summerinfant,
    # uppababy) — found 2026-10-30: nothing here checked for "bassinet" at
    # all, so e.g. "4Moms Mamaroo Sleep Bassinet with Fitted Sheet" fell
    # all the way through to the generic site_category fallback with no
    # subcategory (the " with " guard below correctly keeps it out of
    # Crib Bedding, but nothing else was catching it either).
    if "bassinet" in name_l:
        return "Kids Furniture", "Bassinets"
    if "toddler bed" in name_l:
        return "Kids Furniture", "Toddler Beds"
    if "toy box" in name_l:
        return "Kids Furniture", "Toy Boxes"
    if "wardrobe" in name_l:
        return "Kids Furniture", "Wardrobes"
    if "dresser" in name_l or "changing table" in name_l or "cot top changer" in name_l:
        return "Kids Furniture", "Changing Tables & Dressers"
    if re.search(r"table.{0,6}chair", name_l) or "chair desk" in name_l:
        return "Kids Furniture", "Tables & Chairs"
    # "Cot with ... Mattress" / "Sleep Bassinet with ... Fitted Sheet" is a
    # furniture item that happens to include a mattress/sheet, not a
    # mattress/bedding product in its own right — only trigger Crib Bedding
    # off a bare "mattress"/"fitted sheet" mention when it's not part of a
    # "with ..." furniture bundle description.
    if "bedding set" in name_l:
        return "Kids Furniture", "Crib Bedding"
    if ("fitted sheet" in name_l or "mattress" in name_l) and " with " not in name_l:
        return "Kids Furniture", "Crib Bedding"
    if re.search(r"\bcot bed\b|\bsleigh cot\b|\bcot\b|\bcrib\b", name_l):
        return "Kids Furniture", "Cribs & Cots"
    if "night light" in name_l:
        return "Kids Furniture", "Crib Accessories"

    # Игрушки/развивающие товары — сайт сваливает всё в общую "Baby Play & Toys"
    # без подкатегории, включая уличные (горки, бассейны, домики), которые по
    # смыслу не сравнимы с ходунками или сенсорными игрушками для дома.
    if "swinging crib" in name_l:
        return "Play & Development", "Rockers & Bouncers"
    if "water slide" in name_l or "water & sand" in name_l or "sand activity" in name_l or "playhouse" in name_l or "picnic table" in name_l:
        return "Play & Development", "Outdoor Play"
    if "walker" in name_l:
        return "Play & Development", "Baby Walkers"
    if any(kw in name_l for kw in ("activity mirror", "cuddle soother", "tummy time roller", "activity seat", "activity centre", "entertainer")):
        return "Play & Development", "Activity Toys"

    # Молокоотсосы/бутылочки/подушки для кормления — сайт сваливает в общую
    # "Highchairs & Feeding" без подкатегории наравне со стерилизаторами.
    if "nursing" in name_l and "pillow" in name_l:
        return "Nursing & Feeding", "Nursing Pillows"
    if "bottle warmer" in name_l or "pouch warmer" in name_l:
        return "Nursing & Feeding", "Bottle Warmers"
    if "baby bottle" in name_l or (re.search(r"\bbottles?\b", name_l) and "warmer" not in name_l):
        return "Nursing & Feeding", "Feeding Bottles"

    if site_category in CATEGORY_MAP:
        return CATEGORY_MAP[site_category]

    # Иногда сайт отдаёт в поле category само название товара вместо категории
    # (наблюдалось на реальных данных) — не доверяем неизвестным значениям напрямую,
    # определяем категорию по ключевым словам в названии как запасной вариант.
    if any(kw in name_l for kw in ("travel system", "pushchair", "pram", "stroller", "buggy", "carrycot")):
        return "Pushchairs", None
    if "car seat" in name_l or "carseat" in name_l:
        return "Car Seats", None
    if "cot" in name_l or "crib" in name_l or "mattress" in name_l:
        return "Kids Furniture", None

    return "other", None


BUNDLE_NAME_RE = re.compile(r"bundle|travel system|\d+-piece", re.IGNORECASE)


def product_type_for_crib_bedding(name_l):
    """Crib Bedding mixes fitted sheets, bedding sets, bedspreads, pillowcases,
    mattress covers and standalone mattresses — genuinely different product
    types that "similar products" shouldn't cross-match. Most specific check
    first."""
    if "mattress cover" in name_l:
        return "Mattress Cover"
    # "Crib Set"/"Cot Set (N Pieces)" sounds like a coordinated multi-item set
    # but Chicco's own product text (and URL slugs — "chicco-crib-sheets-...")
    # confirm these are just N identical fitted sheets, not a sheet+pillowcase/
    # duvet set like Avery Row's actual "Bedding Set" — check "sheet" first.
    if "sheet" in name_l:
        return "Fitted Sheet"
    if "bedding set" in name_l:
        return "Bedding Set"
    if "bedspread" in name_l:
        return "Bedspread"
    if "pillowcase" in name_l:
        return "Pillowcase"
    if "crib set" in name_l or "cot set" in name_l:
        return "Fitted Sheet"
    if "mattress" in name_l:
        return "Mattress"
    return None


def product_type_for_sleep_bedding(name_l):
    """Sleep & Bedding mixes swaddles, sleeping bags, pram-specific blankets
    and plain blankets — genuinely different product types."""
    if "sleeping bag" in name_l:
        return "Sleeping Bag"
    if "sleepsack" in name_l or "swaddle" in name_l:
        return "Swaddle"
    if "pram blanket" in name_l:
        return "Pram Blanket"
    if "blanket" in name_l:
        return "Blanket"
    return None


def map_category(site_category, name):
    name_l = (name or "").lower()
    mapped = _map_category_raw(site_category, name_l)
    if mapped is None:
        return None, None, None
    category, subcategory = mapped
    # Multi-item listings ("...3-Piece Bundle", "...Travel System") never
    # carry the literal word "bundle" consistently, so they were left with no
    # subcategory at all in whichever category they landed in (not just
    # Pushchairs — e.g. a Play & Development playhouse+slide+table bundle).
    # Matches the same "Bundle" detection the frontend applies client-side
    # (catalog.html), but stored here so it's consistent everywhere this
    # product renders (its own page, "Similar products", etc.), not just the
    # catalog filter, which was reading it from the name at display time only.
    if subcategory is None and BUNDLE_NAME_RE.search(name_l):
        subcategory = "Bundle"
    if subcategory == "Crib Bedding":
        product_type = product_type_for_crib_bedding(name_l)
    elif subcategory == "Sleep & Bedding":
        product_type = product_type_for_sleep_bedding(name_l)
    else:
        product_type = None
    return category, subcategory, product_type


def parse_bundle_items(html):
    """Extract what's included from the page's "Package Includes" section.
    Two different templates carry this on the site: a Contentful-style JSON
    blob (quotes backslash-escaped since it sits inside a JS string literal,
    seen on bundle/travel-system pages), and a plain HTML
    <h3>Package includes</h3><ul>...</ul> block (seen on e.g. bedding-set
    pages) — try the JSON form first, fall back to the HTML form."""
    idx = html.find('\\"title\\":\\"Package Includes\\"')
    if idx != -1:
        # Stop at the next content section's title, or a generous fallback
        # window — the section itself is normally well under 3000 chars.
        end_idx = html.find('\\"title\\":\\"', idx + 30)
        window = html[idx:end_idx if end_idx != -1 else idx + 3000]
        items = re.findall(r'\\"value\\":\\"([^"\\]+)\\"', window)
        items = [i.strip() for i in items if i.strip()]
        if items:
            return items

    m = re.search(r'Package includes</h3>\s*<ul[^>]*>(.*?)</ul>', html, re.IGNORECASE | re.DOTALL)
    if m:
        items = re.findall(r'<li[^>]*>(.*?)</li>', m.group(1), re.IGNORECASE | re.DOTALL)
        items = [re.sub(r'<[^>]+>', '', i).strip() for i in items]
        items = [i for i in items if i]
        return items if items else None

    return None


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


# The PRODUCT's own weight (chassis), never a child weight limit — see
# product-details.html's normalizeSpecs on the site for the full
# reasoning/validation.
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


# Car Seats: same extraction added to scraper_pramworld.py 2026-10-07 — run
# against the raw retailer description at scrape time (before any AI
# rewrite might drop it), not the stored description, so this stays
# accurate even if the text gets replaced later.
CAR_SEAT_GROUP_RE = re.compile(r'group\s*([0-3]\+?(?:\s*[/\-]\s*[0-3]\+?)*)', re.IGNORECASE)
CAR_SEAT_ISIZE_RE = re.compile(r'i-?\s?size|r\s?129', re.IGNORECASE)
CAR_SEAT_ISOFIX_RE = re.compile(r'isofix', re.IGNORECASE)
CAR_SEAT_HEIGHT_RE = re.compile(r'\b(\d{2,3})\s*(?:to|-|–)\s*(\d{2,3})\s*cm\b', re.IGNORECASE)
CAR_SEAT_WEIGHT_RE = re.compile(r'(?:up to|max\.?|maximum)\s*(\d{1,2})\s*kg', re.IGNORECASE)


def extract_car_seat_specs(text):
    if not text:
        return None, None, None
    is_isize = bool(CAR_SEAT_ISIZE_RE.search(text))
    is_isofix = bool(CAR_SEAT_ISOFIX_RE.search(text))
    group_match = CAR_SEAT_GROUP_RE.search(text)
    if group_match:
        seat_group = f"Group {group_match.group(1)}"
    else:
        height_match = CAR_SEAT_HEIGHT_RE.search(text)
        weight_match = CAR_SEAT_WEIGHT_RE.search(text)
        parts = []
        if height_match:
            parts.append(f"{height_match.group(1)}-{height_match.group(2)}cm")
        if weight_match:
            parts.append(f"up to {weight_match.group(1)}kg")
        seat_group = ", ".join(parts) if parts else None
    if seat_group is None and not is_isofix and not is_isize:
        return None, None, None
    return seat_group, is_isofix, is_isize


# Pushchair feature extraction — same text-mining approach as
# extract_car_seat_specs() above, for the "Pushchair features" filter
# (Suitable from birth / Travel system compatible / One-hand fold) added
# 2026-10-15. Standalone carrycots/footmuffs are excluded — a claim like
# "this pushchair is suitable from birth" doesn't apply to an accessory
# sold on its own.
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


AGE_SUITABILITY_LI_RE = re.compile(r'<li>(?:<b>)?Age Suitability(?:</b>)?:?\s*(?:</b>)?:?\s*([^<]+)</li>', re.IGNORECASE)


def get_product_urls():
    r = requests.get(SITEMAP_URL, headers=HEADERS, timeout=30)
    r.raise_for_status()
    urls = re.findall(r'<loc>(.*?)</loc>', r.text)
    # Только страницы товаров (/p/...), не категории/статьи
    return sorted(set(u.strip() for u in urls if "/p/" in u))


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


def fetch_product(url):
    try:
        r = requests.get(url, headers=HEADERS, timeout=20)
        if r.status_code != 200:
            return None
        r.encoding = "utf-8"
        html = r.text

        schema_match = re.search(
            r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
            html, re.DOTALL
        )
        if not schema_match:
            return None

        try:
            schema = json.loads(schema_match.group(1))
        except Exception:
            return None

        if schema.get("@type") != "Product":
            return None

        name = (schema.get("name") or "")[:250]
        if is_stand_only(name):
            return None
        description = (schema.get("description") or "").strip()

        images = schema.get("image", [])
        if isinstance(images, str):
            images = [images]
        # schema.org "image" иногда содержит ссылку на демо-видео товара
        # (YouTube, videos.ctfassets.net, .mp4) вперемешку с реальными фото — отсеиваем.
        images = [
            img for img in images
            if not any(kw in img.lower() for kw in ("youtube", "vimeo", "videos.ctfassets", ".mp4"))
        ]
        images = [resize_ctfassets_image(img) for img in images]
        image_url = images[0] if images else ""

        offer = schema.get("offers", {}) or {}
        price_val = offer.get("price")
        price_current = f"£{float(price_val):.2f}" if price_val is not None else None

        availability_raw = offer.get("availability", "") or ""
        if "InStock" in availability_raw:
            availability = "in_stock"
        elif "OutOfStock" in availability_raw:
            availability = "out_of_stock"
        elif "PreOrder" in availability_raw or "LimitedAvailability" in availability_raw:
            availability = "unknown"
        else:
            availability = "unknown"

        # RRP/скидка — отдельный блок данных Next.js внутри страницы (не в schema.org),
        # кавычки в нём экранированы обратным слэшем: \"price\":{\"price\":X,\"rrp\":Y,...}
        price_original = None
        rrp_match = re.search(r'\\"price\\":\{\\"price\\":([\d.]+),\\"rrp\\":([\d.]+)', html)
        if rrp_match:
            rrp_val = float(rrp_match.group(2))
            if price_val is not None and rrp_val > float(price_val):
                price_original = f"£{rrp_val:.2f}"
        discount_type = "sale" if price_original else "none"

        brand_obj = schema.get("brand") or {}
        brand = brand_obj.get("name", "") if isinstance(brand_obj, dict) else str(brand_obj)
        if brand.strip().upper() == "UNBRANDED":
            brand = ""

        sku = schema.get("sku") or ""
        external_id = f"tns-{sku}" if sku else f"tns-{url.rstrip('/').split('/')[-1][:100]}"

        site_category = schema.get("category", "")
        category, subcategory, product_type = map_category(site_category, name)
        if category is None:
            return None
        # "Age Suitability" lives in a bullet the JSON-LD `description` field
        # above doesn't carry — found 2026-10-16. For a bundle, several
        # components each get their own bullet (pushchair, car seat, swing,
        # ...); the first one in page order is consistently the pushchair's
        # own, so only that one is used.
        age_suit_match = AGE_SUITABILITY_LI_RE.search(html)
        age_suit_text = age_suit_match.group(1) if age_suit_match else ""
        age_min_months = extract_age_min_months(f"{name} {description} {age_suit_text}")
        weight_kg = extract_weight_kg(f"{name} {description} {age_suit_text}")
        dimensions_cm = extract_dimensions_cm(f"{name} {description} {age_suit_text}")
        material = extract_material(f"{name} {description} {age_suit_text}")
        bundle_items = parse_bundle_items(html) if subcategory == "Bundle" or product_type == "Bedding Set" else None
        seat_group, is_isofix, is_isize = extract_car_seat_specs(f"{name} {description}") if category == "Car Seats" else (None, None, None)
        is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved = extract_pushchair_flags(f"{name} {description} {age_suit_text}", subcategory) if category == "Pushchairs" else (None, None, None, None)

        return {
            "external_id":    external_id,
            "name":           name,
            "brand":          brand,
            "source_store":   SOURCE_STORE,
            "image_url":      image_url,
            "images":         images,
            "product_url":    url,
            "category_url":   url,
            "last_seen_at":   datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "category":       category,
            "subcategory":    subcategory,
            "product_type":   product_type,
            "discount_type":  discount_type,
            "price_current":  price_current,
            "price_original": price_original,
            "currency":       "GBP",
            "availability":   availability,
            "in_stock":       availability == "in_stock",
            "description":    description,
            "age_min_months": age_min_months,
            "weight_kg":      weight_kg,
            "dimensions_cm":  dimensions_cm,
            "material":       material,
            "bundle_items":   bundle_items,
            "seat_group":     seat_group,
            "is_isofix":      is_isofix,
            "is_isize":       is_isize,
            "is_from_birth":    is_from_birth,
            "is_one_hand_fold": is_one_hand_fold,
            "is_travel_system": is_travel_system,
            "is_cabin_approved": is_cabin_approved,
        }
    except Exception as e:
        print(f"  Ошибка {url}: {e}")
        return None


def fetch_all(urls, max_workers=8):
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
            if done % 50 == 0:
                print(f"  {done}/{total}...")
    return products


def save_to_supabase(products):
    products = [p for p in products if p.get("image_url") or p.get("description")]
    in_stock_list = [p for p in products if p.get("availability") == "in_stock"]
    valid_ids = [p["external_id"] for p in in_stock_list]

    print(f"Товаров для сохранения: {len(in_stock_list)}")

    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()

    # Защита от массового удаления при сбое скрапинга (например, сайт заблокировал
    # запросы с IP раннера и все товары ошибочно получили availability=unknown/out_of_stock).
    # Если новых in_stock товаров 0, а в БД сейчас есть товары этого магазина — это почти
    # наверняка сбой скрапинга, а не реальная распродажа всего ассортимента за ночь.
    cur.execute("SELECT COUNT(*) FROM products WHERE source_store = %s", (SOURCE_STORE,))
    existing_count = cur.fetchone()[0]
    if len(in_stock_list) == 0 and existing_count > 0:
        print(
            f"ВНИМАНИЕ: 0 товаров помечены как in_stock, но в БД сейчас "
            f"{existing_count} товаров {SOURCE_STORE}. Похоже на сбой скрапинга "
            f"(например, блокировка сайта) — пропускаем удаление и обновление, "
            f"чтобы не стереть каталог."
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
                availability, in_stock, description, age_min_months, weight_kg, dimensions_cm, material, bundle_items,
                seat_group, is_isofix, is_isize, is_from_birth, is_one_hand_fold, is_travel_system, is_cabin_approved, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(product_type)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s, %(age_min_months)s, %(weight_kg)s, %(dimensions_cm)s, %(material)s, %(bundle_items)s,
                %(seat_group)s, %(is_isofix)s, %(is_isize)s, %(is_from_birth)s, %(is_one_hand_fold)s, %(is_travel_system)s, %(is_cabin_approved)s, NOW()
            )
            ON CONFLICT (external_id) DO UPDATE SET
                name            = EXCLUDED.name,
                brand           = EXCLUDED.brand,
                source_store    = EXCLUDED.source_store,
                image_url       = CASE WHEN products.image_url_override THEN products.image_url ELSE EXCLUDED.image_url END,
                images          = CASE WHEN products.image_url_override THEN products.images ELSE EXCLUDED.images END,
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
                weight_kg       = COALESCE(EXCLUDED.weight_kg, products.weight_kg),
                dimensions_cm   = COALESCE(EXCLUDED.dimensions_cm, products.dimensions_cm),
                material        = COALESCE(EXCLUDED.material, products.material),
                bundle_items    = COALESCE(EXCLUDED.bundle_items, products.bundle_items),
                seat_group      = COALESCE(EXCLUDED.seat_group, products.seat_group),
                is_isofix       = COALESCE(EXCLUDED.is_isofix, products.is_isofix),
                is_isize        = COALESCE(EXCLUDED.is_isize, products.is_isize),
                is_from_birth    = COALESCE(EXCLUDED.is_from_birth, products.is_from_birth),
                is_one_hand_fold = COALESCE(EXCLUDED.is_one_hand_fold, products.is_one_hand_fold),
                is_travel_system = COALESCE(EXCLUDED.is_travel_system, products.is_travel_system),
                is_cabin_approved = COALESCE(EXCLUDED.is_cabin_approved, products.is_cabin_approved),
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
    print("Парсим The Nursery Store (thenurserystore.com)")
    print("=" * 50)

    urls = get_product_urls()
    print(f"Найдено URL в sitemap: {len(urls)}")

    products = fetch_all(urls)
    products = [p for p in products if p]
    print(f"Успешно спарсено: {len(products)} товаров")

    by_cat = {}
    for p in products:
        by_cat.setdefault(p["category"], 0)
        by_cat[p["category"]] += 1
    for cat, cnt in sorted(by_cat.items()):
        print(f"  {cat}: {cnt}")

    products = enrich_descriptions(products)
    save_to_supabase(products)
    print("Готово!")


if __name__ == "__main__":
    main()
