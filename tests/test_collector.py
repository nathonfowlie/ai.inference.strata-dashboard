#!/usr/bin/env python3
"""Synthetic tests for the collector state machine (issue #2).

No engine needed: payloads are fed through Collector.ingest() directly,
covering accumulation, reset detection, same-since counter decreases,
collector stop/resume without double counting, and missed-launch counting
from the engine log.

Run:  python3 -m unittest discover -s tests -v
"""

import os
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "collector"))
from collector import Collector  # noqa: E402


def mk(since, version, requests, prompt, out, reused=0, off=0, acc=0,
       phase="idle", queued=0):
    return {
        "engine": {"version": version, "max_context": 131072},
        "totals": {"since": since, "requests": requests,
                   "prompt_tokens": prompt, "reused": reused,
                   "output_tokens": out, "drafts_offered": off,
                   "drafts_accepted": acc},
        "live": {"phase": phase, "queued": queued},
        "history": {"tok_s": [10.0, 20.0]},
    }


class CollectorCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="strata-col-test-")
        self.db_path = os.path.join(self.tmp, "collector.db")
        self.log_path = os.path.join(self.tmp, "engine.log")
        open(self.log_path, "w").close()

    def collector(self):
        c = Collector(self.db_path, "http://127.0.0.1:1", 2.0, self.log_path)
        self.addCleanup(c.db.close)
        return c

    def alltime(self, c):
        return c.db.execute(
            "SELECT requests, prompt_tokens, reused, output_tokens,"
            " drafts_offered, drafts_accepted, first_capture,"
            " launches_count, missed_launches FROM alltime WHERE id=1"
        ).fetchone()

    def launches(self, c):
        return c.db.execute(
            "SELECT launch_key, end_reason, requests, prompt_tokens,"
            " output_tokens FROM launches ORDER BY first_t"
        ).fetchall()


class TestAccumulationAndReset(CollectorCase):
    def test_accumulate_then_reset_rolls_over(self):
        c = self.collector()
        # launch A grows over three polls
        c.ingest(mk(1000.0, "0.1.84", 1, 100, 10))
        c.ingest(mk(1000.0, "0.1.84", 2, 200, 20))
        c.ingest(mk(1000.0, "0.1.84", 3, 300, 30, reused=7, off=40, acc=30))
        at = self.alltime(c)
        self.assertEqual(at[:6], (0, 0, 0, 0, 0, 0),
                         "open launch must not be rolled while running")
        self.assertEqual(at[7], 1, "one launch counted")

        # engine restarts: new since, counters back down
        c.ingest(mk(2000.0, "0.1.84", 1, 50, 5))
        ls = self.launches(c)
        self.assertEqual(len(ls), 2)
        self.assertEqual(ls[0][1], "reset_observed")
        self.assertEqual(ls[0][2:5], (3, 300, 30))
        self.assertIsNone(ls[1][1], "new launch stays open")
        at = self.alltime(c)
        self.assertEqual(at[:6], (3, 300, 7, 30, 40, 30),
                         "launch A rolled into all-time on reset")
        self.assertEqual(at[7], 2)
        self.assertEqual(at[6], 1000.0, "first_capture = earliest launch seen")

    def test_same_since_requests_decrease_new_segment(self):
        c = self.collector()
        c.ingest(mk(1000.0, "0.1.84", 5, 500, 50))
        # same boot stamp but counters went backwards: engine re-armed
        c.ingest(mk(1000.0, "0.1.84", 2, 200, 20))
        ls = self.launches(c)
        self.assertEqual(len(ls), 2, "counter decrease splits the segment")
        self.assertTrue(ls[1][0].startswith(ls[0][0]) and ":" in ls[1][0],
                        "second segment gets a suffix key")
        self.assertEqual(self.alltime(c)[:4], (5, 500, 0, 50))

    def test_version_change_splits(self):
        c = self.collector()
        c.ingest(mk(1000.0, "0.1.83", 2, 200, 20))
        c.ingest(mk(1000.0, "0.1.84", 1, 100, 10))
        ls = self.launches(c)
        self.assertEqual(len(ls), 2)
        self.assertEqual(ls[0][1], "reset_observed")


class TestStopResume(CollectorCase):
    def test_stop_then_resume_same_launch_no_double_count(self):
        c = self.collector()
        c.ingest(mk(1000.0, "0.1.84", 3, 300, 30))
        c._close_open("collector_stop", time.time())
        self.assertEqual(self.alltime(c)[:4], (3, 300, 0, 30))

        # collector restarts while the engine kept running the same launch
        c2 = self.collector()
        missed = c2.resume_or_detect_gaps()
        self.assertEqual(missed, 0)
        c2.ingest(mk(1000.0, "0.1.84", 5, 500, 50))
        c2._close_open("collector_stop", time.time())
        at = self.alltime(c2)
        self.assertEqual(at[:4], (5, 500, 0, 50),
                         "resumed launch contributes only its increment")

    def test_stop_then_engine_restarted(self):
        c = self.collector()
        c.ingest(mk(1000.0, "0.1.84", 3, 300, 30))
        c._close_open("collector_stop", time.time())

        c2 = self.collector()
        c2.resume_or_detect_gaps()
        # engine came back with a new boot stamp while we were away
        c2.ingest(mk(2000.0, "0.1.84", 1, 50, 5))
        ls = self.launches(c2)
        self.assertEqual(len(ls), 2)
        self.assertEqual(ls[0][1], "reset_observed")
        self.assertEqual(self.alltime(c2)[:4], (3, 300, 0, 30))


class TestMissedLaunches(CollectorCase):
    def test_missed_launches_counted_from_log(self):
        # last sample was 60s ago; engine started twice since then
        last_t = time.time() - 60
        with open(self.log_path, "w") as fh:
            fh.write("[strata] older noise engine started: something\n")
            for delta in (40, 20):
                ts = datetime.fromtimestamp(last_t + delta)
                fh.write("[strata] %s engine started: qwen4\n"
                         % ts.strftime("%Y-%m-%d %H:%M:%S"))
        c = self.collector()
        c.ingest(mk(1000.0, "0.1.84", 1, 10, 1))
        c.db.commit()
        # force last sample time to `last_t`
        c.db.execute("UPDATE samples SET t=?", (last_t,))
        c.db.commit()
        c2 = self.collector()
        missed = c2.resume_or_detect_gaps()
        self.assertEqual(missed, 2)
        at = self.alltime(c2)
        self.assertEqual(at[8], 2, "missed launches recorded")

    def test_no_log_no_missed(self):
        os.remove(self.log_path)
        c = self.collector()
        self.assertEqual(c.resume_or_detect_gaps(), 0)


class TestPrune(CollectorCase):
    def test_old_samples_pruned(self):
        c = self.collector()
        c.ingest(mk(1000.0, "0.1.84", 1, 10, 1), now=time.time() - 20 * 86400)
        c.ingest(mk(1000.0, "0.1.84", 2, 20, 2))
        removed = c.prune()
        self.assertEqual(removed, 1)
        n = c.db.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
        self.assertEqual(n, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)