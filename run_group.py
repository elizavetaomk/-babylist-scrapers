"""Run a group of scrapers one after another inside ONE GitHub Actions job.

Why: Actions bills every job rounded UP to a whole minute. With one job per
store (66 jobs, most finishing in ~20-30 s) we paid ~60 min/night just in
rounding + per-job setup. One job per group = one setup, no rounding waste.

Each scraper still runs in its own process, with only the secrets it had
before (so e.g. a scraper that never saw ANTHROPIC_API_KEY still doesn't),
its own time limit, and a failure never stops the rest of the group. The
job fails at the end if any scraper failed, so the red ❌ still shows.

    python run_group.py uk            # every scraper in group "uk"
    python run_group.py uk --only kaos,chicco
"""
import os
import subprocess
import sys
import time

# name: (script, group, env vars it receives). Groups: uk, us, post (after both).
SCRAPERS = {
    # ── UK ──
    "bugaboo":          ("crapper bugaboo.py", "uk", ["ANTHROPIC_API_KEY", "DB_URL", "SUPABASE_SERVICE_KEY"]),
    "kaos":             ("scraper_kaos.py", "uk", ["AWIN_API_KEY", "DB_URL"]),
    "outnabout":        ("scraper_outnabout.py", "uk", ["ANTHROPIC_API_KEY", "DB_URL"]),
    "medela":           ("scraper_medela.py", "uk", ["ANTHROPIC_API_KEY", "DB_URL", "SUPABASE_SERVICE_KEY"]),
    "doona":            ("scraper_doona.py", "uk", ["ANTHROPIC_API_KEY", "DB_URL"]),
    "mamasandpapas":    ("scraper_mamasandpapas.py", "uk", ["ANTHROPIC_API_KEY", "DB_URL"]),
    "silvercross":      ("scraper_silvercross.py", "uk", ["ANTHROPIC_API_KEY", "DB_URL"]),
    "cosatto":          ("scraper_cosatto.py", "uk", ["DB_URL"]),
    "icklebubba":       ("scraper_icklebubba.py", "uk", ["DB_URL"]),
    "tuttibambini":     ("scraper_tuttibambini.py", "uk", ["DB_URL"]),
    "boori":            ("scraper_boori.py", "uk", ["DB_URL"]),
    "littlegreensheep": ("scraper_littlegreensheep.py", "uk", ["DB_URL"]),
    "pramworld":        ("scraper_pramworld.py", "uk", ["ANTHROPIC_API_KEY", "DB_URL"]),
    "nurserystore":     ("scraper_nurserystore.py", "uk", ["ANTHROPIC_API_KEY", "DB_URL"]),
    "kiddieskingdom":   ("scraper_kiddieskingdom.py", "uk", ["DB_URL"]),
    "studiohop":        ("scraper_studiohop.py", "uk", ["ANTHROPIC_API_KEY", "DB_URL"]),
    "ettaloves":        ("scraper_ettaloves.py", "uk", ["ANTHROPIC_API_KEY", "DB_URL"]),
    "chicco":           ("scraper_chicco.py", "uk", ["DB_URL"]),
    "bebello":          ("scraper_bebello.py", "uk", ["ANTHROPIC_API_KEY", "DB_URL"]),
    "averyrow":         ("scraper_averyrow.py", "uk", ["ANTHROPIC_API_KEY", "DB_URL"]),
    "minicamp":         ("scraper_minicamp.py", "uk", ["ANTHROPIC_API_KEY", "DB_URL"]),
    "shnuggle":         ("scraper_shnuggle.py", "uk", ["ANTHROPIC_API_KEY", "DB_URL"]),
    "jartoo":           ("scraper_jartoo.py", "uk", ["ANTHROPIC_API_KEY", "DB_URL"]),
    "hubbleconnected":  ("scraper_hubbleconnected.py", "uk", ["ANTHROPIC_API_KEY", "DB_URL"]),
    "starlightbeds":    ("scraper_starlightbeds.py", "uk", ["AWIN_API_KEY", "DB_URL"]),
    "readysteadybed":   ("scraper_readysteadybed.py", "uk", ["AWIN_API_KEY", "DB_URL"]),
    "amazonsellersprogramme": ("scraper_amazon_sellersprogramme.py", "uk", ["AWIN_API_KEY", "DB_URL"]),
    "joybuy":           ("scraper_joybuy.py", "uk", ["AWIN_API_KEY", "DB_URL"]),
    "samueljohnston":   ("scraper_samueljohnston.py", "uk", ["ANTHROPIC_API_KEY", "DB_URL"]),
    "naturalbabyshower": ("scraper_naturalbabyshower.py", "uk", ["ANTHROPIC_API_KEY", "DB_URL"]),
    "icandyworld":      ("scraper_icandyworld.py", "uk", ["ANTHROPIC_API_KEY", "DB_URL"]),
    "cybex":            ("scraper_cybex.py", "uk", ["DB_URL"]),
    "cuddleco":         ("scraper_cuddleco.py", "uk", ["ANTHROPIC_API_KEY", "DB_URL"]),
    "elodiedetails":    ("scraper_elodiedetails.py", "uk", ["DB_URL"]),
    "sorenshouse":      ("scraper_sorenshouse.py", "uk", ["ANTHROPIC_API_KEY", "DB_URL"]),
    # ── US ──
    "silvercrossus":    ("scraper_silvercrossus.py", "us", ["DB_URL"]),
    "strolleria":       ("scraper_strolleria.py", "us", ["DB_URL"]),
    "babytrend":        ("scraper_babytrend.py", "us", ["DB_URL"]),
    "dadadababy":       ("scraper_dadadababy.py", "us", ["DB_URL"]),
    "wayb":             ("scraper_wayb.py", "us", ["DB_URL"]),
    "uppababy":         ("scraper_uppababy.py", "us", ["DB_URL"]),
    "joovy":            ("scraper_joovy.py", "us", ["DB_URL"]),
    "evenflo":          ("scraper_evenflo.py", "us", ["DB_URL"]),
    "chiccousa":        ("scraper_chiccousa.py", "us", ["DB_URL"]),
    "summerinfant":     ("scraper_summerinfant.py", "us", ["DB_URL"]),
    "besrey":           ("scraper_besrey.py", "us", ["DB_URL"]),
    "aubaby":           ("scraper_aubaby.py", "us", ["DB_URL"]),
    "bumbleride":       ("scraper_bumbleride.py", "us", ["DB_URL"]),
    "safety1st":        ("scraper_safety1st.py", "us", ["DB_URL"]),
    "babyletto":        ("scraper_babyletto.py", "us", ["DB_URL"]),
    "mountainbuggy":    ("scraper_mountainbuggy.py", "us", ["DB_URL"]),
    "nuna":             ("scraper_nuna.py", "us", ["DB_URL"]),
    "gracobaby":        ("scraper_gracobaby.py", "us", ["DB_URL"]),
    "britax":           ("scraper_britax.py", "us", ["DB_URL"]),
    "mima":             ("scraper_mima.py", "us", ["DB_URL"]),
    "mockingbird":      ("scraper_mockingbird.py", "us", ["DB_URL"]),
    "joolz":            ("scraper_joolz.py", "us", ["DB_URL"]),
    "hush":             ("scraper_hush.py", "us", ["DB_URL"]),
    "armsreach":        ("scraper_armsreach.py", "us", ["DB_URL"]),
    "bunglecribs":      ("scraper_bunglecribs.py", "us", ["DB_URL"]),
    "anbbaby":          ("scraper_anbbaby.py", "us", ["DB_URL"]),
    "albeebaby":        ("scraper_albeebaby.py", "us", ["DB_URL"]),
    # ── after every store (order matters: retags before matching) ──
    "retag_bundles":            ("retag_bundles.py", "post", ["DB_URL"]),
    "retag_car_seat_strollers": ("retag_car_seat_strollers.py", "post", ["DB_URL"]),
    "extract_eco_attributes":   ("extract_eco_attributes.py", "post", ["DB_URL"]),
    "match_products":           ("match_products.py", "post", ["DB_URL"]),
    "backfill_descriptions":    ("backfill_descriptions.py", "post", ["DB_URL"]),
}
SECRET_NAMES = ["DB_URL", "ANTHROPIC_API_KEY", "AWIN_API_KEY", "SUPABASE_SERVICE_KEY",
                "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"]
PER_SCRAPER_TIMEOUT = int(os.environ.get("PER_SCRAPER_TIMEOUT", "1800"))


def main():
    group = sys.argv[1]
    only = None
    if "--only" in sys.argv:
        only = {x.strip() for x in sys.argv[sys.argv.index("--only") + 1].split(",") if x.strip()}
    names = [n for n, (_, g, _) in SCRAPERS.items() if g == group and (not only or n in only)]
    base_env = {k: v for k, v in os.environ.items() if k not in SECRET_NAMES}
    results = []
    for n in names:
        script, _, env_names = SCRAPERS[n]
        env = dict(base_env)
        for k in env_names:
            if os.environ.get(k):
                env[k] = os.environ[k]
        print(f"::group::{n}", flush=True)
        t = time.time()
        try:
            rc = subprocess.run([sys.executable, script], env=env, timeout=PER_SCRAPER_TIMEOUT).returncode
        except subprocess.TimeoutExpired:
            rc = "timeout"
        dur = time.time() - t
        print("::endgroup::", flush=True)
        ok = rc == 0
        if not ok:
            print(f"::error title={n} failed::{n} → {rc}", flush=True)
        results.append((n, ok, rc, dur))
    print("\n=== Итог группы", group, "===")
    for n, ok, rc, dur in results:
        print(f"{'✓' if ok else '✗'} {n:28} {dur:6.0f}s {'' if ok else rc}")
    failed = [n for n, ok, *_ in results if not ok]
    print(f"Всего {len(results)}, с ошибкой {len(failed)}: {', '.join(failed)}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
