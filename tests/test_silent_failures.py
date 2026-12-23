"""The wire-ins that make a delivery failure loud (agent-bus and polar-notify): consecutive-failure counters. Every outside call is a fake; the real alarm never fires (HARNESS_ALARM=0 from _isolate)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolate  # noqa: F401,E402  (role local, temp bus.db, HARNESS_ALARM=0)
import importlib.machinery, importlib.util, json, subprocess, tempfile, unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / 'bin'


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def fake(path, code=0, log=None):
    """A shell script that records its arguments in `log` and exits `code`."""
    Path(path).write_text('#!/bin/sh\n%secho "$@" >> "%s"\nexit %d\n' % ("", log or "/dev/null", code))
    os.chmod(path, 0o755)
    return str(path)


def lines(p):
    try:
        return Path(p).read_text().splitlines()
    except OSError:
        return []


class AgentBusWireTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ab = load('agent_bus_silent', BIN / 'agent-bus')

    def setUp(self):
        d = tempfile.mkdtemp(prefix='streak-')
        p = mock.patch.dict(os.environ, {'AGENT_BUS_DB': os.path.join(d, 'bus.db')})
        p.start()
        self.addCleanup(p.stop)
        self.calls = []
        m = mock.patch.object(self.ab, 'harness_alarm', lambda *a: self.calls.append(a) or True)
        m.start()
        self.addCleanup(m.stop)

    def test_streak_alarms_on_second_failure_and_resets(self):
        ab = self.ab
        self.assertEqual(ab.fail_streak('x', False, 2), 1)
        self.assertEqual(self.calls, [])  # one failure is not an alarm
        self.assertEqual(ab.fail_streak('x', False, 2), 2)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0], 'agent-bus:x')
        self.assertEqual(ab.fail_streak('x', True, 2), 0)
        self.assertEqual(ab.fail_streak('x', False, 2), 1)
        self.assertEqual(len(self.calls), 1)

    def test_wake_card_counts_whole_calls(self):
        with mock.patch.object(self.ab, 'polar_bin', lambda: '/usr/bin/false'):
            self.assertFalse(self.ab.polar_wake_card('t', 'c', 'p'))
            self.assertEqual(self.calls, [])
            self.assertFalse(self.ab.polar_wake_card('t', 'c', 'p'))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0], 'agent-bus:polar-wake-card')
        with mock.patch.object(self.ab, 'polar_bin', lambda: '/usr/bin/true'):
            self.assertTrue(self.ab.polar_wake_card('t', 'c', 'p'))
        with mock.patch.object(self.ab, 'polar_bin', lambda: '/usr/bin/false'):
            self.ab.polar_wake_card('t', 'c', 'p')
        self.assertEqual(len(self.calls), 1)  # the success reset the count

    def test_polar_notice_counts(self):
        class P:  # a failing `sh -c` run: a connection error (exit 255) keeps the streak
            returncode, stderr = 255, 'boom'
        with mock.patch.object(self.ab.subprocess, 'run', lambda *a, **k: P()):
            self.ab.polar_notice('t', 'b', 'sid')
            self.assertEqual(self.calls, [])
            self.ab.polar_notice('t', 'b', 'sid')
        self.assertEqual([c[0] for c in self.calls], ['agent-bus:polar-notice'])

    def test_polar_notice_refusal_is_not_a_streak(self):
        class P:  # a validation refusal: exit 1 with a message, Polar is up
            returncode, stderr = 1, 'ValueError: no evidence'
        with mock.patch.object(self.ab.subprocess, 'run', lambda *a, **k: P()):
            self.ab.polar_notice('t', 'b', 'sid')
            self.ab.polar_notice('t', 'b', 'sid')
        self.assertEqual([c[0] for c in self.calls], ['agent-bus:polar-notice-refused'] * 2)

    def test_laptop_notice_counts(self):
        with mock.patch.object(self.ab.subprocess, 'run', side_effect=OSError('no polar')):
            self.ab.laptop_polar_notice('t', 'b', 'sid')
            self.ab.laptop_polar_notice('t', 'b', 'sid')
        self.assertEqual([c[0] for c in self.calls], ['agent-bus:laptop-polar-notice'])

    def test_harness_alarm_log_only_passes_the_flag(self):
        d = tempfile.mkdtemp(prefix='alarmbin-')
        out = os.path.join(d, 'argv')
        exe = os.path.join(d, 'alarm')
        with open(exe, 'w') as f:
            f.write('#!/bin/sh\necho "$@" > %s\n' % out)
        os.chmod(exe, 0o755)
        m = mock.patch.dict(os.environ, {'HARNESS_ALARM': '', 'HARNESS_ALARM_BIN': exe})
        m.start()
        self.addCleanup(m.stop)
        real = load('agent_bus_silent3', BIN / 'agent-bus')
        self.assertTrue(real.harness_alarm('k', 't', 'x', log_only=True))
        self.assertTrue(open(out).read().startswith('--log-only --key k'))
        self.assertTrue(real.harness_alarm('k', 't', 'x'))
        self.assertTrue(open(out).read().startswith('--key k'))

    def test_harness_alarm_off_switch(self):
        m = mock.patch.dict(os.environ, {'HARNESS_ALARM': '0'})
        m.start()
        self.addCleanup(m.stop)
        real = load('agent_bus_silent2', BIN / 'agent-bus')
        self.assertFalse(real.harness_alarm('k', 't'))


class PolarNotifyWireTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pn = load('polar_notify_silent', BIN / 'polar-notify')

    def setUp(self):
        self.calls = []
        m = mock.patch.object(self.pn, 'alarm', lambda *a: self.calls.append(a) or True)
        m.start()
        self.addCleanup(m.stop)

    def test_list_failure_alarms_on_third_run(self):
        st = {}
        for want in (1, 2):
            self.assertEqual(self.pn.streak(st, 'list_fails', True, 3, 't'), want)
        self.assertEqual(self.calls, [])
        self.pn.streak(st, 'list_fails', True, 3, 't')
        self.assertEqual([c[0] for c in self.calls], ['polar-notify:list_fails'])
        self.assertEqual(self.pn.streak(st, 'list_fails', False, 3, 't'), 0)
        self.assertEqual(st['list_fails'], 0)

    def test_main_counts_list_failures(self):
        d = tempfile.mkdtemp(prefix='pn-')
        with mock.patch.object(self.pn, 'STATE', os.path.join(d, 'state.json')), \
                mock.patch.object(self.pn, 'polar_list', lambda since: None), \
                mock.patch.object(self.pn, 'bus', lambda *a, **k: (0, 'nothing to deliver')), \
                mock.patch.object(self.pn, 'is_server', lambda: False):
            for _ in range(3):
                self.pn.main()
            self.assertEqual(json.load(open(os.path.join(d, 'state.json')))['list_fails'], 3)
        self.assertEqual([c[0] for c in self.calls], ['polar-notify:list_fails'])

    def test_bus_away_old_item_alarms(self):
        d = tempfile.mkdtemp(prefix='pn-')
        old = '2020-01-01T00:00:00Z'
        card = {'id': 'c1', 'title': 't', 'status': 'chosen', 'decided_at': old, 'requester': 'x'}
        st = {'last': '2019-01-01T00:00:00Z', 'pending': {'c1': {'at': old, 'tries': 3}}}
        json.dump(st, open(os.path.join(d, 'state.json'), 'w'))
        with mock.patch.object(self.pn, 'STATE', os.path.join(d, 'state.json')), \
                mock.patch.object(self.pn, 'polar_list', lambda since: [card]), \
                mock.patch.object(self.pn, 'handle', lambda r: (False, 'bus away, pending c1: x')), \
                mock.patch.object(self.pn, 'claim_mail', lambda r, again=False: (True, '')), \
                mock.patch.object(self.pn, 'rescue_revise', lambda *a, **k: []), \
                mock.patch.object(self.pn, 'bus', lambda *a, **k: (0, 'nothing to deliver')), \
                mock.patch.object(self.pn, 'is_server', lambda: False):
            self.pn.main()
        self.assertIn('polar-notify:bus-away', [c[0] for c in self.calls])

    def test_failed_rescue_counts(self):
        d = tempfile.mkdtemp(prefix='pn-')
        with mock.patch.object(self.pn, 'STATE', os.path.join(d, 'state.json')), \
                mock.patch.object(self.pn, 'polar_list', lambda since: []), \
                mock.patch.object(self.pn, 'rescue_revise', lambda *a, **k: ['rescue c1 failed (1): x']), \
                mock.patch.object(self.pn, 'bus', lambda *a, **k: (0, 'nothing to deliver')), \
                mock.patch.object(self.pn, 'is_server', lambda: False):
            for _ in range(3):
                self.pn.main()
        self.assertEqual([c[0] for c in self.calls], ['polar-notify:rescue_fails'])


from test_agent_bus import BusBase, bus  # noqa: E402

S1 = '1' * 8 + '-0000-0000-0000-' + '0' * 12
S2 = '2' * 8 + '-0000-0000-0000-' + '0' * 12


class RefusedRestartTest(BusBase):
    """agent-bus refused_restart_sweep: restart a session that Anthropic refused, after the account switch. Every
    outside call is a fake: no tmux key, no ssh, no resume, no alarm."""

    def setUp(self):
        super().setUp()
        self.acct = os.path.join(self.tmp.name, 'state.json')
        self.typed, self.delivered, self.alarms, self.tmux_up = [], [], [], set()
        self.ssh_cmds, self.screen, self.restart_rc = [], '❯ \n', 0
        patches = [
            mock.patch.dict(os.environ, {'AGENT_BUS_ACCOUNT_STATE': self.acct, 'AGENT_BUS_RESUME_BUDGET': '0'}),
            mock.patch.object(bus, 'deliver_tmux', lambda name, text, stash=False: self.typed.append((name, text)) or 0),
            mock.patch.object(bus, 'ssh', self.fake_ssh),
            mock.patch.object(bus, 'deliver', lambda c, sid, text, **k: self.delivered.append((sid, text, k))
                              or f"met task:deliver-1 of {sid[:8]}; ok: {sid} -> {bus.SERVER_LABEL} task-w{sid[:8]}"),
            mock.patch.object(bus, 'harness_alarm', lambda *a, **kw: self.alarms.append(a) or True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def fake_ssh(self, cmd, timeout=40):
        self.ssh_cmds.append(cmd)
        if 'capture-pane' in cmd:
            return 0, self.screen
        if 'restart.sh' in cmd:
            return self.restart_rc, ''
        for name in self.tmux_up:
            if f"'={name}'" in cmd:
                return 0, ''
        return 1, ''

    def account(self, switch_ago=300, current='pear', blocked_for=0):
        st = {'lastSwitch': int(bus.time.time() - switch_ago), 'current': current,
              'blocked': {current: int(bus.time.time() + blocked_for)} if blocked_for else {'apple': 9999999999}}
        Path(self.acct).write_text(json.dumps(st))

    def session(self, sid, start_ago=600, tmux=None, cwd='/srv/work/repo'):
        t = bus.ago_s(start_ago)
        with self.c:
            self.c.execute("INSERT INTO sessions(session_id, cwd, started_at, last_seen, host, tmux) VALUES(?,?,?,?,?,?)",
                           (sid, cwd, t, t, bus.SERVER_LABEL, tmux or f'task-w{sid[:8]}'))
            self.c.execute("INSERT INTO events VALUES(?,?,?,?)", (t, sid, 'start', '{}'))

    def refuse(self, sid, ago=60):
        with self.c:
            self.c.execute("INSERT INTO events VALUES(?,?,?,?)",
                           (bus.ago_s(ago), sid, 'refused', '{"error": "oauth_org_not_allowed"}'))

    def sweep(self):
        return bus.refused_restart_sweep(self.c)

    def end(self, sid):
        with self.c:
            self.c.execute("UPDATE sessions SET ended_at=? WHERE session_id=?", (bus.now(), sid))

    def test_two_steps_exit_then_resume(self):
        self.account(switch_ago=300)
        self.session(S1, start_ago=600)
        self.refuse(S1, ago=60)
        self.assertEqual(self.sweep(), [])
        self.assertEqual(self.typed, [(f'task-w{S1[:8]}', '/exit')])
        self.assertEqual(self.delivered, [])
        self.assertEqual(self.sweep(), [])  # not ended yet: wait, no second /exit
        self.assertEqual(len(self.typed), 1)
        self.end(S1)
        self.tmux_up.add(f'task-w{S1[:8]}')  # the tmux is still closing: wait
        self.assertEqual(self.sweep(), [])
        self.assertEqual(self.delivered, [])
        self.tmux_up.clear()
        out = self.sweep()
        self.assertEqual(len(self.delivered), 1)
        sid, text, k = self.delivered[0]
        self.assertEqual(sid, S1)
        self.assertIn('rechazó la cuenta', text)
        self.assertTrue(k['ref'].startswith('refused-restart:'))
        self.assertIn('Reinicié', out[0])
        self.assertEqual(len(self.alarms), 1)
        self.assertIn(f'task-w{S1[:8]}', self.alarms[0][2])
        self.assertEqual(self.sweep(), [])  # done: nothing again
        self.assertEqual((len(self.typed), len(self.delivered), len(self.alarms)), (1, 1, 1))

    def test_session_that_worked_after_the_refusal_is_left_alone(self):
        self.account(switch_ago=300)
        self.session(S1, start_ago=600)
        self.refuse(S1, ago=60)
        with self.c:
            bus.touch(self.c, S1, bus.ago_s(10))  # a tool call or a turn end after the refusal
        self.assertEqual(self.sweep(), [])
        self.assertEqual(self.typed, [])

    def test_refusal_without_switch_after_start_is_not_enough(self):
        self.account(switch_ago=900)  # the switch is older than the process
        self.session(S1, start_ago=600)
        self.refuse(S1, ago=60)
        self.sweep()
        self.assertEqual(self.typed, [])

    def test_switch_without_refusal_is_not_enough(self):
        self.account(switch_ago=300)
        self.session(S1, start_ago=600)
        self.sweep()
        self.assertEqual(self.typed, [])
        self.refuse(S1, ago=700)  # a refusal before this process started is old
        self.sweep()
        self.assertEqual(self.typed, [])

    def test_blocked_or_unknown_live_account_is_not_enough(self):
        self.account(switch_ago=300, blocked_for=3600)
        self.session(S1, start_ago=600)
        self.refuse(S1, ago=60)
        self.sweep()
        self.assertEqual(self.typed, [])
        Path(self.acct).write_text(json.dumps({'lastSwitch': int(bus.time.time() - 300)}))  # no current
        self.sweep()
        Path(self.acct).write_text('not json')
        self.sweep()
        self.assertEqual(self.typed, [])

    def test_started_after_switch_and_refused_again_is_not_a_candidate(self):
        self.account(switch_ago=900)
        self.session(S1, start_ago=600)  # resumed on the new account: that account is the bad one
        self.refuse(S1, ago=30)
        self.sweep()
        self.assertEqual(self.typed, [])

    def test_ended_or_parked_row_is_not_a_candidate(self):
        self.account(switch_ago=300)
        self.session(S1, start_ago=600)
        self.refuse(S1, ago=60)
        self.end(S1)
        self.sweep()
        self.assertEqual(self.typed, [])

    def test_resume_budget_holds(self):
        self.account(switch_ago=300)
        self.session(S1, start_ago=600)
        self.session(S2, start_ago=600)
        self.refuse(S1, ago=60)
        self.refuse(S2, ago=50)
        with mock.patch.dict(os.environ, {'AGENT_BUS_RESUME_BUDGET': '1'}):
            self.sweep()
            self.assertEqual(len(self.typed), 1)  # the exit sent takes the one slot
            with self.c:
                self.c.execute("INSERT INTO events VALUES(?,?,?,?)", (bus.now(), 'other', 'wake', '{}'))
            self.end(S1)
            self.sweep()
            self.assertEqual(self.delivered, [])  # budget used: S1 waits for the next pull
            self.assertEqual(len(self.typed), 1)
        self.sweep()
        self.assertEqual(len(self.delivered), 1)

    def test_loop_guard(self):
        self.account(switch_ago=300)
        self.session(S1, start_ago=600)
        with self.c:
            for ago in (1200, 900):
                self.c.execute("INSERT INTO events VALUES(?,?,?,?)", (bus.ago_s(ago), S1, 'refused-exit',
                                                                      json.dumps({'refused_at': bus.ago_s(ago + 5)})))
        self.refuse(S1, ago=60)
        out = self.sweep()
        self.assertEqual(self.typed, [])
        self.assertIn('ya se reinició 2 veces', out[0])
        self.assertEqual(len(self.alarms), 1)
        self.assertEqual(self.sweep(), [])  # told once
        self.assertEqual(len(self.alarms), 1)

    def desk(self, ago=60, error='oauth_org_not_allowed'):
        self.account(switch_ago=300)
        self.session(S1, start_ago=600, tmux='release-desk', cwd='/srv/release-desk')
        with self.c:
            self.c.execute("INSERT INTO events VALUES(?,?,?,?)", (bus.ago_s(ago), S1, 'refused', json.dumps({'error': error})))

    def restarts(self):
        return [c for c in self.ssh_cmds if 'restart.sh' in c]

    def test_release_desk_restarts_with_its_own_script_never_exit_or_resume(self):
        self.desk()
        out = self.sweep()
        self.assertEqual((self.typed, self.delivered), ([], []))  # no /exit, no resume: no second copy
        self.assertEqual(len(self.restarts()), 1)
        self.assertIn('release-desk/restart.sh', self.restarts()[0])
        self.assertIn('con su script', out[0])
        self.assertEqual(len(self.alarms), 1)
        self.sweep()
        self.assertEqual(len(self.restarts()), 1)  # once only

    def test_release_desk_in_a_turn_waits_without_an_alarm(self):
        self.desk()
        self.screen = '✻ Working… (12s · esc to interrupt)\n'
        self.assertEqual(self.sweep(), [])
        self.assertEqual((self.restarts(), self.alarms), ([], []))
        self.screen = '❯ \n'  # the turn ended
        self.sweep()
        self.assertEqual(len(self.restarts()), 1)

    def test_release_desk_script_failure_is_reported_and_not_repeated(self):
        self.desk()
        self.restart_rc = 1
        out = self.sweep()
        self.assertIn('No reinicié', out[0])
        self.sweep()
        self.assertEqual(len(self.restarts()), 1)
        self.assertEqual([a[0] for a in self.alarms], ['agent-bus:refused-restart:pear'])  # the account, no time in it

    def test_the_alarm_does_not_blame_anthropic_for_an_old_login(self):
        self.account(switch_ago=300)
        self.session(S1, start_ago=600)
        with self.c:
            self.c.execute("INSERT INTO events VALUES(?,?,?,?)", (bus.ago_s(60), S1, 'refused',
                                                                  '{"error": "old_account_limit"}'))
        self.sweep()
        self.end(S1)
        out = self.sweep()
        self.assertEqual(self.alarms[-1][1], 'Sesiones movidas a la cuenta activa')
        self.assertNotIn('Anthropic', self.alarms[-1][1] + self.alarms[-1][2] + out[0])
        # a refusal by Anthropic keeps its own title
        self.session(S2, start_ago=600)
        self.refuse(S2, ago=30)
        self.sweep()
        self.end(S2)
        self.sweep()
        self.assertEqual(self.alarms[-1][1], 'Sesiones rechazadas por Anthropic')

    def test_release_desk_later_pulls_do_not_restart_or_report_again(self):
        self.desk()
        self.restart_rc = 1
        for _ in range(4):
            self.sweep()
        self.assertEqual((len(self.restarts()), len(self.alarms)), (1, 1))
        # the desk loop guard marks the event too: no repeat «sin reiniciar»
        with self.c:
            self.c.execute("DELETE FROM events WHERE type LIKE 'refused-%'")
            self.c.execute("INSERT INTO events VALUES(?,?,?,?)", (bus.ago_s(20), S1, 'refused-restart', '{"refused_at": "x"}'))
        before = len(self.alarms)
        for _ in range(3):
            self.sweep()
        self.assertEqual(len(self.alarms), before + 1)

    def test_release_desk_new_process_in_the_same_tmux_is_never_restarted_for_the_old_row(self):
        self.desk()
        with self.c:  # the owner restarted the desk by hand: a new row in the same tmux, after the refusal
            self.c.execute("INSERT INTO sessions(session_id, cwd, started_at, last_seen, host, tmux) VALUES(?,?,?,?,?,?)",
                           (S2, '/srv/release-desk', bus.ago_s(10), bus.ago_s(5), bus.SERVER_LABEL, 'release-desk'))
        self.assertEqual(self.sweep(), [])
        self.assertEqual((self.restarts(), self.alarms), ([], []))
        self.sweep()
        self.assertEqual(self.restarts(), [])  # marked: left alone for good

    def test_old_account_limit_restarts_a_session_with_the_same_conversation(self):
        self.account(switch_ago=300)
        self.session(S1, start_ago=600)
        with self.c:
            self.c.execute("INSERT INTO events VALUES(?,?,?,?)", (bus.ago_s(60), S1, 'refused',
                                                                  '{"error": "old_account_limit"}'))
        self.sweep()
        self.assertEqual(self.typed, [(f'task-w{S1[:8]}', '/exit')])
        self.end(S1)
        out = self.sweep()
        sid, text, k = self.delivered[0]  # deliver resumes the same session id (and its recorded model)
        self.assertEqual(sid, S1)
        self.assertIn('misma conversación', text)
        self.assertIn('Reinicié', out[0])

    def test_old_account_limit_leaves_alone_a_session_started_after_the_switch(self):
        self.account(switch_ago=900)  # it already runs on the live login
        self.session(S1, start_ago=600)
        with self.c:
            self.c.execute("INSERT INTO events VALUES(?,?,?,?)", (bus.ago_s(30), S1, 'refused',
                                                                  '{"error": "old_account_limit"}'))
        self.sweep()
        self.assertEqual(self.typed, [])

    def test_old_account_limit_hook_event_is_recorded(self):
        self.hook({'session_id': S1, 'hook_event_name': 'StopFailure', 'error': 'old_account_limit'})
        data = json.loads(self.c.execute("SELECT data FROM events WHERE type='refused'").fetchone()[0])
        self.assertEqual(data['error'], 'old_account_limit')

    def test_no_close_after_exit_is_reported_not_forced(self):
        self.account(switch_ago=300)
        self.session(S1, start_ago=600)
        self.refuse(S1, ago=600 - 10)
        with self.c:
            self.c.execute("INSERT INTO events VALUES(?,?,?,?)", (bus.ago_s(400), S1, 'refused-exit',
                                                                  json.dumps({'refused_at': bus.ago_s(590)})))
        out = self.sweep()
        self.assertIn('no se cerró', out[0])
        self.assertEqual((self.typed, self.delivered), ([], []))

    def test_laptop_row_is_not_touched(self):
        self.account(switch_ago=300)
        self.session(S1, start_ago=600)
        with self.c:
            self.c.execute("UPDATE sessions SET host='local' WHERE session_id=?", (S1,))
        self.refuse(S1, ago=60)
        self.assertEqual(self.sweep(), [])
        self.assertEqual(self.typed, [])

    def test_hook_records_refusal_and_start(self):
        bus.hook(json.dumps({'session_id': S1, 'hook_event_name': 'SessionStart', 'cwd': self.tmp.name,
                             'source': 'resume'}), host=bus.SERVER_LABEL, tmux='task-w11111111', c=self.c)
        bus.hook(json.dumps({'session_id': S1, 'hook_event_name': 'SessionStart', 'cwd': self.tmp.name,
                             'source': 'compact'}), host=bus.SERVER_LABEL, tmux='task-w11111111', c=self.c)
        self.hook({'session_id': S1, 'hook_event_name': 'StopFailure', 'error': 'oauth_org_not_allowed'})
        self.hook({'session_id': S1, 'hook_event_name': 'StopFailure', 'error': 'rate_limit'})
        types = [r[0] for r in self.c.execute("SELECT type FROM events WHERE session_id=? ORDER BY rowid", (S1,))]
        self.assertEqual(types.count('start'), 1)  # a compact is the same process
        self.assertEqual(types.count('refused'), 1)
        data = json.loads(self.c.execute("SELECT data FROM events WHERE type='refused'").fetchone()[0])
        self.assertEqual(data['error'], 'oauth_org_not_allowed')
        for raw in ('not json', '[]', '{}', '{"hook_event_name": "StopFailure"}'):
            self.hook(None, raw=raw)  # asserts exit 0


if __name__ == '__main__':
    unittest.main()
