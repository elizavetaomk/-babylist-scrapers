"""Fills in a blank/marketing-only description by borrowing one from a
matched cross-store listing of the exact same product, instead of calling
Claude — free, and often better, since it's the retailer's own real copy
rather than a generated summary.

Runs centrally, after match_products.py (needs product_group_key to be
set). Found 2026-10-06: Winstanleys Pramworld's own scraper never captures
a real description at all (its category-card scrape has no per-product
page visit for this), so every one of its ~2,700 products relies entirely
on the per-scraper Claude enrichment step — which, with ANTHROPIC_API_KEY
currently invalid, has been silently leaving all of them blank. Separately
to fixing the API key, this closes real gaps for free wherever a matched
listing already has usable text: e.g. "Doona Travel Bag - Black" is blank
at Pramworld but has a full description at CuddleCo, and the two are
already linked by match_products.py via product_group_key.

Deliberately conservative like retag_bundles.py: only touches rows with a
blank/marketing-looking description, and only copies from a group-mate
whose own description passes the same "not marketing copy" check — a junk
description shouldn't propagate to another row just because they're the
same product.
"""

import os
import re
import psycopg2

DB_URL = os.environ.get("DB_URL", "")

# Same heuristic generate_description()'s callers already use (scraper_doona.py,
# scraper_pramworld.py, scraper_cuddleco.py) — kept in sync by eye, not imported,
# since each scraper's copy is a standalone module. Bare "purchase" was
# dropped here (and should be in the other three too) — found 2026-10-06
# via this exact backfill wrongly rejecting a perfectly good CuddleCo
# description as "marketing copy" purely because it contained the ordinary
# sentence "effective from the day of purchase" (a warranty-terms line,
# not a call to action). The multi-word CTA phrases below don't have this
# false-positive problem.
MARKETING_PHRASES = [
    "shop now", "buy now", "order now", "available at", "visit our", "visit us",
    "discover our", "explore our", "find out more", "click here", "learn more at",
    "add to cart", "add to bag", "complete your purchase", "free delivery", "free shipping",
]


def is_marketing_copy(text):
    if not text or len(text.strip()) < 30:
        return True
    return any(phrase in text.lower() for phrase in MARKETING_PHRASES)


def main():
    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()

    cur.execute("""
        SELECT id, product_group_key, description FROM products
        WHERE in_stock = true AND product_group_key IS NOT NULL
    """)
    rows = cur.fetchall()

    by_group = {}
    for id_, key, desc in rows:
        by_group.setdefault(key, []).append((id_, desc))

    updates = []  # (id, borrowed_description)
    for key, members in by_group.items():
        blanks = [m for m in members if is_marketing_copy(m[1])]
        if not blanks:
            continue
        candidates = [m for m in members if not is_marketing_copy(m[1])]
        if not candidates:
            continue
        best = max(candidates, key=lambda m: len(m[1]))
        for id_, _ in blanks:
            updates.append((id_, best[1]))

    print(f"Товаров с пустым/маркетинговым описанием, но есть чем заполнить: {len(updates)}")

    for id_, desc in updates:
        cur.execute("UPDATE products SET description = %s WHERE id = %s", (desc, id_))

    conn.commit()
    cur.close()
    conn.close()
    print("Готово.")


if __name__ == "__main__":
    main()
