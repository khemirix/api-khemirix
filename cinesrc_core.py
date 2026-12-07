"""
Core cinesrc stream resolution logic.
Optimized for Render Free tier: stateless, no persistent browser.
"""
import asyncio
import os
import re
from typing import Optional, List, Dict, Any
from urllib.parse import urljoin

from playwright.async_api import async_playwright

# Headers for nebula HLS requests
HLS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/157.0.0.0 Safari/537.36"
    ),
    "Accept": "*/*",
    "Referer": "https://cinesrc.st/",
    "Origin": "https://cinesrc.st",
}


async def fetch_master_m3u8(tmdb_id: str, media_type: str = "movie", season: int = None, episode: int = None) -> tuple[str, str]:
    """
    Returns (master_url, master_playlist_text).
    Raises on failure.
    """
    if media_type == "movie":
        embed_url = f"https://cinesrc.st/embed/movie/{tmdb_id}?color=%239b5cff&controls=true&continueprompt=true"
    else:
        embed_url = f"https://cinesrc.st/embed/tv/{tmdb_id}/{season}/{episode}?color=%239b5cff&controls=true&continueprompt=true"

    master_url_captured = None
    master_response_body = None
    debug_events = []

    async def on_request(request):
        nonlocal master_url_captured
        url = request.url
        if "nebula.bright67.online" in url and "master.m3u8" in url:
            master_url_captured = url
            print(f"[DEBUG] Captured master.m3u8 request: {url}")
            debug_events.append(f"req:master:{url[:160]}")
        elif "cinesrc.st/api/" in url or "q0sbvslkjwk6" in url:
            debug_events.append(f"req:{request.method}:{url[:160]}")

    async def on_response(response):
        nonlocal master_response_body
        url = response.url
        if master_url_captured and url == master_url_captured:
            try:
                master_response_body = await response.text()
                print(f"[DEBUG] Captured master.m3u8 response: {len(master_response_body)} bytes")
                debug_events.append(f"resp:master:{response.status}:{len(master_response_body)}")
            except Exception as e:
                print(f"[DEBUG] Failed to read response: {e}")
                debug_events.append(f"resp:master_err:{e}")
        elif "cinesrc.st/api/" in url or "q0sbvslkjwk6" in url:
            try:
                body = await response.text()
                debug_events.append(f"resp:{response.status}:{url[:120]}::{body[:120]}")
            except Exception:
                debug_events.append(f"resp:{response.status}:{url[:120]}::<no-body>")

    p = await async_playwright().start()
    browser = None
    try:
        launch_kwargs = dict(
            headless=True,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-extensions",
                "--disable-background-networking",
                "--disable-default-apps",
                "--disable-software-rasterizer",
                "--disable-features=Translate,BackForwardCache,AcceptCHFrame,MediaRouter,OptimizationHints",
                "--mute-audio",
                "--no-first-run",
                "--no-zygote",
                "--js-flags=--max-old-space-size=128",
            ],
        )
        chromium_path = os.environ.get("CHROMIUM_PATH")
        if chromium_path and os.path.exists(chromium_path):
            launch_kwargs["executable_path"] = chromium_path

        browser = await p.chromium.launch(**launch_kwargs)
        context = await browser.new_context(
            user_agent=HLS_HEADERS["User-Agent"],
            viewport={"width": 1280, "height": 720},
        )

        # Block heavy resources to save memory on Render free tier
        async def _route(route):
            rtype = route.request.resource_type
            url = route.request.url
            if rtype in ("image", "font", "media", "stylesheet"):
                await route.abort()
            elif any(x in url for x in ["cineflix.st/api/track", "donut.js", "burger.js", "googletag", "doubleclick"]):
                await route.abort()
            else:
                await route.continue_()

        await context.route("**/*", _route)

        page = await context.new_page()

        page.on("request", on_request)
        page.on("response", on_response)
        page.on("pageerror", lambda e: debug_events.append(f"pageerror:{str(e)[:200]}"))
        page.on("requestfailed", lambda r: debug_events.append(f"reqfailed:{r.url[:180]}:{r.failure}") if ("cinesrc.st/api" in r.url or "nebula" in r.url or "q0sbvslkjwk6" in r.url) else None)

        print(f"[DEBUG] Navigating to {embed_url}")
        try:
            await page.goto(embed_url, wait_until="domcontentloaded", timeout=45000)
            print("[DEBUG] Navigation complete (domcontentloaded)")
        except Exception as e:
            print(f"[DEBUG] Navigation issue (continuing): {e}")
            # fallback: try commit
            try:
                await page.goto(embed_url, wait_until="commit", timeout=30000)
                print("[DEBUG] Navigation fallback (commit)")
            except Exception as e2:
                print(f"[DEBUG] Navigation fallback failed: {e2}")

        # Give scripts time to initialize, then click to trigger player
        await asyncio.sleep(3)
        try:
            await page.mouse.click(640, 360)
        except Exception:
            pass

        # Wait for challenge resolution (nebula request)
        print("[DEBUG] Waiting for master.m3u8 request...")
        for i in range(45):  # max 45 seconds
            await asyncio.sleep(1)
            if master_response_body:
                print(f"[DEBUG] Got response after {i+1}s")
                break
            # retry click a couple times (some embeds need user gesture)
            if i in (5, 12, 20):
                try:
                    await page.mouse.click(640, 360)
                except Exception:
                    pass
            if i % 5 == 0:
                print(f"[DEBUG] Still waiting... ({i}s)")

    finally:
        if browser:
            try:
                await browser.close()
            except Exception:
                pass
        try:
            await p.stop()
        except Exception:
            pass

    if not master_response_body or not master_url_captured:
        tail = " | ".join(debug_events[-12:]); raise RuntimeError(f"master.m3u8 not captured - challenge may have failed or timed out. debug={tail}")

    return master_url_captured, master_response_body


def parse_variants(master_text: str, master_url: str) -> List[Dict[str, Any]]:
    """Parse #EXT-X-STREAM-INF entries from master playlist."""
    lines = [l.strip() for l in master_text.strip().splitlines()]
    variants = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("#EXT-X-STREAM-INF:"):
            info = line
            uri = None
            j = i + 1
            while j < len(lines):
                if lines[j] and not lines[j].startswith("#"):
                    uri = lines[j]
                    break
                j += 1
            if uri:
                def attr(key):
                    m = re.search(rf'{key}=([^,]+)', info)
                    return m.group(1).strip('"') if m else None
                variants.append({
                    "name": attr("NAME"),
                    "resolution": attr("RESOLUTION"),
                    "bandwidth": int(attr("BANDWIDTH")) if attr("BANDWIDTH") else 0,
                    "uri": uri,
                    "url": urljoin(master_url, uri),
                })
            i = j
        i += 1
    return variants


def pick_variant(variants: List[Dict], preferred: str = "best") -> Dict:
    """Select variant by quality preference."""
    if not variants:
        raise RuntimeError("No variants found")
    if preferred in ("best", None):
        return sorted(variants, key=lambda v: v.get("bandwidth", 0), reverse=True)[0]
    if preferred == "worst":
        return sorted(variants, key=lambda v: v.get("bandwidth", 0))[0]
    pref = preferred.lower()
    for v in variants:
        name = (v.get("name") or "").lower()
        res = (v.get("resolution") or "").lower()
        if pref in name or pref in res:
            return v
    return sorted(variants, key=lambda v: v.get("bandwidth", 0), reverse=True)[0]


import requests
def fetch_variant_playlist(variant_url: str) -> str:
    """Fetch the variant playlist (media playlist)."""
    r = requests.get(variant_url, headers=HLS_HEADERS, timeout=15)
    r.raise_for_status()
    return r.text


async def resolve_stream(tmdb_id: str, media_type: str = "movie", season: int = None, episode: int = None, quality: str = "best") -> Dict[str, Any]:
    """
    Main entry point: returns dict with stream info.
    """
    master_url, master_text = await fetch_master_m3u8(tmdb_id, media_type, season, episode)
    variants = parse_variants(master_text, master_url)
    chosen = pick_variant(variants, quality)
    variant_text = await asyncio.to_thread(fetch_variant_playlist, chosen["url"])

    return {
        "tmdb_id": tmdb_id,
        "media_type": media_type,
        "season": season,
        "episode": episode,
        "quality": quality,
        "master_url": master_url,
        "variant_url": chosen["url"],
        "variant_name": chosen.get("name") or chosen.get("resolution") or "variant",
        "variant_playlist": variant_text,
        "variants": [
            {"name": v.get("name"), "resolution": v.get("resolution"), "bandwidth": v.get("bandwidth"), "url": v["url"]}
            for v in variants
        ],
    }