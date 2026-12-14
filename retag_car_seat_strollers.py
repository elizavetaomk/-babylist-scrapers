"""Tags standalone Doona listings as subcategory='Car Seat Strollers'.

Doona is the one brand in the catalogue whose "Car Seat" listing is a
single integrated device — a car seat with fold-out wheels that becomes
the stroller itself — not two separate products sold together (see
retag_bundles.py's 2026-09-29 note for the full reasoning on why "Car
Seat & Stroller" wording there is NOT a bundle signal). Industry/retail
convention (Pramworld's own URL is "/doona-car-seat-stroller/", Boots
lists it as "Car Seats & Strollers", Target as "Doona Car Seat Stroller")
calls this product type a "Car Seat Stroller" — using that as the
subcategory label instead of inventing one.

Runs once, centrally, after every scraper — same reasoning as
retag_bundles.py: three different scrapers (Doona's own site,
Mamas & Papas, Winstanleys Pramworld) produce Doona listings, so fixing
it in one place beats duplicating brand-specific logic across all three.

Requiring "car seat" in the name (case-insensitive) is what separates the
genuine standalone units from Doona's own separately-sold ISOFIX base
listings ("Doona i ISOFIX Base - Black", "Doona X ISOFIX Car Seat Base")
— those don't contain "car seat" as their own product, they're the base
accessory, and should keep their existing Accessories/Base subcategory
untouched.

Deliberately conservative like retag_bundles.py: only touches rows where
subcategory IS NULL, so a listing already correctly classified as Bundle
(genuine Doona + separate ISOFIX base combo) or Accessories/Base is left
alone.
"""

import os
import re
import psycopg2

DB_URL = os.environ.get("DB_URL", "")

CAR_SEAT_RE = re.compile(r"\bcar seat\b", re.IGNORECASE)


def main():
    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()

    cur.execute("""
        SELECT id, name FROM products
        WHERE in_stock = true
          AND category = 'Car Seats'
          AND brand ILIKE 'Doona'
          AND subcategory IS NULL
    """)
    rows = cur.fetchall()

    ids = [id_ for id_, name in rows if CAR_SEAT_RE.search(name or "")]
    print(f"Кандидатов на переразметку в Car Seat Strollers: {len(ids)} из {len(rows)} без подкатегории")

    if ids:
        cur.execute(
            "UPDATE products SET subcategory = 'Car Seat Strollers' WHERE id = ANY(%s)",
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
