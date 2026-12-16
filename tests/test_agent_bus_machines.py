"""agent-bus: the harness version of each machine (`machines` rows, `agent-bus machines`)."""
import _isolate  # noqa: F401
import contextlib, importlib.machinery, importlib.util, io, json, os, subprocess, sys, tempfile, unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(ROOT, "bin/agent-bus")
loader = importlib.machinery.SourceFileLoader("agent_bus_machines", PATH)
spec = importlib.util.spec_from_loader(loader.name, loader)
bus = importlib.util.module_from_spec(spec)
loader.exec_module(bus)

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}


def make_repo(root, content):
    repo = os.path.join(root, "repo")
    p = os.path.join(repo, "bin")
    os.makedirs(p)
    with open(os.path.join(p, "agent-bus"), "wb") as f:
        f.write(content)
    env = {**os.environ, **GIT_ENV}
    for a in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "x"]):
        subprocess.run(["git", "-C", repo] + a, check=True, env=env, capture_output=True)
    head = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], check=True, env=env, capture_output=True, text=True)
    return repo, head.stdout.strip()


class Machines(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = {"AGENT_BUS_DB": os.path.join(self.tmp.name, "bus.db"), "AGENT_BUS_ROLE": "local",
               "AGENT_HARNESS_REPO": os.path.join(self.tmp.name, "none"), **GIT_ENV}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        self.c = bus.connect()

    def row(self, name):
        r = self.c.execute("SELECT seen, data FROM machines WHERE name=?", (name,)).fetchone()
        return r["seen"], json.loads(r["data"])

    def put(self, name, harness, seen=None):
        d = {"up_since": bus.now()} if harness is None else {"harness": harness}
        with self.c:
            self.c.execute("INSERT OR REPLACE INTO machines(name, seen, data) VALUES(?,?,?)",
                           (name, seen or bus.now(), json.dumps(d)))

    def test_matches_the_repo_blob(self):
        with open(PATH, "rb") as f:
            repo, head = make_repo(self.tmp.name, f.read())
        with mock.patch.dict(os.environ, {"AGENT_HARNESS_REPO": repo}):
            h = bus.harness_version()
        self.assertEqual(h["commit"], head)
        self.assertEqual(h["bus"], h["repo_bus"])
        self.assertEqual(len(h["bus"]), 40)

    def test_repo_with_other_script_differs(self):
        repo, head = make_repo(self.tmp.name, b"other\n")
        with mock.patch.dict(os.environ, {"AGENT_HARNESS_REPO": repo}):
            h = bus.harness_version()
        self.assertEqual(h["commit"], head)
        self.assertNotEqual(h["bus"], h["repo_bus"])

    def test_missing_repo(self):
        h = bus.harness_version()
        self.assertIsNone(h["commit"])
        self.assertIsNone(h["repo_bus"])
        self.assertEqual(len(h["bus"]), 40)

    def test_throttle(self):
        h = bus.harness_version()
        with mock.patch.object(bus.subprocess, "run") as run:
            self.assertIs(bus.harness_version(h), h)
            run.assert_not_called()
        old = dict(h, at=bus.ago_s(bus.HARNESS_VERSION_TTL_S + 60), commit="x")
        self.assertIsNone(bus.harness_version(old)["commit"])  # recomputed (no repo here)
        other = dict(h, bus="0" * 40, commit="x")
        self.assertIsNone(bus.harness_version(other)["commit"])
        repo, head = make_repo(self.tmp.name, b"x\n")
        with mock.patch.dict(os.environ, {"AGENT_HARNESS_REPO": repo}), mock.patch.object(bus.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout=head + "\n")
            bus.harness_version(other)
            self.assertEqual(run.call_count, 2)

    def test_a_moved_head_is_read_at_once(self):
        repo, head = make_repo(self.tmp.name, b"x\n")
        with mock.patch.dict(os.environ, {"AGENT_HARNESS_REPO": repo}):
            h = bus.harness_version()
            self.assertIs(bus.harness_version(h), h)
            subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty",
                            "-m", "two"], check=True, capture_output=True)
            h2 = bus.harness_version(h)
        self.assertEqual(h["commit"], head)
        self.assertNotEqual(h2["commit"], head)

    def test_never_raises(self):
        with mock.patch("builtins.open", side_effect=OSError):
            self.assertIsNone(bus.harness_version()["bus"])
            old = {"bus": "a", "at": "x"}
            self.assertIs(bus.harness_version(old), old)

    def test_laptop_heartbeat_keeps_other_keys(self):
        bus.laptop_heartbeat(self.c, agents=[])
        _, d1 = self.row("laptop")
        self.assertEqual(d1["harness"]["bus"], bus.harness_version()["bus"])
        self.assertIn("present_since", d1)
        self.assertEqual(d1["status"], {})
        bus.laptop_heartbeat(self.c)
        _, d2 = self.row("laptop")
        self.assertEqual(d2["harness"], d1["harness"])
        self.assertEqual(d2["present_since"], d1["present_since"])
        self.assertEqual(d2["status"], {})

    def test_server_tick_keeps_up_since(self):
        bus.server_tick(self.c)
        _, d1 = self.row(bus.SERVER_TICK_NAME)
        bus.server_tick(self.c)
        _, d2 = self.row(bus.SERVER_TICK_NAME)
        self.assertEqual(d1["up_since"], d2["up_since"])
        self.assertEqual(d2["harness"], d1["harness"])
        self.assertEqual(d2["harness"]["bus"], bus.harness_version()["bus"])

    def test_machine_versions(self):
        base = {"bus": "a" * 40, "commit": "b" * 40, "repo_bus": "a" * 40, "at": bus.now()}
        self.put(bus.SERVER_TICK_NAME, base)
        self.put("laptop", dict(base))
        rows = bus.machine_versions(self.c)
        self.assertEqual([m["name"] for m in rows], [bus.SERVER_TICK_NAME, "laptop"])
        self.assertIsNone(rows[0]["same_as_server"])
        self.assertTrue(rows[1]["same_as_server"])
        self.assertTrue(rows[1]["installed_matches_repo"])
        self.assertFalse(rows[1]["away"])
        self.put("laptop", dict(base, bus="c" * 40), seen=bus.ago_s(bus.LAPTOP_AWAY_S + 60))
        m = bus.machine_versions(self.c)[1]
        self.assertFalse(m["same_as_server"])
        self.assertFalse(m["installed_matches_repo"])
        self.assertTrue(m["away"])

    def test_old_rows_have_nulls(self):
        with self.c:
            self.c.execute("INSERT INTO machines(name, seen, data) VALUES('laptop', ?, ?)",
                           (bus.now(), json.dumps({"at": bus.now(), "status": {}})))
        self.put(bus.SERVER_TICK_NAME, None)
        m = bus.machine_versions(self.c)[1]
        self.assertIsNone(m["bus"])
        self.assertIsNone(m["same_as_server"])
        self.assertIsNone(m["installed_matches_repo"])
        txt = bus.machines_text(bus.machine_versions(self.c))
        self.assertIn("laptop", txt)

    def test_sync_column(self):
        h = {"bus": "a" * 40, "commit": "b" * 40, "repo_bus": "a" * 40, "at": bus.now()}
        self.put(bus.SERVER_TICK_NAME, h)
        self.put("laptop", h)
        self.assertIsNone(bus.machine_versions(self.c)[1]["sync"])  # an old row
        self.assertIn("sync", self.run_cli().splitlines()[0])
        with self.c:
            self.c.execute("UPDATE machines SET data=? WHERE name='laptop'", (json.dumps(
                {"harness": h, "harness_sync": {"result": "conflict", "at": bus.ago_s(600), "commit": "b" * 40}}),))
        self.assertEqual(bus.machine_versions(self.c)[1]["sync"]["result"], "conflict")
        self.assertIn("conflict 10m ago", self.run_cli())
        self.assertEqual(json.loads(self.run_cli("--json"))[1]["sync"]["result"], "conflict")

    def run_cli(self, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            bus.cli(["machines", *args])
        return buf.getvalue()

    def test_command(self):
        h = {"bus": "a" * 40, "commit": "b" * 40, "repo_bus": "a" * 40, "at": bus.now()}
        self.put(bus.SERVER_TICK_NAME, h)
        self.put("laptop", dict(h, bus="c" * 40))
        txt = self.run_cli()
        self.assertIn("vs server", txt)
        self.assertIn("different", txt)
        self.assertIn("= repo", txt)
        self.assertIn("aaaaaaa", txt)
        data = json.loads(self.run_cli("--json"))
        self.assertEqual([m["name"] for m in data], [bus.SERVER_TICK_NAME, "laptop"])
        self.assertFalse(data[1]["same_as_server"])


if __name__ == "__main__":
    unittest.main()
