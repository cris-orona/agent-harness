"""agent-bus: scheduled follow-ups (followup add/list/cancel/set-card and delivery in `due`)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolate  # noqa: F401,E402
import contextlib, importlib.machinery, importlib.util, io, json, os, tempfile, unittest
from datetime import timedelta
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(ROOT, "bin/agent-bus")
T0 = "2026-11-25T18:00:00Z"  # Wednesday 12:00 in the test time zone (UTC-6)


def load():
    loader = importlib.machinery.SourceFileLoader("agent_bus_followups", PATH)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class Followups(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        env = {"AGENT_BUS_DB": os.path.join(self.tmp.name, "bus.db"), "AGENT_BUS_ROLE": "local",
               "AGENT_BUS_STATE_DIR": self.tmp.name, "AGENT_BUS_TZ": "America/Mexico_City", "HOME": self.tmp.name}
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        for k in ("CLAUDE_SESSION_ID", "POLAR_SESSION_ID"):
            os.environ.pop(k, None)
        self.bus = load()
        self.bus.state_dir = lambda: self.tmp.name
        self.at(T0)
        self.c = self.bus.connect()
        for sid, prev in (("s1", None), ("s2", "s1"), ("s3", None), ("s4", None)):
            self.session(sid, prev)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def at(self, iso):
        b = self.bus
        b.now = lambda: iso
        b.ago = lambda days: b.utc_iso(b.utc_dt(iso) - timedelta(days=days))

    def session(self, sid, prev=None, started="2026-11-25T10:00:00Z"):
        with self.c:
            self.c.execute("INSERT INTO sessions(session_id, title, started_at, last_seen) VALUES(?,?,?,?)",
                           (sid, "Sesión " + sid, started, started))
            if prev:
                self.c.execute("UPDATE sessions SET handoff_from=? WHERE session_id=?", (prev, sid))

    def add(self, sid, when, text="revisa", **kw):
        return self.bus.followup_add(self.c, sid, when, text, **kw)

    def deliveries(self):
        return [dict(r) for r in self.c.execute("SELECT * FROM deliveries ORDER BY id").fetchall()]

    # ---- parsing ---------------------------------------------------------------------------------------------------
    def test_when_forms_are_mexico_time(self):
        cases = {
            "mañana 9:00": "2026-11-26T15:00:00Z",
            "manana": "2026-11-26T15:00:00Z",
            "Mañana a las 18:30": "2026-11-27T00:30:00Z",
            "+3d 9:00": "2026-11-28T15:00:00Z",
            "lunes 9:00": "2026-11-30T15:00:00Z",
            "el lunes": "2026-11-30T15:00:00Z",
            "miércoles": "2026-12-02T15:00:00Z",
            "30-nov 10:00": "2026-11-30T16:00:00Z",
            "30 de noviembre a las 10:00": "2026-11-30T16:00:00Z",
            "30-nov-2026 10:00": "2026-11-30T16:00:00Z",
            "2026-11-30 10:00": "2026-11-30T16:00:00Z",
            "2026-11-30": "2026-11-30T15:00:00Z",
            "time:2026-11-30T16:00:00Z": "2026-11-30T16:00:00Z",
            "time:30-nov 10:00": "2026-11-30T16:00:00Z",
            "+2h": "2026-11-25T20:00:00Z",
            "+90m": "2026-11-25T19:30:00Z",
            "hoy 18:00": "2026-11-26T00:00:00Z",
            "5-ene": "2027-01-05T15:00:00Z",
        }
        for spec, key in cases.items():
            with self.subTest(spec=spec):
                self.assertEqual(self.bus.parse_when(spec), ("time", key))
        self.assertEqual(self.bus.parse_when("prod:nexus-portal#870"), ("prod", "nexus-portal#870"))
        self.assertEqual(self.bus.parse_when("ci:repo-x#12"), ("ci", "repo-x#12"))

    def test_bad_when_is_one_spanish_sentence(self):
        for spec, word in (("24-nov 10:00", "ya pasó"), ("hoy 8:00", "ya pasó"), ("xyz", "No entiendo"),
                           ("+90d", "Máximo 60"), ("", "Falta"), ("mañana 25:00", "hora"),
                           ("31-feb", "No entiendo"), ("prod:nexus-portal", "prod:<repo>#<número>")):
            with self.subTest(spec=spec):
                with self.assertRaises(self.bus.FollowupError) as e:
                    self.bus.parse_when(spec)
                self.assertIn(word, str(e.exception))

    def test_words(self):
        self.assertEqual(self.bus.followup_words("time", "2026-11-30T16:00:00Z"), ("30-nov 10:00", "el 30-nov 10:00"))
        self.assertEqual(self.bus.followup_words("prod", "nexus-portal#870"),
                         ("nexus-portal#870 en producción", "cuando nexus-portal#870 salga a producción"))
        self.assertEqual(self.bus.followup_words("ci", "repo#12"), ("CI de repo#12", "cuando termine el CI de repo#12"))

    # ---- add, cancel, list -----------------------------------------------------------------------------------------
    def test_add_returns_the_contract_fields(self):
        r = self.add("s3", "30-nov 10:00", "Mide Polar", card="c785c3c38f3f", title="Informe")
        self.assertEqual({k: r[k] for k in ("session", "kind", "key", "label", "phrase", "by", "text", "card",
                                            "title", "duplicate")},
                         {"session": "s3", "kind": "time", "key": "2026-11-30T16:00:00Z", "label": "30-nov 10:00",
                          "phrase": "el 30-nov 10:00", "by": "session", "text": "Mide Polar", "card": "c785c3c38f3f",
                          "title": "Informe", "duplicate": False})
        self.assertIsInstance(r["id"], int)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM events WHERE type='followup-add'").fetchone()[0], 1)

    def test_dry_run_stores_nothing(self):
        r = self.add("s3", "+2h", dry=True)
        self.assertNotIn("id", r)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM followups").fetchone()[0], 0)

    def test_duplicate_returns_the_old_row(self):
        a = self.add("s3", "mañana", card="aaaaaaaaaaaa")
        b = self.add("s3", "manana 9:00", card="aaaaaaaaaaaa")
        self.assertTrue(b["duplicate"])
        self.assertEqual(a["id"], b["id"])
        c = self.add("s3", "mañana", card="bbbbbbbbbbbb")
        self.assertFalse(c["duplicate"])

    def test_three_open_per_handoff_chain(self):
        self.add("s1", "+1h")
        self.add("s1", "+2h")
        self.add("s2", "+3h")  # s2 continues s1: one session
        with self.assertRaises(self.bus.FollowupError) as e:
            self.add("s2", "+4h")
        self.assertIn("máximo 3", str(e.exception))
        with self.assertRaises(self.bus.FollowupError):
            self.add("s1", "+4h", dry=True)
        self.add("s3", "+4h")  # another session has its own 3

    def test_refusals(self):
        with self.assertRaises(self.bus.FollowupError) as e:
            self.add("nope", "+1h")
        self.assertIn("No conozco", str(e.exception))
        with self.assertRaises(self.bus.FollowupError) as e:
            self.add("s3", "+1h", text="")
        self.assertIn("Falta qué revisar", str(e.exception))
        r = self.add("s3", "+1h", text="", by="owner", card="cccccccccccc")
        self.assertEqual(r["by"], "owner")
        with self.assertRaises(self.bus.FollowupError):
            self.add("s3", "+1h", text="x" * 501)

    def test_cancel_states(self):
        a = self.add("s3", "+1h")
        self.assertEqual(self.bus.followup_cancel(self.c, a["id"]), {"id": a["id"], "cancelled": True, "state": "cancelled"})
        self.assertEqual(self.bus.followup_cancel(self.c, a["id"]), {"id": a["id"], "cancelled": True, "state": "cancelled"})
        b = self.add("s3", "+1h")
        self.at("2026-11-25T19:30:00Z")
        self.bus.due(self.c, followups="")
        self.assertEqual(self.bus.followup_cancel(self.c, b["id"]), {"id": b["id"], "cancelled": False, "state": "delivered"})
        with self.assertRaises(self.bus.FollowupError):
            self.bus.followup_cancel(self.c, 999)

    def test_list_open_by_default_and_all(self):
        a = self.add("s1", "+1h", card="aaaaaaaaaaaa")
        b = self.add("s3", "+2h")
        self.bus.followup_cancel(self.c, b["id"])
        rows = self.bus.followup_list(self.c)
        self.assertEqual([r["id"] for r in rows], [a["id"]])
        self.assertEqual(set(rows[0]), set(self.bus.FOLLOWUP_OUT))
        self.assertEqual(rows[0]["session_title"], "Sesión s1")
        self.assertEqual(rows[0]["state"], "open")
        self.assertEqual([r["id"] for r in self.bus.followup_list(self.c, all_=True)], [b["id"], a["id"]])
        self.assertEqual([r["id"] for r in self.bus.followup_list(self.c, session="s2")], [a["id"]])
        self.assertEqual([r["id"] for r in self.bus.followup_list(self.c, card="aaaaaaaaaaaa")], [a["id"]])
        self.assertEqual(self.bus.followup_list(self.c, card="zzzzzzzzzzzz"), [])

    # ---- delivery --------------------------------------------------------------------------------------------------
    def test_time_followup_goes_to_the_newest_session_once(self):
        a = self.add("s1", "+1h", "Mide Polar contra la línea base", card="c785c3c38f3f", title="Informe X")
        self.assertEqual(self.bus.due(self.c, followups=""), 0)
        self.at("2026-11-25T19:00:00Z")
        self.assertEqual(self.bus.due(self.c, followups=""), 1)
        self.assertEqual(self.bus.due(self.c, followups=""), 0)
        d = self.deliveries()
        self.assertEqual(len(d), 1)
        self.assertEqual((d[0]["session_id"], d[0]["ref"], d[0]["source"]), ("s2", f"followup:{a['id']}", "followup"))
        self.assertIn("Mide Polar contra la línea base", d[0]["text"])
        self.assertIn("card c785c3c38f3f «Informe X»", d[0]["text"])
        self.assertIn("polar report", d[0]["text"])
        self.assertIn("Do not create an initiative", d[0]["text"])
        row = self.bus.followup_list(self.c, all_=True)[0]
        self.assertEqual((row["state"], row["delivered_to"]), ("delivered", "s2"))

    def test_owner_followup_text(self):
        self.add("s3", "+1h", "", by="owner", card="dddddddddddd", title="Pendientes de Finanzas")
        self.at("2026-11-25T19:00:00Z")
        self.bus.due(self.c, followups="")
        text = self.deliveries()[0]["text"]
        self.assertTrue(text.startswith("Polar (revisión programada #"))
        self.assertIn("the owner asked", text)
        self.assertIn("«Pendientes de Finanzas»", text)

    def test_a_prod_followup_is_met_by_the_desk_comment(self):
        p = self.add("s3", "prod:repo-a#2092")
        self.assertEqual(self.bus.due(self.c, followups="", prod_fn=lambda r, n: False, prod_ttl=0), 0)
        self.assertEqual(self.bus.due(self.c, followups="", prod_fn=lambda r, n: r == "repo-a", prod_ttl=0), 1)
        self.assertEqual([d["ref"] for d in self.deliveries()], [f"followup:{p['id']}"])

    def test_prod_and_ci_followups(self):
        p = self.add("s3", "prod:nexus-portal#870")
        q = self.add("s4", "ci:repo-x#12")
        calls = []

        def ci(repo, num):
            calls.append((repo, num))
            return "pending"
        self.assertEqual(self.bus.due(self.c, followups='{"repo": "nexus-portal", "pr": 869}\n', ci_fn=ci), 0)
        self.assertEqual(calls, [("repo-x", "12")])
        n = self.bus.due(self.c, followups='{"repo": "nexus-portal", "pr": 870}\n', ci_fn=lambda r, n: "done", ci_ttl=0)
        self.assertEqual(n, 2)
        refs = {d["ref"]: d["session_id"] for d in self.deliveries()}
        self.assertEqual(refs, {f"followup:{p['id']}": "s3", f"followup:{q['id']}": "s4"})

    def test_daily_cap_moves_the_rest_to_next_day_from_8(self):
        cap = self.bus.FOLLOWUP_DAY_CAP
        for i in range(cap + 2):
            sid = f"s{10 + i}"
            self.session(sid)
            self.add(sid, f"+{60 + i}m", f"tarea {sid}")
        self.at("2026-11-25T20:00:00Z")
        self.assertEqual(self.bus.due(self.c, followups=""), cap)
        states = [r["state"] for r in self.bus.followup_list(self.c, all_=True)]
        self.assertEqual(sorted(states), ["delivered"] * cap + ["met"] * 2)
        self.at("2026-11-26T05:00:00Z")  # 23:00 local: still the same day, cap reached
        self.assertEqual(self.bus.due(self.c, followups=""), 0)
        self.at("2026-11-26T13:00:00Z")  # 07:00 local next day: held ones wait for 08:00
        self.assertEqual(self.bus.due(self.c, followups=""), 0)
        self.at("2026-11-26T14:00:00Z")  # 08:00 local
        self.assertEqual(self.bus.due(self.c, followups=""), 2)
        held = self.deliveries()[-1]["text"]
        self.assertIn(f"daily cap of {cap}", held)
        self.assertIn("It was due on 25-nov 14:00", held)

    def test_unmet_prod_followup_expires_after_30_days(self):
        p = self.add("s3", "prod:nexus-portal#870")
        t = self.add("s4", "+59d")
        self.at("2026-12-26T18:00:00Z")
        self.assertEqual(self.bus.due(self.c, followups=""), 0)
        st = {r["id"]: r["state"] for r in self.bus.followup_list(self.c, all_=True)}
        self.assertEqual(st, {p["id"]: "expired", t["id"]: "open"})
        self.assertEqual(self.bus.followup_cancel(self.c, p["id"])["state"], "expired")

    # ---- CLI -------------------------------------------------------------------------------------------------------
    def run_cli(self, *argv):
        out = io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out):
            try:
                self.bus.cli(list(argv))
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()

    def test_cli_add_list_cancel_set_card(self):
        code, out = self.run_cli("followup", "add", "--when", "30-nov 10:00", "--text", "Mide Polar", "--session", "s3",
                                 "--title", "Informe Y")
        self.assertEqual(code, 0)
        r = json.loads(out)
        self.assertEqual((r["label"], r["by"], r["card"]), ("30-nov 10:00", "session", None))
        code, out = self.run_cli("followup", "set-card", str(r["id"]), "eeeeeeeeeeee")
        self.assertEqual(json.loads(out), {"id": r["id"], "card": "eeeeeeeeeeee"})
        code, out = self.run_cli("followup", "list", "--json", "--card", "eeeeeeeeeeee")
        self.assertEqual([x["id"] for x in json.loads(out)], [r["id"]])
        code, out = self.run_cli("followup", "cancel", str(r["id"]), "--by", "owner")
        self.assertEqual(json.loads(out), {"id": r["id"], "cancelled": True, "state": "cancelled"})
        code, out = self.run_cli("followup", "add", "--when", "ayer", "--text", "x", "--session", "s3")
        self.assertEqual(code, 2)
        self.assertIn("error", json.loads(out))
        code, out = self.run_cli("followup", "add", "--when", "+1h", "--text", "x")
        self.assertEqual((code, json.loads(out)), (2, {"error": "Falta la sesión."}))


if __name__ == "__main__":
    unittest.main()
