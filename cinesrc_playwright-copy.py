#!/usr/bin/env python3
"""
Hybrid approach: Use Playwright to load cinesrc embed page,
let browser compute the challenge, intercept the nebula master.m3u8 request.

Then fetch the selected variant playlist and optionally download via ffmpeg.
"""

import sys
import asyncio
import re
import subprocess
from pathlib import Path
from urllib.parse import urljoin

import requests

try:
    from playwright.async_api import async_playwright
except ImportError:
    print("Install: pip install playwright && playwright install chromium")
    sys.exit(1)


# Headers used by cinesrc player when fetching nebula HLS
HLS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/157.0.0.0 Safari/537.36 OPR/140.0.0.0"
    ),
    "Accept": "*/*",
    "Accept-Language": "en,ar;q=0.9,es;q=0.8,zh-CN;q=0.7,zh;q=0.6,pl;q=0.5,ru;q=0.4",
    "Referer": "https://cinesrc.st/",
    "Origin": "https://cinesrc.st",
}


async def fetch_master_m3u8(tmdb_id: str, media_type: str = "movie", season: int = None, episode: int = None):
    """
    Returns (master_url, master_playlist_text).
    """
    if media_type == "movie":
        embed_url = f"https://cinesrc.st/embed/movie/{tmdb_id}?color=%239b5cff&controls=true&continueprompt=true"
    else:
        embed_url = f"https://cinesrc.st/embed/tv/{tmdb_id}/{season}/{episode}?color=%239b5cff&controls=true&continueprompt=true"

    master_url_captured = None
    master_response_body = None

    async def on_request(request):
        nonlocal master_url_captured
        url = request.url
        if "nebula.bright67.online" in url and url.endswith("master.m3u8"):
            master_url_captured = url
            print(f"[INTERCEPTED] master.m3u8 request: {url}")

    async def on_response(response):
        nonlocal master_response_body
        if master_url_captured and response.url == master_url_captured:
            try:
                master_response_body = await response.text()
                print(f"[CAPTURED] master.m3u8 response ({len(master_response_body)} bytes)")
            except Exception as e:
                print(f"[ERROR] reading response: {e}")

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
            ],
        )
        context = await browser.new_context(
            user_agent=HLS_HEADERS["User-Agent"],
            viewport={"width": 1707, "height": 1067},
        )
        page = await context.new_page()

        page.on("request", on_request)
        page.on("response", on_response)

        print(f"[NAVIGATE] {embed_url}")
        try:
            await page.goto(embed_url, wait_until="networkidle", timeout=60000)
        except Exception as e:
            print(f"[WARN] Navigation issue (may be expected): {e}")

        print("[WAIT] Waiting for stream resolution...")
        for i in range(30):  # up to 30 seconds
            await asyncio.sleep(1)
            if master_response_body:
                break
            if i % 5 == 0:
                print(f"  ... {i}s")

        await browser.close()

    if not master_response_body or not master_url_captured:
        raise RuntimeError("master.m3u8 not captured. Challenge may have failed or timed out.")

    return master_url_captured, master_response_body


def parse_variants(master_text: str, master_url: str):
    """
    Parse #EXT-X-STREAM-INF entries.
    Returns list of dicts: {name, resolution, bandwidth, uri, url}
    """
    lines = [l.strip() for l in master_text.strip().splitlines()]
    variants = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("#EXT-X-STREAM-INF:"):
            info = line
            # next non-empty non-comment line is the URI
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
                    "bandwidth": attr("BANDWIDTH"),
                    "uri": uri,
                    "url": urljoin(master_url, uri),
                })
            i = j
        i += 1
    return variants


def pick_variant(variants, preferred: str = None):
    """
    preferred: '1080p', '720p', 'best', 'worst', or None (best).
    """
    if not variants:
        raise RuntimeError("No variants found in master playlist")
    if not preferred or preferred == "best":
        # pick highest bandwidth
        return sorted(variants, key=lambda v: int(v.get("bandwidth") or 0), reverse=True)[0]
    if preferred == "worst":
        return sorted(variants, key=lambda v: int(v.get("bandwidth") or 0))[0]
    pref = preferred.lower()
    for v in variants:
        name = (v.get("name") or "").lower()
        res = (v.get("resolution") or "").lower()
        if pref in name or pref in res:
            return v
    # fallback to best
    return sorted(variants, key=lambda v: int(v.get("bandwidth") or 0), reverse=True)[0]


def fetch_variant_playlist(variant_url: str):
    r = requests.get(variant_url, headers=HLS_HEADERS, timeout=30)
    r.raise_for_status()
    return r.text


def download_with_ffmpeg(playlist_url: str, output_path: str):
    """
    Download HLS using ffmpeg. Requires ffmpeg on PATH.
    """
    cmd = [
        "ffmpeg",
        "-y",
        "-headers", f"Referer: {HLS_HEADERS['Referer']}\r\nOrigin: {HLS_HEADERS['Origin']}\r\n",
        "-i", playlist_url,
        "-c", "copy",
        "-bsf:a", "aac_adtstoasc",
        output_path,
    ]
    print("\n[FFMPEG] Running:")
    print(" ".join(cmd))
    proc = subprocess.run(cmd)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg exited with code {proc.returncode}")
    print(f"\n[OK] Downloaded to {output_path}")


def find_media_players():
    """
    Return list of (name, path) for known media players on Windows.
    """
    import os
    players = []
    # Common install paths
    candidate_paths = {
        "VLC": [
            r"C:\Program Files\VideoLAN\VLC\vlc.exe",
            r"C:\Program Files (x86)\VideoLAN\VLC\vlc.exe",
        ],
        "mpv": [
            r"C:\Program Files\mpv\mpv.exe",
            r"C:\Program Files (x86)\mpv\mpv.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\mpv\mpv.exe"),
        ],
        "MPC-HC": [
            r"C:\Program Files\MPC-HC\mpc-hc64.exe",
            r"C:\Program Files (x86)\MPC-HC\mpc-hc64.exe",
            r"C:\Program Files\MPC-HC\mpc-hc.exe",
            r"C:\Program Files (x86)\MPC-HC\mpc-hc.exe",
        ],
        "MPC-BE": [
            r"C:\Program Files\MPC-BE\mpc-be64.exe",
            r"C:\Program Files (x86)\MPC-BE\mpc-be64.exe",
            r"C:\Program Files\MPC-BE\mpc-be.exe",
            r"C:\Program Files (x86)\MPC-BE\mpc-be.exe",
        ],
        "PotPlayer": [
            r"C:\Program Files\DAUM\PotPlayer\PotPlayerMini64.exe",
            r"C:\Program Files (x86)\DAUM\PotPlayer\PotPlayerMini64.exe",
            r"C:\Program Files\DAUM\PotPlayer\PotPlayerMini.exe",
            r"C:\Program Files (x86)\DAUM\PotPlayer\PotPlayerMini.exe",
        ],
        "IINA": [],  # macOS only
    }
    for name, paths in candidate_paths.items():
        for p in paths:
            if os.path.exists(p):
                players.append((name, p))
                break
    return players


def play_with_player(playlist_url: str, player_name: str = None):
    """
    Launch the playlist URL in a media player.
    If player_name is None, auto-detect the first available player.
    """
    import os
    import subprocess as sp

    players = find_media_players()
    if not players:
        raise RuntimeError(
            "No supported media player found. Install VLC, mpv, MPC-HC, MPC-BE, or PotPlayer."
        )

    target = None
    if player_name:
        for name, path in players:
            if name.lower() == player_name.lower():
                target = (name, path)
                break
        if not target:
            raise RuntimeError(f"Player '{player_name}' not found. Available: {[n for n,_ in players]}")
    else:
        target = players[0]  # auto-pick first found

    name, path = target
    print(f"\n[PLAY] Launching with {name} ({path})...")
    print(f"       URL: {playlist_url}")

    # For players that need referrer/origin headers, we can't easily pass them.
    # Most players will just fetch the URL directly. If auth is needed,
    # the session cookie/headers might not work. For nebula, it seems to work without.
    try:
        # Use start /b to detach on Windows, or Popen with DETACHED_PROCESS
        if os.name == "nt":
            sp.Popen([path, playlist_url], creationflags=sp.DETACHED_PROCESS | sp.CREATE_NEW_PROCESS_GROUP)
        else:
            sp.Popen([path, playlist_url], start_new_session=True)
        print(f"[OK] {name} started. Close the player window to stop.")
    except Exception as e:
        raise RuntimeError(f"Failed to launch {name}: {e}")


def play_with_default(playlist_url: str):
    """
    Open URL with system default handler (Windows: start, macOS: open, Linux: xdg-open).
    """
    import os
    import subprocess as sp
    import sys

    print(f"\n[PLAY] Opening with system default handler...")
    try:
        if sys.platform == "win32":
            os.startfile(playlist_url)
        elif sys.platform == "darwin":
            sp.Popen(["open", playlist_url], start_new_session=True)
        else:
            sp.Popen(["xdg-open", playlist_url], start_new_session=True)
        print("[OK] Opened with default application.")
    except Exception as e:
        raise RuntimeError(f"Failed to open with default handler: {e}")


def save_text(text: str, path: str):
    Path(path).write_text(text, encoding="utf-8")
    print(f"Saved: {path}")


def usage():
    print("Usage:")
    print("  python cinesrc_playwright.py <tmdb_id> [movie|tv] [season] [episode] [options]")
    print()
    print("Options:")
    print("  --quality 1080p|720p|best|worst   Select stream quality (default: best)")
    print("  --download out.mp4                Download video using ffmpeg")
    print("  --play                            Play video in media player (auto-detect)")
    print("  --player VLC|mpv|MPC-HC|...       Specific player to use with --play")
    print("  --default                         Open with system default handler (instead of specific player)")
    print()
    print("Examples:")
    print("  python cinesrc_playwright.py 969681")
    print("  python cinesrc_playwright.py 969681 movie --quality 1080p --download spiderman.mp4")
    print("  python cinesrc_playwright.py 123456 tv 1 5 --quality 720p --download ep5.mp4")
    print("  python cinesrc_playwright.py 969681 --play")
    print("  python cinesrc_playwright.py 969681 --play --player mpv")
    print("  python cinesrc_playwright.py 969681 --play --default")


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        usage()
        sys.exit(0)

    # Parse positional args
    tmdb_id = args[0]
    media_type = "movie"
    season = None
    episode = None
    quality = "best"
    download_out = None
    play = False
    play_player = None
    play_default = False

    # Collect positionals and flags
    positionals = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--quality" and i + 1 < len(args):
            quality = args[i + 1]
            i += 2
            continue
        if a == "--download" and i + 1 < len(args):
            download_out = args[i + 1]
            i += 2
            continue
        if a == "--play":
            play = True
            i += 1
            continue
        if a == "--player" and i + 1 < len(args):
            play_player = args[i + 1]
            i += 2
            continue
        if a == "--default":
            play_default = True
            i += 1
            continue
        positionals.append(a)
        i += 1

    if len(positionals) >= 2:
        media_type = positionals[1]
    if len(positionals) >= 4:
        season = int(positionals[2])
        episode = int(positionals[3])

    if media_type == "tv" and (season is None or episode is None):
        print("TV mode requires season and episode")
        sys.exit(1)

    try:
        master_url, master_text = asyncio.run(
            fetch_master_m3u8(tmdb_id, media_type, season, episode)
        )

        print("\n" + "=" * 60)
        print("MASTER PLAYLIST:")
        print("=" * 60)
        print(master_text)
        save_text(master_text, f"master_{tmdb_id}_{media_type}.m3u8")

        variants = parse_variants(master_text, master_url)
        if not variants:
            print("No variants parsed from master playlist.")
            sys.exit(1)

        print("\nVariants:")
        for v in variants:
            print(f"  - {v.get('name') or v.get('resolution')}: {v['url']} (bw={v.get('bandwidth')})")

        chosen = pick_variant(variants, quality)
        print(f"\nSelected: {chosen.get('name') or chosen.get('resolution')} -> {chosen['url']}")

        variant_text = fetch_variant_playlist(chosen["url"])
        variant_name = (chosen.get("name") or chosen.get("resolution") or "variant").replace(" ", "_")
        variant_file = f"variant_{tmdb_id}_{media_type}_{variant_name}.m3u8"
        save_text(variant_text, variant_file)

        # Show a small preview
        preview_lines = variant_text.strip().splitlines()[:20]
        print("\nVariant playlist preview:")
        print("\n".join(preview_lines))
        if len(variant_text.strip().splitlines()) > 20:
            print("...")

        if download_out:
            download_with_ffmpeg(chosen["url"], download_out)

        if play or play_default:
            if play_default:
                play_with_default(chosen["url"])
            else:
                play_with_player(chosen["url"], play_player)

        if not download_out and not play and not play_default:
            print("\nTo download with ffmpeg:")
            print(f'  ffmpeg -headers "Referer: https://cinesrc.st/\\r\\nOrigin: https://cinesrc.st/\\r\\n" -i "{chosen["url"]}" -c copy -bsf:a aac_adtstoasc "{tmdb_id}.mp4"')
            print("\nTo play directly:")
            print(f'  python cinesrc_playwright.py {tmdb_id} --play')
            print(f'  python cinesrc_playwright.py {tmdb_id} --play --player vlc')

    except Exception as e:
        print(f"\nERROR: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
