"""agent-bus lineage, initiative deliver (C2, C4) and the stuck input box (H1)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolate  # noqa: F401,E402
import importlib.machinery, importlib.util, json, subprocess, tempfile, unittest
from pathlib import Path

PATH = Path(__file__).resolve().parents[1] / 'bin/agent-bus'
loader = importlib.machinery.SourceFileLoader('agent_bus_rel', str(PATH))
spec = importlib.util.spec_from_loader('agent_bus_rel', loader)
bus = importlib.util.module_from_spec(spec)
loader.exec_module(bus)

def sid(ch):
    return ch * 8 + '-0000-0000-0000-' + '0' * 12
A, B, C, D = sid('a'), sid('b'), sid('c'), sid('d')


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ['AGENT_BUS_DB'] = os.path.join(self.tmp.name, 'bus.db')
        os.environ['AGENT_BUS_STATE_DIR'] = self.tmp.name
        self.c = bus.connect()

    def tearDown(self):
        self.c.close()
        self.tmp.cleanup()

    def session(self, s, **kw):
        with self.c:
            bus.touch(self.c, s)
            for k, v in kw.items():
                self.c.execute(f'UPDATE sessions SET {k}=? WHERE session_id=?', (v, s))


class LineageTest(Base):
    def test_chain_oldest_first_and_unknown(self):
        self.session(A)
        self.session(B, handoff_from=A, started_at='2026-11-25T01:00:00Z')
        self.session(C, handoff_from=B, started_at='2026-11-25T02:00:00Z')
        self.session(D)
        self.assertEqual(bus.lineage(self.c, A), [A, B, C])
        self.assertEqual(bus.lineage(self.c, C), [C])
        self.assertEqual(bus.lineage(self.c, 'zzz'), ['zzz'])

    def test_cli(self):
        self.session(A)
        self.session(B, handoff_from=A)
        r = subprocess.run([sys.executable, str(PATH), 'lineage', A], capture_output=True, text=True,
                           env=dict(os.environ))
        self.assertEqual(json.loads(r.stdout), [A, B])


class InitiativeDeliverTest(Base):
    def setUp(self):
        super().setUp()
        self.got = []
        self.orig = bus.deliver
        bus.deliver = lambda c, s, text, **kw: self.got.append((s, text)) or 'ok'
        bus.initiative_set(self.c, 'plan-x', title='Plan X')

    def tearDown(self):
        bus.deliver = self.orig
        super().tearDown()

    def join(self, s):
        bus.initiative_set(self.c, 'plan-x', s, join=True)

    def test_bad_slug(self):
        self.assertEqual(bus.initiative_deliver(self.c, 'nope', 'hi')[0], 2)

    def test_none(self):
        code, res = bus.initiative_deliver(self.c, 'plan-x', 'hi')
        self.assertEqual((code, res['route'], res['session']), (3, 'none', None))
        self.assertEqual(self.got, [])

    def test_live_newest_wins_over_parked(self):
        self.session(A)
        self.join(A)
        self.session(B)
        self.join(B)
        with self.c:
            self.c.execute("UPDATE sessions SET last_seen=? WHERE session_id=?", (bus.ago(1), A))
            self.c.execute("UPDATE sessions SET parked_at=?, ended_at=? WHERE session_id=?", (bus.now(), bus.now(), B))
        code, res = bus.initiative_deliver(self.c, 'plan-x', 'hi')
        self.assertEqual((code, res['route'], res['session']), (0, 'live', A))
        self.assertEqual(self.got, [(A, 'hi')])

    def test_parked_when_no_live(self):
        self.session(A)
        self.join(A)
        with self.c:
            self.c.execute("UPDATE sessions SET parked_at=?, ended_at=? WHERE session_id=?", (bus.now(), bus.now(), A))
        code, res = bus.initiative_deliver(self.c, 'plan-x', 'hi')
        self.assertEqual((code, res['route'], res['session']), (0, 'parked', A))


if __name__ == '__main__':
    unittest.main()
