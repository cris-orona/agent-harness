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


C = 'cccccccc-0000-0000-0000-000000000003'
D = 'dddddddd-0000-0000-0000-000000000004'


class PinFollowsSessionTest(PinBase):
    """A pin follows its session to the successor (handoff, /clear, fresh wake) and the pull sweep is the safety net."""

    def add_session(self, sid, handoff_from=None, ended=False, parked=False, started='2026-12-01T10:00:00Z', ended_at=None):
        with self.c:
            self.c.execute("INSERT OR REPLACE INTO sessions(session_id, pane, cwd, started_at, last_seen, ended_at, parked_at, "
                           "handoff_from) VALUES(?,?,?,?,?,?,?,?)",
                           (sid, '', self.tmp.name, started, bus.now(), (ended_at or started) if ended else None,
                            started if parked else None, handoff_from))

    def pins(self):
        return {r['session_id']: r['label'] for r in self.c.execute('SELECT session_id, label FROM session_pins')}

    def pin(self, sid, label='Main work', at='2026-12-01T09:00:00Z'):
        with self.c:
            self.c.execute('INSERT INTO session_pins(session_id, label, at) VALUES(?,?,?)', (sid, label, at))

    def test_handoff_moves_the_pin(self):
        self.pin(A)
        code, msg = bus.handoff(self.c, A, 'x', 'note', new_sid=C, allow_dirty=True, spawn=False)
        self.assertEqual(code, 0, msg)
        self.assertEqual(self.pins(), {C: 'Main work'})
        self.assertEqual(self.c.execute('SELECT at FROM session_pins').fetchone()[0], '2026-12-01T09:00:00Z')

    def test_clear_moves_the_pin_and_does_not_call_herdr(self):
        self.pin(A)
        with self.c:
            self.c.execute("UPDATE sessions SET pane='w1:p1' WHERE session_id=?", (A,))
        bus.hook(json.dumps({'session_id': C, 'hook_event_name': 'SessionStart', 'cwd': self.tmp.name, 'source': 'clear'}),
                 pre={'pane': 'w1:p1', 'cwd': self.tmp.name}, c=self.c)
        self.assertEqual(self.pins(), {C: 'Main work'})
        self.assertEqual(self.calls, [])  # the tab keeps its label across a /clear; no Herdr call under the write lock

    def test_clear_with_a_tab_error_still_moves_the_pin(self):
        self.pin(A)
        with self.c:
            self.c.execute("UPDATE sessions SET pane='w1:p1' WHERE session_id=?", (A,))

        def boom(*a, **k):
            raise RuntimeError('herdr down')
        with mock.patch.object(bus, 'tab_of_pane', boom):
            bus.hook(json.dumps({'session_id': C, 'hook_event_name': 'SessionStart', 'cwd': self.tmp.name, 'source': 'clear'}),
                     pre={'pane': 'w1:p1', 'cwd': self.tmp.name}, c=self.c)
        self.assertEqual(self.pins(), {C: 'Main work'})
        self.assertEqual(self.c.execute('SELECT ended_at IS NOT NULL FROM sessions WHERE session_id=?', (A,)).fetchone()[0], 1)

    def end(self, sid, at):
        with self.c:
            self.c.execute('UPDATE sessions SET ended_at=? WHERE session_id=?', (at, sid))

    def test_sweep_deletes_the_pin_of_an_ended_session_with_no_successor_after_the_grace_period(self):
        self.pin(A)
        self.end(A, bus.ago(8))
        self.assertEqual(bus.pin_sweep(self.c), 1)
        self.assertEqual(self.pins(), {})

    def test_sweep_keeps_the_pin_of_a_session_ended_inside_the_grace_period_and_writes_nothing(self):
        self.pin(A)
        self.end(A, bus.ago(1))
        stmts = []
        self.c.set_trace_callback(stmts.append)
        self.assertEqual(bus.pin_sweep(self.c), 0)
        self.c.set_trace_callback(None)
        self.assertEqual(self.pins(), {A: 'Main work'})
        self.assertFalse([x for x in stmts if x.split()[0].upper() in ('BEGIN', 'INSERT', 'UPDATE', 'DELETE')], stmts)

    def test_pin_survives_a_reboot_and_the_session_coming_back_with_the_same_id(self):
        self.pin(A)
        self.end(A, bus.now())  # dead_sweep / SessionEnd after a reboot
        bus.pull(self.c)
        self.assertEqual(self.pins(), {A: 'Main work'})
        bus.hook(json.dumps({'session_id': A, 'hook_event_name': 'SessionStart', 'cwd': self.tmp.name, 'source': 'resume'}),
                 pre={'pane': 'w1:p1', 'cwd': self.tmp.name}, c=self.c)
        self.assertIsNone(self.c.execute('SELECT ended_at FROM sessions WHERE session_id=?', (A,)).fetchone()[0])
        self.assertEqual(self.run_cli('pins', '--ids').split(), [A])

    def test_sweep_deletes_a_pin_with_no_session_row_only_after_the_grace_period(self):
        self.pin('f0000000-0000-0000-0000-00000000000f', at=bus.ago(1))
        self.pin('e0000000-0000-0000-0000-00000000000e', at=bus.ago(8))
        self.assertEqual(bus.pin_sweep(self.c), 1)
        self.assertEqual(list(self.pins()), ['f0000000-0000-0000-0000-00000000000f'])

    def test_sweep_moves_the_pin_to_the_live_last_successor_of_a_chain(self):
        self.add_session(A, ended=True)
        self.add_session(C, handoff_from=A, ended=True, started='2026-12-01T11:00:00Z')
        self.add_session(D, handoff_from=C, started='2026-12-01T12:00:00Z')
        self.pin(A)
        self.panes = {D: 'w9:p9'}
        self.assertEqual(bus.pin_sweep(self.c), 1)
        self.assertEqual(self.pins(), {D: 'Main work'})
        self.assertEqual(self.calls, [('tab', 'rename', 'w9:t9', '\U0001F4CC Main work')])

    def test_sweep_follows_a_clear_without_handoff_from(self):
        self.add_session(A, ended=True)
        self.add_session(C)
        bus.event(self.c, A, 'cleared-into', {'to': C})
        self.c.commit()
        self.pin(A)
        bus.pin_sweep(self.c)
        self.assertEqual(self.pins(), {C: 'Main work'})

    def test_sweep_keeps_the_pin_of_a_live_session(self):
        self.add_session(C, handoff_from=A, started='2026-12-01T11:00:00Z')  # A has a successor but A is not ended
        self.pin(A)
        self.assertEqual(bus.pin_sweep(self.c), 0)
        self.assertEqual(self.pins(), {A: 'Main work'})

    def test_sweep_keeps_the_pin_of_a_parked_session(self):
        self.add_session(C, ended=True, parked=True)
        self.pin(C)
        self.assertEqual(bus.pin_sweep(self.c), 0)
        self.assertEqual(self.pins(), {C: 'Main work'})

    def test_sweep_does_nothing_on_an_empty_table(self):
        n = []
        self.c.set_trace_callback(n.append)
        self.assertEqual(bus.pin_sweep(self.c), 0)
        self.c.set_trace_callback(None)
        self.assertEqual(len(n), 1)  # one cheap read, no write

    def test_sweep_moves_the_pin_to_an_ended_last_successor_and_deletes_it_after_the_grace_period(self):
        self.add_session(A, ended=True, ended_at=bus.ago(9))
        self.add_session(C, handoff_from=A, ended=True, started='2026-12-01T11:00:00Z', ended_at=bus.ago(1))
        self.pin(A)
        self.assertEqual(bus.pin_sweep(self.c), 1)
        self.assertEqual(self.pins(), {C: 'Main work'})  # the owner may resume C
        self.assertEqual(self.calls, [])  # C is gone: no tab rename
        self.end(C, bus.ago(8))
        self.assertEqual(bus.pin_sweep(self.c), 1)
        self.assertEqual(self.pins(), {})

    def test_sweep_tab_error_does_not_fail_and_the_pin_moves(self):
        self.add_session(A, ended=True)
        self.add_session(C, handoff_from=A, started='2026-12-01T11:00:00Z')
        self.pin(A)
        self.panes = {C: 'w9:p9'}

        def boom(*a, **k):
            raise RuntimeError('herdr down')
        with mock.patch.object(bus, 'herdr', boom):
            self.assertEqual(bus.pin_sweep(self.c), 1)
        self.assertEqual(self.pins(), {C: 'Main work'})

    def test_successor_with_its_own_pin_keeps_its_row(self):
        self.add_session(A, ended=True)
        self.add_session(C, handoff_from=A, started='2026-12-01T11:00:00Z')
        self.pin(A, 'old label')
        self.pin(C, 'own label')
        self.assertEqual(bus.pin_sweep(self.c), 1)
        self.assertEqual(self.pins(), {C: 'own label'})

    def test_handoff_with_a_pinned_successor_id_does_not_crash(self):
        self.pin(A, 'old label')
        self.pin(C, 'own label')
        code, msg = bus.handoff(self.c, A, 'x', 'note', new_sid=C, allow_dirty=True, spawn=False)
        self.assertEqual(code, 0, msg)
        self.assertEqual(self.pins(), {C: 'own label'})

    def test_pull_runs_the_sweep(self):
        self.pin(A)
        self.end(A, bus.ago(8))
        bus.pull(self.c)
        self.assertEqual(self.pins(), {})


class PinOnResumeTest(PinBase):
    """A pinned session that comes back with its own id in a new laptop tab (deliver / wake) gets the pin mark again."""

    def setUp(self):
        super().setUp()
        with self.c:
            self.c.execute("UPDATE sessions SET ended_at=?, cwd=? WHERE session_id=?", (bus.now(), self.tmp.name, A))
            self.c.execute("INSERT INTO waits(session_id, kind, key, about, created_at, met_at) VALUES(?,?,?,?,?,?)",
                           (A, 'task', 't-a', 'task t-a', bus.now(), bus.now()))
        self.herdr_fail = False

        def herdr(*a, **k):
            self.calls.append(a)
            if self.herdr_fail and a[:2] == ('tab', 'rename'):
                raise RuntimeError('herdr down')
            return ''

        def herdr_json(*a):
            if a[:2] == ('tab', 'create'):
                return {'tab': {'tab_id': 'w9:t6'}}
            if a[:2] == ('pane', 'list'):
                return {'panes': [{'tab_id': 'w9:t6', 'pane_id': 'w9:p6'}]}
            return {}
        for target, repl in (('herdr', herdr), ('herdr_json', herdr_json), ('live_agent_panes', lambda: {}),
                             ('transcript_file', lambda sid: os.path.join(self.tmp.name, 'none.jsonl')), ('move_to_server', lambda c, sid, s: (False, 'test')),
                             ('prepare_start', lambda cwd, home=None: (self.tmp.name, '')),
                             ('start_in_pane', lambda *a, **k: 'ok'), ('work_space', lambda create=True: 'w9'),
                             ('tab_position', lambda tab: '6'), ('log_line', lambda *a, **k: None)):
            q = mock.patch.object(bus, target, repl)
            q.start()
            self.addCleanup(q.stop)

    def resume(self):
        s = self.c.execute('SELECT * FROM sessions WHERE session_id=?', (A,)).fetchone()
        ws = self.c.execute('SELECT * FROM waits WHERE session_id=?', (A,)).fetchall()
        return bus._wake_one(self.c, A, s, ws, ready_timeout=1, poll=0)

    def renames(self):
        return [a for a in self.calls if a[:2] == ('tab', 'rename')]

    def test_pinned_session_resumed_in_a_new_tab_gets_the_pin_mark(self):
        with self.c:
            self.c.execute("INSERT INTO session_pins(session_id, label, at) VALUES(?,?,?)", (A, 'Main UI', bus.now()))
        ok, msg = self.resume()
        self.assertTrue(ok, msg)
        self.assertEqual(self.renames(), [('tab', 'rename', 'w9:t6', '\U0001F4CC Main UI')])

    def test_unpinned_session_resumed_is_not_renamed(self):
        ok, msg = self.resume()
        self.assertTrue(ok, msg)
        self.assertEqual(self.renames(), [])

    def test_herdr_error_in_the_rename_does_not_fail_the_resume(self):
        with self.c:
            self.c.execute("INSERT INTO session_pins(session_id, label, at) VALUES(?,?,?)", (A, 'Main UI', bus.now()))
        self.herdr_fail = True
        ok, msg = self.resume()
        self.assertTrue(ok, msg)
        self.assertEqual(len(self.renames()), 1)


class PinOnRegisterTest(PinBase):
    """The bus learns a new pane for a session (server-tasks tidy move, reconcile): the new tab gets the pin mark."""

    def setUp(self):
        super().setUp()
        q = mock.patch.object(bus, 'tab_of_pane', lambda pane: {'w1:p1': 'w1:t1', 'w5:p5': 'w5:t5'}.get(pane))
        q.start()
        self.addCleanup(q.stop)
        self.panes = {A: 'w1:p1'}  # a stale agent list: it still shows the old pane
        with self.c:
            self.c.execute("UPDATE sessions SET pane='w1:p1' WHERE session_id=?", (A,))

    def pin(self):
        with self.c:
            self.c.execute("INSERT INTO session_pins(session_id, label, at) VALUES(?,?,?)", (A, 'Main UI', bus.now()))

    def renames(self):
        return [a for a in self.calls if a[:2] == ('tab', 'rename')]

    def test_new_pane_of_a_pinned_session_renames_the_tab_of_that_pane(self):
        self.pin()
        self.assertEqual(self.run_cli('register', '--session', A, '--pane', 'w5:p5').strip(), 'ok')
        self.assertEqual(self.renames(), [('tab', 'rename', 'w5:t5', '\U0001F4CC Main UI')])

    def test_unpinned_session_is_not_renamed(self):
        self.run_cli('register', '--session', A, '--pane', 'w5:p5')
        self.assertEqual(self.renames(), [])

    def test_same_pane_or_no_pane_is_not_renamed(self):
        self.pin()
        self.run_cli('register', '--session', A, '--pane', 'w1:p1')
        self.run_cli('register', '--session', A, '--title', 'x')
        self.assertEqual(self.renames(), [])

    def test_viewer_of_a_mac_server_session_is_not_renamed(self):
        self.pin()
        self.run_cli('register', '--session', A, '--host', 'server', '--pane', 'w5:p5')
        self.assertEqual(self.renames(), [])

    def test_herdr_error_does_not_fail_register(self):
        self.pin()

        def boom(*a, **k):
            raise RuntimeError('herdr down')
        with mock.patch.object(bus, 'herdr', boom):
            self.assertEqual(self.run_cli('register', '--session', A, '--pane', 'w5:p5').strip(), 'ok')
        self.assertEqual(self.c.execute('SELECT pane FROM sessions WHERE session_id=?', (A,)).fetchone()[0], 'w5:p5')

    def test_pin_mark_tab_prefers_the_given_pane_over_a_stale_agent_list(self):
        self.pin()
        bus.pin_mark_tab(self.c, A, pane='w5:p5')
        self.assertEqual(self.renames(), [('tab', 'rename', 'w5:t5', '\U0001F4CC Main UI')])


if __name__ == '__main__':
    unittest.main()
