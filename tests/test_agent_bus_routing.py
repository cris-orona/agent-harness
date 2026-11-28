"""agent-bus routing (2026-11-27): session profile, same-person memory, «no es mío» per thread, one owner."""
import contextlib, importlib.machinery, importlib.util, io, json, os, tempfile, unittest
from datetime import timedelta
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(ROOT, "bin/agent-bus")
T0 = "2026-11-27T18:00:00Z"
CH, DM = "C0123ABC", "D0999XYZ"


def load():
    loader = importlib.machinery.SourceFileLoader("agent_bus_routing", PATH)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class Routing(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        env = {"AGENT_BUS_DB": os.path.join(self.tmp.name, "bus.db"), "AGENT_BUS_ROLE": "local",
               "AGENT_BUS_STATE_DIR": self.tmp.name, "HOME": self.tmp.name}
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        for k in ("CLAUDE_SESSION_ID", "POLAR_SESSION_ID"):
            os.environ.pop(k, None)
        self.bus = load()
        self.bus.state_dir = lambda: self.tmp.name
        self.at(T0)
        self.c = self.bus.connect()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def at(self, iso):
        b = self.bus
        b.now = lambda: iso
        b.ago = lambda days: b.utc_iso(b.utc_dt(iso) - timedelta(days=days))

    def session(self, sid, title="", cwd="", ended=None, parked=None, repo="", branch=""):
        with self.c:
            self.c.execute("INSERT INTO sessions(session_id, title, cwd, repo, branch, started_at, last_seen, ended_at, "
                           "parked_at) VALUES(?,?,?,?,?,?,?,?,?)", (sid, title, cwd, repo, branch, T0, T0, ended, parked))

    def cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            try:
                self.bus.cli(list(argv))
            except SystemExit as e:
                if e.code:
                    out.write(f"[exit {e.code}]")
        return out.getvalue()

    def ids(self, r):
        return [x["session_id"] for x in r["candidates"]]

    # 1. profile -------------------------------------------------------------------------------------------------
    def test_sessions_json_has_initiative_area_card_and_waits(self):
        self.session("s1", "Tarifas Acme", "/Users/x/work/app-db", repo="app-db", branch="feat/tariffs")
        self.bus.initiative_set(self.c, "tarifas-q4", title="Tarifas Q4 flotas", sid="s1")  # new: needs --title
        self.bus.initiative_set(self.c, "tarifas-q4", "s1", join=True)
        self.bus.remember_card(self.c, "s1", {"id": "abc", "title": "Aprobar tarifa Acme", "created_at": T0})
        with self.c:
            self.c.execute("INSERT INTO waits(session_id, kind, key, about, created_at) VALUES('s1','person','ana','tarifa',?)", (T0,))
        rows = [json.loads(l) for l in self.cli("sessions", "--json").splitlines()]
        d = rows[0]
        self.assertEqual(d["initiative"][0]["slug"], "tarifas-q4")
        self.assertEqual(d["area"], {"repo": "app-db", "branch": "feat/tariffs", "dir": "app-db"})
        self.assertEqual(d["last_card"], "Aprobar tarifa Acme")
        self.assertEqual(d["waits"][0]["key"], "ana")

    def test_remember_card_keeps_the_newest_title(self):
        self.session("s1")
        self.bus.remember_card(self.c, "s1", {"id": "b", "title": "Nuevo", "created_at": "2026-11-27T10:00:00Z"})
        self.bus.remember_card(self.c, "s1", {"id": "a", "title": "Viejo", "created_at": "2026-11-26T10:00:00Z"})
        self.assertEqual(self.c.execute("SELECT title FROM session_cards").fetchone()[0], "Nuevo")

    def test_profile_words_feed_the_match(self):
        self.session("s1", "uno", "/Users/x/work/a")
        self.session("s2", "dos", "/Users/x/work/b")
        self.bus.remember_card(self.c, "s2", {"id": "c", "title": "Conciliación facturas Globex", "created_at": T0})
        r = self.bus.route(self.c, CH, "1.1", text="Ya subimos las facturas de Globex?")
        self.assertEqual(r["decision"], "profile")
        self.assertEqual(r["owner"], "s2")
        self.assertIn("globex", r["candidates"][0]["why"])

    def test_two_close_profiles_are_a_tie_with_no_owner(self):
        for sid in ("s1", "s2"):
            self.session(sid)
            self.bus.remember_card(self.c, sid, {"id": sid, "title": "Tarifa Acme", "created_at": T0})
        r = self.bus.route(self.c, CH, "1.1", text="tarifa acme")
        self.assertEqual((r["decision"], r["owner"]), ("tie", None))
        self.assertEqual(len(r["candidates"]), 2)

    def test_router_and_release_desk_are_never_candidates(self):
        self.session("r1", "slack-router")
        self.session("d1", "x", "/Users/x/release-desk")
        self.bus.remember_card(self.c, "r1", {"id": "r", "title": "tarifa acme", "created_at": T0})
        self.bus.remember_card(self.c, "d1", {"id": "d", "title": "tarifa acme", "created_at": T0})
        self.assertEqual(self.bus.route(self.c, CH, "1.1", text="tarifa acme")["candidates"], [])

    # 2. same person, same chat; «no es mío» ----------------------------------------------------------------------
    def deliver_mem(self, sid, ts, sender="U1", thread=None, channel=DM):
        self.bus.route_remember(self.c, sid, f"slack:{channel}:{ts}", sender, thread)

    def test_same_person_same_chat_goes_to_the_previous_session(self):
        self.session("s1")
        self.session("s2")
        self.deliver_mem("s1", "100.1")
        r = self.bus.route(self.c, DM, "100.9", sender="U1")
        self.assertEqual((r["decision"], r["owner"]), ("sticky", "s1"))
        self.assertEqual(self.bus.route(self.c, DM, "100.9", sender="U2")["decision"], "none")
        self.assertEqual(self.bus.route(self.c, CH, "100.9", sender="U1")["decision"], "none")

    def test_sticky_expires_after_24_hours(self):
        self.session("s1")
        self.deliver_mem("s1", "100.1")
        self.at("2026-11-28T18:01:00Z")
        self.assertEqual(self.bus.route(self.c, DM, "100.9", sender="U1")["decision"], "none")

    def test_thread_claim_beats_sticky_and_sticky_beats_profile(self):
        for sid in ("s1", "s2", "s3"):
            self.session(sid)
        with self.c:
            self.bus.claim(self.c, "thread", f"{DM}:50.0", "s3")
        self.deliver_mem("s1", "100.1")
        self.bus.remember_card(self.c, "s2", {"id": "x", "title": "tarifa acme", "created_at": T0})
        r = self.bus.route(self.c, DM, "100.9", thread="50.0", sender="U1", text="tarifa acme")
        self.assertEqual(self.ids(r)[:3], ["s3", "s1", "s2"])
        self.assertEqual(r["decision"], "exact")

    def test_deliver_cli_remembers_sender(self):
        self.session("s1", "t", ended=T0)
        with mock.patch.object(self.bus, "deliver", return_value="delivered to s1 in w1:p1"):
            self.cli("deliver", "s1", "--text", "hola", "--ref", f"slack:{DM}:200.5", "--sender", "U7", "--thread", "200.0")
        row = self.c.execute("SELECT channel, sender, thread, session_id FROM route_memory").fetchone()
        self.assertEqual(tuple(row), (DM, "U7", "200.0", "s1"))
        with mock.patch.object(self.bus, "deliver", return_value="not delivered: closed"):
            self.cli("deliver", "s1", "--text", "hola", "--ref", f"slack:{DM}:200.6", "--sender", "U7", "--if-live")
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM route_memory").fetchone()[0], 1)

    def test_notmine_blocks_the_session_for_that_thread_only(self):
        self.session("s1")
        self.session("s2")
        self.deliver_mem("s1", "300.1", thread="300.1")
        self.deliver_mem("s2", "300.2", sender="U2", thread="300.2")
        with self.c:
            self.bus.claim(self.c, "pr", "app-db#1", "s1")
        self.cli("notmine", "pr", "app-db#1", "--session", "s1")
        r = self.bus.route(self.c, DM, "300.1", sender="U1")  # same sender, same chat: s1 said no
        self.assertEqual(r["decision"], "none")
        # another thread of another sender still routes to s2
        self.assertEqual(self.bus.route(self.c, DM, "400.0", sender="U2")["owner"], "s2")

    def test_notmine_with_a_thread_key_blocks_exact_owner(self):
        self.session("s1")
        with self.c:
            self.bus.claim(self.c, "thread", f"{CH}:77.0", "s1")
        self.cli("notmine", "thread", f"{CH}:77.0", "--session", "s1")
        r = self.bus.route(self.c, CH, "78.0", thread="77.0")
        self.assertEqual(r["candidates"], [])
        # a claim made again later (sync-polar) does not bring it back for this thread
        with self.c:
            self.bus.claim(self.c, "thread", f"{CH}:77.0", "s1")
        self.assertEqual(self.bus.route(self.c, CH, "79.0", thread="77.0")["candidates"], [])

    def test_notmine_flag_thread_blocks_named_thread(self):
        self.session("s1")
        self.cli("notmine", "topic", "x", "--session", "s1", "--thread", f"{DM}:900.0")
        self.assertTrue(self.bus.route_blocked(self.c, "s1", DM, "900.0"))
        self.assertFalse(self.bus.route_blocked(self.c, "s1", DM, "901.0"))

    # 3. closed sessions and one owner -----------------------------------------------------------------------------
    def test_closed_session_is_a_candidate_and_marked_closed(self):
        self.session("s1", ended="2026-11-27T12:00:00Z")
        self.deliver_mem("s1", "100.1")
        c = self.bus.route(self.c, DM, "100.2", sender="U1")["candidates"][0]
        self.assertEqual((c["session_id"], c["state"]), ("s1", "closed"))

    def test_closed_session_is_resumed_by_a_plain_deliver(self):
        self.session("s1", ended="2026-11-27T12:00:00Z")
        d = {"id": 1, "session_id": "s1", "host": "local", "text": "hola", "ref": "slack:D1:1.1", "wait": None,
             "live_only": 0, "created_at": T0, "outcome": None, "place": None, "source": "router"}
        with mock.patch.object(self.bus, "meet", return_value=1) as meet, \
             mock.patch.object(self.bus, "can_wake", return_value=True), \
             mock.patch.object(self.bus, "wake", return_value=["resumed"]), \
             mock.patch.object(self.bus, "own_wait", side_effect=[None, {"woken_at": T0, "session_id": "s1", "cancelled_at": None}]):
            ok, msg = self.bus._delivery_try(self.c, d)
        self.assertTrue(ok)
        self.assertTrue(meet.called)
        self.assertTrue(msg.startswith("met "))

    def test_settle_names_one_primary_and_keeps_the_others_as_also(self):
        self.session("s1")
        self.session("s2", ended="2026-11-27T11:00:00Z")
        with self.c:
            self.bus.claim(self.c, "pr", "app-db#9", "s1", "primary")
        with self.c:
            self.bus.claim(self.c, "pr", "app-db#9", "s2", "also")
        r = json.loads(self.cli("settle", "pr", "app-db#9", "--session", "s2"))
        self.assertEqual((r["owner"], r["others"]), ("s2", ["s1"]))
        roles = {o["session_id"]: o["role"] for o in self.bus.owners(self.c, "pr", "app-db#9")}
        self.assertEqual(roles, {"s2": "primary", "s1": "also"})

    def test_settle_without_session_keeps_the_primary_and_fails_on_no_owner(self):
        self.session("s1")
        self.session("s2")
        with self.c:
            self.bus.claim(self.c, "pr", "n#1", "s1")
        with self.c:
            self.bus.claim(self.c, "pr", "n#1", "s2", "also")
        self.assertEqual(json.loads(self.cli("settle", "pr", "n#1"))["owner"], "s1")
        self.assertTrue(self.cli("settle", "pr", "n#2").endswith("[exit 3]"))


if __name__ == "__main__":
    unittest.main()
