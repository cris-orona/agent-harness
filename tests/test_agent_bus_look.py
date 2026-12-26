"""agent-bus look: the read-only view of one session and of the moment. No network, no ssh, no real home."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolate  # noqa: F401,E402
import contextlib, importlib.machinery, importlib.util, io, json, sqlite3, subprocess, tempfile, time, unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(ROOT, "bin/agent-bus")
NOW = "2026-12-23T18:00:00Z"
OLD = "aaaaaaaa-1111-4000-8000-000000000001"
NEW = "bbbbbbbb-2222-4000-8000-000000000002"
TWIN1 = "cccccccc-3333-4000-8000-000000000003"
TWIN2 = "cccccccc-4444-4000-8000-000000000004"
FAKE_TOKEN = "ghp_" + "x" * 30
# (text, the part that must not show). Built from pieces: no line of this file looks like a key.
SECRETS = [
    ("db postgres://" + "ana:clave-1@db.test/x", "clave-1"),
    ("https://" + "abcdef0123@git.test/r", "abcdef0123"),
    ("nxa_" + "k" * 20, "k" * 20),
    ("-----BEGIN RSA " + "PRIVATE KEY-----\nMIIabc\n-----END RSA " + "PRIVATE KEY----- fin", "MIIabc"),
    ("-----BEGIN " + "PRIVATE KEY-----\\nMIIcut", "MIIcut"),
    ("Authorization: Basic " + "dXNlcjpwYXNz", "dXNlcjpwYXNz"),
    ("authorization: bearer " + "abc123def456", "abc123def456"),
    ('{"a": {"password": "' + 'corta"}}', "corta"),
    ('{\\"token\\": \\"' + 'esc-aped\\"}', "esc-aped"),
    ("DB_PASSWORD=" + "hunter22", "hunter22"),
    ("stripe sk_" + "live_" + "a" * 24, "a" * 24),
    ("stripe sk_" + "test_" + "b" * 24, "b" * 24),
    ("stripe rk_" + "live_" + "c" * 24, "c" * 24),
    ("sb_" + "secret_" + "d" * 24, "d" * 24),
    ("dp." + "st.dev." + "e" * 40, "e" * 40),
    ("dp." + "pt." + "f" * 40, "f" * 40),
    ("glpat" + "-" + "g" * 20, "g" * 20),
    ("npm" + "_" + "h" * 36, "h" * 36),
    ("xoxe" + "-1-" + "i" * 20, "i" * 20),
    ("xoxe.xoxp" + "-1-" + "j" * 20, "j" * 20),
    ("xoxd" + "-" + "k%2F" * 6, "k%2F"),
    ("ya29" + "." + "l" * 30, "l" * 30),
    ("EA" + "AG" + "m" * 30, "m" * 30),
    ("https://hooks.slack.com" + "/services/T000/B000/" + "n" * 24, "n" * 24),
    ("SERVICE_ROLE_" + "KEY=falso-rol-uno", "falso-rol"),
    ("ENCRYPTION_" + "KEY=falso-cifrado", "falso-cifrado"),
    ("TOK" + "ENS=falso-lista", "falso-lista"),
    ("API_" + "KEYS: falso-varias", "falso-varias"),
    ("CLIENT_" + "SECRETS=falso-cliente", "falso-cliente"),
    ("auth_" + "key: falsoauth", "falsoauth"),
    ("pass" + "word: falsaclave", "falsaclave"),
    ("la contra" + "seña es falsa-frase", "falsa-frase"),
]


def load():
    loader = importlib.machinery.SourceFileLoader("agent_bus_look", PATH)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class Look(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.polar = os.path.join(self.tmp.name, "polar-data")
        env = {"AGENT_BUS_DB": os.path.join(self.tmp.name, "bus.db"), "AGENT_BUS_ROLE": "local",
               "HOME": self.tmp.name, "POLAR_DATA_DIR": self.polar, "AGENT_BUS_PROD_GH": "off"}
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        self.bus = load()
        self.bus.now = lambda: NOW
        self.bus.ago = lambda days: "2026-12-22T18:00:00Z"
        self.bus.ssh = lambda *a, **k: self.fail("ssh must not run")
        self.bus.look_ci = lambda repo, n: "pending"
        self.c = self.bus.connect()
        self.session(OLD, ended="2026-12-23T10:00:00Z")
        self.session(NEW, prev=OLD)
        self.session(TWIN1)
        self.session(TWIN2)

    def tearDown(self):
        self.c.close()
        self.env.stop()
        self.tmp.cleanup()

    def session(self, sid, prev=None, ended=None, host="local", title=None):
        with self.c:
            self.c.execute("INSERT INTO sessions(session_id, title, host, handoff_from, ended_at, started_at, last_seen) "
                           "VALUES(?,?,?,?,?,?,?)", (sid, title or "title " + sid[:4], host, prev, ended,
                                                     "2026-12-23T09:00:00Z", "2026-12-23T17:00:00Z"))

    def polar_db(self, rows):
        os.makedirs(self.polar, exist_ok=True)
        db = sqlite3.connect(os.path.join(self.polar, "polar.db"))
        db.execute("CREATE TABLE requests(id TEXT, kind TEXT, status TEXT, title TEXT, created_at TEXT, requester TEXT, "
                   "draft_text TEXT, options_json TEXT)")
        for r in rows:
            r = {"status": "done", "title": r["id"], "created_at": NOW, "draft_text": "", "options_json": None, **r}
            db.execute("INSERT INTO requests VALUES(:id,:kind,:status,:title,:created_at,:requester,:draft_text,"
                       ":options_json)", r)
        db.commit()
        db.close()

    def transcript(self, sid, entries):
        d = os.path.join(self.tmp.name, ".claude", "projects", "p")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, sid + ".jsonl"), "w") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")

    def look(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.bus.cli(["look", *args])
        return out.getvalue()

    def refused(self, *args):
        with self.assertRaises(SystemExit) as e:
            self.look(*args)
        return str(e.exception.code)

    def test_prefix_unique_ambiguous_unknown(self):
        self.assertEqual(json.loads(self.look("bbbbbbbb", "--json"))["session"]["id"], NEW)
        msg = self.refused("cccccccc")
        self.assertIn(TWIN1, msg)
        self.assertIn(TWIN2, msg)
        self.assertIn("no session", self.refused("dddddddd"))
        self.assertIn("8 characters", self.refused("bbbbbb"))

    def test_lineage_and_row(self):
        d = json.loads(self.look(NEW, "--json"))["session"]
        self.assertEqual(d["lineage"], [NEW, OLD])
        self.assertEqual((d["handoff_from"], d["host"], d["state"], d["age"]), (OLD, "laptop", "live", "1h"))

    def test_latest_report_and_open_cards(self):
        links = json.dumps({"PR": "https://example.test/1"})
        self.polar_db([
            {"id": "r1", "kind": "report", "requester": OLD, "created_at": "2026-12-23T11:00:00Z"},
            {"id": "r2", "kind": "report", "requester": NEW + " %12 pane", "created_at": "2026-12-23T12:00:00Z",
             "draft_text": "Resultado: listo " + FAKE_TOKEN, "options_json": links},
            {"id": "r3", "kind": "report", "requester": NEW, "status": "replaced", "created_at": "2026-12-23T13:00:00Z"},
            {"id": "o1", "kind": "decision", "requester": OLD + " task", "status": "revise"},
            {"id": "o2", "kind": "reply", "requester": NEW, "status": "pending"},
            {"id": "o3", "kind": "reply", "requester": NEW, "status": "approved"},
            {"id": "o4", "kind": "reply", "requester": TWIN1, "status": "pending"},
        ])
        cards = json.loads(self.look(NEW, "--json"))["cards"]
        self.assertEqual({c["id"] for c in cards["open"]}, {"o1", "o2"})
        self.assertEqual(cards["report"]["id"], "r2")
        self.assertIn("[hidden]", cards["report"]["body"])
        self.assertNotIn(FAKE_TOKEN, cards["report"]["body"])
        self.assertEqual(cards["report"]["links"], {"PR": "https://example.test/1"})
        self.assertIn("latest report r2", self.look(NEW))

    def test_transcript(self):
        def a(text, **kw):
            return {"type": "assistant", "timestamp": "T2", "message": {"content": [{"type": "text", "text": text}]}, **kw}
        self.transcript(NEW, [
            {"type": "user", "timestamp": "T1", "message": {"content": "haz esto <system-reminder>x</system-reminder>"}},
            a("Hecho con " + FAKE_TOKEN + " " + "z" * 100 + "\n¿Sigo?"),
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "tool out"}]}},
            a("sidechain text", isSidechain=True),
        ])
        m = json.loads(self.look(NEW, "--json", "--chars", "40"))["messages"]
        self.assertEqual(m["user"]["text"], "haz esto")
        self.assertTrue(m["assistant"]["text"].startswith("Hecho con [hidden]"))
        self.assertGreater(m["assistant"]["cut_chars"], 0)
        self.assertTrue(m["waiting"])
        self.assertNotIn(FAKE_TOKEN, self.look(NEW))

    def test_missing_sources_are_not_checked(self):
        with self.c:
            self.c.execute("INSERT INTO claims(kind, key, session_id, role, at) VALUES('pr','repo#1',?,'primary',?)",
                           (NEW, NOW))
        out = self.look(NEW)  # returns: no SystemExit, so exit 0
        self.assertIn("cards: not checked (no Polar database", out)
        self.assertIn("last message: not checked (no transcript", out)
        self.assertIn("repo#1 | ci: pending | production: not checked", out)

    def test_client_reads_the_server_and_degrades(self):
        os.environ.pop("POLAR_DATA_DIR")
        self.bus.bus_role = lambda: "client"
        self.bus.ssh = lambda *a, **k: (None, "", "timeout")
        cards, why = self.bus.look_cards([NEW])
        self.assertIsNone(cards)
        self.assertIn("did not answer", why)
        text, why = self.bus.look_messages(NEW, "server", 100)
        self.assertIsNone(text)
        self.assertIn("transcript is on server", why)
        self.bus.ssh = lambda *a, **k: (1, "", "usage")
        self.assertIn("no `look` yet", self.bus.look_cards([NEW])[1])

    def test_remote_halves(self):
        self.polar_db([{"id": "o1", "kind": "reply", "requester": NEW, "status": "shown"}])
        self.assertEqual(json.loads(self.look("--cards-only", NEW))["cards"]["open"][0]["id"], "o1")
        self.assertIsNone(json.loads(self.look("--transcript-only", NEW))["transcript"])

    def test_picture_and_max_chars(self):
        for i in range(60):
            self.session(f"eeeeeeee-0000-4000-8000-{i:012d}", title="a long session title " * 3)
        self.polar_db([{"id": "o1", "kind": "reply", "requester": NEW, "status": "pending"},
                       {"id": "r1", "kind": "report", "requester": NEW}])
        full = json.loads(self.look("--json", "--max-chars", "100000"))
        self.assertEqual((full["live"], full["ended"], full["open_by_kind"]), (63, 1, {"reply": 1}))
        self.assertEqual([r["id"] for r in full["reports"]], ["r1"])
        out = self.look("--max-chars", "1500")
        self.assertLessEqual(len(out.rstrip("\n")), 1500)
        self.assertIn("cut by --max-chars:", out)
        self.assertIn("sessions", out.split("cut by --max-chars:")[1])
        self.assertIn("r1 ", out)

    def priorities(self, text):
        path = os.path.join(self.tmp.name, ".local/share/agent-tasks/owner-priorities.md")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        at = self.bus.utc_dt("2026-12-23T16:00:00Z").timestamp()
        os.utime(path, (at, at))

    def test_priorities_begin_the_picture(self):
        head = "== the owner's priorities (~/.local/share/agent-tasks/owner-priorities.md"
        self.assertEqual(self.look().splitlines()[1:4], [head + ")", "none written yet", "== initiatives (bus initiatives and items)"])
        self.priorities("2026-12-23 Acme primero\n2026-12-22 Globex, clave " + FAKE_TOKEN + "\n")
        lines = self.look().splitlines()
        self.assertEqual(lines[1:3], [head + ", changed 2h ago)", "2026-12-23 Acme primero"])
        self.assertNotIn(FAKE_TOKEN, "\n".join(lines))
        d = json.loads(self.look("--json"))["priorities"]
        self.assertEqual(d["changed"], "2026-12-23T16:00:00Z")
        self.assertTrue(d["text"].startswith("2026-12-23 Acme primero\n2026-12-22 Globex"))

    def test_max_chars_never_cuts_the_priorities(self):
        for i in range(60):
            self.session(f"eeeeeeee-0000-4000-8000-{i:012d}", title="a long session title " * 3)
        self.priorities("p" * 3000)
        out = self.look("--max-chars", "3500")
        self.assertLessEqual(len(out.rstrip("\n")), 3500)
        self.assertIn("\n" + "p" * 2493 + " …[cut]\n", out)
        self.assertIn("cut by --max-chars:", out)

    def test_the_laptop_reads_the_priorities_of_the_server(self):
        self.priorities("Acme primero")
        answer, calls = self.look("--priorities-only"), []
        self.priorities("the file of the laptop")
        self.bus.bus_role = lambda: "client"
        self.bus.ssh = lambda cmd, **k: calls.append(cmd) or (0, answer, "")
        self.assertEqual(self.bus.look_priorities()[0]["text"], "Acme primero")
        self.assertIn("look --priorities-only --json", calls[0])
        for rc, words in ((None, "did not answer"), (1, "no `look` yet")):  # away, or an older agent-bus
            self.bus.ssh = lambda *a, **k: (rc, "", "")
            got, why = self.bus.look_priorities()
            self.assertIsNone(got)
            self.assertIn(words, why)

    def wait(self, sid, key, about="", met=None):
        with self.c:
            self.c.execute("INSERT INTO waits(session_id, kind, key, about, created_at, met_at) VALUES(?,'person',?,?,?,?)",
                           (sid, key, about, NOW, met))

    def test_picture_lists_only_cards_that_wait_for_the_owner(self):
        self.polar_db([{"id": "w1", "kind": "decision", "status": "shown", "requester": NEW},
                       {"id": "w2", "kind": "reply", "status": "pending", "requester": NEW},
                       {"id": "x1", "kind": "decision", "status": "revise", "requester": NEW},
                       {"id": "x2", "kind": "report", "status": "revise", "requester": NEW, "created_at": "2026-11-20"},
                       {"id": "n1", "kind": "report", "status": "noted", "requester": NEW, "created_at": "2026-11-20"},
                       {"id": "n2", "kind": "report", "status": "noted", "requester": NEW, "created_at": "2026-11-21"}])
        d = json.loads(self.look("--json"))
        self.assertEqual({x["id"] for x in d["open_cards"]}, {"w1", "w2"})
        self.assertEqual((d["reports_unread"], d["reports"]), (2, []))
        out = self.look()
        self.assertIn("\n2 reports not reviewed", out)
        self.assertNotIn("n1 ", out)

    def test_volume_is_fast_and_cuts_the_oldest(self):
        def at(i):
            return f"2026-12-{1 + i // 60:02d}T10:{i % 60:02d}:00Z"
        self.polar_db([{"id": f"card{i:04d}", "kind": "decision", "status": "shown", "requester": NEW, "created_at": at(i),
                        "title": "una tarjeta con un título largo " * 3} for i in range(1200)])
        with self.c:
            for i in range(1200):
                self.c.execute("INSERT INTO sessions(session_id, title, started_at, last_seen) VALUES(?,?,?,?)",
                               (f"{i:08x}-0000-4000-8000-000000000000", "sesión " * 9, NOW, "2026-12-23T%02d:%02d:00Z" % (
                                   i // 100, i % 60)))
                if i < 100:
                    self.c.execute("INSERT INTO initiatives(slug, title, state, created_at, updated_at) VALUES(?,?,?,?,?)",
                                   (f"ini-{i:03d}", "t", "active", at(i), at(i)))
        for args in ((), ("--json",)):
            start = time.monotonic()
            out = self.look(*args)
            self.assertLess(time.monotonic() - start, 2)
            self.assertLessEqual(len(out.rstrip("\n")), self.bus.LOOK_MAX_CHARS)
            self.assertIn("card1199", out)
            self.assertNotIn("card0000", out)
            self.assertIn("ini-099", out)
            self.assertNotIn("ini-000", out)
        d = json.loads(self.look("--json", "--max-chars", "10000000"))
        self.assertEqual((len(d["open_cards"]), d["open_by_kind"]), (self.bus.LOOK_ROWS_MAX, {"decision": 1200}))

    def test_waits_and_old_parked_sessions(self):
        old = "ffffffff-5555-4000-8000-000000000005"
        gone = "ffffffff-6666-4000-8000-000000000006"
        for sid in (old, gone):
            self.session(sid)
        with self.c:
            self.c.execute("UPDATE sessions SET parked_at='x', ended_at='x', last_seen='2026-12-01T00:00:00Z' WHERE "
                           "session_id IN (?,?)", (old, gone))
        self.wait(old, "sam", "la llave")
        self.wait(gone, "ana", met=NOW)
        self.wait(NEW, "lee")
        out = self.look()
        self.assertIn("waits on person:sam la llave", out)
        self.assertIn("waits on person:lee", out)
        self.assertNotIn(gone[:8] + " laptop parked 21d | - | title ffff\n", out)
        self.assertEqual(json.loads(self.look("--json"))["parked"], 1)
        self.assertIn("waits on: person:lee", self.look(NEW))
        for i in range(60):
            self.session(f"cccccccc-{i:04d}-4000-8000-000000000007")
        states = {x["state"] for x in json.loads(self.look("--json", "--max-chars", "2500"))["sessions"]}
        self.assertEqual(states, {"live", "parked"})  # a cut keeps both

    def test_no_rows_added(self):
        self.polar_db([{"id": "o1", "kind": "reply", "requester": NEW, "status": "shown"}])
        self.wait(NEW, "lee")

        def dump():
            names = [r[0] for r in self.c.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            return {n: [tuple(r) for r in self.c.execute(f"SELECT * FROM {n}")] for n in names}
        before = dump()
        for args in ((), ("--json",), (NEW,), (NEW, "--json"), ("--cards-only",), ("--transcript-only", NEW), ("--priorities-only",)):
            self.look(*args)
        self.assertEqual(dump(), before)

    def test_host_and_session_write_nothing(self):
        def rows():
            return [tuple(r) for r in self.c.execute("SELECT * FROM sessions ORDER BY session_id")]
        before = rows()
        for sid in (NEW, "dddddddd-7777-4000-8000-000000000007"):
            self.assertIn("no option", self.refused("--host", "server", "--session", sid))
        self.assertEqual(rows(), before)

    def test_scrub_patterns(self):
        for text, hidden in SECRETS:
            with self.subTest(text=text[:12]):
                self.assertNotIn(hidden, self.bus.look_scrub(text))
        for text in ("PR #12 https://github.com/a/b/pull/1", "a basic question about tokens", "Basic Authentication",
                     "el token: falta", "bearer of news"):
            self.assertEqual(self.bus.look_scrub(text), text)

    def test_ordinary_text_is_kept(self):
        for text in ("The key point is that each token has a password policy, see f45a27a.",
                     "La llave, el token y la contraseña son palabras; commit " + "f45a27a" * 5 + "abcde",
                     "session " + NEW + " holds the lane; max_tokens=200000", "npm_config_registry is set"):
            self.assertEqual(self.bus.look_scrub(text), text)
            self.assertEqual(self.bus.look_clean({"title": text}), {"title": text})

    def test_spaces_after_a_password_phrase_are_fast(self):
        for phrase in ("contraseña es", "password is"):
            text = phrase + " " * 5000
            start = time.monotonic()
            self.assertEqual(self.bus.look_clean(text), text)
            self.assertLess(time.monotonic() - start, 1)

    def test_long_strings_are_cut_before_the_patterns(self):
        for unit in ("eyJ", "BEGIN PRIVATE KEY ", "-----BEGIN " + "PRIVATE KEY-----x "):
            with self.subTest(unit=unit):
                start = time.monotonic()
                out = self.bus.look_clean({"t": unit * (50000 // len(unit)), "n": 50000})
                self.assertLess(time.monotonic() - start, 2)
                self.assertLess(len(out["t"]), self.bus.LOOK_SCRUB_CHARS + 100)
                self.assertTrue(out["t"].endswith(" …[cut]"))
                self.assertEqual(out["n"], 50000)
                self.assertEqual(self.bus.look_clean(out), out)
        self.transcript(NEW, [{"type": "assistant", "message": {"content": [{"type": "text", "text": "x " * 9000
                                                                             + "\n¿Sigo?"}]}}])
        self.assertTrue(self.bus.look_transcript(NEW, 40)["waiting"])

    def test_more_password_forms_are_hidden(self):
        word = "falsa" + "123"
        for text in ("pwd=" + word, "DB_PASS=" + word, "clave: " + word, "the password is " + word):
            with self.subTest(text=text):
                self.assertNotIn(word, self.bus.look_clean(text))
        for key in ("pwd", "DB_PASS", "clave"):
            self.assertEqual(self.bus.look_clean({key: word}), {key: "[hidden]"})

    def test_ordinary_names_are_kept_and_real_secrets_are_not(self):
        for text in ("sort_key=created_at_desc", "primary_key: user_id_1", "idempotency_key: order-2026-12",
                     "next_token: page2token99", "total_tokens=abcdefgh", "secrets: inherit", '"max_tokens": "200000"',
                     "OLDPWD=/tmp/x"):
            with self.subTest(text=text):
                self.assertEqual(self.bus.look_clean(text), text)
        data = {"sort_key": "created_at", "primary_key": "user_id_1", "idempotency_key": "order-1",
                "next_token": "page2", "total_tokens": 10, "max_tokens": 200000, "output_tokens": 5,
                "secrets": "inherit"}
        self.assertEqual(self.bus.look_clean(data), data)
        value = "falso" + "123"
        for name in ("api_" + "key=", "secret_" + "key: ", "access_" + "token=", "tok" + "en: ", "pass" + "word=",
                     "secr" + "ets: "):
            with self.subTest(name=name):
                self.assertNotIn(value, self.bus.look_clean(name + value))
        for name in ("next_token=", "max_tokens: ", "secrets: inherit "):
            with self.subTest(name=name):
                self.assertNotIn("x" * 30, self.bus.look_clean(name + FAKE_TOKEN))

    def test_one_session_cuts_long_titles(self):
        long = "t" * 30000
        with self.c:
            self.c.execute("UPDATE sessions SET title=? WHERE session_id=?", (long, NEW))
        self.polar_db([{"id": "r1", "kind": "report", "requester": NEW, "title": long},
                       {"id": "o1", "kind": "reply", "status": "shown", "requester": NEW, "title": long}])
        d = json.loads(self.look(NEW, "--json", "--max-chars", "1000000"))
        for title in (d["session"]["title"], d["cards"]["report"]["title"], d["cards"]["open"][0]["title"]):
            self.assertEqual(len(title), self.bus.LOOK_TITLE_CHARS)
        self.assertLessEqual(len(self.look(NEW).rstrip("\n")), self.bus.LOOK_MAX_CHARS)

    def test_every_value_under_a_secret_name_is_hidden(self):
        data = {"password": 12345678, "tokens": ["uno", "dos"], "auth_key": {"a": "tres"}, "SECRETS": 0, "pr": 7,
                "token": None}
        self.assertEqual(self.bus.look_clean(data), {"password": "[hidden]", "tokens": "[hidden]",
                                                     "auth_key": "[hidden]", "SECRETS": "[hidden]", "pr": 7,
                                                     "token": None})

    def test_one_session_keeps_max_chars(self):
        self.polar_db([{"id": "r1", "kind": "report", "requester": NEW, "draft_text": "informe " * 2000}]
                      + [{"id": f"o{i:02d}", "kind": "reply", "status": "shown", "requester": NEW} for i in range(30)])
        self.transcript(NEW, [{"type": "assistant", "message": {"content": [{"type": "text", "text": "dicho " * 900}]}}])
        with self.c:
            for i in range(80):
                self.c.execute("INSERT INTO claims(kind, key, session_id, role, at) VALUES('topic',?,?,'primary',?)",
                               (f"tema-{i:03d}", NEW, f"2026-12-23T10:{i % 60:02d}:{i // 60:02d}Z"))
        for extra in ((), ("--json",)):
            for cap in (None, 2000):
                out = self.look(NEW, *extra, *(("--max-chars", str(cap)) if cap else ()))
                self.assertLessEqual(len(out.rstrip("\n")), cap or self.bus.LOOK_MAX_CHARS)
                if extra:
                    self.assertTrue(json.loads(out)["cut"])
                else:
                    self.assertIn("\ncut by --max-chars: ", out)
        whole = self.look(NEW, "--max-chars", "1000000")
        self.assertNotIn("cut by --max-chars", whole)
        self.assertIn("tema-000", whole)

    def test_pr_reads_take_the_newest_claims(self):
        self.bus.prod_comment = lambda repo, n: False
        with self.c:
            for i in range(1, 11):
                self.c.execute("INSERT INTO claims(kind, key, session_id, role, at) VALUES('pr',?,?,'primary',?)",
                               (f"repo#{i}", NEW, f"2026-12-23T10:{i:02d}:00Z"))
        proof = json.loads(self.look(NEW, "--json", "--max-chars", "100000"))["proof"]
        read = {k for k, v in proof.items() if v["ci"] == "pending"}
        self.assertEqual(read, {f"repo#{i}" for i in range(3, 11)})

    def test_every_field_is_scrubbed(self):
        for n, (text, _) in enumerate(SECRETS):
            sid = f"99999999-{n:04d}-4000-8000-000000000009"
            self.session(sid, title=text)
            with self.c:
                self.c.execute("UPDATE sessions SET cwd=?, branch=?, repo=?, pane=? WHERE session_id=?",
                               (text, text, text, text, sid))
                self.c.execute("INSERT INTO session_cards(session_id, card, title, at) VALUES(?,?,?,?)", (sid, "c", text, NOW))
                self.c.execute("INSERT INTO initiative_items(slug, title, state, holder, wait_kind, waits_on) "
                               "VALUES('s',?,'open',?,'person',?)", (text, sid, text))
                self.c.execute("INSERT INTO claims(kind, key, session_id, role, at) VALUES('topic',?,?,'primary',?)",
                               (text, sid, NOW))
            self.wait(sid, "ana", text)
        rows = []
        for n, (text, _) in enumerate(SECRETS):
            who = f"99999999-{n:04d}-4000-8000-000000000009"
            rows += [{"id": f"o{n}", "kind": "reply", "status": "shown", "title": text, "requester": who},
                     {"id": f"r{n}", "kind": "report", "title": text, "requester": who, "draft_text": text,
                      "options_json": json.dumps({"x": text, "deep": {"token": "simple"}})}]
        self.polar_db(rows)
        for n, (text, hidden) in enumerate(SECRETS):
            sid = f"99999999-{n:04d}-4000-8000-000000000009"
            self.transcript(sid, [{"type": "user", "message": {"content": text}},
                                  {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}])
            for args in ((sid,), (sid, "--json"), ("--cards-only", sid), ("--transcript-only", sid),
                         ("--max-chars", "1000000"), ("--max-chars", "1000000", "--json")):
                with self.subTest(n=n, args=args[-1]):
                    out = self.look(*args)
                    self.assertNotIn(hidden, out)
                    self.assertNotIn("simple", out)
                    if "--json" in args:
                        json.loads(out)

    def test_a_secret_in_the_links_does_not_break_the_command(self):
        self.polar_db([{"id": "r1", "kind": "report", "requester": NEW,
                        "options_json": json.dumps({"token": "z" * 40, "PR": "https://example.test/1"})}])
        self.assertEqual(json.loads(self.look(NEW, "--json"))["cards"]["report"]["links"],
                         {"token": "[hidden]", "PR": "https://example.test/1"})
        self.assertNotIn("zzzz", self.look(NEW))

    def test_notice(self):
        for args in ((), (NEW,)):
            self.assertEqual(self.look(*args).splitlines()[0], self.bus.LOOK_NOTICE)
            self.assertEqual(json.loads(self.look(*args, "--json"))["notice"], self.bus.LOOK_NOTICE)

    def test_bad_answer_from_the_server_is_not_checked(self):
        os.environ.pop("POLAR_DATA_DIR")
        self.bus.bus_role = lambda: "client"
        for answer in ("{broken", "[]", ""):
            self.bus.ssh = lambda *a, **k: (0, answer, "")
            cards, why = self.bus.look_cards([])
            self.assertIsNone(cards)
            self.assertIn("failed", why)

    def test_locked_or_corrupt_polar_is_not_checked(self):
        self.polar_db([])
        path = os.path.join(self.polar, "polar.db")
        lock = sqlite3.connect(path, isolation_level=None)
        lock.execute("BEGIN EXCLUSIVE")
        real = sqlite3.connect
        with mock.patch.object(self.bus.sqlite3, "connect", lambda *a, **k: real(*a, **{**k, "timeout": 0.05})):
            self.assertIn("not checked: cards: database is locked", self.look())
        lock.execute("ROLLBACK")
        lock.close()
        with open(path, "wb") as f:
            f.write(b"not a database " * 100)
        self.assertIn("not checked: cards: ", self.look())
        self.assertIn("cards: not checked (", self.look(NEW))

    def test_failed_gh_is_not_checked(self):
        self.bus = load()  # the real look_ci
        want = [((1, "", "error connecting to api.github.com"), None), ((4, "", "gh auth login"), None),
                ((1, "test\tfail\t1m\turl\n", ""), "done"), ((0, "test\tpass\t1m\turl\n", ""), "done"),
                ((8, "test\tpending\t0\turl\n", ""), "pending")]
        for (rc, out, err), state in want:
            with mock.patch.object(self.bus.subprocess, "run",
                                   lambda *a, **k: subprocess.CompletedProcess(a, rc, out, err)):
                self.assertEqual(self.bus.look_ci("repo", "1"), state)
                if state is None:
                    self.assertEqual(self.bus.look_pr_states(["repo#1"])["repo#1"]["ci"], "not checked")

    def main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["agent-bus", *args]), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            self.bus.main()
        return out.getvalue(), err.getvalue()

    def test_unreadable_bus_is_soft(self):
        bad = os.path.join(self.tmp.name, "bad.db")
        with open(bad, "wb") as f:
            f.write(b"not a database " * 100)
        with mock.patch.dict(os.environ, {"AGENT_BUS_DB": bad}):
            for args in (("look",), ("look", NEW, "--json")):
                out, err = self.main(*args)
                self.assertEqual(json.loads(out), {"not_checked": ["bus: no answer"]})
                self.assertEqual(len(err.strip().splitlines()), 1)
                self.assertIn("cannot be read", err)
            with self.assertRaises(sqlite3.Error):  # the other commands behave as before
                self.main("waits")

    def test_offline_client_is_soft(self):
        def offline():
            raise self.bus.BusOffline("no link")
        self.bus.bus_role = lambda: "client"
        self.bus.connect = offline
        out, err = self.main("look")
        self.assertEqual(json.loads(out), {"not_checked": ["bus: no answer"]})
        self.assertIn("unreachable", err)

    def test_picture_without_polar(self):
        out = self.look()
        self.assertIn("open cards: not checked", out)
        self.assertIn("not checked: cards: no Polar database", out)


if __name__ == "__main__":
    unittest.main()
