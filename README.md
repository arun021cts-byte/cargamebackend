# CarGame Backend (Nevada Roam)

Authoritative local/multiplayer HTTP backend for Nevada Roam, built with Python (`http.server.ThreadingHTTPServer`), SQLAlchemy 2.x, Alembic, and SQLite (WAL mode).

## Features

- **Authentication & Sessions**: PBKDF2-HMAC-SHA256 password hashing (60,000 iterations, 16-byte random salt) and SHA-256 hashed bearer tokens with TTL and revocation.
- **Player Isolation & Economy**: Per-player profiles, progression, wallets, idempotent transaction ledgers, passes, garage ownership, upgrades, and customization.
- **Authoritative Vehicle Validation**: Loads the canonical 22-car specs from `scripts/vehicle/specs/vehicle_database.gd`, validates upgrades/ownership, detects stat tampering, and computes SHA-256 config fingerprints.
- **Lobbies & 4-Player Race Rooms**: P1–P4 slot allocation (`slot_idx` 0–3), ready states, deterministic host migration, and disconnect/reconnect slot preservation.
- **60 Hz Telemetry Sync**: Sequence/timestamp anti-stale checks, anti-spoofing slot/identity enforcement, throttled DB heartbeats, and authoritative race finish recording.

## Requirements

- Python 3.11+ (tested on Python 3.14.4)
- Dependencies in `requirements.txt` (`sqlalchemy>=2.0.0,<3.0.0`, `alembic>=1.13.0,<2.0.0`)

## Quick Start (Local HTTP Development)

```bash
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# Linux/macOS:
# source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env
```

Run database migrations (optional for fresh DB, or `server.py` initializes tables automatically):

```bash
alembic upgrade head
```

Start the local HTTP server:

```bash
python backend/server.py --host 127.0.0.1 --port 8765
```

Health check:

```bash
curl http://127.0.0.1:8765/health
# {"ok": true}
```

## Running Tests

```bash
python -m pytest -v
```

Note: `tests/test_stage3a_performance.py` runs a 60-second simulated 4-player 15 Hz load test. To run all fast tests without the 60s load test:

```bash
python -m pytest -v -k "not test_stage3a_60s"
```

## Production / HTTPS Reverse-Proxy Deployment

`backend/server.py` serves plain HTTP/1.1 (`BackendHTTPServer` with `daemon_threads=True` and `allow_reuse_address=True`) and supports `HOST` and `PORT` environment variables.

In production, terminate TLS in front of the backend using a reverse proxy (Nginx, Caddy, or a managed load balancer):

1. Bind the backend to localhost (e.g. `HOST=127.0.0.1 PORT=8765`).
2. Configure your reverse proxy to terminate HTTPS and forward requests to `http://127.0.0.1:8765` with standard `Host` and `X-Forwarded-For` / `X-Forwarded-Proto` headers.
3. Use `HEAD /health` or `GET /health` for proxy health checks.
4. Keep `backend/data/` on persistent storage and run `alembic upgrade head` before starting new releases.
