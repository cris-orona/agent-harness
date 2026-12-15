"""agent-bus: polar waits on cards the owner already answered."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolate  # noqa: F401,E402
import importlib.machinery, importlib.util, json, os, sys, tempfile, unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(ROOT, "bin/agent-bus")


def load():
    loader = importlib.machinery.SourceFileLoader("agent_bus_stale_polar", PATH)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class StalePolarWaits(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        env = {"AGENT_BUS_DB": os.path.join(self.tmp.name, "bus.db"), "AGENT_BUS_ROLE": "local",
               "AGENT_BUS_STATE_DIR": self.tmp.name, "HOME": self.tmp.name}
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        self.bus = load()
        self.bus.state_dir = lambda: self.tmp.name
        # These tests use fixed dates of 2026-11 for the «decided before the wait» path. The later rule for a card
        # that closed after the wait (polar_wait_dead, test_agent_bus_dead_polar_waits.py) is switched off here.
        self.bus.POLAR_DEAD_GRACE_S = 10 ** 12
        self.c = self.bus.connect()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def wait(self, sid, kind, key, created="2026-11-23T10:00:00Z"):
        with self.c:
            self.c.execute("INSERT INTO waits(session_id, kind, key, about, created_at) VALUES(?,?,?,?,?)",
                           (sid, kind, key, "x", created))

    def state(self, sid, kind):
        return tuple(self.c.execute("SELECT met_at, cancelled_at FROM waits WHERE session_id=? AND kind=?",
                              (sid, kind)).fetchone())

    def cards(self, table):
        return lambda pid: table.get(pid)

    def test_revise_card_answered_before_park_is_cancelled_when_a_time_wait_stays(self):
        self.wait("s1", "polar", "aaaaaaaaaaaa")
        self.wait("s1", "time", "2099-01-01T00:00:00Z")
        n = self.bus.due(self.c, followups="", polar_fn=self.cards({"aaaaaaaaaaaa": ("revise", "2026-11-23T09:00:00Z", None)}))
        self.assertEqual(n, 0)
        met, cancelled = self.state("s1", "polar")
        self.assertIsNone(met)
        self.assertIsNotNone(cancelled)
        self.assertEqual(self.state("s1", "time"), (None, None))
        ev = self.c.execute("SELECT data FROM events WHERE type='wait-cancel'").fetchone()
        self.assertIn("revise", json.loads(ev[0])["reason"])

    def test_times_are_compared_as_datetimes_not_strings(self):
        # Real formats: Polar decided_at = polar/db.py now_iso(), bus created_at = agent-bus now(); both
        # %Y-%m-%dT%H:%M:%SZ. A fraction or an offset must not change the order (as a string compare would).
        t = self.bus.polar_time
        self.assertEqual(t("2026-11-23T09:00:00Z"), t("2026-11-23T03:00:00-06:00"))
        self.assertLess(t("2026-11-23T09:59:59.900000Z"), t("2026-11-23T10:00:00Z"))
        self.assertIsNone(t(""))
        self.assertIsNone(t(None))
        self.assertIsNone(t("not a time"))
        # decided 09:30 UTC, written with an offset: as a string «2026-11-23T03:30:00-06:00» < created, so it is
        # older; as a datetime also older. Decided 10:30 UTC with -06:00 is «04:30» as a string (wrongly older)
        # but after the wait as a datetime: the wait must stay.
        self.wait("s3", "polar", "cccccccccccc")
        self.wait("s4", "polar", "dddddddddddd")
        n = self.bus.due(self.c, followups="", polar_fn=self.cards({
            "cccccccccccc": ("answered", "2026-11-23T03:30:00-06:00", None),
            "dddddddddddd": ("answered", "2026-11-23T04:30:00-06:00", None)}))
        self.assertEqual(n, 1)
        self.assertIsNotNone(self.state("s3", "polar")[0])
        self.assertEqual(self.state("s4", "polar"), (None, None))

    def test_same_second_or_unreadable_time_keeps_the_wait(self):
        self.wait("s5", "polar", "eeeeeeeeeeee")
        self.wait("s6", "polar", "ffffffffffff")
        n = self.bus.due(self.c, followups="", polar_fn=self.cards({
            "eeeeeeeeeeee": ("answered", "2026-11-23T10:00:00Z", None),
            "ffffffffffff": ("answered", "garbage", None)}))
        self.assertEqual(n, 0)
        self.assertEqual(self.state("s5", "polar"), (None, None))
        self.assertEqual(self.state("s6", "polar"), (None, None))

    def test_last_wait_on_an_old_answer_is_met_so_the_session_wakes(self):
        self.wait("s2", "polar", "bbbbbbbbbbbb")
        n = self.bus.due(self.c, followups="", polar_fn=self.cards({"bbbbbbbbbbbb": ("answered", "2026-11-23T09:00:00Z", None)}))
        self.assertEqual(n, 1)
        self.assertIsNotNone(self.state("s2", "polar")[0])

    def test_open_card_or_answer_after_the_park_is_left_alone(self):
        self.wait("s3", "polar", "cccccccccccc")
        self.wait("s4", "polar", "dddddddddddd")
        self.wait("s5", "polar", "eeeeeeeeeeee")
        table = {"cccccccccccc": ("shown", None, None), "dddddddddddd": ("answered", "2026-11-23T11:00:00Z", None)}
        self.assertEqual(self.bus.due(self.c, followups="", polar_fn=self.cards(table)), 0)  # eeee: status unknown
        for sid in ("s3", "s4", "s5"):
            self.assertEqual(self.state(sid, "polar"), (None, None))

    def test_park_adds_no_wait_for_a_revise_card(self):
        rows = [{"id": "aaaaaaaaaaaa", "status": "revise", "requester": "s6 t"},
                {"id": "bbbbbbbbbbbb", "status": "shown", "requester": "s6 t"},
                {"id": "cccccccccccc", "status": "pending", "requester": "other t"}]
        out = mock.Mock(returncode=0, stdout="\n".join(json.dumps(r) for r in rows), stderr="")
        with mock.patch.object(self.bus.subprocess, "run", return_value=out):
            self.assertEqual(self.bus.polar_open_ids("s6"), ["bbbbbbbbbbbb"])


if __name__ == "__main__":
    unittest.main()


class LongWaitCard(StalePolarWaits):
    """A park that waits more than a day only for a time asks the owner (owner, 2026-11-24)."""

    def test_only_a_long_time_park_asks(self):
        t = "2026-11-24T12:00:00Z"
        f = self.bus.long_time_park
        self.assertEqual(f([("time", "2026-11-30T23:00:00Z")], t), "2026-11-30T23:00:00Z")
        self.assertEqual(f([("time", "2026-11-30T23:00:00Z"), ("time", "2026-11-26T00:00:00Z")], t),
                         "2026-11-26T00:00:00Z")
        self.assertIsNone(f([("time", "2026-11-24T20:00:00Z")], t))  # under a day
        self.assertIsNone(f([("time", "2026-11-30T23:00:00Z"), ("person", "ana")], t))
        self.assertIsNone(f([("time", "2026-11-30T23:00:00Z"), ("prod", "repo#1")], t))
        self.assertIsNone(f([], t))

    def test_answer_now_wakes_wait_keeps_parked(self):
        self.wait("a", "time", "2099-01-01T00:00:00Z")
        self.wait("a", "task", "longwait:aaaaaaaaaaaa")
        self.wait("b", "time", "2099-01-01T00:00:00Z")
        self.wait("b", "task", "longwait:bbbbbbbbbbbb")
        self.wait("d", "task", "longwait:dddddddddddd")
        table = {"aaaaaaaaaaaa": ("chosen", "2026-11-24T13:00:00Z", "ahora"),
                 "bbbbbbbbbbbb": ("chosen", "2026-11-24T13:00:00Z", "esperar"),
                 "dddddddddddd": ("shown", None, None)}
        n = self.bus.due(self.c, followups="", polar_fn=self.cards(table), discard_fn=lambda pid: None)
        self.assertEqual(n, 1)
        self.assertIsNotNone(self.state("a", "task")[0])
        met, cancelled = self.state("b", "task")
        self.assertIsNone(met)
        self.assertIsNotNone(cancelled)
        self.assertEqual(self.state("b", "time"), (None, None))
        self.assertEqual(self.state("d", "task"), (None, None))

    def real_polar(self, rc, out):
        """No polar_fn: the module's own polar_card_status reads `polar status` over ssh (a fake here)."""
        calls = []
        self.bus.ssh = lambda cmd, timeout=40: calls.append(cmd) or (rc, out)
        return calls

    def test_polar_card_status_is_defined_once(self):
        import ast
        tree = ast.parse(open(PATH).read())
        names = [n.name for n in tree.body if isinstance(n, ast.FunctionDef)]
        self.assertEqual(names.count("polar_card_status"), 1)
        self.assertEqual(names.count("polar_card_choice"), 1)

    def test_ahora_meets_the_long_wait_with_the_real_status_reader(self):
        self.wait("a", "time", "2099-01-01T00:00:00Z")
        self.wait("a", "task", "longwait:aaaaaaaaaaaa")
        self.real_polar(0, json.dumps({"status": "chosen", "decided_at": "2026-11-24T13:00:00Z",
                                       "chosen_option": "ahora"}))
        self.assertEqual(self.bus.due(self.c, followups="", discard_fn=lambda pid: None), 1)
        self.assertIsNotNone(self.state("a", "task")[0])
        self.assertEqual(self.state("a", "time"), (None, None))

    def test_polar_failure_changes_nothing_and_is_not_cached(self):
        self.wait("a", "time", "2099-01-01T00:00:00Z")
        self.wait("a", "task", "longwait:aaaaaaaaaaaa")
        self.wait("s", "polar", "bbbbbbbbbbbb")
        for rc, out in ((255, ""), (0, "not json"), (0, json.dumps({"error": "down"})), (0, "[1, 2]")):
            calls = self.real_polar(rc, out)
            self.assertEqual(self.bus.due(self.c, followups="", discard_fn=lambda pid: None), 0, out)
            self.assertEqual(self.state("a", "task"), (None, None), out)
            self.assertEqual(self.state("s", "polar"), (None, None), out)
            self.assertEqual(self.state("a", "time"), (None, None), out)
            self.assertEqual(len(calls), 2, out)  # asked again each time: a failure is not cached
        for bad in (None, ("chosen", None), (None, None, None), "chosen"):
            self.assertEqual(self.bus.due(self.c, followups="", polar_fn=lambda pid: bad,
                                          discard_fn=lambda pid: None), 0, bad)
            self.assertEqual(self.state("a", "task"), (None, None), bad)

    def test_card_still_sending_keeps_the_wait(self):
        self.wait("a", "time", "2099-01-01T00:00:00Z")
        self.wait("a", "task", "longwait:aaaaaaaaaaaa")
        self.wait("s", "polar", "bbbbbbbbbbbb")
        table = {"aaaaaaaaaaaa": ("sending", None, None), "bbbbbbbbbbbb": ("sending", "2026-11-23T09:00:00Z", None)}
        self.assertEqual(self.bus.due(self.c, followups="", polar_fn=self.cards(table), discard_fn=lambda pid: None), 0)
        self.assertEqual(self.state("a", "task"), (None, None))  # not cancelled while Polar still sends the card
        self.assertEqual(self.state("s", "polar"), (None, None))
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='wait-cancel'").fetchone()[0], 0)

    def test_open_card_of_an_ended_park_is_withdrawn(self):
        from datetime import datetime, timezone
        with self.c:
            self.c.execute("INSERT INTO waits(session_id, kind, key, about, created_at, cancelled_at) VALUES(?,?,?,?,?,?)",
                           ("e", "task", "longwait:eeeeeeeeeeee", "x", "2026-11-23T10:00:00Z",
                            datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")))
        gone = []
        self.bus.due(self.c, followups="", polar_fn=self.cards({"eeeeeeeeeeee": ("pending", None, None)}),
                     discard_fn=gone.append)
        self.assertEqual(gone, ["eeeeeeeeeeee"])

    def test_card_text(self):
        calls = []

        def run(argv, **kw):
            calls.append((argv, kw.get("input")))
            return mock.Mock(returncode=0, stdout='{"id": "abcdefabcdef"}\n', stderr="")
        with mock.patch.object(self.bus.subprocess, "run", side_effect=run):
            pid = self.bus.long_wait_card("medición de 7 días", "2026-11-30T23:00:00Z")
        self.assertEqual(pid, "abcdefabcdef")
        argv, body = calls[0]
        self.assertIn("agent-bus-longwait", argv)
        self.assertIn("esperar:Que espere", argv)
        self.assertIn("ahora:Que avance ya", argv)
        self.assertIn("30 nov, 17:00", argv[argv.index("--title") + 1])
