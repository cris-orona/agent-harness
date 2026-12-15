"""agent-bus: polar waits that no card answer can wake any more (replaced, discarded, answer delivered elsewhere),
and park --auto on a row that has a handoff successor."""
import importlib.machinery, importlib.util, json, os, tempfile, unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(ROOT, "bin/agent-bus")


def load():
    loader = importlib.machinery.SourceFileLoader("agent_bus_dead_polar", PATH)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def iso(delta_s):
    return (datetime.now(timezone.utc) + timedelta(seconds=delta_s)).strftime("%Y-%m-%dT%H:%M:%SZ")


class DeadPolarWaits(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        env = {"AGENT_BUS_DB": os.path.join(self.tmp.name, "bus.db"), "AGENT_BUS_ROLE": "local",
               "AGENT_BUS_STATE_DIR": self.tmp.name, "HOME": self.tmp.name}
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        self.bus = load()
        self.bus.state_dir = lambda: self.tmp.name
        self.c = self.bus.connect()
        self.park_row("s1")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def park_row(self, sid):
        with self.c:
            self.c.execute("INSERT INTO sessions(session_id, started_at, last_seen, parked_at) VALUES(?,?,?,?)",
                           (sid, iso(-5 * 86400), iso(-5 * 86400), iso(-5 * 86400)))

    def wait(self, sid, key, created=None):
        with self.c:
            self.c.execute("INSERT INTO waits(session_id, kind, key, about, created_at) VALUES(?,?,?,?,?)",
                           (sid, "polar", key, "x", created or iso(-5 * 86400)))

    def delivery(self, key, done=True, outcome="not delivered: closed (--if-live: no resume)"):
        with self.c:
            self.c.execute("INSERT INTO deliveries(session_id, host, text, wait, source, created_at, done_at, outcome) "
                           "VALUES(?,?,?,?,?,?,?,?)",
                           ("s1", "local", "ok", "polar:" + key, "polar", iso(-3600), iso(-3500) if done else None, outcome))

    def run_due(self, table):
        return self.bus.due(self.c, followups="", polar_fn=lambda pid: table.get(pid))

    def state(self, key):
        return tuple(self.c.execute("SELECT met_at, cancelled_at FROM waits WHERE key=?", (key,)).fetchone())

    def assert_cancelled_not_woken(self, key):
        met, cancelled = self.state(key)
        self.assertIsNone(met)
        self.assertIsNotNone(cancelled)
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='wait-met'").fetchone()[0], 0)
        self.assertTrue(self.c.execute("SELECT parked_at FROM sessions WHERE session_id='s1'").fetchone()[0])

    def test_replaced_card_cancels_the_wait(self):
        self.wait("s1", "aaaaaaaaaaaa")
        self.assertEqual(self.run_due({"aaaaaaaaaaaa": ("replaced", iso(-3000), None)}), 0)
        self.assert_cancelled_not_woken("aaaaaaaaaaaa")
        ev = json.loads(self.c.execute("SELECT data FROM events WHERE type='wait-cancel'").fetchone()[0])
        self.assertIn("replaced", ev["reason"])

    def test_discarded_card_without_answer_cancels_the_wait(self):
        self.wait("s1", "bbbbbbbbbbbb")
        self.wait("s1", "b2b2b2b2b2b2")
        old, fresh = iso(-4 * 86400), iso(-3000)  # the wait rows are older than both (park_row: -5 days)
        self.assertEqual(self.run_due({"bbbbbbbbbbbb": ("discarded", old, None), "b2b2b2b2b2b2": ("discarded", fresh, None)}), 0)
        self.assert_cancelled_not_woken("bbbbbbbbbbbb")
        self.assertEqual(self.state("b2b2b2b2b2b2"), (None, None))  # polar-notify may still hand it over

    def test_replaced_card_decided_before_the_wait_keeps_the_old_path(self):
        # The session parked on a card that was already replaced: it must wake now (its last wait), not stay parked.
        self.wait("s1", "abababababab", created=iso(-60))
        self.assertEqual(self.run_due({"abababababab": ("replaced", iso(-3600), None)}), 1)
        self.assertIsNotNone(self.state("abababababab")[0])

    def test_decided_card_with_old_finished_delivery_cancels_the_wait(self):
        self.wait("s1", "cccccccccccc")
        self.delivery("cccccccccccc")
        self.assertEqual(self.run_due({"cccccccccccc": ("answered", iso(-3550), None)}), 0)
        self.assert_cancelled_not_woken("cccccccccccc")
        ev = json.loads(self.c.execute("SELECT data FROM events WHERE type='wait-cancel'").fetchone()[0])
        self.assertIn("delivered", ev["reason"])

    def test_filed_report_with_finished_delivery_is_covered_by_the_same_rule(self):
        self.wait("s1", "ffffffffffff")
        self.delivery("ffffffffffff", outcome="router inbox")
        self.run_due({"ffffffffffff": ("filed", iso(-4000), None)})
        self.assert_cancelled_not_woken("ffffffffffff")

    def test_closed_card_with_no_delivery_at_all(self):
        # An «ok» on a report goes --if-live with no wait value, and a folded report makes no delivery: no row at all.
        # The folded report closes its wait after the grace. The «ok» only after the 3-day window of polar-notify:
        # until then the open wait can be the one thing that lets polar-notify find the answer to an old card.
        self.wait("s1", "999999999999")
        self.wait("s1", "898989898989")
        self.wait("s1", "888888888888")
        self.run_due({"999999999999": ("chosen", iso(-4 * 86400), "ok"), "898989898989": ("chosen", iso(-2 * 86400), "ok"),
                      "888888888888": ("filed", iso(-3000), None)})
        self.assert_cancelled_not_woken("999999999999")
        self.assert_cancelled_not_woken("888888888888")
        self.assertEqual(self.state("898989898989"), (None, None))
        ev = json.loads(self.c.execute("SELECT data FROM events WHERE type='wait-cancel' AND data LIKE '%999999999999%'").fetchone()[0])
        self.assertIn("no delivery for it is queued", ev["reason"])

    def test_delivery_of_an_earlier_answer_does_not_count(self):
        # Delivered at -3500 s, then the card was reopened and answered again at -3000 s: that answer is not out yet.
        self.wait("s1", "787878787878")
        self.delivery("787878787878")
        self.run_due({"787878787878": ("answered", iso(-3000), None)})
        self.assertEqual(self.state("787878787878"), (None, None))

    def test_replaced_card_inside_the_grace_time_is_left_alone(self):
        self.wait("s1", "777777777777")
        self.run_due({"777777777777": ("replaced", iso(-60), None)})
        self.assertEqual(self.state("777777777777"), (None, None))

    def test_report_with_no_answer_yet_is_left_alone(self):
        self.wait("s1", "666666666666")
        self.run_due({"666666666666": ("noted", None, None)})
        self.assertEqual(self.state("666666666666"), (None, None))

    def test_decided_inside_the_grace_time_is_left_alone(self):
        self.wait("s1", "dddddddddddd")
        self.delivery("dddddddddddd")
        self.run_due({"dddddddddddd": ("answered", iso(-60), None)})
        self.assertEqual(self.state("dddddddddddd"), (None, None))

    def test_decided_with_a_queued_delivery_is_left_alone(self):
        self.wait("s1", "111111111111")
        self.delivery("111111111111")
        self.delivery("111111111111", done=False)  # a later try is queued: it meets this wait
        self.run_due({"111111111111": ("answered", iso(-3550), None)})
        self.assertEqual(self.state("111111111111"), (None, None))

    def test_open_card_with_finished_delivery_is_left_alone(self):
        self.wait("s1", "222222222222")
        self.delivery("222222222222")
        self.run_due({"222222222222": ("shown", None, None)})
        self.assertEqual(self.state("222222222222"), (None, None))

    def test_decided_before_the_wait_still_meets_the_last_wait(self):
        self.wait("s1", "333333333333", created=iso(-60))
        self.assertEqual(self.run_due({"333333333333": ("answered", iso(-3600), None)}), 1)
        self.assertIsNotNone(self.state("333333333333")[0])


class ParkAutoSuccessor(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        env = {"AGENT_BUS_DB": os.path.join(self.tmp.name, "bus.db"), "AGENT_BUS_ROLE": "server",
               "AGENT_BUS_STATE_DIR": self.tmp.name, "HOME": self.tmp.name}
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        self.bus = load()
        self.bus.state_dir = lambda: self.tmp.name
        self.bus.end_task_tmux = lambda *a, **k: True
        self.bus.spawn_stage = lambda sid: None
        self.c = self.bus.connect()
        with self.c:
            self.c.execute("INSERT INTO sessions(session_id, started_at, last_seen, tmux, cwd, host) VALUES(?,?,?,?,?,?)",
                           ("old", iso(-900), iso(-900), "task-wold", self.tmp.name, self.bus.this_host()))

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def auto(self):
        return self.bus.park(self.c, "old", [], "tu respuesta en Polar", "", polar_fn=lambda sid: ["aaaaaaaaaaaa"], auto=True)

    def waits(self):
        return self.c.execute("SELECT count(*) FROM waits").fetchone()[0]

    def test_row_with_a_successor_is_not_parked(self):
        with self.c:
            self.c.execute("INSERT INTO sessions(session_id, started_at, last_seen, handoff_from) VALUES('new',?,?,'old')",
                           (iso(-10), iso(-10)))
        code, msg = self.auto()
        self.assertEqual(code, 3, msg)
        self.assertIn("successor", msg)
        self.assertEqual(self.waits(), 0)
        self.assertIsNone(self.c.execute("SELECT parked_at FROM sessions WHERE session_id='old'").fetchone()[0])

    def test_successor_that_appears_after_the_read_stops_the_park(self):
        def successor_now(*a, **k):  # between park()'s row read and its write; the old row is not ended yet
            with self.c:
                self.c.execute("INSERT INTO sessions(session_id, started_at, last_seen, handoff_from) "
                               "VALUES('new',?,?,'old')", (iso(-1), iso(-1)))
            return "tab1"
        with mock.patch.object(self.bus, "observe_model", lambda *a, **k: None), \
             mock.patch.object(self.bus, "tab_of_pane", successor_now):
            self.bus.bus_role = lambda: "local"
            self.c.execute("UPDATE sessions SET pane='p1', host='local' WHERE session_id='old'")
            self.c.commit()
            code, msg = self.auto()
        self.assertEqual(code, 3, msg)
        self.assertEqual(self.waits(), 0)
        self.assertIsNone(self.c.execute("SELECT parked_at FROM sessions WHERE session_id='old'").fetchone()[0])

    def test_plain_row_still_parks(self):
        code, msg = self.auto()
        self.assertEqual(code, 0, msg)
        self.assertEqual(self.waits(), 1)

    def test_handoff_that_commits_after_the_read_stops_the_park(self):
        def handoff_now(*a, **k):  # runs between park()'s row read and its write
            self.hand = self.bus.handoff(self.c, "old", "x", "note", new_sid="new", allow_dirty=True, spawn=False)
            return "tab1"
        with mock.patch.object(self.bus, "observe_model", lambda *a, **k: None), \
             mock.patch.object(self.bus, "tab_of_pane", handoff_now):
            self.bus.bus_role = lambda: "local"
            self.c.execute("UPDATE sessions SET pane='p1', host='local' WHERE session_id='old'")
            self.c.commit()
            code, msg = self.auto()
        self.assertEqual(self.hand[0], 0, self.hand)
        self.assertEqual(code, 3, msg)
        self.assertEqual(self.waits(), 0)
        r = self.c.execute("SELECT parked_at, ended_at FROM sessions WHERE session_id='old'").fetchone()
        self.assertIsNone(r["parked_at"])
        self.assertIsNotNone(r["ended_at"])


if __name__ == "__main__":
    unittest.main()
