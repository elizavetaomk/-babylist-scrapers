from datetime import datetime, timezone
import re
import time
import os
import requests
import psycopg2
import psycopg2.extras

STORE_URL = "https://www.avery-row.com"
PRODUCTS_API = f"{STORE_URL}/products.json"

DB_URL = os.environ.get("DB_URL", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")

HEADERS = {"User-Agent": "Mozilla/5.0"}

SOURCE_STORE = "Avery Row"
BRAND_DEFAULT = "Avery Row"

MARKETING_PHRASES = [
    "shop now", "buy now", "order now", "available at", "visit our", "visit us",
    "discover our", "explore our", "find out more", "click here", "learn more at",
    "add to cart", "add to bag", "purchase", "free delivery", "free shipping",
    "keep an eye out", "early access", "avery-row.com", "avery row",
]

# The store's own product_type field is unreliable — the same real product
# type ("Cuddle Cloth", muslin blankets, etc.) is scattered across several
# different type values, and ~30% of listings have no type at all. Classify
# by title/tag keywords instead, checked against real product names
# (2026-09-15).
#
# Not baby-gear at all — seasonal home decor (napkins, ornaments, tea
# towels, bunting, cushions, table runners), digital gift cards/checkout
# line items (personalisation fee, "Carriage" = shipping), and mum-focused
# self-care sets (candles, cosmetics bags, pregnancy/wellness gift sets) —
# no price-comparison value for a baby-product aggregator. Checked against
# real product names (2026-09-15). Skip before any category matching.
SKIP_KEYWORDS = (
    "gift card", "gift note", "christmas tree decoration", "christmas ornament",
    "paper christmas", "napkins, set of", "tea towels, set of",
    "embroidered bow napkins", "personalisation", "carriage",
    "bunting", "table runner", "stocking", "cushion", "eye mask",
    "time for you", "cosmetics case", "vanity case", "keepsake case",
    "wellness gift set", "new mum gift set", "pregnancy gift set",
    "free gift:",
)

# Knitwear/clothing accessories (bonnets, booties, bed socks) and genuine
# clothing (pyjamas, sleepsuits) — sized items with no meaningful price-
# comparison value across stores, same reasoning as Elodie Details' clothing
# skip list.
SKIP_CLOTHING_KEYWORDS = ("bonnet", "booties", "bed socks", "pyjamas", "sleepsuit")

# Multi-item gift-set bundles that mix products across our categories —
# keep them (real, comparable-priced products) but file under "Bundle" in
# whichever category best matches their actual contents rather than leaving
# them uncategorised.
BUNDLE_KEYWORDS = {
    "nursery bundle":                     ("Kids Furniture", "Bundle"),
    "baby nursing bundle":                ("Nursing & Feeding", "Bundle"),
    "baby changing accessories bundle":   ("Bathtime & Changing", "Bundle"),
    "out & about bundle":                 ("Bags & Storage", "Bundle"),
}

# "New Baby Gift Set"/"Gift Box" items — explicitly marketed and boxed as
# gifts, not practical bundles — go to the same shared gifting category as
# Elodie's "Sets" and Studio Hop's personalised items, rather than being
# split across whichever category their individual contents would suggest
# (a rattle+muslins set isn't really "Toys", a blanket-in-a-gift-box isn't
# really just "Sleep & Bedding").
GIFT_SET_KEYWORDS = ("new baby gift set", "new baby essentials gift set", "gift box")


def classify(title, tags):
    t = title.lower()
    tags_l = " ".join(tags or []).lower()

    if any(kw in t for kw in SKIP_KEYWORDS):
        return None
    if any(kw in t for kw in SKIP_CLOTHING_KEYWORDS):
        return None

    for kw, mapped in BUNDLE_KEYWORDS.items():
        if kw in t:
            return mapped

    if any(kw in t for kw in GIFT_SET_KEYWORDS):
        return ("Baby Gifts", "Sets")

    if "changing backpack" in t or "changing tote bag" in t or "changing bag" in t or "pram organiser" in t or "wash bag" in t or "nappy bag" in t:
        return ("Bags & Storage", "Changing Bags")
    if "nappy caddy" in t or "storage basket" in t:
        return ("Bags & Storage", "Organisers")

    if "pram bag clips" in t:
        return None

    # A replacement cover isn't a standalone changing mat — it's a fabric
    # accessory for a mat you already own, not comparable to the full
    # product it's lumped in with. Check before the general "changing mat"
    # match below, since "changing mat cover" also contains "changing mat"
    # as a substring (found 2026-10-06: 8 Avery Row covers sitting in the
    # Changing Mats subcategory alongside actual mats). Named specifically
    # rather than a generic "Accessories" bucket, matching this same
    # category's existing "Wipes Covers" subcategory precedent.
    if "changing mat" in t and "cover" in t:
        return ("Bathtime & Changing", "Changing Mat Covers")
    if "changing mat" in t or "pram liner" in t or "changing basket" in t:
        return ("Bathtime & Changing", "Changing Mats")
    if "hooded towel" in t or "bath mitt" in t:
        return ("Bathtime & Changing", "Hooded Towels")
    if "wipes cover" in t:
        return ("Bathtime & Changing", "Wipes Covers")

    if "pillowcase" in t:
        return ("Kids Furniture", "Crib Bedding")
    if any(kw in t for kw in ("bedding set", "fitted sheet", "bedspread", "cot bumper", "sleep bag liner")):
        return ("Kids Furniture", "Crib Bedding")

    if "nursing pillow" in t:
        return ("Nursing & Feeding", "Nursing Pillows")
    if "sleeved bib" in t or re.search(r"\bbib\b", t):
        return ("Nursing & Feeding", "Bibs")
    if "pacifier holder" in t:
        return ("Nursing & Feeding", "Newborn Essentials")
    if "muslin blanket" in t:
        return ("Kids Furniture", "Sleep & Bedding")
    if "muslin" in t:
        return ("Nursing & Feeding", "Muslin Squares")
    if "sleeping bag" in t:
        return ("Kids Furniture", "Sleep & Bedding")
    if "blanket" in t:
        return ("Kids Furniture", "Sleep & Bedding")

    if "cuddle cloth" in t:
        return ("Play & Development", "Comforters")
    if "mat & book bundle" in t:
        return ("Play & Development", "Bundle")
    if "activity mat" in t or "stay & play mat" in t or "playmat" in t:
        return ("Play & Development", "Playmat")
    if "fabric book" in t:
        return ("Play & Development", "Book")
    if "crown" in t and ("dress" in tags_l or "toy" in tags_l):
        return ("Play & Development", "Dolls & Pretend Play")
    if "rattle" in t or "little hands toy" in t:
        return ("Play & Development", "Toys")
    if "toy bundle" in t:
        return ("Play & Development", "Bundle")

    return None


def resize_shopify_image(url):
    """Requests a smaller rendition from Shopify's CDN instead of the full-size
    original — product cards only ever display these at a few hundred px wide,
    but the raw CDN URL can be 300-800KB+ per image."""
    if not url:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}width=600&format=pjpg"


def clean_html(html):
    """Strip tags but keep the structure the frontend's own formatter looks
    for (product-details.html's formatDescriptionHtml): bullet points as
    "\\n\u2022 ..." lines and paragraph breaks as blank lines — collapsing
    everything to one flat space-joined string loses list/paragraph
    structure the source HTML actually had."""
    if not html:
        return ""
    text = html

    # Handle each <li>...</li> as one unit first \u2014 Avery Row's own markup
    # often has stray tags/newlines *inside* a single bullet (e.g.
    # "<li>\n<meta charset=\"UTF-8\">Made from ... <br>\n</li>"), so replacing
    # the opening/closing tags separately leaves the bullet marker and its
    # text on different lines instead of one clean "\u2022 text" line.
    def li_repl(m):
        inner = re.sub(r"<[^>]+>", " ", m.group(1))
        inner = re.sub(r"\s+", " ", inner).strip()
        return f"\n\u2022 {inner}" if inner else ""
    text = re.sub(r"<li[^>]*>(.*?)</li>", li_repl, text, flags=re.IGNORECASE | re.DOTALL)

    text = re.sub(r"</p>", "\n\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"[ \t]+", " ", text)
    lines = [ln.strip() for ln in text.split("\n")]

    # Drop blank lines that separate two consecutive bullets — the frontend's
    # own formatter (formatDescriptionHtml) treats a blank line as a hard
    # block break, so leaving one between bullets would fragment one list
    # into several single-item lists instead of one clean 5-item list.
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


def parse_bedding_set_items(body_html):
    """Bedding set listings state what's in the set as a single bullet —
    "Includes duvet cover and pillowcase" — inside the product's own
    body_html. Split that into individual component items.

    Must anchor to a whole <li> whose cleaned text *starts with* "Includes"
    — a bare, unanchored search for "Includes" anywhere in the page matches
    ordinary sentence text too (e.g. "...this new baby gift set includes
    our soft organic cotton muslins...") and captures garbage from the
    wrong part of the description entirely."""
    for li_match in re.finditer(r"<li[^>]*>(.*?)</li>", body_html or "", re.IGNORECASE | re.DOTALL):
        text = re.sub(r"<[^>]+>", " ", li_match.group(1))
        text = re.sub(r"\s+", " ", text).strip()
        if text.lower().startswith("includes "):
            parts = re.split(r",\s*|\s+and\s+", text[len("includes "):].strip())
            items = [p.strip().capitalize() for p in parts if p.strip()]
            return items if items else None
    return None


def parse_gift_set_items(body_html):
    """Gift-set listings use one of two patterns: a "Set includes:" label
    followed by a dedicated <ul> with one component per <li> (the richer
    sets — nappy caddy, changing mat, muslins, wipes cover, toy, etc.), or —
    same as bedding sets — a single "Includes X and Y" bullet when there are
    only two components. Try the structured list first; a stray empty
    <ul></ul> often sits between the intro paragraph and the real one, so
    scan forward for the first <ul> that actually has <li> content."""
    body_html = body_html or ""
    # Require the colon — "Set includes:" is the structured-list label;
    # without it this also matches ordinary sentence text like "...this new
    # baby gift set includes our soft organic cotton muslins..." which has
    # no dedicated <ul> of components at all.
    idx = body_html.lower().find("set includes:")
    if idx != -1:
        for ul_match in re.finditer(r"<ul[^>]*>(.*?)</ul>", body_html[idx:], re.IGNORECASE | re.DOTALL):
            items = re.findall(r"<li[^>]*>(.*?)</li>", ul_match.group(1), re.IGNORECASE | re.DOTALL)
            items = [re.sub(r"<[^>]+>", " ", i) for i in items]
            items = [re.sub(r"\s+", " ", i).strip() for i in items]
            items = [i for i in items if i]
            if items:
                return items
    return parse_bedding_set_items(body_html)


def is_marketing_copy(text):
    if not text or len(text.strip()) < 30:
        return True
    return any(phrase in text.lower() for phrase in MARKETING_PHRASES)


def generate_description(name, raw_description, category):
    import anthropic
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    prompt = (
        f"You are writing product descriptions for a UK baby products "
        f"comparison website.\n\n"
        f"Product: {name}\n"
        f"Category: {category}\n"
        f"Original text from the retailer: {raw_description}\n\n"
        f"Write a factual, neutral product description (2-3 sentences) that:\n"
        f"- Describes what the product is and its key features\n"
        f"- Does NOT mention the store, buying, shopping, or prices\n"
        f"- Does NOT use 'coming soon' / launch teaser language\n"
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


# Age (months) — never extracted at all for this store before (found
# 2026-10-20 checking why Play & Development showed 0% coverage here, even
# though copy regularly says "newborn"/"newborns" — Avery Row's own
# lifestyle-brand phrasing, e.g. "thoughtful keepsake for newborns", rarely
# uses "from birth" the other stores' product copy favours). Same regex set
# already proven across the other Shopify-based scrapers.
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


def process_product(p):
    title = p.get("title", "")
    handle = p.get("handle", "")
    tags = p.get("tags", [])

    mapped = classify(title, tags)
    if mapped is None:
        return None
    category, subcategory = mapped

    product_type = None
    if subcategory == "Crib Bedding":
        # Crib Bedding mixes fitted sheets, bedding sets, bedspreads,
        # pillowcases, mattress covers and standalone mattresses — genuinely
        # different product types that "similar products" shouldn't
        # cross-match. Most specific check first.
        # "Crib Set"/"Cot Set (N Pieces)" sounds like a coordinated multi-item
        # set but on Chicco's listings that name always turned out to mean
        # N identical fitted sheets, not a sheet+pillowcase/duvet set like
        # Avery Row's actual "Bedding Set" — check "sheet" first.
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
    elif subcategory == "Sleep & Bedding":
        # Mixes swaddles, sleeping bags, pram-specific blankets and plain
        # blankets — genuinely different product types that "similar
        # products" shouldn't cross-match.
        title_l = title.lower()
        if "sleeping bag" in title_l:
            product_type = "Sleeping Bag"
        elif "sleepsack" in title_l or "swaddle" in title_l:
            product_type = "Swaddle"
        elif "pram blanket" in title_l:
            product_type = "Pram Blanket"
        elif "blanket" in title_l:
            product_type = "Blanket"

    vendor = p.get("vendor", "") or BRAND_DEFAULT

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
    discount_type = (
        "sale"
        if price_original and max(compare_prices) > min(prices)
        else "none"
    )

    images = p.get("images", [])
    image_url = resize_shopify_image(images[0]["src"]) if images else ""
    all_images = [resize_shopify_image(img["src"]) for img in images if img.get("src")]

    description = clean_html(p.get("body_html", ""))
    age_min_months = extract_age_min_months(f"{title} {description}")
    dimensions_cm = extract_dimensions_cm(f"{title} {description}")
    material = extract_material(f"{title} {description}")
    if product_type == "Bedding Set":
        bundle_items = parse_bedding_set_items(p.get("body_html", ""))
    elif subcategory == "Sets":
        bundle_items = parse_gift_set_items(p.get("body_html", ""))
    else:
        bundle_items = None

    return {
        "external_id":    f"averyrow-{handle}",
        "name":           title[:250],
        "brand":          vendor[:100],
        "source_store":   SOURCE_STORE,
        "image_url":      image_url,
        "images":         all_images[:10],
        "image_hover_url": all_images[1] if len(all_images) > 1 else None,
        "product_url":    f"{STORE_URL}/products/{handle}",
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
        "age_min_months": age_min_months,
        "bundle_items":   bundle_items,
        "dimensions_cm":  dimensions_cm,
        "material":       material,
    }


def is_url_alive(url):
    """Shopify products.json can list products whose pages 404. HEAD always
    returns 200 on Shopify (quirk), so validate with GET."""
    try:
        r = requests.get(url, headers=HEADERS, timeout=15, allow_redirects=True)
        if r.url.rstrip("/") != url.rstrip("/") and "/products/" not in r.url:
            return False  # redirected away from the product page
        return r.status_code == 200
    except Exception:
        return False


def filter_dead_urls(products):
    alive, dead = [], []
    for p in products:
        if is_url_alive(p["product_url"]):
            alive.append(p)
        else:
            dead.append(p["name"])
        time.sleep(0.3)
    if dead:
        print(f"Пропущено {len(dead)} товаров с недоступным URL:")
        for name in dead:
            print(f"  - {name}")
    return alive


def save_to_supabase(products):
    in_stock_list = [p for p in products if p.get("availability") == "in_stock"]
    in_stock_list = filter_dead_urls(in_stock_list)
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
                availability, in_stock, description, image_hover_url, age_min_months, bundle_items,
                dimensions_cm, material, updated_at
            ) VALUES (
                %(external_id)s, %(name)s, %(brand)s, %(source_store)s,
                %(image_url)s, %(images)s, %(product_url)s, %(category_url)s,
                %(last_seen_at)s, %(category)s, %(subcategory)s, %(product_type)s, %(discount_type)s,
                %(price_current)s, %(price_original)s, %(currency)s,
                %(availability)s, %(in_stock)s, %(description)s, %(image_hover_url)s, %(age_min_months)s, %(bundle_items)s,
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
                bundle_items    = COALESCE(EXCLUDED.bundle_items, products.bundle_items),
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
    print("Парсим Avery Row")
    print("=" * 50)

    raw_products = get_all_products()
    print(f"Всего из API: {len(raw_products)}")

    products = []
    for p in raw_products:
        processed = process_product(p)
        if processed:
            products.append(processed)

    print(f"После фильтрации: {len(products)} товаров")
    for p in products:
        flag = "in_stock" if p["availability"] == "in_stock" else "out_of_stock"
        print(f"  [{flag}] {p['name']} — {p['price_current']} "
              f"({p['category']} / {p['subcategory'] or 'без подкатегории'})")

    products = enrich_descriptions(products)
    save_to_supabase(products)
    print("Готово!")


if __name__ == "__main__":
    main()
