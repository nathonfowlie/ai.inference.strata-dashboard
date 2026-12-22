#!/usr/bin/env python3
"""Strata dashboard backend.

Serves the live dashboard and a small JSON API. The engine exposes no CORS
headers, so the browser cannot poll it directly — this server proxies it
server-side and reads the collector's SQLite store.

Endpoints
    GET /                dashboard (static files from ../dashboard)
    GET /api/status      proxied engine health + metrics (0.5s cache)
    GET /api/totals      all-time + per-launch totals and coverage (store)
    GET /api/history     downsampled sample series for charts (store)
    GET /api/hardware    engine hardware block + NIC counters (psutil opt)

Stdlib only (psutil optional, for NIC counters). Read-only toward the
engine. Run on the same host as the engine (or point --engine at a
reachable URL; a loopback Host header is added automatically for
non-loopback hosts, which the engine's local-access policy requires):

    python3 server/server.py [--port 8090] [--engine http://127.0.0.1:8080]
                             [--db PATH]
"""

import argparse
import json
import os
import sqlite3
import sys
import threading
import time
import urllib.request
from urllib.parse import urlparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
DASHBOARD_DIR = os.path.join(REPO, "dashboard")

DEFAULT_ENGINE = "http://127.0.0.1:8080"
DEFAULT_DB = os.path.join(
    os.path.expanduser("~"), ".local", "state", "strata-dashboard", "collector.db"
)

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json",
    ".png": "image/png",
    ".svg": "image/svg+xml",
}


class Cache:
    """Tiny TTL cache so several browser tabs don't multiply engine load."""

    def __init__(self, ttl):
        self.ttl = ttl
        self.lock = threading.Lock()
        self.value = None
        self.at = 0.0

    def get(self, fn):
        with self.lock:
            if self.value is None or time.time() - self.at > self.ttl:
                self.value = fn()
                self.at = time.time()
            return self.value


def fetch_json(url, timeout=4.0):
    """GET + JSON. The engine enforces a local-access policy: it answers 403
    to requests whose Host header isn't localhost/127.0.0.1. When the engine
    is addressed by a non-loopback name (e.g. host.docker.internal from
    inside a container), present a loopback Host header."""
    req = urllib.request.Request(url)
    parsed = urlparse(url)
    if (parsed.hostname or "").lower() not in ("localhost", "127.0.0.1", "::1"):
        port = ":%d" % parsed.port if parsed.port else ""
        req.add_header("Host", "localhost" + port)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class AppState:
    def __init__(self, engine_url, db_path):
        self.engine_url = engine_url
        self.db_path = db_path
        # TTLs match the dashboard's 0.5 s poll cadence so each poll sees
        # fresh engine data; the cache still dedupes concurrent requests
        # (several tabs / the four panel timers) into a single engine fetch.
        self.metrics_cache = Cache(0.5)
        self.health_cache = Cache(0.5)
        self.hw_cache = Cache(0.5)
        self.started = time.time()

    def engine_metrics(self):
        return self.metrics_cache.get(lambda: fetch_json(self.engine_url + "/metrics"))

    def engine_health(self):
        return self.health_cache.get(lambda: fetch_json(self.engine_url + "/health"))

    def db(self):
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def hardware(self):
        def gather():
            out = {"t": time.time(), "gpu": None, "net": None, "net_source": None}
            try:
                m = self.engine_metrics()
                out["gpu"] = m.get("hardware")
                out["gpu_static"] = m.get("hardware_static")
            except Exception:
                pass
            try:
                import psutil  # optional
                pernic = psutil.net_io_counters(pernic=True)
                nets = {}
                for name, io in pernic.items():
                    if name.lower().startswith("lo"):
                        continue
                    nets[name] = {"rx_bytes": io.bytes_recv, "tx_bytes": io.bytes_sent}
                out["net"] = nets
                out["net_source"] = "psutil"
            except Exception:
                out["net_source"] = "unavailable"
            return out
        return self.hw_cache.get(gather)

    def totals(self):
        conn = self.db()
        try:
            at = conn.execute("SELECT * FROM alltime WHERE id=1").fetchone()
            launches = conn.execute(
                "SELECT launch_key, engine_since, version, first_t, last_t,"
                " requests, prompt_tokens, reused, output_tokens,"
                " drafts_offered, drafts_accepted, end_reason"
                " FROM launches ORDER BY first_t DESC LIMIT 12"
            ).fetchall()
            open_seg = conn.execute(
                "SELECT * FROM launches WHERE end_reason IS NULL"
                " ORDER BY last_t DESC LIMIT 1"
            ).fetchone()
            latest = conn.execute("SELECT t FROM latest WHERE id=1").fetchone()
            stats = conn.execute(
                "SELECT COUNT(*) n, MAX(t) last_t FROM samples"
            ).fetchone()
            size = 0
            if os.path.exists(self.db_path):
                size = os.path.getsize(self.db_path)

            # Effective all-time = rolled launches + the currently open
            # launch's live counters, minus whatever was already rolled for
            # that same launch key (a collector stop/resume cycle rolls the
            # open launch's progress into alltime, and the reopened segment
            # mirrors the engine's cumulative counters — summing both would
            # double count).
            eff = None
            if at:
                keys = ("requests", "prompt_tokens", "reused", "output_tokens",
                        "drafts_offered", "drafts_accepted")
                eff = {k: at[k] or 0 for k in keys}
                eff["launches_count"] = at["launches_count"] or 0
                eff["missed_launches"] = at["missed_launches"] or 0
                eff["coverage_note"] = at["coverage_note"]
                starts = [x for x in (at["first_capture"],) if x]
                if open_seg:
                    rolled_row = conn.execute(
                        "SELECT requests, prompt_tokens, reused, output_tokens,"
                        " drafts_offered, drafts_accepted FROM rolled WHERE launch_key=?",
                        (open_seg["launch_key"],),
                    ).fetchone()
                    for k in keys:
                        already = (rolled_row[k] if rolled_row else 0) or 0
                        eff[k] = (at[k] or 0) - already + (open_seg[k] or 0)
                    for x in (open_seg["engine_since"], open_seg["first_t"]):
                        if x:
                            starts.append(x)
                eff["first_capture"] = min(starts) if starts else None

            return {
                "ok": True,
                "alltime": eff,
                "launches": [dict(r) for r in launches],
                "open_segment": dict(open_seg) if open_seg else None,
                "collector": {
                    "last_sample_t": latest["t"] if latest else None,
                    "samples_total": stats["n"],
                    "db_path": self.db_path,
                    "db_bytes": size,
                    "server_uptime_s": time.time() - self.started,
                },
            }
        finally:
            conn.close()

    def history(self, window_s, points):
        conn = self.db()
        try:
            cutoff = time.time() - window_s
            try:
                rows = conn.execute(
                    "SELECT t, tok_s, prefill_tok_s, prompt_tokens, output_tokens,"
                    " requests, queue FROM samples WHERE t >= ? ORDER BY t",
                    (cutoff,),
                ).fetchall()
            except Exception:
                # prefill column not present yet (collector migration pending)
                rows = conn.execute(
                    "SELECT t, tok_s, NULL AS prefill_tok_s, prompt_tokens,"
                    " output_tokens, requests, queue FROM samples WHERE t >= ? ORDER BY t",
                    (cutoff,),
                ).fetchall()
        finally:
            conn.close()
        rows = [dict(r) for r in rows]
        if not rows:
            return {"ok": True, "points": []}
        # bucket-average downsample; cumulative fields take the bucket's last
        step = max(1, len(rows) // max(10, points))
        out = []
        for i in range(0, len(rows), step):
            bucket = rows[i:i + step]
            toks = [r["tok_s"] for r in bucket if r["tok_s"] is not None]
            pres = [r["prefill_tok_s"] for r in bucket if r["prefill_tok_s"] is not None]
            out.append({
                "t": bucket[0]["t"],
                "tok_s": sum(toks) / len(toks) if toks else None,
                "prefill_tok_s": sum(pres) / len(pres) if pres else None,
                "prompt_tokens": bucket[-1]["prompt_tokens"],
                "output_tokens": bucket[-1]["output_tokens"],
                "requests": bucket[-1]["requests"],
                "queue": bucket[-1]["queue"],
            })
        return {"ok": True, "points": out}


class Handler(BaseHTTPRequestHandler):
    state: AppState  # set by main()
    server_version = "strata-dashboard/0.1"

    def log_message(self, format, *args):  # quiet, single-line access log
        sys.stderr.write("[server] %s %s\n" % (self.address_string(), format % args))

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        query = self.path.split("?", 1)[1] if "?" in self.path else ""
        try:
            if path.startswith("/api/"):
                return self._api(path, query)
            return self._static(path)
        except BrokenPipeError:
            pass
        except Exception as exc:
            self._send(500, {"ok": False, "error": str(exc)})

    def _api(self, path, query):
        st = self.state
        if path == "/api/status":
            try:
                m = st.engine_metrics()
            except Exception as exc:
                return self._send(503, {"ok": False, "error": "engine unreachable: %s" % exc})
            hw = _safe(st.hardware) or {}
            return self._send(200, {
                "ok": True,
                "t": time.time(),
                "health": _safe(st.engine_health),
                "engine": m.get("engine"),
                "live": m.get("live"),
                "totals": m.get("totals"),
                "requests": (m.get("requests") or [])[-14:][::-1],
                "conversation_cache": m.get("conversation_cache"),
                "gpu": hw.get("gpu"),
                "gpu_static": hw.get("gpu_static"),
            })
        if path == "/api/totals":
            if not os.path.exists(st.db_path):
                return self._send(200, {"ok": False,
                                        "error": "collector store not found — start collector.py"})
            return self._send(200, st.totals())
        if path == "/api/history":
            params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
            window = float(params.get("window", "3600"))
            points = int(float(params.get("points", "360")))
            return self._send(200, st.history(window, points))
        if path == "/api/hardware":
            return self._send(200, {"ok": True, **st.hardware()})
        return self._send(404, {"ok": False, "error": "no such endpoint"})

    def _static(self, path):
        if path in ("/", "/index.html"):
            fname = "index.html"
        else:
            fname = os.path.normpath(path.lstrip("/"))
            if fname.startswith("..") or os.path.isabs(fname):
                return self._send(403, {"ok": False, "error": "forbidden"})
        full = os.path.join(DASHBOARD_DIR, fname)
        if not os.path.isfile(full):
            return self._send(404, {"ok": False, "error": "not found"})
        ext = os.path.splitext(full)[1]
        with open(full, "rb") as fh:
            body = fh.read()
        self._send(200, body, CONTENT_TYPES.get(ext, "application/octet-stream"))


def _safe(fn):
    try:
        return fn()
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--host", default="127.0.0.1",
                    help="bind address (0.0.0.0 to expose beyond loopback)")
    ap.add_argument("--engine", default=DEFAULT_ENGINE)
    ap.add_argument("--db", default=DEFAULT_DB)
    args = ap.parse_args()

    Handler.state = AppState(args.engine, args.db)
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    print("[server] strata dashboard on http://%s:%d (engine %s, db %s)"
          % (args.host, args.port, args.engine, args.db), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()