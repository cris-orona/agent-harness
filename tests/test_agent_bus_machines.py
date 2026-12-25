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


class MachinesBase(unittest.TestCase):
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


class Machines(MachinesBase):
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


GOOD_ROOM = {"free_gb": 6.0, "swap_pct": 40.0, "pressure": 1, "load1": 3.9, "ncpu": 10, "lid_closed": False,
             "on_battery": False, "battery_pct": 80, "polar_tasks": 2, "polar_limit": 8}


def fake_tools(**over):
    """room_out with the real output format of each tool; over: tool name -> text."""
    out = {"sysctl": "kern.memorystatus_vm_pressure_level: 1\n"
                     "vm.swapusage: total = 6144.00M  used = 5349.00M  free = 795.00M  (encrypted)\n"
                     "vm.loadavg: { 3.89 4.55 4.80 }\nhw.ncpu: 10\n",
           "vm_stat": "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
                      "Pages free:                              131072.\nPages active:                            500000.\n"
                      "Pages inactive:                          196608.\nPages speculative:                        65536.\n",
           "pmset": "Now drawing from 'AC Power'\n -InternalBattery-0 (id=1)\t70%; charging; 1:10 remaining present: true\n",
           "ioreg": '+-o IOPMrootDomain  <class IOPMrootDomain>\n    {\n      "AppleClamshellCausesSleep" = Yes\n'
                    '      "AppleClamshellState" = No\n    }\n'}
    out.update(over)
    return lambda *argv: out[os.path.basename(argv[0])]


ROOM_OUT = bus.room_out  # the real one: LaptopRoom replaces it


class LaptopRoom(MachinesBase):
    """`agent-bus laptop-room`: may Polar put a new task on the laptop by itself?"""
    def setUp(self):
        super().setUp()
        self.state = os.path.join(self.tmp.name, "server-tasks.json")
        with open(self.state, "w") as fh:
            json.dump({"laptop": {"a": {"sid": "1"}, "c": {"sid": "3", "done": True}},
                       "laptop_starting": {"b": {"sid": "2", "stage": "starting"}}}, fh)
        for k, v in (("SERVER_TASKS_STATE", self.state), ("room_out", fake_tools())):
            p = mock.patch.object(bus, k, v)
            p.start()
            self.addCleanup(p.stop)

    def beat(self, age=5, present=3600, measured=None, drop=(), **room):
        r = {**GOOD_ROOM, "measured_at": bus.ago_s(age if measured is None else measured), **room}
        for k in drop:
            r.pop(k)
        d = {"room": r}
        if present is not None:
            d["present_since"] = d["awake_since"] = bus.ago_s(present)
        with self.c:
            self.c.execute("INSERT OR REPLACE INTO machines(name, seen, data) VALUES('laptop',?,?)",
                           (bus.ago_s(age), json.dumps(d)))

    def code(self, **kw):
        self.beat(**kw)
        r = bus.laptop_room(self.c)
        self.assertEqual(r["available"], r["code"] == "free")
        self.assertEqual(set(r), {"available", "code", "why", "room", "at"})
        return r["code"]

    def test_free(self):
        self.assertEqual(self.code(), "free")
        self.assertEqual(bus.laptop_room(self.c)["why"], "laptop libre")

    def test_rule_table(self):
        for want, kw in (
                ("away", {"age": 90}), ("free", {"age": 45}), ("away", {"age": -300}),
                ("recent", {"present": 14 * 60}), ("free", {"present": 16 * 60}), ("unknown", {"present": None}),
                ("lid_closed", {"lid_closed": True}), ("lid_closed", {"lid_closed": True, "on_battery": True}),
                ("pressure", {"pressure": 2}), ("pressure", {"pressure": 4}),
                ("memory", {"free_gb": 2.9}), ("free", {"free_gb": 3.0}),
                ("load", {"load1": 15.1}), ("free", {"load1": 15.0}),
                ("full", {"polar_tasks": 8}), ("free", {"polar_tasks": 7}), ("full", {"polar_tasks": 0, "polar_limit": 0}),
                ("battery", {"on_battery": True, "battery_pct": 29}), ("free", {"on_battery": True, "battery_pct": 30}),
                ("free", {"battery_pct": 5}), ("free", {"battery_pct": None})):  # on power the charge does not matter
            with self.subTest(kw):
                self.assertEqual(self.code(**kw), want)

    def test_high_swap_alone_does_not_block(self):
        # measured 2026-12-25: swap at 87% with pressure 1 and 48% of the memory free
        self.assertEqual(self.code(swap_pct=87.0), "free")
        self.assertEqual(self.code(swap_pct=None), "free")

    def test_a_needed_value_that_is_missing_or_odd_blocks(self):
        for k in ("free_gb", "pressure", "load1", "ncpu", "lid_closed", "on_battery", "polar_tasks", "polar_limit"):
            for kw in ({k: None}, {"drop": (k,)}, {k: "x"}):
                with self.subTest(kw):
                    self.assertEqual(self.code(**kw), "unknown")
        self.assertEqual(self.code(ncpu=0), "unknown")
        self.assertEqual(self.code(on_battery=True, battery_pct=None), "unknown")

    def test_no_row_and_old_client(self):
        self.assertEqual(bus.laptop_room(self.c)["code"], "no_beat")
        with self.c:  # a beat of a client that knows no `room`
            self.c.execute("INSERT INTO machines(name, seen, data) VALUES('laptop',?,?)",
                           (bus.now(), json.dumps({"present_since": bus.ago_s(9999)})))
        r = bus.laptop_room(self.c)
        self.assertEqual((r["code"], r["room"]), ("unknown", {}))
        for bad in ("[]", "nope", None, '{"room": 3, "present_since": 4}'):
            with self.c:
                self.c.execute("UPDATE machines SET data=?", (bad,))
            self.assertEqual(bus.laptop_room(self.c)["code"], "unknown", bad)

    def test_old_client_after_a_rollback_leaves_an_old_measure(self):
        # an old client copies the unknown keys of the row: the beat is fresh and the room is not
        self.assertEqual(self.code(age=5, measured=600), "unknown")

    def test_measure(self):
        r = bus.laptop_room_measure()
        self.assertTrue(r.pop("measured_at"))
        self.assertEqual(r, {"free_gb": 6.0, "swap_pct": 87.1, "pressure": 1, "load1": 3.89, "ncpu": 10,
                             "lid_closed": False, "on_battery": False, "battery_pct": 70, "polar_tasks": 2, "polar_limit": 8})

    def test_measure_reads_strictly(self):
        for text, want in (('"AppleClamshellState" = Yes', True), ('"AppleClamshellState" = No', False),
                           ('"AppleClamshellState" = Maybe', None), ('"AppleClamshellCausesSleep" = No', None), ("", None)):
            with mock.patch.object(bus, "room_out", fake_tools(ioreg=text)):
                self.assertIs(bus.laptop_room_measure()["lid_closed"], want, text)
        with mock.patch.object(bus, "room_out", fake_tools(pmset="Now drawing from 'Battery Power'\n x\t29%; discharging")):
            r = bus.laptop_room_measure()
            self.assertEqual((r["on_battery"], r["battery_pct"]), (True, 29))

    def test_measure_that_fails_gives_nulls_and_the_beat_goes_on(self):
        self.beat()
        with mock.patch.object(bus, "room_out", lambda *a: ""), mock.patch.object(bus, "SERVER_TASKS_STATE", "/nonexistent"):
            r = bus.laptop_room_measure()
            self.assertEqual({v for k, v in r.items() if k not in ("measured_at", "polar_limit")}, {None})
            bus.laptop_heartbeat(self.c)
        self.assertEqual(bus.laptop_room(self.c)["code"], "unknown")
        self.beat()
        with mock.patch.object(bus, "laptop_room_measure", side_effect=RuntimeError("x")):
            bus.laptop_heartbeat(self.c)
        seen, d = self.row("laptop")
        self.assertEqual(d["room"], {})  # not the measure of an earlier beat
        self.assertGreaterEqual(seen, bus.ago_s(5))

    def test_beat_carries_the_room_and_keeps_the_other_keys(self):
        self.beat()
        bus.laptop_heartbeat(self.c, [{"agent": "claude", "agent_status": "idle", "agent_session": {"value": "s"}}])
        d = self.row("laptop")[1]
        self.assertEqual(d["room"]["free_gb"], 6.0)
        self.assertEqual(d["status"], {"s": "idle"})
        self.assertEqual(bus.laptop_room(self.c)["code"], "free")

    def test_a_short_sleep_starts_the_wait_again_for_the_room_only(self):
        self.beat(age=9 * 60)  # the lid was closed for 9 minutes
        before = self.row("laptop")[1]
        bus.laptop_heartbeat(self.c)
        d = self.row("laptop")[1]
        self.assertEqual(bus.laptop_room(self.c)["code"], "recent")
        self.assertEqual(d["present_since"], before["present_since"])  # the delivery alarm counts from here
        self.beat(age=100)
        bus.laptop_heartbeat(self.c)
        self.assertEqual(bus.laptop_room(self.c)["code"], "free")

    def test_a_row_with_no_awake_since_waits(self):
        self.beat()
        with self.c:
            self.c.execute("UPDATE machines SET data=json_remove(data, '$.awake_since')")
        self.assertEqual(bus.laptop_room(self.c)["code"], "unknown")
        bus.laptop_heartbeat(self.c)
        self.assertEqual(bus.laptop_room(self.c)["code"], "recent")

    def test_the_tools_answer_in_the_c_locale(self):
        with mock.patch.dict(os.environ, {"LC_ALL": "es_MX.UTF-8"}):
            self.assertEqual(ROOM_OUT("/bin/sh", "-c", "printf %s $LC_ALL"), "C")

    def test_limits_from_the_environment(self):
        with mock.patch.dict(os.environ, {"LAPTOP_TASK_MAX": "2"}):
            self.assertEqual(bus.laptop_room_measure()["polar_limit"], 2)
        with mock.patch.dict(os.environ, {"AGENT_BUS_LAPTOP_ROOM_FREE_GB": "7"}):
            self.assertEqual(self.code(), "memory")

    def cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            bus.cli(["laptop-room", *argv])
        return out.getvalue()

    def test_command(self):
        self.beat()
        r = json.loads(self.cli("--json"))
        self.assertEqual((r["available"], r["code"]), (True, "free"))
        self.assertIn("laptop libre", self.cli())

    def test_here_measures_this_machine_now(self):
        self.beat(age=90, free_gb=1.0)  # a long slack-watch run: the last beat is old, but this machine is awake
        self.assertEqual(json.loads(self.cli("--here", "--json"))["code"], "free")
        with mock.patch.object(bus, "room_out", fake_tools(ioreg='"AppleClamshellState" = Yes')):
            self.assertEqual(json.loads(self.cli("--here", "--json"))["code"], "lid_closed")
        self.beat(age=9 * 60)  # back from sleep and no beat yet: the presence starts again
        self.assertEqual(json.loads(self.cli("--here", "--json"))["code"], "recent")

    def test_bus_error_is_not_an_answer(self):
        env = {**os.environ, "AGENT_BUS_DB": "/nonexistent/dir/bus.db"}
        r = subprocess.run([sys.executable, PATH, "laptop-room", "--json"], capture_output=True, text=True, env=env)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "")


if __name__ == "__main__":
    unittest.main()
