<div align="center">

<h1>Billboard</h1>
<hr>

**Digital signage in one place: video queue, weather screen, live updates over WebSocket, admin with 2FA**

![Python](https://img.shields.io/badge/PYTHON-3.11-3776AB?style=flat-square&logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FASTAPI-ASGI-009688?style=flat-square&logo=fastapi&logoColor=white)
![Docker](https://img.shields.io/badge/DOCKER-compose-2496ED?style=flat-square&logo=docker&logoColor=white)
![License](https://img.shields.io/badge/LICENSE-MIT-green?style=flat-square)

[Stack](#technical-stack) · [Quick start](#quick-start) · [License](#license)

</div>

> [!NOTE]
> Archived — this project is no longer maintained.

## What it is

A FastAPI application that runs a single advertising screen. It plays a configurable queue of videos and a weather screen, and the admin panel changes the queue without reloading the display: updates are pushed to the screen over WebSocket.

State lives in two JSON files (`config.json`, `credentials.json`), so it runs on a small single machine with one `docker compose up`.

## Highlights

- Playback queue of videos (mp4, webm, ogg, mov) and weather slots, edited from the admin panel.
- Weather from Open-Meteo, with currency rates from the National Bank of Kazakhstan RSS feed.
- Single administrator with an Argon2id password and TOTP 2FA, set up through a QR code on first start.
- Optional public access through a Cloudflare Tunnel (temporary link or token-based domain).

## Technical stack

| Layer | Technology |
|-------|------------|
| Backend | Python 3.11, FastAPI, Uvicorn, native WebSocket |
| Auth | `argon2-cffi`, `pyotp`, `qrcode`, session cookie |
| Frontend | Vanilla JS, HTML5 video |
| External data | Open-Meteo, National Bank of Kazakhstan RSS |
| Infra | Docker, Docker Compose, Cloudflare Tunnel |

## Quick start

Requirements: Docker with the Compose plugin.

```bash
touch credentials.json   # bind-mounted file, filled in during setup
docker compose up -d
```

The screen is at `http://localhost:8000`. Open `/admin` once: it redirects to `/setup`, where you scan the QR code with an authenticator app and set a password (8 characters minimum).

```bash
docker compose --profile tunnel up -d   # temporary public URL, see `docker logs cloudflared`
```

| Variable | Default | Purpose |
|----------|---------|---------|
| `SECURE_COOKIES` | `false` | Set to `true` behind HTTPS (for example a tunnel) |
| `CLOUDFLARE_TUNNEL_TOKEN` | empty | Token for the `tunnel-token` profile |

## Project structure

```text
main.py              FastAPI app: API, WebSocket, auth, config storage
static/              billboard screen, admin, setup, login, weather pages
media/videos/        uploaded videos (volume)
docker-compose.yml   billboard service and Cloudflare Tunnel profiles
```

## License

MIT, see [LICENSE](LICENSE).
