"""agent-bus pin / unpin / pins. Herdr is mocked."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolate  # noqa: F401,E402  (role local, temp bus.db)
import contextlib, importlib.machinery, importlib.util, io, json, tempfile, unittest  # noqa: E402
from pathlib import Path  # noqa: E402
from unittest import mock  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def load(name, rel):
    loader = importlib.machinery.SourceFileLoader(name, str(ROOT / rel))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


bus = load('agent_bus_pin', 'bin/agent-bus')
A = 'aaaaaaaa-0000-0000-0000-000000000001'
B = 'bbbbbbbb-0000-0000-0000-000000000002'


class PinBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.dict(os.environ, {'AGENT_BUS_DB': os.path.join(self.tmp.name, 'bus.db'), 'HERDR_PANE_ID': 'w1:p1',
                                       'CLAUDE_SESSION_ID': A})
        p.start()
        self.addCleanup(p.stop)
        self.c = bus.connect()
        for sid in (A, B):
            bus.touch(self.c, sid)
        self.c.commit()
        self.calls = []

        def herdr(*a, **k):
            self.calls.append(a)
            return ''
        self.panes = {B: 'w9:p9'}  # live_agent_panes: where the other session runs
        tabs = {'w1:p1': 'w1:t1', 'w9:p9': 'w9:t9'}
        self.pid_session = None  # ~/.claude/sessions/<pid>.json of the caller
        for target, repl in (('session_from_pids', lambda: self.pid_session), ('herdr', herdr), ('tab_of_pane', lambda pane: tabs.get(pane)),
                             ('live_agent_panes', lambda: self.panes)):
            q = mock.patch.object(bus, target, repl)
            q.start()
            self.addCleanup(q.stop)

    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            bus.cli(list(argv))
        return out.getvalue()


class PinCommandTest(PinBase):
    def test_pin_stores_row_and_renames_tab(self):
        out = json.loads(self.run_cli('pin', 'Billing', 'main', '--session', A))
        self.assertEqual(out, {'pinned': A, 'label': 'Billing main'})
        row = self.c.execute('SELECT label FROM session_pins WHERE session_id=?', (A,)).fetchone()
        self.assertEqual(row['label'], 'Billing main')
        self.assertEqual(self.calls, [('tab', 'rename', 'w1:t1', '\U0001F4CC Billing main')])

    def test_pin_twice_is_an_upsert(self):
        self.run_cli('pin', 'one', '--session', A)
        self.run_cli('pin', 'two', '--session', A)
        rows = self.c.execute('SELECT label FROM session_pins').fetchall()
        self.assertEqual([r['label'] for r in rows], ['two'])

    def test_no_label_uses_bus_name_else_keeps_tab(self):
        self.run_cli('pin', '--session', A)  # no name yet: no rename
        self.assertEqual(self.calls, [])
        bus.session_name(self.c, B)
        self.c.commit()
        name = bus.session_name(self.c, B, create=False)
        out = json.loads(self.run_cli('pin', '--session', B))
        self.assertEqual(out['label'], name)
        self.assertEqual(self.calls, [('tab', 'rename', 'w9:t9', '\U0001F4CC ' + name)])

    def tab_labels(self, labels):
        q = mock.patch.object(bus, 'herdr_json', lambda *a, **k: {'tabs': [{'tab_id': k_, 'label': v} for k_, v in labels.items()]})
        q.start()
        self.addCleanup(q.stop)

    def test_unpin_deletes_the_row(self):
        self.run_cli('pin', 'x', '--session', A)
        self.calls.clear()
        self.tab_labels({'w1:t1': 'plain'})
        out = json.loads(self.run_cli('unpin', '--session', A))
        self.assertEqual(out['removed'], 1)
        self.assertEqual(self.c.execute('SELECT COUNT(*) FROM session_pins').fetchone()[0], 0)

    def test_unpin_renames_a_pinned_tab_to_zero(self):
        self.run_cli('pin', 'x', '--session', A)
        self.calls.clear()
        self.tab_labels({'w1:t1': '\U0001F4CC x'})
        out = json.loads(self.run_cli('unpin', '--session', A))
        self.assertEqual(out['tab'], 'renamed')
        self.assertEqual(self.calls, [('tab', 'rename', 'w1:t1', '0')])

    def test_unpin_leaves_another_label_alone(self):
        self.run_cli('pin', 'x', '--session', A)
        self.calls.clear()
        self.tab_labels({'w1:t1': 'router'})
        out = json.loads(self.run_cli('unpin', '--session', A))
        self.assertNotIn('tab', out)
        self.assertEqual(self.calls, [])

    def test_unpin_herdr_error_does_not_fail(self):
        self.run_cli('pin', 'x', '--session', A)

        def boom(*a, **k):
            raise RuntimeError('herdr down')
        with mock.patch.object(bus, 'herdr_json', boom):
            out = json.loads(self.run_cli('unpin', '--session', A))
        self.assertEqual(out['removed'], 1)
        self.assertNotIn('tab', out)

    def test_pins_ids_lists_only_live_sessions(self):
        self.run_cli('pin', 'a', '--session', A)
        self.run_cli('pin', 'b', '--session', B)
        self.c.execute('UPDATE sessions SET ended_at=? WHERE session_id=?', (bus.now(), B))
        self.c.commit()
        self.assertEqual(self.run_cli('pins', '--ids').split(), [A])
        table = self.run_cli('pins')
        self.assertIn(A[:8], table)
        self.assertNotIn(B[:8], table)

    def clear_env(self, **env):
        for k in ('CLAUDE_SESSION_ID', 'POLAR_SESSION_ID'):
            os.environ.pop(k, None)
        os.environ.update(env)

    def test_stale_env_id_uses_the_process_session(self):  # after /clear: POLAR_SESSION_ID is the old id
        self.clear_env(POLAR_SESSION_ID='dead0000-0000-0000-0000-000000000000')
        self.pid_session = B
        out = json.loads(self.run_cli('pin', 'x'))
        self.assertEqual(out['pinned'], B)
        self.assertNotIn('tab', out)
        self.assertEqual(self.calls, [('tab', 'rename', 'w9:t9', '\U0001F4CC x')])  # the live pane, not the stale env pane

    def test_env_id_without_live_row_uses_the_pane_session(self):
        self.clear_env(POLAR_SESSION_ID='dead0000-0000-0000-0000-000000000000')
        self.panes = {B: 'w1:p1'}
        out = json.loads(self.run_cli('pin', 'x'))
        self.assertEqual(out['pinned'], B)
        self.assertEqual(self.calls, [('tab', 'rename', 'w1:t1', '\U0001F4CC x')])

    def test_env_id_with_live_row_is_kept(self):
        self.clear_env(POLAR_SESSION_ID=A)
        self.panes = {B: 'w1:p1'}
        self.assertEqual(json.loads(self.run_cli('pin', 'x'))['pinned'], A)

    def test_no_pane_and_no_live_row_keeps_the_env_id(self):
        dead = 'dead0000-0000-0000-0000-000000000000'
        self.clear_env(POLAR_SESSION_ID=dead)
        self.panes = {}
        os.environ.pop('HERDR_PANE_ID', None)
        self.assertEqual(json.loads(self.run_cli('pin', 'x'))['pinned'], dead)
        self.assertEqual(self.calls, [])

    def test_unpin_uses_the_same_resolution(self):
        self.clear_env(POLAR_SESSION_ID='dead0000-0000-0000-0000-000000000000')
        self.pid_session = B
        self.run_cli('pin', 'x')
        self.assertEqual(json.loads(self.run_cli('unpin'))['removed'], 1)

    def test_other_session_renames_its_own_tab(self):
        out = json.loads(self.run_cli('pin', 'Other', '--session', B))
        self.assertNotIn('tab', out)
        self.assertEqual(self.calls, [('tab', 'rename', 'w9:t9', '\U0001F4CC Other')])

    def test_other_session_without_pane_skips_the_rename(self):
        self.panes = {}
        out = json.loads(self.run_cli('pin', 'Other', '--session', B))
        self.assertEqual(out['tab'], 'not renamed')
        self.assertEqual(self.calls, [])
        self.assertEqual(self.c.execute('SELECT COUNT(*) FROM session_pins').fetchone()[0], 1)

    def test_initiative_joins_the_session(self):
        bus.initiative_set(self.c, 'billing-ui', A, title='Billing UI')
        out = json.loads(self.run_cli('pin', 'x', '--initiative', 'billing-ui', '--session', A))
        self.assertEqual(out['initiative'], 'billing-ui')
        self.assertEqual(self.c.execute('SELECT updated_by FROM initiatives WHERE slug=?', ('billing-ui',)).fetchone()[0], A)

    def test_unknown_initiative_fails_and_writes_no_pin(self):
        with self.assertRaises(SystemExit) as e, contextlib.redirect_stderr(io.StringIO()) as err:
            self.run_cli('pin', 'x', '--initiative', 'no-such', '--session', A)
        self.assertEqual(e.exception.code, 2)
        self.assertIn('no initiative `no-such`', err.getvalue())
        self.assertEqual(self.c.execute('SELECT COUNT(*) FROM session_pins').fetchone()[0], 0)

    def test_herdr_failure_does_not_fail_the_command(self):
        def boom(*a, **k):
            raise RuntimeError('herdr down')
        with mock.patch.object(bus, 'tab_of_pane', boom):
            out = json.loads(self.run_cli('pin', 'x', '--session', A))
        self.assertEqual(out['pinned'], A)
        self.assertEqual(self.c.execute('SELECT COUNT(*) FROM session_pins').fetchone()[0], 1)


if __name__ == '__main__':
    unittest.main()
