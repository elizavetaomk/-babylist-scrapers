"""Fails loudly (non-zero exit) if any store's catalogue looks stale or
empty after tonight's run — catches failures a scraper job's own "success"
status won't. A job can finish with exit code 0 while writing 0 products
(e.g. the target site quietly changed its page structure, started
blocking requests, or a sitemap URL moved) — that's exactly the case
where "Price checked today" on the site would otherwise be silently
wrong. This is the actual freshness guarantee; the on-site date label
just reports what this script would catch.
"""

import os
import sys
from datetime import date
import psycopg2
import requests

DB_URL = os.environ.get("DB_URL", "")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

# One entry per store with an active nightly scraper job in scraper.yml —
# keep this list in sync with that workflow's job list.
EXPECTED_STORES = [
    "Bugaboo GB", "KAOS", "Out n About", "Medela UK", "Doona",
    "Mamas & Papas", "Silver Cross", "Winstanleys Pramworld",
    "The Nursery Store", "Studio Hop", "Etta Loves",
    "Chicco UK", "Bebello", "Avery Row", "Minicamp", "Shnuggle", "Jartoo",
    "Hubble Connected", "Samuel Johnston", "Natural Baby Shower",
    "iCandy World", "Cybex UK", "CuddleCo", "Elodie Details",
    "Soren's House", "Starlight Beds", "Ready Steady Bed",
    # US scrapers — this list hadn't been touched since the UK-only days
    # (found 2026-10-29 auditing why no alert fired): 16 stores across
    # both waves of additions were silently never covered, so a store
    # breaking here could run empty/stale indefinitely with no alert.
    "Silver Cross US", "Baby Trend", "dadada Baby", "WAYB", "UPPAbaby",
    "Joovy", "Evenflo", "Chicco US", "Summer Infant",
    "JoyBuy UK",
]

MAX_STALE_DAYS = 1  # tolerate one missed night before flagging as a problem


def notify_telegram(text):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram не настроен (нет токена/chat_id) — пропускаем уведомление.")
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            data={"chat_id": TELEGRAM_CHAT_ID, "text": text},
            timeout=15,
        )
    except Exception as e:
        print(f"Не удалось отправить уведомление в Telegram: {e}")


def main():
    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()
    cur.execute(
        """
        SELECT source_store, COUNT(*) FILTER (WHERE in_stock), MAX(last_seen_at)
        FROM products
        WHERE source_store = ANY(%s)
        GROUP BY source_store
        """,
        (EXPECTED_STORES,),
    )
    found = {store: (count, last_seen) for store, count, last_seen in cur.fetchall()}
    cur.close()
    conn.close()

    today = date.today()
    problems = []

    for store in EXPECTED_STORES:
        if store not in found:
            problems.append(f"{store}: no rows in DB at all")
            continue
        count, last_seen = found[store]
        if count == 0:
            problems.append(f"{store}: 0 in-stock products")
            continue
        age_days = (today - last_seen).days if last_seen else None
        if last_seen is None or age_days > MAX_STALE_DAYS:
            problems.append(f"{store}: last updated {last_seen} ({age_days} days ago), {count} products")

    print(f"Проверено магазинов: {len(EXPECTED_STORES)}, дата: {today.isoformat()}")
    for store in EXPECTED_STORES:
        if store in found:
            count, last_seen = found[store]
            is_bad = any(p.startswith(f"{store}:") for p in problems)
            print(f"  {'[!] ' if is_bad else '     '}{store}: {count} товаров, last_seen_at={last_seen}")
        else:
            print(f"  [!] {store}: НЕТ ДАННЫХ В БАЗЕ")

    if problems:
        print()
        print("ПРОБЛЕМЫ:")
        for p in problems:
            print(f"  - {p}")

        message = "⚠️ BabyList: проблема со свежестью данных\n\n" + "\n".join(f"• {p}" for p in problems)
        notify_telegram(message)

        sys.exit(1)

    print()
    print("Все магазины в порядке.")


if __name__ == "__main__":
    main()
