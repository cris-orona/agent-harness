"""agent-bus: the laptop installs the harness by itself (`harness-sync`, and the pull step `harness_follow`)."""
import _isolate  # noqa: F401
import contextlib, importlib.machinery, importlib.util, io, json, os, subprocess, sys, tempfile, time, unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(ROOT, "bin/agent-bus")
loader = importlib.machinery.SourceFileLoader("agent_bus_harness_sync", PATH)
spec = importlib.util.spec_from_loader(loader.name, loader)
bus = importlib.util.module_from_spec(spec)
loader.exec_module(bus)

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
# A stub scripts/sync.py: `check` and `apply` answer from a file in the repo folder's parent (STUB.json).
STUB = r'''
import json, os, sys
p = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "STUB.json")
s = json.load(open(p))
mode = sys.argv[1]
if s.get("warn"):
    sys.stderr.write("warning: something on stderr\n")
open(p + ".calls", "a").write(mode + "\n")
if mode == "check":
    print(json.dumps({"mode": "check", "files": [{"target": t, "state": st} for t, st in s["states"].items()],
                      "ok": all(v == "matching" for v in s["states"].values())}))
    sys.exit(0 if all(v == "matching" for v in s["states"].values()) else 1)
if s.get("apply_fail"):
    print(json.dumps({"ok": False, "error_type": "LockError", "message": "sync lock held"}))
    sys.exit(1)
print(json.dumps({"ok": True, "updated": [t for t, st in s["states"].items() if st != "matching"]}))
'''


def git(repo, *a, check=True):
    r = subprocess.run(["git", "-C", repo] + list(a), capture_output=True, text=True, env={**os.environ, **GIT_ENV})
    if check and r.returncode:
        raise AssertionError(r.stderr)
    return r.stdout.strip()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = self.tmp.name
        self.origin = os.path.join(t, "origin.git")
        self.repo = os.path.join(t, "clone")
        self.pusher = os.path.join(t, "pusher")
        git(t, "init", "-q", "--bare", "-b", "main", self.origin)
        git(t, "clone", "-q", self.origin, self.pusher)
        os.makedirs(os.path.join(self.pusher, "scripts"))
        with open(os.path.join(self.pusher, "scripts/sync.py"), "w") as f:
            f.write(STUB)
        self.commit("one")
        git(t, "clone", "-q", self.origin, self.repo)
        self.client = os.path.join(t, "client")
        env = {"AGENT_HARNESS_REPO": self.repo, "AGENT_BUS_CLIENT_DIR": self.client, "AGENT_BUS_ROLE": "client",
               "AGENT_BUS_HOST": "", "GIT_SSH_COMMAND": "ssh -o BatchMode=yes", **GIT_ENV}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        self.stub({"/h/.local/bin/agent-bus": "matching"})
        self.alarms = []
        pa = mock.patch.object(bus, "harness_alarm", lambda key, title, text="", wait=True, log_only=False:
                               self.alarms.append((key, log_only, text)) or True)
        pa.start()
        self.addCleanup(pa.stop)
        pr = mock.patch.object(bus, "harness_sync_row", lambda res: self.rows.append(dict(res)))
        self.rows = []
        pr.start()
        self.addCleanup(pr.stop)

    def commit(self, name):
        with open(os.path.join(self.pusher, name), "w") as f:
            f.write(name)
        git(self.pusher, "add", ".")
        git(self.pusher, "commit", "-q", "-m", name)
        git(self.pusher, "push", "-q", "origin", "HEAD:main")
        return git(self.pusher, "rev-parse", "HEAD")

    def stub(self, states, **kw):
        with open(os.path.join(self.tmp.name, "STUB.json"), "w") as f:
            json.dump({"states": states, **kw}, f)

    def calls(self):
        try:
            return open(os.path.join(self.tmp.name, "STUB.json.calls")).read().split()
        except OSError:
            return []

    def head(self):
        return git(self.repo, "rev-parse", "HEAD")

    def run_cli(self, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = bus.harness_sync_cli(list(args))
        return rc, buf.getvalue()


class Run(Base):
    def test_ok_when_nothing_changed(self):
        rc, out = self.run_cli("--json")
        d = json.loads(out)
        self.assertEqual((rc, d["result"]), (0, "ok"))
        self.assertEqual(self.calls(), ["check"])
        self.assertEqual(self.alarms, [])
        self.assertFalse(os.path.exists(os.path.join(self.client, "harness-sync.log")))  # nothing changed: no log line
        self.assertEqual(len(self.rows), 1)

    def test_updated_moves_head_and_applies(self):
        new = self.commit("two")
        self.stub({"/h/.local/bin/agent-bus": "managed_update"})
        rc, out = self.run_cli("--json", "--target", new)
        d = json.loads(out)
        self.assertEqual((rc, d["result"]), (0, "updated"))
        self.assertEqual(self.head(), new)
        self.assertEqual(self.calls(), ["check", "apply"])
        self.assertEqual(d["files"], ["/h/.local/bin/agent-bus"])
        self.assertTrue(d["matches_server"])
        self.assertEqual(bus.harness_sync_state()["result"], "updated")
        self.assertIn("updated", open(os.path.join(self.client, "harness-sync.log")).read())

    def test_missing_file_is_created(self):
        self.stub({"/h/x": "missing"})
        self.assertEqual(json.loads(self.run_cli("--json")[1])["result"], "updated")
        self.assertEqual(self.calls(), ["check", "apply"])

    def test_conflict_applies_nothing_and_alarms_once(self):
        self.commit("two")
        self.stub({"/h/a": "conflict", "/h/b": "managed_update"})
        rc, out = self.run_cli("--json", "--target", "a" * 40)
        d = json.loads(out)
        self.assertEqual((rc, d["result"], d["files"]), (1, "conflict", ["/h/a"]))
        self.assertEqual(self.calls(), ["check"])
        self.assertEqual(len(self.alarms), 1)
        self.assertFalse(self.alarms[0][1])  # a push alarm
        self.assertIn("sync.py check", self.alarms[0][2])
        self.run_cli("--target", "a" * 40)  # same commit again: no second alarm
        self.assertEqual(len(self.alarms), 1)
        self.run_cli("--target", "b" * 40)  # a new commit: a new alarm
        self.assertEqual(len(self.alarms), 2)

    def test_dirty_tree_is_not_installed(self):
        with open(os.path.join(self.repo, "scripts/sync.py"), "a") as f:
            f.write("# local\n")
        self.commit("two")
        d = json.loads(self.run_cli("--json")[1])
        self.assertEqual(d["result"], "dirty")
        self.assertEqual(self.calls(), [])
        self.assertTrue(self.alarms[0][1])  # log only

    def test_untracked_file_does_not_block(self):
        open(os.path.join(self.repo, "scratch.txt"), "w").write("x")
        self.assertEqual(json.loads(self.run_cli("--json")[1])["result"], "ok")

    def test_not_main(self):
        git(self.repo, "checkout", "-q", "-b", "feature")
        d = json.loads(self.run_cli("--json")[1])
        self.assertEqual(d["result"], "not_main")
        self.assertEqual(self.calls(), [])

    def test_ahead_installs_nothing(self):
        open(os.path.join(self.repo, "mine"), "w").write("m")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "local")
        d = json.loads(self.run_cli("--json")[1])
        self.assertEqual(d["result"], "ahead")
        self.assertEqual(self.calls(), [])

    def test_diverged_is_not_ff(self):
        open(os.path.join(self.repo, "mine"), "w").write("m")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "local")
        self.commit("two")
        self.assertEqual(json.loads(self.run_cli("--json")[1])["result"], "not_ff")

    def test_fetch_failure(self):
        git(self.repo, "remote", "set-url", "origin", os.path.join(self.tmp.name, "gone.git"))
        d = json.loads(self.run_cli("--json")[1])
        self.assertEqual(d["result"], "fetch_failed")
        self.assertEqual(self.calls(), [])
        self.assertTrue(self.alarms[0][1])

    def test_apply_failure(self):
        self.stub({"/h/a": "managed_update"}, apply_fail=True)
        d = json.loads(self.run_cli("--json")[1])
        self.assertEqual(d["result"], "apply_failed")
        self.assertIn("sync lock", d["detail"])

    def test_launch_agent_change_alarms_once(self):
        self.stub({"/h/Library/LaunchAgents/com.x.job.plist": "managed_update"})
        self.run_cli("--target", "c" * 40)
        self.assertEqual(len(self.alarms), 1)
        self.assertFalse(self.alarms[0][1])
        self.assertIn("com.x.job", self.alarms[0][2])

    def test_stderr_text_does_not_break_the_json(self):
        self.stub({"/h/a": "managed_update"}, warn=True)
        self.assertEqual(json.loads(self.run_cli("--json")[1])["result"], "updated")
        self.assertEqual(self.calls(), ["check", "apply"])
        self.stub({"/h/a": "matching"}, warn=True)
        self.assertEqual(json.loads(self.run_cli("--json")[1])["result"], "ok")

    def test_lock_busy(self):
        fd = bus._lock("harness-sync.lock", wait=0)
        self.addCleanup(bus._unlock, fd)
        rc, out = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertEqual(self.calls(), [])

    def test_not_the_laptop_is_a_no_op(self):
        for env in ({"AGENT_BUS_ROLE": "server"}, {"AGENT_BUS_ROLE": "local"}, {"AGENT_BUS_HOST": "agent-kit"}):
            with mock.patch.dict(os.environ, env):
                rc, out = self.run_cli("--json")
            self.assertEqual(rc, 0, env)
            self.assertIn("laptop only", out)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.rows, [])


class Follow(Base):
    def setUp(self):
        super().setUp()
        self.target = "d" * 40
        self.started = []
        p = mock.patch.object(bus, "start_harness_sync", lambda t: self.started.append(t) or True)
        p.start()
        self.addCleanup(p.stop)
        self.server = self.target
        p2 = mock.patch.object(bus, "harness_server_commit", lambda c: self.server)
        p2.start()
        self.addCleanup(p2.stop)

    def follow(self):
        return bus.harness_follow(None)

    def forget_stamp(self):
        os.remove(os.path.join(self.client, "harness-follow.stamp"))

    def test_starts_for_a_new_server_commit_then_throttles(self):
        self.assertTrue(self.follow())
        self.assertEqual(self.started, [self.target])
        self.assertFalse(self.follow())  # inside 60 s: not even a read
        self.assertEqual(len(self.started), 1)

    def test_no_start_when_already_followed_and_ok(self):
        bus.harness_sync_save({"target": self.target, "result": "ok", "at": bus.now()})
        self.assertFalse(self.follow())
        self.forget_stamp()
        bus.harness_sync_save({"target": self.target, "result": "updated", "at": bus.ago_s(9999)})
        self.assertFalse(self.follow())

    def test_new_server_commit_starts_again(self):
        bus.harness_sync_save({"target": "e" * 40, "result": "ok", "at": bus.now()})
        self.assertTrue(self.follow())

    def test_failure_retries_only_after_five_minutes(self):
        bus.harness_sync_save({"target": self.target, "result": "fetch_failed", "at": bus.now()})
        self.assertFalse(self.follow())
        self.forget_stamp()
        bus.harness_sync_save({"target": self.target, "result": "fetch_failed", "at": bus.ago_s(bus.HARNESS_SYNC_RETRY_S + 5)})
        self.assertTrue(self.follow())

    def test_no_server_commit_no_start(self):
        self.server = None
        self.assertFalse(self.follow())

    def test_not_on_the_laptop(self):
        for env in ({"AGENT_BUS_ROLE": "server"}, {"AGENT_BUS_ROLE": "local"}, {"AGENT_BUS_HOST": "agent-kit"}):
            with mock.patch.dict(os.environ, env):
                self.assertFalse(self.follow(), env)
        self.assertEqual(self.started, [])

    def test_never_raises(self):
        with mock.patch.object(bus, "harness_server_commit", side_effect=RuntimeError("x")):
            self.assertFalse(self.follow())
        self.forget_stamp()
        with mock.patch.object(bus, "harness_server_commit", side_effect=bus.BusOffline("x")):
            self.assertFalse(self.follow())


class Summary(Base):
    def row(self):
        r = self.c.execute("SELECT data FROM machines WHERE name='laptop'").fetchone()
        return json.loads(r["data"]) if r else None

    def test_summary_none_without_a_result(self):
        self.assertIsNone(bus.harness_sync_summary({}))
        self.assertIsNone(bus.harness_sync_summary({"at": bus.now()}))
        self.assertIsNone(bus.harness_sync_summary(None))
        self.assertEqual(bus.harness_sync_summary({"result": "ok", "at": "t", "after": "c", "files": ["a"]})["files"], 1)

    def test_heartbeat_carries_the_file_summary(self):
        with mock.patch.dict(os.environ, {"AGENT_BUS_ROLE": "local", "AGENT_BUS_DB": os.path.join(self.tmp.name, "bus.db")}):
            self.c = bus.connect()
            bus.laptop_heartbeat(self.c, agents=[])
            self.assertNotIn("harness_sync", self.row())  # no file: no key
            bus.harness_sync_save({"result": "conflict", "at": bus.now(), "target": "t" * 40, "after": "c" * 40,
                                   "files": ["/h/a", "/h/b"]})
            bus.laptop_heartbeat(self.c, agents=[])
            self.assertEqual(self.row()["harness_sync"]["result"], "conflict")
            self.assertEqual(self.row()["harness_sync"]["files"], 2)
            bus.harness_sync_save({"result": "ok", "at": bus.now(), "after": "d" * 40, "files": []})
            bus.laptop_heartbeat(self.c)  # replaces the older value
            self.assertEqual(self.row()["harness_sync"]["result"], "ok")
            self.assertEqual(self.row()["harness_sync"]["commit"], "d" * 40)


class Start(Base):
    def test_start_is_one_detached_child_and_skips_when_locked(self):
        with mock.patch.object(bus.subprocess, "Popen") as popen, mock.patch.object(bus.subprocess, "run") as run:
            self.assertTrue(bus.start_harness_sync("f" * 40))
            run.assert_not_called()  # no git or ssh work here
            argv = popen.call_args[0][0]
            self.assertEqual(argv[2:], ["harness-sync", "--quiet", "--target", "f" * 40])
            self.assertTrue(popen.call_args[1]["start_new_session"])
            fd = bus._lock("harness-sync.lock", wait=0)
            try:
                popen.reset_mock()
                self.assertFalse(bus.start_harness_sync("f" * 40))
                popen.assert_not_called()
            finally:
                bus._unlock(fd)

    def test_popen_failure_does_not_raise(self):
        with mock.patch.object(bus.subprocess, "Popen", side_effect=OSError):
            self.assertFalse(bus.start_harness_sync("f" * 40))


class Server(unittest.TestCase):
    def test_server_commit_reads_the_row(self):
        c = bus.connect() if bus.bus_role() == "local" else None
        self.assertIsNotNone(c)
        with c:
            c.execute("INSERT OR REPLACE INTO machines(name, seen, data) VALUES(?, ?, ?)",
                      (bus.SERVER_TICK_NAME, bus.now(), json.dumps({"harness": {"commit": "a" * 40}})))
        self.assertEqual(bus.harness_server_commit(c), "a" * 40)
        with c:
            c.execute("UPDATE machines SET data=? WHERE name=?", (json.dumps({"harness": {"commit": "zz"}}), bus.SERVER_TICK_NAME))
        self.assertIsNone(bus.harness_server_commit(c))


if __name__ == "__main__":
    unittest.main()
