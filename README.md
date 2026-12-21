# Strata Dashboard

Futuristic web-based dashboard for monitoring Strata status, LLM performance/usage metrics, and model activity. Runs as a lightweight Docker container — stdlib-only Python, no build step, no external assets (fonts embedded), ~75 MB image.

![Live dashboard](docs/dashboard-screenshot.png)

*Live dashboard — real telemetry proxied from the engine's `/metrics`, plus all-time totals persisted by the collector across engine restarts.*

## Run

```bash
docker compose up -d --build
```

Then open http://localhost:8090.

The container reads the engine from `ENGINE_URL` (default `http://host.docker.internal:8080`, which works on Docker Desktop and, with the `extra_hosts` mapping below, on native Linux too). The engine's local-access policy rejects non-loopback `Host` headers, so the collector and server add a loopback `Host` header automatically when the engine URL is not loopback.

Collected history lives in the `strata-data` volume (`/data/collector.db`) and survives container recreation.

### Without Docker

```bash
python3 collector/collector.py &   # poll /metrics, persist samples + totals
python3 server/server.py           # serve dashboard + JSON API on :8090
```

## Layout

| Path | Role |
|---|---|
| `collector/collector.py` | polls `/metrics`, detects engine restarts, persists samples and all-time totals to SQLite |
| `server/server.py` | serves the dashboard and a small JSON API; proxies the engine (it sends no CORS headers) |
| `dashboard/` | static frontend — no build step, fonts embedded, fully offline |
| `run.py` | container entrypoint: supervises collector + server |
| `mockup/` | original design mockup with simulated telemetry |
| `tests/` | collector unit tests (stdlib `unittest`) |
| `docs/capture/` | raw `/metrics` captures backing REQUIREMENTS.md |

See [REQUIREMENTS.md](REQUIREMENTS.md) for the full data-source catalogue and metric inventory.