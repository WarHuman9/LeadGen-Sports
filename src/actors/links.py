"""actors/links.py -- Playwright local-executor stage module.
The executor owns worker lifecycle (generation, recycle, restarts);
the runner only sees open -> run(call) -> close, plus a live stats dict.
"""
from contextlib import contextmanager
import logging
import random
import time
from contracts import Call, CallAborted, Kind, Outcome, Resolution, Executor
from . import _instagram

logger = logging.getLogger(__name__)

KEY, MAX_ATTEMPTS, DRIFT_GATED = "links", 1, False
FIELDS = ("Instagram URL", "Instagram Handle", "Facebook URL", "Playwright Status", "Fallback Status")
NEEDS = frozenset({"Website"})
DEFAULTS = {
    "Instagram URL": None,
    "Instagram Handle": None,
    "Facebook URL": None,
    "Playwright Status": "",
    "Fallback Status": "",
}

WORKER_INIT_MAX_RETRIES = 3
WORKER_INIT_RETRY_BACKOFF = (10.0, 20.0)


def skip(lead, cfg):
    name = lead.get("Business Name") or lead.get("place_id") or "Unknown"
    if lead.get("permanently_closed"):
        logger.info("  🚫 Skipping %r — marked permanently closed.", name)
        return Outcome(
            {
                "Instagram URL": None,
                "Instagram Handle": None,
                "Facebook URL": None,
                "Playwright Status": "Skipped - Permanently Closed",
                "Fallback Status": "",
            },
            Kind.SKIPPED,
            False,
        )

    website = lead.get("Website") or ""
    if not website or not str(website).strip():
        logger.info("  ⏩ Skipping %r — no website.", name)
        return Outcome(
            {
                "Instagram URL": None,
                "Instagram Handle": None,
                "Facebook URL": None,
                "Playwright Status": "Skipped - No Website",
                "Fallback Status": "",
            },
            Kind.SKIPPED,
            False,
        )

    from playwright_engine import _is_skippable_website

    if _is_skippable_website(str(website)):
        logger.info("  🚫 Skipping institutional/junk domain: %s", website)
        return Outcome(
            {
                "Instagram URL": None,
                "Instagram Handle": None,
                "Facebook URL": None,
                "Playwright Status": "Skipped - Institutional Domain",
                "Fallback Status": "",
            },
            Kind.SKIPPED,
            False,
        )

    return None


def plan(pending, cfg, history):
    total = len(pending)
    return [
        Call(
            l["place_id"],
            {
                "website": l.get("Website"),
                "name": l.get("Business Name"),
                "index": idx,
                "total": total,
            },
            (l["place_id"],),
        )
        for idx, l in enumerate(pending, 1)
    ]


@contextmanager
def open_executor(cfg):
    from playwright_engine import DiagnosticHeartbeat, PlaywrightWorker, resolve_social_links

    stats = {
        "worker_generations": 0,
        "worker_restarts": 0,
        "watchdog_timeouts": 0,
        "sites_crawled": 0,
        "total_engine_seconds": 0.0,
    }
    worker = None
    processed_in_current_worker = 0
    batch_limit = (cfg.get("extras") or {}).get("session_batch_limit", 10)
    step_start_time = time.monotonic()

    # FX-13: keep DiagnosticHeartbeat isolated inside the Playwright stage executor
    heartbeat = DiagnosticHeartbeat(interval=5.0)
    for handler in logging.getLogger().handlers:
        if isinstance(handler, logging.FileHandler):
            heartbeat.attach_file_handler(handler.baseFilename)
    heartbeat.start()

    def _spin_up_worker(reason: str):
        nonlocal worker
        for attempt in range(1, WORKER_INIT_MAX_RETRIES + 1):
            try:
                w = PlaywrightWorker()
                stats["worker_generations"] += 1
                logger.info(f"⚙️ [WORKER #{stats['worker_generations']}] Started ({reason}) — attempt {attempt}/{WORKER_INIT_MAX_RETRIES}.")
                return w
            except Exception as e:
                logger.error(f"❌ [WORKER INIT FAILED] Attempt {attempt}/{WORKER_INIT_MAX_RETRIES}: {e}")
                if attempt < WORKER_INIT_MAX_RETRIES:
                    backoff = random.uniform(*WORKER_INIT_RETRY_BACKOFF) * attempt
                    logger.info(f"    ↳ Retrying in {backoff:.1f}s...")
                    time.sleep(backoff)
        return None

    try:
        worker = _spin_up_worker("initial startup")
        if worker is None:
            logger.error("Could not start Playwright browser after multiple attempts.")
            raise CallAborted("no browser", halt_stage=True)

        def run(call: Call) -> list[dict]:
            nonlocal worker, processed_in_current_worker
            website = call.request.get("website")
            if not website:
                return []

            # 1. Scheduled recycling
            if processed_in_current_worker >= batch_limit:
                delay = random.uniform(15.0, 30.0)  # Legacy recycling cooldown
                logger.info(
                    "⚙️ [SESSION RESET] Recycling browser (new UA/viewport) after %d sites. Sleeping %.1fs...",
                    processed_in_current_worker,
                    delay,
                )
                if worker:
                    worker.kill()
                time.sleep(delay)
                worker = _spin_up_worker("scheduled recycling")
                stats["worker_restarts"] += 1
                processed_in_current_worker = 0
                if worker is None:
                    raise CallAborted("browser failed during scheduled recycling", halt_stage=True)

            # 2. Inter-site delay (legacy: 1.5 - 3.5s)
            time.sleep(random.uniform(1.5, 3.5))

            t0 = time.monotonic()
            stats["sites_crawled"] += 1
            idx = call.request.get("index")
            total = call.request.get("total")
            prefix = f"[{idx}/{total}] " if (idx is not None and total is not None) else ""
            logger.info("  %s🌐 [PLAYWRIGHT] Scraping: %s", prefix, website)
            logger.info(
                "    ⇄ [ENGINE CALL] resolve_social_links(worker=#%d, website=%r)",
                stats["worker_generations"],
                website,
            )

            try:
                if worker is None:
                    raise CallAborted("browser unavailable", halt_stage=True)
                res = resolve_social_links(worker, website)
            except CallAborted:
                raise
            except Exception as e:
                dt = time.monotonic() - t0
                logger.error("    ⇄ [ENGINE CALL FAILED] Unexpected exception after %.1fs: %s", dt, e)
                stats["worker_restarts"] += 1
                if worker:
                    worker.kill()
                worker = _spin_up_worker("restart after exception")
                processed_in_current_worker = 0
                res = {
                    "instagram_url": None,
                    "instagram_handle": None,
                    "facebook_url": None,
                    "playwright_status": f"Engine Error: {e}",
                    "fallback_status": "Not attempted - unexpected engine exception",
                    "watchdog_timed_out": False,
                }

            dt = time.monotonic() - t0
            stats["total_engine_seconds"] += dt

            ig_found = "Y" if res.get("instagram_url") else "N"
            fb_found = "Y" if res.get("facebook_url") else "N"
            wd_flag = "YES" if res.get("watchdog_timed_out") else "no"
            logger.info(
                "    ⇄ [ENGINE RETURN] %.1fs elapsed | status=%r | ig=%s fb=%s | watchdog=%s",
                dt,
                res.get("playwright_status"),
                ig_found,
                fb_found,
                wd_flag,
            )

            # 3. Watchdog handling & replacement (legacy: 5 - 10s cooldown)
            if res.get("watchdog_timed_out") or (worker and worker.is_dead):
                stats["watchdog_timeouts"] += 1
                stats["worker_restarts"] += 1
                if worker:
                    worker.kill()
                wd_sleep = random.uniform(5.0, 10.0)  # Legacy watchdog respawn sleep
                logger.warning(
                    "    ⚠️ [WATCHDOG] Worker wedged/dead — sleeping %.1fs before respawn...",
                    wd_sleep,
                )
                time.sleep(wd_sleep)
                worker = _spin_up_worker("replacing dead worker after watchdog")
                processed_in_current_worker = 0
                if worker is None:
                    raise CallAborted("browser restart failed after watchdog timeout", halt_stage=True)
            else:
                processed_in_current_worker += 1

            return [
                {
                    "ig": res.get("instagram_url"),
                    "ig_handle": res.get("instagram_handle"),
                    "fb": res.get("facebook_url"),
                    "pw_status": res.get("playwright_status"),
                    "fb_status": res.get("fallback_status"),
                }
            ]

        yield Executor(run, stats)
    finally:
        heartbeat.stop()
        if worker is not None:
            logger.info("⚙️ Cleaning up browser processes...")
            worker.kill()
        if stats["sites_crawled"] > 0:
            step_elapsed_min = (time.monotonic() - step_start_time) / 60.0
            avg_engine = stats["total_engine_seconds"] / stats["sites_crawled"]
            logger.info(
                "\n📊 [LINKS SUMMARY] %.1f min total | %d site(s) crawled | %d worker generation(s) used | %d restart(s) | %d watchdog timeout(s)",
                step_elapsed_min,
                stats["sites_crawled"],
                stats["worker_generations"],
                stats["worker_restarts"],
                stats["watchdog_timeouts"],
            )
            logger.info("   Avg engine time/crawled site: %.1fs", avg_engine)


def resolve(call, leads, items, ctx):
    place_id = call.covers[0]
    if not items:
        return Resolution(
            {
                place_id: Outcome(
                    {
                        "Instagram URL": None,
                        "Instagram Handle": None,
                        "Facebook URL": None,
                        "Playwright Status": "Failed (No Result)",
                        "Fallback Status": "",
                    },
                    Kind.AMBIGUOUS,
                    False,
                )
            }
        )

    res = items[0]
    ig_url = res.get("ig")
    fb_url = res.get("fb")
    pw_status = res.get("pw_status", "Crawled")
    fb_status = res.get("fb_status", "")
    ig_handle = res.get("ig_handle") or (_instagram.handle_from_url(ig_url) if ig_url else None)
    kind = Kind.DEFINITIVE if (ig_url or fb_url) else Kind.SKIPPED

    if ig_url and not ig_handle:
        logger.warning(
            "    ⚠️ [INSTAGRAM]: Could not extract handle from URL %r; lead %r will be skipped in social stage.",
            ig_url,
            place_id,
        )
    if ig_handle:
        logger.info("    ↳ 📸 [INSTAGRAM]: %s", ig_handle)
    if fb_url:
        logger.info("    ↳ 👤 [FACEBOOK]: %s", fb_url)
    if not ig_url and not fb_url:
        logger.info("    ↳ ⏩ [NO LINKS] %s", fb_status or pw_status)

    return Resolution(
        {
            place_id: Outcome(
                {
                    "Instagram URL": ig_url,
                    "Instagram Handle": ig_handle,
                    "Facebook URL": fb_url,
                    "Playwright Status": pw_status,
                    "Fallback Status": fb_status,
                },
                kind,
                bool(ig_url or fb_url),
            )
        }
    )


def on_pending(lead):
    return {"Playwright Status": "Pending - Not Crawled (No Browser Available)"}


def grade(lead, kind):
    if not lead.get("Instagram URL") and not lead.get("Facebook URL"):
        return 3
    return 2 if kind is Kind.AMBIGUOUS else 1
