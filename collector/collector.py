#!/usr/bin/env python3
"""Strata dashboard collector.

Polls the Strata engine's /metrics endpoint and persists token totals to a
local SQLite store. The engine's own ``totals`` block is per-launch and
in-memory: it resets on every engine restart (verified 2026-12-21, see
REQUIREMENTS.md section 2 / issue #2). This collector owns the
cross-restart history:

  * every poll is a ``samples`` row (typed columns only, no raw payload);
  * each engine launch is a ``launches`` segment keyed by
    ``sha256(totals.since + '|' + version)``;
  * when a reset is observed (``totals.since`` jumps forward, ``requests``
    decreases, or the version changes) the open segment is closed and its
    last-observed values are rolled into the ``alltime`` accumulator;
  * launches the engine performed while this collector was offline are
    counted from the engine log (tokens unrecoverable, count is not) and
    surfaced as ``missed_launches`` so coverage gaps are honest.

All-time totals are therefore a lower bound: values rolled on a reset are
the last observed before the reset, never the engine's true final counts.
The UI labels them accordingly.

Read-only toward the engine. Stdlib only. Run:

    python3 collector.py [--engine http://127.0.0.1:8080]
                         [--db PATH] [--interval SEC] [--once]
"""

import argparse
import hashlib
import json
import os
import re
import signal
import sqlite3
import sys
import time
import urllib.request
from urllib.parse import urlparse
from datetime import datetime

DEFAULT_ENGINE = "http://127.0.0.1:8080"
DEFAULT_DB = os.path.join(
    os.path.expanduser("~"), ".local", "state", "strata-dashboard", "collector.db"
)
DEFAULT_INTERVAL = 2.0
DEFAULT_ENGINE_LOG = os.path.join(
    os.path.expanduser("~"), ".local", "state", "strata", "launch", "qwen4.engine.log"
)
SAMPLE_RETENTION_DAYS = 14

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
  t             REAL NOT NULL,
  launch_key    TEXT NOT NULL,
  requests      INTEGER,
  prompt_tokens INTEGER,
  reused        INTEGER,
  output_tokens INTEGER,
  drafts_offered INTEGER,
  drafts_accepted INTEGER,
  tok_s         REAL,
  prefill_tok_s REAL,
  phase         TEXT,
  queue         INTEGER
);
CREATE INDEX IF NOT EXISTS idx_samples_t ON samples(t);
CREATE TABLE IF NOT EXISTS launches (
  launch_key      TEXT PRIMARY KEY,
  engine_since    REAL,
  version         TEXT,
  first_t         REAL,
  last_t          REAL,
  requests        INTEGER,
  prompt_tokens   INTEGER,
  reused          INTEGER,
  output_tokens   INTEGER,
  drafts_offered  INTEGER,
  drafts_accepted INTEGER,
  end_reason      TEXT
);
CREATE TABLE IF NOT EXISTS alltime (
  id               INTEGER PRIMARY KEY CHECK (id = 1),
  requests         INTEGER DEFAULT 0,
  prompt_tokens    INTEGER DEFAULT 0,
  reused           INTEGER DEFAULT 0,
  output_tokens    INTEGER DEFAULT 0,
  drafts_offered   INTEGER DEFAULT 0,
  drafts_accepted  INTEGER DEFAULT 0,
  first_capture    REAL,
  last_update      REAL,
  launches_count   INTEGER DEFAULT 0,
  missed_launches  INTEGER DEFAULT 0,
  coverage_note    TEXT
);
CREATE TABLE IF NOT EXISTS rolled (
  launch_key      TEXT PRIMARY KEY,
  requests        INTEGER DEFAULT 0,
  prompt_tokens   INTEGER DEFAULT 0,
  reused          INTEGER DEFAULT 0,
  output_tokens   INTEGER DEFAULT 0,
  drafts_offered  INTEGER DEFAULT 0,
  drafts_accepted INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS latest (
  id   INTEGER PRIMARY KEY CHECK (id = 1),
  t    REAL,
  raw  TEXT
);
"""

TOTAL_KEYS = (
    "requests",
    "prompt_tokens",
    "reused",
    "output_tokens",
    "drafts_offered",
    "drafts_accepted",
)

ENGINE_STARTED_RE = re.compile(
    r"\[strata\]\s+(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) engine started"
)


def fetch_metrics(engine_url, timeout=4.0):
    """One GET /metrics. Returns dict or raises.

    The engine enforces a local-access policy (403 on non-loopback Host
    headers), so when addressed by a non-loopback name — e.g.
    host.docker.internal from inside a container — present a loopback
    Host header."""
    url = engine_url.rstrip("/") + "/metrics"
    req = urllib.request.Request(url)
    parsed = urlparse(url)
    if (parsed.hostname or "").lower() not in ("localhost", "127.0.0.1", "::1"):
        port = ":%d" % parsed.port if parsed.port else ""
        req.add_header("Host", "localhost" + port)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def launch_key(totals, version):
    basis = "%s|%s" % (totals.get("since"), version)
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]


def count_missed_launches(log_path, after_ts):
    """Engine 'started' lines newer than `after_ts` = launches the engine
    performed while this collector was not observing. Tokens are lost;
    the count (and earliest timestamp) keeps coverage honest."""
    if not log_path or not os.path.exists(log_path) or after_ts is None:
        return 0, None
    count, earliest = 0, None
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                m = ENGINE_STARTED_RE.search(line)
                if not m:
                    continue
                ts = time.mktime(datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").timetuple())
                if ts > after_ts - 1.0:
                    count += 1
                    if earliest is None or ts < earliest:
                        earliest = ts
    except OSError:
        return 0, None
    return count, earliest


class Collector:
    def __init__(self, db_path, engine_url, interval=DEFAULT_INTERVAL,
                 engine_log=DEFAULT_ENGINE_LOG):
        self.engine_url = engine_url
        self.interval = interval
        self.engine_log = engine_log
        self.stop = False
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self.db = sqlite3.connect(db_path, timeout=10.0)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript(SCHEMA)
        # migrate: add the persistent prefill column to stores created before it
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(samples)")}
        if "prefill_tok_s" not in cols:
            self.db.execute("ALTER TABLE samples ADD COLUMN prefill_tok_s REAL")
        self.db.execute(
            "INSERT OR IGNORE INTO alltime (id) VALUES (1)"
        )
        self._cur_key = None       # open launch key
        self._cur_seg = 0          # segment suffix for anomalous resets
        self._last_requests = None
        self._last_t = None

    # ---- segment management ------------------------------------------------
    def _open_launch(self, key, since, version, now):
        self.db.execute(
            "INSERT OR REPLACE INTO launches (launch_key, engine_since, version,"
            " first_t, last_t) VALUES (?,?,?,?,?)",
            (key, since, version, now, now),
        )
        self._cur_key = key
        self._cur_seg = 0
        self._bump_alltime_launches(1)
        return key

    def _close_open(self, reason, now):
        if self._cur_key is None:
            return
        row = self.db.execute(
            "SELECT requests, prompt_tokens, reused, output_tokens,"
            " drafts_offered, drafts_accepted FROM launches WHERE launch_key=?",
            (self._cur_key,),
        ).fetchone()
        if row and any(v is not None for v in row):
            prev = self.db.execute(
                "SELECT requests, prompt_tokens, reused, output_tokens,"
                " drafts_offered, drafts_accepted FROM rolled WHERE launch_key=?",
                (self._cur_key,),
            ).fetchone() or (0, 0, 0, 0, 0, 0)
            deltas = tuple((cur or 0) - (old or 0) for cur, old in zip(row, prev))
            self.db.execute(
                "UPDATE alltime SET"
                " requests=requests+?, prompt_tokens=prompt_tokens+?,"
                " reused=reused+?, output_tokens=output_tokens+?,"
                " drafts_offered=drafts_offered+?, drafts_accepted=drafts_accepted+?,"
                " last_update=?, coverage_note=?"
                " WHERE id=1",
                deltas + (now,
                    "all-time totals are a lower bound: values rolled on reset "
                    "are the last observed before the reset, not the engine's "
                    "final counts"),
            )
            self.db.execute(
                "INSERT OR REPLACE INTO rolled (launch_key, requests,"
                " prompt_tokens, reused, output_tokens, drafts_offered,"
                " drafts_accepted) VALUES (?,?,?,?,?,?,?)",
                (self._cur_key,) + tuple(v or 0 for v in row),
            )
        self.db.execute(
            "UPDATE launches SET end_reason=?, last_t=? WHERE launch_key=?",
            (reason, now, self._cur_key),
        )
        self.db.commit()
        self._cur_key = None

    def _bump_alltime_launches(self, n):
        self.db.execute(
            "UPDATE alltime SET launches_count=launches_count+? WHERE id=1", (n,)
        )

    # ---- per-sample processing ---------------------------------------------
    def ingest(self, metrics, now=None):
        """State machine for one /metrics payload. Returns launch_key."""
        now = now if now is not None else time.time()
        totals = metrics.get("totals") or {}
        version = (metrics.get("engine") or {}).get("version") or "?"
        since = totals.get("since")
        base = launch_key(totals, version)
        requests = totals.get("requests")

        # reset detection: new key, or same key but counters went backwards
        if self._cur_key is None:
            key = self._open_launch(base, since, version, now)
        elif not self._cur_key.startswith(base):
            self._close_open("reset_observed", now)
            key = self._open_launch(base, since, version, now)
        elif (self._last_requests is not None and requests is not None
              and requests < self._last_requests):
            # same since+version but counters decreased: engine re-armed
            # without a new boot stamp — treat as a fresh segment
            self._close_open("reset_observed", now)
            self._cur_seg += 1
            key = "%s:%d" % (base, self._cur_seg)
            self.db.execute(
                "INSERT OR REPLACE INTO launches (launch_key, engine_since,"
                " version, first_t, last_t) VALUES (?,?,?,?,?)",
                (key, since, version, now, now),
            )
            self._bump_alltime_launches(1)
            self._cur_key = key
        else:
            key = self._cur_key

        live = metrics.get("live") or {}
        hist = metrics.get("history") or {}
        tok_series = hist.get("tok_s") or []
        pre_series = hist.get("prefill_tok_s_mean") or []
        self.db.execute(
            "INSERT INTO samples (t, launch_key, requests, prompt_tokens, reused,"
            " output_tokens, drafts_offered, drafts_accepted, tok_s, prefill_tok_s,"
            " phase, queue)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                now, key,
                totals.get("requests"), totals.get("prompt_tokens"),
                totals.get("reused"), totals.get("output_tokens"),
                totals.get("drafts_offered"), totals.get("drafts_accepted"),
                tok_series[-1] if tok_series else None,
                pre_series[-1] if pre_series else None,
                live.get("phase") or live.get("state"),
                live.get("queued"),
            ),
        )
        self.db.execute(
            "UPDATE launches SET last_t=?, requests=?, prompt_tokens=?, reused=?,"
            " output_tokens=?, drafts_offered=?, drafts_accepted=? WHERE launch_key=?",
            (
                now, totals.get("requests"), totals.get("prompt_tokens"),
                totals.get("reused"), totals.get("output_tokens"),
                totals.get("drafts_offered"), totals.get("drafts_accepted"), key,
            ),
        )
        # keep a single latest raw payload for the server/debug (overwritten)
        self.db.execute(
            "INSERT OR REPLACE INTO latest (id, t, raw) VALUES (1,?,?)",
            (now, json.dumps(metrics)),
        )
        # first_capture: earliest engine launch seen so far
        self.db.execute(
            "UPDATE alltime SET first_capture=MIN(COALESCE(first_capture,?),?), "
            "last_update=? WHERE id=1",
            (since, now, now),
        )
        self._last_requests = requests
        self._last_t = now
        self.db.commit()
        return key

    # ---- lifecycle -----------------------------------------------------------
    def resume_or_detect_gaps(self):
        """On (re)start: continue the open launch if the engine reports the
        same one; otherwise close it and count engine launches that happened
        while we were offline (from the engine log)."""
        now = time.time()
        row = self.db.execute(
            "SELECT launch_key FROM launches WHERE end_reason IS NULL"
            " ORDER BY last_t DESC LIMIT 1"
        ).fetchone()
        if row is None:
            # last run ended while a launch was still open: tentatively reopen
            # it; the next ingest closes it properly if the engine rebooted
            row = self.db.execute(
                "SELECT launch_key FROM launches WHERE end_reason='collector_stop'"
                " ORDER BY last_t DESC LIMIT 1"
            ).fetchone()
            if row:
                self.db.execute(
                    "UPDATE launches SET end_reason=NULL WHERE launch_key=?",
                    (row[0],))
                self.db.commit()
        last_t = self.db.execute("SELECT MAX(t) FROM samples").fetchone()[0]
        if row:
            # keep the open segment; the next ingest() will close it with the
            # proper reason if the engine has since rebooted
            self._cur_key = row[0]
            self._cur_seg = int(row[0].split(":")[-1]) if ":" in row[0] else 0
        missed, earliest = count_missed_launches(self.engine_log, last_t)
        if missed:
            self.db.execute(
                "UPDATE alltime SET missed_launches=missed_launches+?, "
                "first_capture=MIN(COALESCE(first_capture,?),?) WHERE id=1",
                (missed, earliest, now),
            )
            self.db.commit()
        return missed

    def prune(self):
        cutoff = time.time() - SAMPLE_RETENTION_DAYS * 86400
        cur = self.db.execute("DELETE FROM samples WHERE t < ?", (cutoff,))
        self.db.commit()
        return cur.rowcount

    def run_once(self):
        metrics = fetch_metrics(self.engine_url)
        return self.ingest(metrics)

    def run_forever(self):
        signal.signal(signal.SIGINT, self._sig)
        signal.signal(signal.SIGTERM, self._sig)
        self.prune()
        missed = self.resume_or_detect_gaps()
        if missed:
            print("[collector] %d engine launch(es) missed while offline "
                  "(counted, tokens not recoverable)" % missed, flush=True)
        while not self.stop:
            t0 = time.time()
            try:
                key = self.run_once()
                print("[collector] %s launch=%s" % (
                    datetime.now().strftime("%H:%M:%S"), key), flush=True)
            except Exception as exc:  # engine down / bad payload: keep trying
                print("[collector] poll failed: %s" % exc, flush=True)
            elapsed = time.time() - t0
            delay = max(0.0, self.interval - elapsed)
            while delay > 0 and not self.stop:
                time.sleep(min(0.25, delay))
                delay -= 0.25
        self._close_open("collector_stop", time.time())
        self.db.close()

    def _sig(self, *_):
        self.stop = True


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--engine", default=DEFAULT_ENGINE)
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--interval", type=float, default=DEFAULT_INTERVAL)
    ap.add_argument("--engine-log", default=DEFAULT_ENGINE_LOG)
    ap.add_argument("--once", action="store_true",
                    help="take a single sample and exit (smoke test)")
    args = ap.parse_args()

    c = Collector(args.db, args.engine, args.interval, args.engine_log)
    if args.once:
        key = c.run_once()
        print("sampled launch", key)
        return
    c.run_forever()


if __name__ == "__main__":
    sys.exit(main())