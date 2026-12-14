"""Tags Pushchairs/Car Seats listings as subcategory='Bundle' when the
product name makes it obvious the listing is two products sold together
(a pushchair + carrycot, a car seat + ISOFIX base, a "Travel System",
etc.) but the store's own category/product_type taxonomy didn't say so.

Runs once, centrally, after every scraper has finished for the night and
after match_products.py — same reasoning as that module: the store-side
product_type mapping each scraper uses is a reasonable first pass, but it
doesn't reliably separate bundles from standalone items (found 2026-09-25:
1146 live listings, 1048 of them from one store alone, had an explicit
"Bundle"/"Travel System"/"+ Carrycot"-style name with no subcategory set
at all). Keeping the detection here, not duplicated across 6 scraper
files, means a new bundle-naming pattern only needs fixing once.

Deliberately conservative in the same way as match_products.py's
BUNDLE_SIGNAL_RE: only touches rows where subcategory IS NULL. A row that
already has a *different* non-null subcategory (Carrycots, Footmuffs,
Accessories, Base...) is left alone even if its name also matches — spot
checks found several genuine false positives there (e.g. "Joolz Aer+
Carrycot" and "Joolz Hub+ Cot" aren't pushchair+carrycot bundles, "Aer+"/
"Hub+" is just the model name; "Mountain Buggy Duet Travel System
Adaptors" is a spare part named after the travel system it fits, not the
system itself). The "+" clause specifically requires a space before the
"+" (a lookbehind, not just "\\+") to tell "Pushchair + Carrycot" (a real
bundle) apart from "Aer+ Carrycot" / "Group O+ ISOFIX Base" (a "+" glued
onto the end of a model/group name, no space).

Found 2026-09-25 (same day this file first shipped, via a user report on
"Bugaboo Dragonfly Plus Stroller + Carrycot"): the regex never actually had
a bare `\btravel system\b` clause, despite the docstring above claiming it
did — every "X Travel System - colour" listing (289 of them) and every
"Car Seat & ISOFIX Base"/"Car Seat & Stroller" listing (Doona, iCandy
Cocoon 360, Nuna Pipa...) was slipping through with no subcategory. Added
`\btravel system\b` and a generic "&"-join clause (mirrors the existing
"+"-join clause, same {0,3}-filler-word allowance so "Car Seat & Spin
Isofix Base" still matches) below.

Also found, same pass: this file never called `html.unescape()` on the
name before matching, unlike match_products.py (fixed there 2026-09-25 for
the identical reason) — Winstanleys Pramworld and several other stores
leave `&amp;` undecoded, so "Pushchair &amp; Carrycot" / "Pushchair +
Cloud T &amp; Base" style names never matched the "&"/"+" clauses at all.
Added `html.unescape()` before the regex check.

Checked every new match by hand against known non-bundle "&"-in-name cases
(store/brand names "Mamas & Papas", "Phil & Teds"; own-name-with-& car seat
models "iCandy Cocoon 360 Baby & Beyond Seat"; generic accessory add-ons
"... with Raincover & Travel Bag", "inc. FREE Wind & Weather Cover"; a
frame+seat listing "Priam Style Frame incl. Seat Hardpart" that's just the
normal way that pushchair is sold, not two separate comparable products;
a "Pram & Pushchair" 2-in-1 convertible, one physical product with two
modes, not two items) — none of these false-trigger the new clauses.

Found 2026-09-29 (user report on "Doona i Car Seat & Stroller Nitro
Black"): "stroller" as a bare "&"/"car seat &" match target was wrong.
Doona is the one brand in the whole catalog that phrases its name this
way ("Car Seat & Stroller"), and for Doona this doesn't mean two separate
products — it's a single integrated device, a car seat with fold-out
wheels that becomes the stroller itself, exactly the same "one physical
product, not two" situation already carved out for "Pram & Pushchair"
2-in-1 convertibles above. Confirmed via a full-catalog scan that no other
brand uses "car seat"/"stroller" together in a name, so removing
"stroller" as a match target has zero effect outside Doona. Genuine Doona
bundles (the standalone unit *plus* a separate ISOFIX base you buy
alongside it — a real second product) still match via the existing
"isofix"/"base" targets, or the new `\bwith\b.{0,20}\b(isofix|base)\b`
clause added at the same time (also newly catches two non-Doona cases
that were previously missed: "Joie i-Level Pro Signature Car Seat with
i-Base Encore", "Mountain Buggy nest Infant Car Seat with Rotating
Base"). 19 already-tagged Doona rows were reverted from Bundle back to
plain (standalone unit, no separate base); 19 others correctly kept.

Found 2026-11-12 (user asked why a plain Jovikids booster seat showed as
"Bundle"): that same `\bwith\b.{0,20}\b(isofix|base)\b` clause's "isofix"
alternative was itself a false-positive source — "ISOFIX" alone describes
how the ONE seat attaches to the car, not a second physical item, so
"Booster Seat with ISOFIX" (no base mentioned anywhere) wrongly matched.
Checked the full live catalogue before fixing: 8 Car Seats rows (Jovikids
Leon/Ranger TT/Rober+/OHHO+ across Amazon and JoyBuy, My Babiie x2 on
JoyBuy) were false positives this way; the other 12 rows this same clause
matched all say "with Base"/"with i-Base"/"with Isofix Base"/"with
Rotating Base" — a real second component — and stay correctly tagged
once "isofix" is dropped as an acceptable target on its own, leaving just
`\bwith\b.{0,20}\bbase\b`.
"""

import html
import os
import re
import psycopg2

DB_URL = os.environ.get("DB_URL", "")

BUNDLE_NAME_RE = re.compile(
    r"\bbundle\b"
    r"|\btravel system\b"
    r"|(?<=\s)\+\s*(?:[\w'-]+[\s&]+){0,3}(base|carrycot|cot|tray)\b"
    r"|(?<=\s)\+\s*free\b"
    r"|\band base\b"
    r"|&\s*(?:[\w'-]+[\s&]+){0,3}(base|carrycot|cot|tray|isofix)\b"
    r"|\bcar seat\s*&\s*(isofix|base)\b"
    r"|&\s*\d*\s*car seat\b"
    r"|\bwith\b.{0,20}\bbase\b"
    r"|\b(with|incl)\b.{0,30}\b(car seat|cloud|aton|pipa|cabriofix|carrycot|carry cot)\b",
    re.IGNORECASE,
)


def main():
    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()

    cur.execute("""
        SELECT id, name FROM products
        WHERE in_stock = true
          AND category IN ('Pushchairs', 'Car Seats')
          AND subcategory IS NULL
    """)
    rows = cur.fetchall()

    ids = [id_ for id_, name in rows if BUNDLE_NAME_RE.search(html.unescape(name or ""))]
    print(f"Кандидатов на переразметку в Bundle: {len(ids)} из {len(rows)} без подкатегории")

    if ids:
        cur.execute(
            "UPDATE products SET subcategory = 'Bundle' WHERE id = ANY(%s)",
            (ids,),
        )
        print(f"Обновлено: {cur.rowcount} записей")
    else:
        print("Нечего обновлять.")

    conn.commit()
    cur.close()
    conn.close()
    print("Готово.")


if __name__ == "__main__":
    main()
