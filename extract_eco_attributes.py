"""Eco & Safety attribute pilot — extracts material/certification/safety/
packaging/longevity claims from each product's own scraped description
and writes them to products.eco_attributes (+ eco_score/eco_score_basis/
eco_checked_at).

Runs centrally after every scraper has finished for the night, same
pattern as match_products.py — not per-scraper logic, so the extraction
rules live in one place and apply uniformly regardless of which store a
listing came from.

Deliberately NOT a certificate-verification system. Every attribute this
writes gets status="brand_claim": a keyword match against a retailer's
own product copy, not a checked certificate, logo scan, or brand audit.
"verified"/"needs_review" statuses are reserved for a future manual pass
and this script never writes them — a reader should never read
"verified" here and assume someone checked a GOTS license number.

Scoped to the 7 categories where a full-catalogue audit found real (not
just noisy-keyword) coverage: Nursing & Feeding (51%), Bathtime &
Changing (36%), Play & Development (36%), Kids Furniture (26%), High
Chairs (13%), Pushchairs (9%) — all from the 2026-10-26/27 pass. Car
Seats was deliberately excluded in that same pass: the materials/
certification vocabulary above was either absent or thin marketing
fluff ("grows with your child") there, confirmed by spot-checking, not
just counting hits. It went back in on 2026-10-30 with its own separate
safety vocabulary instead (R129/i-Size, side-impact, support leg/anti-
rebound bar, crash-tested, energy-absorbing shell — see the Car Seats
block in ATTRIBUTES below) — real coverage 2.2%-47.7% depending on the
attribute, each confirmed genuine by sampling. Everything outside these
7 categories is still excluded. Several attributes an earlier draft of
this list included were dropped entirely after checking the live
catalogue: EU Ecolabel, B Corp and Fairtrade had ~0 matches catalogue-
wide, and a naive "water-repellent" pattern for PFC-free turned out to
have zero actual PFC-free mentions behind any of its 238 matches on
Pushchairs — every one was a plain "water-repellent fabric" line with
no eco claim in it at all.
"""

import os
import re
import json
import psycopg2
import psycopg2.extras
from datetime import date

DB_URL = os.environ.get("DB_URL", "")

ECO_CATEGORIES = {
    "Nursing & Feeding", "Bathtime & Changing", "Play & Development",
    "Kids Furniture", "High Chairs", "Pushchairs", "Car Seats",
}

ATTRIBUTES = [
    # (label, bucket, regex)
    ("Organic cotton", "materials", r'\borganic cotton\b'),
    ("Bamboo", "materials", r'\bbamboo\b'),
    ("Recycled plastic", "materials", r'\brecycled plastic\b'),
    ("Recycled aluminium", "materials", r'\brecycled alumin'),
    ("Recycled fabric", "materials", r'\brecycled (?:fabric|polyester|yarn|textile)\b'),
    ("Natural rubber", "materials", r'\bnatural rubber\b'),
    ("Stainless steel", "materials", r'\bstainless[\s-]?steel\b'),
    ("Food-grade silicone", "materials", r'\bfood[- ]grade silicone\b'),
    ("Wool", "materials", r'\bwool\b'),
    ("Merino wool", "materials", r'\bmerino\b'),
    ("Beechwood", "materials", r'\bbeech[\s-]?wood\b|\bbeech\b'),
    ("Vegan leather", "materials", r'\bvegan leather\b'),
    # Added 2026-10-29 after a user-prompted audit of 10,311 in-scope
    # descriptions for missed eco/safety terms — each below was checked
    # for real, non-noisy hits before adding (several candidates with 0-2
    # genuine matches, e.g. Hemp, Cork, Organic wool, Compostable, were
    # tried and dropped; "REACH" alone was 100% false positives, every
    # single hit was the verb "reach [for/out]", not the EU chemical
    # regulation — not added).
    ("TENCEL/Lyocell", "materials", r'\b(tencel|lyocell)\b'),
    ("Plant-based", "materials", r'\bplant-based\b'),
    ("Rattan", "materials", r'\brattan\b'),
    ("Recycled ocean plastic", "materials", r'\bocean[- ]bound\b|\bocean plastic\b'),
    ("Biodegradable", "materials", r'\bbiodegradable\b'),

    ("GOTS certified", "certifications", r'\bGOTS\b'),
    # OEKO-TEX/GREENGUARD and the whole EN/ASTM/R129 family below are
    # mechanical/chemical-safety standards, not environmental ones — they
    # were sitting in "certifications" alongside genuinely eco standards
    # (GOTS/GRS/FSC), which blended straight into eco_score below. Moved
    # to "safety" (2026-11-16, building the Eco-score feature) so the
    # eco grade only ever reflects genuinely environmental claims — see
    # compute_eco_score/compute_safety_score below.
    ("OEKO-TEX Standard 100", "safety", r'\bOEKO-?TEX\b'),
    ("GREENGUARD Gold", "safety", r'\bGREENGUARD\b'),
    # Found 2026-10-27: a plain \s? pattern missed "EN-71" (hyphenated),
    # the more common way this standard is actually written — e.g.
    # "Tested and approved according to European Safety standard EN-71."
    # Same class of bug checked and fixed for Stainless steel above;
    # every other two-word attribute phrase here was checked against a
    # hyphenated variant too and came back clean (0 misses).
    ("EN71 compliant", "safety", r'\bEN[\s-]?71\b'),
    # Found 2026-10-29 (user spotted it on a Joie high chair): the European
    # safety standard specifically for children's high chairs. Checked
    # real coverage first — 13 products catalogue-wide (High Chairs from
    # Mamas & Papas and Winstanleys Pramworld), all written as plain
    # "EN14988" with no hyphen/space variant in practice, but the pattern
    # still allows for one on the EN71 precedent above.
    ("EN14988 compliant", "safety", r'\bEN[\s-]?14988\b'),
    # The rest of the EN-standard family added in the same 2026-10-29
    # audit — each checked for real catalogue hits first (pushchairs,
    # cots/cradles, booster seats respectively).
    ("EN1888 compliant", "safety", r'\bEN[\s-]?1888\b'),
    ("EN716 compliant", "safety", r'\bEN[\s-]?716\b'),
    ("EN1130 compliant", "safety", r'\bEN[\s-]?1130\b'),
    ("EN12790 compliant", "safety", r'\bEN[\s-]?12790\b'),
    ("ASTM compliant", "safety", r'\bASTM\b'),
    ("GRS certified", "certifications", r'\bGRS\b|global recycled standard'),
    ("FSC certified", "certifications", r'\bFSC\b'),

    # JoyBuy's own copy writes this as "BPA/BPS-free" (found 2026-10-29) —
    # the shared "-free" suffix sits after a second chemical name, not
    # right after "BPA", so a plain \bBPA[- ]?free\b misses it entirely.
    ("BPA-free", "safety", r'\bBPA(?:/\w+)*[- ]?free\b'),
    ("Phthalate-free", "safety", r'\bphthalate[- ]?free\b'),
    ("Fragrance-free", "safety", r'\bfragrance[- ]?free\b'),
    ("Non-toxic", "safety", r'\bnon[- ]?toxic\b'),
    ("Latex-free", "safety", r'\blatex[- ]?free\b'),
    ("PVC-free", "safety", r'\bPVC[- ]?free\b'),
    ("Lead-free", "safety", r'\blead[- ]?free\b'),
    ("Nickel-free", "safety", r'\bnickel[- ]?free\b'),
    # Only 2 real catalogue matches (both soother/dummy clips) — below the
    # bar that dropped Compostable/Organic wool/Zero waste etc. in the
    # 2026-10-29 audit, kept anyway per explicit user request given it's a
    # mouth/skin-contact safety claim on a product type babies chew on.
    ("Metal-free", "safety", r'\bmetal[- ]?free\b'),
    ("Toxin-free", "safety", r'\btoxin[- ]?free\b'),
    ("Chemical-free", "safety", r'\bchemical[- ]?free\b'),
    ("Hypoallergenic", "safety", r'\bhypoallergenic\b'),
    ("Dermatologically tested", "safety", r'\bdermatologically tested\b'),

    # Scoped tightly to the word "packaging" itself so a material claim
    # like "plastic-free toy" never gets miscounted as a packaging claim —
    # found 2026-10-26 that a looser pattern would have conflated the two.
    ("Plastic-free packaging", "packaging", r'plastic[- ]?free[^.]{0,30}packaging|packaging[^.]{0,30}plastic[- ]?free'),
    ("Recyclable packaging", "packaging", r'recyclable[^.]{0,30}packaging|packaging[^.]{0,30}recyclable'),
    ("Minimal packaging", "packaging", r'\bminimal packaging\b'),

    ("Reusable", "longevity", r'\breusable\b'),
    ("Repairable", "longevity", r'\brepairable\b'),
    ("Grows with your child", "longevity", r'\bgrows? with (?:me|your child|baby)\b|\bgrow[- ]with[- ]me\b'),
    ("Multi-use", "longevity", r'\bmulti[- ]use\b'),
    ("Lifetime warranty", "longevity", r'\blifetime warranty\b'),

    # Car Seats — added 2026-10-30 when Car Seats itself went back into
    # ECO_CATEGORIES. The materials/eco-certification vocabulary above was
    # exactly what the 2026-10-26/27 audit found mostly absent or fluffy
    # for this category — these five are a different, car-seat-specific
    # safety vocabulary instead, each checked for real (not noisy)
    # catalogue coverage first: R129/i-Size 47.7% (435/911), side-impact
    # 40.0% (364), support leg/anti-rebound bar 11.5% (105), crash-tested
    # 2.2% (20), energy-absorbing shell 3.5% (32) — all confirmed genuine
    # safety claims by sampling, not just counting hits.
    ("R129 / i-Size approved", "certifications", r'\bR\s?129\b|\bi-?Size\b'),
    ("Side-impact protection", "safety", r'side[- ]impact'),
    ("Support leg / anti-rebound bar", "safety", r'\b(?:support|load)[- ]leg\b|anti-rebound bar\b'),
    ("Crash tested", "safety", r'crash[- ]tested?\b|crash[- ]test\b'),
    ("Energy-absorbing shell", "safety", r'energy[- ]absorb'),
]

COMPILED = [(label, bucket, re.compile(rx, re.IGNORECASE)) for label, bucket, rx in ATTRIBUTES]

# Certifications are the strongest, most specific signal (a named
# standard with real criteria behind it) — weighted higher than a bare
# material mention, which only says what something is made of, not that
# it passed any check.
BUCKET_WEIGHT = {"certifications": 25, "materials": 15, "safety": 15, "packaging": 10, "longevity": 10}

# eco_score and safety_score are deliberately two separate numbers now
# (2026-11-16, building the Eco-score feature from
# "BabySorted — три инновационные функции.pdf") — "ecological" and
# "safe" are different questions, and blending a car seat's R129
# compliance into the same score as its recycled-plastic housing read as
# nonsensical once we tried to put an A-E eco grade on top of it. Every
# non-safety bucket is "eco"; the safety bucket (now including the
# mechanical/chemical-safety certifications moved there above) is its
# own score.
ECO_BUCKETS = {"certifications", "materials", "packaging", "longevity"}
SAFETY_BUCKETS = {"safety"}


def extract_attributes(description):
    if not description:
        return []
    return [(label, bucket) for label, bucket, rx in COMPILED if rx.search(description)]


def _compute_bucket_score(found, buckets, noun):
    matched = [(label, bucket) for label, bucket in found if bucket in buckets]
    # Never score off a single weak signal — matches the "don't call it
    # eco-friendly for one attribute" rule this whole pilot is built
    # around.
    if len(matched) < 2:
        return None, None
    score = min(100, sum(BUCKET_WEIGHT[bucket] for _, bucket in matched))
    basis = f"Based on {len(matched)} brand-stated {noun} attribute{'s' if len(matched) != 1 else ''}"
    return score, basis


def compute_eco_score(found):
    return _compute_bucket_score(found, ECO_BUCKETS, "eco")


def compute_safety_score(found):
    return _compute_bucket_score(found, SAFETY_BUCKETS, "safety")


def build_eco_attributes_json(found, checked_at):
    return json.dumps([
        {"attribute": label, "bucket": bucket, "status": "brand_claim",
         "source": "scraped_description", "checked_at": checked_at}
        for label, bucket in found
    ])


def main():
    today = date.today().isoformat()
    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()

    cur.execute(
        "SELECT id, description FROM products "
        "WHERE category = ANY(%s) AND in_stock = true",
        (list(ECO_CATEGORIES),),
    )
    rows = cur.fetchall()
    print(f"Товаров в охваченных категориях: {len(rows)}")

    # Every in-scope row gets written every run, including a genuine zero
    # match — eco_attributes = '[]' (checked, found nothing) is a distinct,
    # meaningful state from NULL (category out of scope / never checked),
    # which product-details.html uses to show an explicit "we looked and
    # found nothing" note instead of just hiding the whole section. Found
    # 2026-10-29: before this, a zero-match row was simply skipped here and
    # left NULL by whatever value it already had, indistinguishable from a
    # category this pilot never scans at all.
    updates = []
    with_any = 0
    with_eco_score = 0
    with_safety_score = 0
    for product_id, description in rows:
        found = extract_attributes(description)
        if found:
            with_any += 1
        eco_score, eco_basis = compute_eco_score(found)
        if eco_score is not None:
            with_eco_score += 1
        safety_score, safety_basis = compute_safety_score(found)
        if safety_score is not None:
            with_safety_score += 1
        updates.append((
            build_eco_attributes_json(found, today),
            eco_score, eco_basis, safety_score, safety_basis, today, product_id,
        ))

    print(f"С хотя бы одним атрибутом: {with_any}")
    print(f"С eco_score (2+ eco-атрибута): {with_eco_score}")
    print(f"С safety_score (2+ safety-атрибута): {with_safety_score}")

    if updates:
        psycopg2.extras.execute_batch(
            cur,
            "UPDATE products SET eco_attributes = %s, eco_score = %s, "
            "eco_score_basis = %s, safety_score = %s, safety_score_basis = %s, "
            "eco_checked_at = %s WHERE id = %s",
            updates, page_size=200,
        )
        print(f"Обновлено: {len(updates)} записей")

    # Out-of-scope categories (or now out-of-stock items) should never
    # carry eco data from an earlier run that included them by mistake.
    cur.execute(
        "UPDATE products SET eco_attributes = NULL, eco_score = NULL, "
        "eco_score_basis = NULL, safety_score = NULL, safety_score_basis = NULL, "
        "eco_checked_at = NULL "
        "WHERE eco_attributes IS NOT NULL "
        "AND (category != ALL(%s) OR in_stock = false)",
        (list(ECO_CATEGORIES),),
    )
    if cur.rowcount:
        print(f"Сброшено eco-данных вне охвата/не в наличии: {cur.rowcount}")

    conn.commit()
    cur.close()
    conn.close()
    print("Готово.")


if __name__ == "__main__":
    main()
