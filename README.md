# KTV Stream Resolver

Drop-in replacement for Showbox API. Resolves TMDB movie/TV IDs to playable HLS streams via cinesrc.st.

## Quick Start

### 1. Deploy to Render (Free Tier)

```bash
# Push to GitHub
git init
git add .
git commit -m "ktv stream resolver"
git remote add origin https://github.com/YOUR_USERNAME/ktv-stream-resolver.git
git push -u origin main
```

1. Go to [Render Dashboard](https://dashboard.render.com) → **New** → **Web Service**
2. Connect your GitHub repo
3. Settings:
   - **Runtime**: Docker
   - **Plan**: Free
   - **Build Command**: (auto from Dockerfile)
   - **Start Command**: (auto from Dockerfile)
4. Click **Create Web Service**
5. Wait for deploy → copy your URL: `https://ktv-stream-resolver.onrender.com`

### 2. Test the API

```bash
# Health check
curl https://your-url.onrender.com/health

# Get stream URL (async - recommended for free tier)
curl "https://your-url.onrender.com/play/969681?quality=1080p"

# Movie
curl "https://your-url.onrender.com/resolve?tmdb_id=969681&media_type=movie&quality=best"

# TV Show
curl "https://your-url.onrender.com/resolve?tmdb_id=123456&media_type=tv&season=1&episode=5&quality=best"
```

### 3. Use in Your Project

```python
# Install client
pip install requests

# Replace Showbox API
from ktv_client import init_client, get_stream_url

init_client("https://your-url.onrender.com")

# Movie
url = get_stream_url("969681")
# Play in VLC, mpv, Video.js, etc.
```

## API Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/health` | GET | Health check |
| `/stream` | GET | **Simple:** `tmdb_id` (+ `type`, `season`, `episode`) -> returns streaming link JSON |
| `/resolve` | GET | Full resolve (may timeout on free tier) |
| `/resolve-async` | POST | Start async job (recommended on free tier) |
| `/job/{job_id}` | GET | Poll job status |
| `/play/{tmdb_id}` | GET | Returns variant URL JSON |

### Simple contract (what you asked for)
```bash
# Movie
GET /stream?tmdb_id=969681&type=movie

# TV episode
GET /stream?tmdb_id=1399&type=tv&season=1&episode=1
```
Response:
```json
{ "ok": true, "tmdb_id": "969681", "type": "movie", "season": null, "episode": null, "quality": "1080p", "url": "https://nebula.bright67.online/hls/.../1080p/playlist.jpg" }
```

### Parameters

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| `tmdb_id` | string | Yes | TMDB ID (e.g., "969681") |
| `media_type` | string | No | "movie" or "tv" (default: "movie") |
| `season` | int | TV only | Season number |
| `episode` | int | TV only | Episode number |
| `quality` | string | No | "best", "worst", "1080p", "720p", "480p" (default: "best") |

## Render Free Tier Notes

- **Spins down after 15 min inactivity** → First request: 30-60s cold start
- **30s request timeout** → Use `/resolve-async` + polling for production
- **512 MB RAM** → Single worker, no concurrent requests
- **No persistent disk** → Browser profile recreated each deploy

### Recommended Usage Pattern (Free Tier)

```python
# 1. Create async job (returns immediately)
POST /resolve-async {"tmdb_id": "969681", "media_type": "movie"}
→ {"job_id": "abc-123", "status": "pending"}

# 2. Poll until done (every 2s)
GET /job/abc-123
→ {"job_id": "abc-123", "status": "done", "result": {"variant_url": "https://..."}}

# 3. Use variant_url in your player
```

## Local Development

```bash
# Build & run locally
docker build -t ktv-resolver .
docker run -p 10000:10000 ktv-resolver

# Test
curl http://localhost:10000/play/969681
```

## Project Structure

```
ktv/
├── api.py                 # FastAPI service
├── cinesrc_core.py        # Core resolution logic
├── ktv_client.py          # Python client library
├── examples/
│   └── showbox_replacement.py  # Migration guide
├── Dockerfile             # Render-optimized
├── render.yaml            # Render IaC config
├── requirements.txt
└── README.md
```

## Migration from Showbox

```python
# OLD (Showbox)
sources = showbox.get_sources(tmdb_id)
# [{"file": "https://...", "label": "1080p", "type": "hls"}]

# NEW (KTV)
from ktv_client import init_client, get_showbox_sources
init_client("https://your-render-url.onrender.com")
sources = get_showbox_sources(tmdb_id)
# Same format!
```

## Supported Players

- **Desktop**: VLC, mpv, MPC-HC, PotPlayer, IINA
- **Web**: Video.js + hls.js, Clappr, Plyr, JWPlayer, native `<video>` + hls.js
- **Mobile**: ExoPlayer (Android), AVPlayer (iOS)

## Troubleshooting

| Issue | Solution |
|-------|----------|
| 504 Gateway Timeout | Use `/resolve-async` instead of `/resolve` |
| "master.m3u8 not captured" | cinesrc.st may be blocking; retry or check logs |
| Cold start too slow | Upgrade to Render Starter ($7/mo) for no spin-down |
| Memory OOM | Ensure `--workers 1` in gunicorn |

## License

MIT - Use freely in your projects.