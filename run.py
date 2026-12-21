#!/usr/bin/env python3
"""Container entrypoint: runs the collector and the dashboard server as
sibling processes, forwards signals, and exits when either child exits
(so the container restart policy can recover cleanly).

Configuration comes from the environment (see Dockerfile / compose.yaml):
    ENGINE_URL     engine base URL          (default http://127.0.0.1:8080)
    DB_PATH        collector SQLite store   (default /data/collector.db)
    POLL_INTERVAL  collector poll seconds   (default 2)
    PORT           dashboard port           (default 8090)
    BIND_HOST      dashboard bind address   (default 0.0.0.0)
    ENGINE_LOG     engine log path for missed-launch counting (optional)
"""

import os
import signal
import subprocess
import sys
import time

APP = os.path.dirname(os.path.abspath(__file__))


def main():
    engine = os.environ.get("ENGINE_URL", "http://127.0.0.1:8080")
    db = os.environ.get("DB_PATH", "/data/collector.db")
    interval = os.environ.get("POLL_INTERVAL", "2")
    port = os.environ.get("PORT", "8090")
    bind = os.environ.get("BIND_HOST", "0.0.0.0")
    engine_log = os.environ.get("ENGINE_LOG", "")

    collector_cmd = [sys.executable, os.path.join(APP, "collector", "collector.py"),
                     "--engine", engine, "--db", db, "--interval", interval]
    if engine_log:
        collector_cmd += ["--engine-log", engine_log]
    server_cmd = [sys.executable, os.path.join(APP, "server", "server.py"),
                  "--port", port, "--host", bind,
                  "--engine", engine, "--db", db]

    procs = {}

    def spawn(name, cmd):
        p = subprocess.Popen(cmd)
        procs[name] = p
        print("[run] started %s (pid %d)" % (name, p.pid), flush=True)

    def shutdown(signum, _frame):
        for p in procs.values():
            if p.poll() is None:
                try:
                    p.send_signal(signal.SIGTERM)
                except ProcessLookupError:
                    pass

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    spawn("collector", collector_cmd)
    spawn("server", server_cmd)

    while True:
        for name, p in procs.items():
            rc = p.poll()
            if rc is not None:
                print("[run] %s exited rc=%s" % (name, rc), flush=True)
                for q in procs.values():
                    if q.poll() is None:
                        try:
                            q.terminate()
                        except ProcessLookupError:
                            pass
                sys.exit(rc if rc and rc > 0 else 0)
        time.sleep(0.5)


if __name__ == "__main__":
    main()