"""agent-bus CLI and hook tests (temp DB)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolate  # noqa: F401,E402  (role local, temp bus.db)
import time, uuid, sqlite3, importlib.machinery, importlib.util, shlex, shutil, io, json, os, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

PATH = Path(__file__).resolve().parents[1] / "bin/agent-bus"
loader = importlib.machinery.SourceFileLoader('agent_bus', str(PATH))
spec = importlib.util.spec_from_loader('agent_bus', loader)
bus = importlib.util.module_from_spec(spec)
loader.exec_module(bus)

A, B = 'a' * 8 + '-0000-0000-0000-' + '0' * 12, 'b' * 8 + '-0000-0000-0000-' + '0' * 12
NEW = 'c' * 8 + '-0000-0000-0000-' + '0' * 12


class BusBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ['AGENT_BUS_DB'] = os.path.join(self.tmp.name, 'bus.db')
        os.environ['AGENT_BUS_NO_MOVE'] = '1'  # only MoveToServerTest turns moves on
        self.c = bus.connect()
        for s in (A, B):
            with self.c:
                bus.touch(self.c, s)

    def tearDown(self):
        self.c.close()
        self.tmp.cleanup()

    def with_transcripts(self):
        """Each session has a transcript here. A laptop resume needs one since 2026-11-26 (no_transcript_stop), and
        the test ids have none in ~/.claude/projects."""
        def tf(sid):
            p = os.path.join(self.tmp.name, f'{sid}.jsonl')
            open(p, 'a').close()
            return p
        p = mock.patch.object(bus, 'transcript_file', tf)
        p.start()
        self.addCleanup(p.stop)

    def hook(self, payload, raw=None):
        env = dict(os.environ, HERDR_PANE_ID='w1:p1')
        r = subprocess.run([sys.executable, str(PATH), 'hook'], input=raw if raw is not None else json.dumps(payload),
                           capture_output=True, text=True, env=env, timeout=5)
        self.assertEqual(r.returncode, 0)
        return r

    def cli(self, *a):
        env = dict(os.environ)
        r = subprocess.run([sys.executable, str(PATH), *a], capture_output=True, text=True, env=env, timeout=5)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout



class BusTest(BusBase):
    def test_claim_and_owners_order(self):
        with self.c:
            bus.claim(self.c, 'pr', 'app-db#1', A, 'also')
            bus.claim(self.c, 'pr', 'app-db#1', B, 'primary')
        o = bus.owners(self.c, 'pr', 'app-db#1')
        self.assertEqual([x['session_id'] for x in o], [B, A])
        self.assertEqual(o[0]['role'], 'primary')

    def test_owners_dm_gives_the_sessions_that_asked_in_that_dm(self):
        with self.c:
            bus.claim(self.c, 'thread', 'DAAA:1795000001.000100', A, 'primary')
            bus.claim(self.c, 'thread', 'DAAA:1795000900.000100', B, 'primary')
            bus.claim(self.c, 'thread', 'DAAA:1795000950.000100', B, 'primary')
            bus.claim(self.c, 'thread', 'DAAAB:1795000990.000100', A, 'primary')
            bus.claim(self.c, 'thread', 'CAAA:1795000990.000100', A, 'primary')
            self.c.execute("UPDATE claims SET at='2026-01-01T00:00:01Z' WHERE key='DAAA:1795000001.000100'")
            self.c.execute("UPDATE claims SET at=? WHERE key='DAAA:1795000900.000100'", (bus.ago(1),))
        o = bus.owners(self.c, 'dm', 'DAAA')
        self.assertEqual([(x['session_id'], x['key']) for x in o], [(B, 'DAAA:1795000950.000100')])
        self.assertEqual([x['session_id'] for x in bus.owners(self.c, 'dm', 'DAAAB')], [A])
        self.assertEqual(bus.owners(self.c, 'dm', 'CAAA'), [])
        self.assertEqual(bus.owners(self.c, 'dm', "DAAA' OR 1=1"), [])

    def test_owners_all_also_gives_the_claims_of_old_sessions(self):
        with self.c:
            bus.claim(self.c, 'thread', 'mail:T1', A)
            self.c.execute("UPDATE sessions SET last_seen='2020-01-01T00:00:00Z', ended_at='2020-01-01T00:00:00Z' "
                           "WHERE session_id=?", (A,))
        self.assertEqual(bus.owners(self.c, 'thread', 'mail:T1'), [])
        self.assertEqual([o['session_id'] for o in bus.owners(self.c, 'thread', 'mail:T1', True)], [A])
        self.assertEqual(json.loads(self.cli('owners', 'thread', 'mail:T1')), [])
        self.assertEqual(json.loads(self.cli('owners', 'thread', 'mail:T1', '--all'))[0]['session_id'], A)

    def test_claim_no_touch_leaves_a_closed_session_closed(self):
        with self.c:
            self.c.execute("UPDATE sessions SET last_seen='2026-01-01T00:00:00Z', ended_at='2026-01-02T00:00:00Z' "
                           "WHERE session_id=?", (A,))
        self.cli('claim', 'thread', 'mail:T1', '--session', A, '--no-touch')
        row = self.c.execute('SELECT last_seen, ended_at FROM sessions WHERE session_id=?', (A,)).fetchone()
        self.assertEqual((row['last_seen'], row['ended_at']), ('2026-01-01T00:00:00Z', '2026-01-02T00:00:00Z'))
        self.assertEqual([o['session_id'] for o in bus.owners(self.c, 'thread', 'mail:T1', True)], [A])
        self.cli('claim', 'thread', 'mail:T2', '--session', A)  # the plain claim still marks the session live
        self.assertIsNone(self.c.execute('SELECT ended_at FROM sessions WHERE session_id=?', (A,)).fetchone()[0])

    def test_new_primary_demotes_old(self):
        with self.c:
            bus.claim(self.c, 'topic', 'x', A)
            bus.claim(self.c, 'topic', 'x', B)
        roles = {x['session_id']: x['role'] for x in bus.owners(self.c, 'topic', 'x')}
        self.assertEqual(roles, {A: 'also', B: 'primary'})

    def test_release_and_notmine(self):
        with self.c:
            bus.claim(self.c, 'thread', 'C1:1.2', A)
        self.cli('notmine', 'thread', 'C1:1.2', '--session', A)
        self.assertEqual(bus.owners(self.c, 'thread', 'C1:1.2'), [])
        ev = json.loads(self.cli('events'))
        self.assertEqual(ev[0]['session_id'], A)
        self.assertEqual(json.loads(ev[0]['data'])['key'], 'C1:1.2')

    def test_stale_and_ended_skipped(self):
        with self.c:
            bus.claim(self.c, 'pr', 'sales#9', A)
            self.c.execute("UPDATE sessions SET last_seen='2020-01-01T00:00:00Z' WHERE session_id=?", (A,))
        self.assertEqual(bus.owners(self.c, 'pr', 'sales#9'), [])
        with self.c:
            bus.touch(self.c, A)
            self.c.execute("UPDATE sessions SET ended_at='2020-01-01T00:00:00Z' WHERE session_id=?", (A,))
        self.assertEqual(bus.owners(self.c, 'pr', 'sales#9'), [])
        with self.c:
            self.c.execute("UPDATE sessions SET ended_at=? WHERE session_id=?", (bus.now(), A))
        self.assertEqual(len(bus.owners(self.c, 'pr', 'sales#9')), 1)

    def test_cli_claim_owners_who(self):
        self.cli('claim', 'pr', 'supply#5', '--session', A)
        self.cli('claim', 'pr', 'supply#5', '--session', B, '--role', 'also')
        o = json.loads(self.cli('owners', 'pr', 'supply#5'))
        self.assertEqual([x['role'] for x in o], ['primary', 'also'])
        self.assertEqual(json.loads(self.cli('who', A))[0]['key'], 'supply#5')
        self.assertIn(A, self.cli('sessions'))

    def test_hook_malformed_exits_zero(self):
        for raw in ('', 'not json', '[]', '{"hook_event_name":"PostToolUse"}', 'null'):
            self.hook(None, raw)

    def test_hook_session_lifecycle(self):
        sid = 'c' * 8 + '-0000-0000-0000-' + '0' * 12
        self.hook({'session_id': sid, 'hook_event_name': 'SessionStart', 'cwd': self.tmp.name})
        r = self.c.execute('SELECT * FROM sessions WHERE session_id=?', (sid,)).fetchone()
        self.assertEqual(r['pane'], 'w1:p1')
        self.hook({'session_id': sid, 'hook_event_name': 'UserPromptSubmit'})
        self.hook({'session_id': sid, 'hook_event_name': 'Stop'})
        self.hook({'session_id': sid, 'hook_event_name': 'SessionEnd'})
        r = self.c.execute('SELECT * FROM sessions WHERE session_id=?', (sid,)).fetchone()
        self.assertTrue(r['ended_at'])

    def test_hook_branch_claim(self):
        repo = os.path.join(self.tmp.name, 'myrepo')
        subprocess.run(['git', 'init', '-q', '-b', 'feat/x', repo], check=True)
        self.hook({'session_id': A, 'hook_event_name': 'SessionStart', 'cwd': repo})
        self.assertEqual(bus.owners(self.c, 'branch', 'myrepo:feat/x')[0]['session_id'], A)

    def bash(self, sid, cmd, resp=''):
        self.hook({'session_id': sid, 'hook_event_name': 'PostToolUse', 'tool_name': 'Bash',
                   'tool_input': {'command': cmd}, 'tool_response': {'stdout': resp}})

    def test_gh_pr_create(self):
        self.bash(A, 'gh pr create --draft --title x', 'https://github.com/your-org/app-db/pull/2601\n')
        o = bus.owners(self.c, 'pr', 'app-db#2601')
        self.assertEqual((o[0]['session_id'], o[0]['role']), (A, 'primary'))

    def test_extra_repo_matches_but_other_repo_of_same_owner_and_third_owner_do_not(self):
        with mock.patch.dict(os.environ, {'AGENT_BUS_GH_EXTRA_REPOS': 'acme-user/widget'}):  # the hook runs in a subprocess
            self.bash(A, 'gh pr create', 'https://github.com/acme-user/widget/pull/514\n')
            self.assertEqual(bus.owners(self.c, 'pr', 'widget#514')[0]['session_id'], A)
            self.bash(B, 'gh pr checks 9 --repo acme-user/widget')
            self.assertEqual(bus.owners(self.c, 'pr', 'widget#9')[0]['session_id'], B)
            self.bash(A, 'gh pr create', 'https://github.com/acme-user/other/pull/5\n')
            self.bash(A, 'gh pr create', 'https://github.com/someone/widget/pull/6\n')
            self.bash(A, 'gh pr checks 7 --repo acme-user/widget-x')
            self.bash(A, 'gh pr checks 8 --repo someone/widget')
            self.assertEqual(self.c.execute("SELECT count(*) FROM claims WHERE kind='pr'").fetchone()[0], 2)

    def test_gh_pr_create_without_url_does_nothing(self):
        self.bash(A, 'gh pr create', 'error')
        self.assertEqual(self.c.execute('SELECT count(*) FROM claims').fetchone()[0], 0)

    def test_gh_pr_follow(self):
        self.bash(A, 'gh pr checks 77 --repo your-org/sales')
        self.bash(B, 'cd x && gh pr view 77 --repo your-org/sales --json state')
        roles = {x['session_id']: x['role'] for x in bus.owners(self.c, 'pr', 'sales#77')}
        self.assertEqual(roles, {A: 'primary', B: 'also'})

    def test_polar_ask_thread(self):
        self.bash(A, 'polar ask reply --channel C0000000001 --thread 1795032901.251529 --title t --text-file f')
        self.assertEqual(bus.owners(self.c, 'thread', 'C0000000001:1795032901.251529')[0]['session_id'], A)
        self.bash(B, 'polar ask decision --title t')  # no channel: no claim
        self.assertEqual(self.c.execute("SELECT count(*) FROM claims WHERE session_id=?", (B,)).fetchone()[0], 0)

    def test_sync_polar(self):
        rows = [
            {'id': '1', 'kind': 'reply', 'requester': A + ' w4:p2VK', 'target_channel': 'D1', 'target_thread_ts': '1.1'},
            {'id': '2', 'kind': 'reply', 'requester': B + ' w4:p1', 'result_json': json.dumps({'channel': 'C2', 'ts': '2.2'})},
            {'id': '3', 'kind': 'reply', 'requester': A + ' w4:p2VK',
             'permalink': 'https://example.slack.com/archives/D0000000001/p1795039194527849?thread_ts=1795038533.739559&cid=D0000000001'},
            {'id': '4', 'kind': 'decision', 'requester': 'release-desk b-1'},
            {'id': '5', 'kind': 'reply', 'requester': 'claude 02de09d3 (setup)'},
        ]
        text = '\n'.join(json.dumps(r) for r in rows) + '\nnot json\n'
        self.assertEqual(bus.sync_polar(self.c, text), 3)
        self.assertEqual(bus.sync_polar(self.c, text), 0)  # idempotent
        self.assertEqual(bus.owners(self.c, 'thread', 'D1:1.1')[0]['session_id'], A)
        self.assertEqual(bus.owners(self.c, 'thread', 'C2:2.2')[0]['session_id'], B)
        self.assertEqual(bus.owners(self.c, 'thread', 'D0000000001:1795038533.739559')[0]['session_id'], A)


class ParkTest(BusBase):
    def setUp(self):
        super().setUp()
        self.with_transcripts()

    def repo(self, dirty=False):
        d = os.path.join(self.tmp.name, 'wt')
        subprocess.run(['git', 'init', '-q', d], check=True)
        if dirty:
            open(os.path.join(d, 'f'), 'w').write('x')
        with self.c:
            self.c.execute('UPDATE sessions SET cwd=?, pane=?, title=? WHERE session_id=?', (d, 'w4:p1', 'Alex tariff work', A))
        return d

    def fake_herdr(self):
        calls = []
        def fake(*a, timeout=15):
            calls.append(a)
            if a[:2] == ('tab', 'create'):
                return json.dumps({'result': {'tab': {'tab_id': 'w4:t9'}}})
            if a[:2] == ('pane', 'list'):
                return json.dumps({'result': {'panes': [{'pane_id': 'w4:p1', 'tab_id': 'w4:t1'}, {'pane_id': 'w4:p9', 'tab_id': 'w4:t9'}]}})
            if a[:2] == ('pane', 'read'):
                return '❯ '
            return ''
        bus.herdr = fake
        bus.schedule_tab_close = lambda tab, delay=15: calls.append(('close', tab))
        bus.time = __import__('types').SimpleNamespace(**{k: getattr(__import__('time'), k) for k in dir(__import__('time')) if not k.startswith('_')})
        bus.time.sleep = lambda s: None
        return calls

    def test_park_refuses_without_wait(self):
        self.repo()
        r = subprocess.run([sys.executable, str(PATH), 'park', '--session', A, '--about', 'x', '--note-file', '-'],
                           input='n', capture_output=True, text=True, timeout=5)
        self.assertEqual(r.returncode, 2)
        self.assertIn('at least one', r.stderr)

    def test_park_refuses_dirty_then_allows(self):
        self.repo(dirty=True)
        quiet = os.path.join(self.tmp.name, 'quiet-bin')  # the CLI lists open Polar cards first: an empty list
        os.makedirs(quiet)
        with open(os.path.join(quiet, 'polar'), 'w') as fh:
            fh.write('#!/bin/sh\nexit 0\n')
        os.chmod(os.path.join(quiet, 'polar'), 0o755)
        env = dict(os.environ, PATH=quiet + os.pathsep + os.environ['PATH'])
        r = subprocess.run([sys.executable, str(PATH), 'park', '--session', A, '--wait', 'person:Alex', '--about', 'x', '--note-file', '-'],
                           input='n', capture_output=True, text=True, timeout=5, env=env)
        self.assertEqual(r.returncode, 2)
        self.assertIn('uncommitted', r.stderr)
        self.assertIsNone(self.c.execute('SELECT parked_at FROM sessions WHERE session_id=?', (A,)).fetchone()[0])
        calls = self.fake_herdr()
        code, msg = bus.park(self.c, A, ['person:Alex'], 'x', 'note', allow_dirty=True, polar_fn=lambda sid: [])
        self.assertEqual(code, 0)
        self.assertIn(('close', 'w4:t1'), calls)

    def park(self, specs, about='tariff reply'):
        self.repo()
        calls = self.fake_herdr()
        code, msg = bus.park(self.c, A, specs, about, 'next: apply tariff')
        self.assertEqual(code, 0, msg)
        return calls

    def msg(self, **kw):
        m = {'ts': str(__import__('time').time() + 5), 'channel': 'D1', 'sender': 'Alex', 'is_dm': True, 'text': 'ok go ahead'}
        m.update(kw)
        return m

    def test_park_stores_waits_and_note(self):
        self.park(['person:Alex', 'time:+2h', 'prod:sales#5'])
        self.assertEqual(self.c.execute('SELECT count(*) FROM waits').fetchone()[0], 3)
        self.assertTrue(self.c.execute('SELECT parked_at FROM sessions WHERE session_id=?', (A,)).fetchone()[0])
        self.assertEqual(self.cli('note', A).strip(), 'next: apply tariff')

    def test_polar_wait_kind_validation(self):
        self.assertEqual(bus.parse_wait('polar:ABCDEF012345'), ('polar', 'abcdef012345'))
        for bad in ('polar:xyz', 'polar:abcdef01234', 'polar:'):
            with self.assertRaises(ValueError):
                bus.parse_wait(bad)

    def test_park_adds_polar_waits(self):
        self.repo()
        self.fake_herdr()
        code, msg = bus.park(self.c, A, ['person:Alex', 'polar:aaaaaaaaaaaa'], 'x', 'n',
                             polar_fn=lambda sid: ['aaaaaaaaaaaa', 'bbbbbbbbbbbb'])
        self.assertEqual(code, 0, msg)
        self.assertIn('bbbbbbbbbbbb', msg)
        keys = [r[0] for r in self.c.execute("SELECT key FROM waits WHERE kind='polar' ORDER BY id")]
        self.assertEqual(keys, ['aaaaaaaaaaaa', 'bbbbbbbbbbbb'])

    # park --auto: the task runner parks a session that sits quiet on an open Polar card
    def auto(self, cards=('aaaaaaaaaaaa',), **kw):
        fn = cards if callable(cards) else (lambda sid: list(cards))
        return bus.park(self.c, A, [], 'tu respuesta en Polar', '', polar_fn=fn, auto=True, **kw)

    def parked(self):
        return self.c.execute('SELECT parked_at FROM sessions WHERE session_id=?', (A,)).fetchone()[0]

    def test_auto_park_needs_no_wait_no_note_and_no_clean_worktree(self):
        self.repo(dirty=True)
        calls = self.fake_herdr()
        seen = self.c.execute('SELECT last_seen FROM sessions WHERE session_id=?', (A,)).fetchone()[0]
        with self.c:
            self.c.execute("UPDATE sessions SET last_seen='2026-01-01T00:00:00Z' WHERE session_id=?", (A,))
        code, msg = self.auto()
        self.assertEqual(code, 0, msg)
        self.assertTrue(self.parked())
        self.assertEqual([tuple(r) for r in self.c.execute('SELECT kind, key, about FROM waits')],
                         [('polar', 'aaaaaaaaaaaa', 'tu respuesta en Polar')])
        self.assertIn(('close', 'w4:t1'), calls)
        # not a turn of the session: last_seen stays, so a stage made before the park stays valid
        self.assertEqual(self.c.execute('SELECT last_seen FROM sessions WHERE session_id=?', (A,)).fetchone()[0],
                         '2026-01-01T00:00:00Z')
        self.assertNotEqual(seen, '2026-01-01T00:00:00Z')
        park = bus.last_park(self.c, A)
        self.assertEqual((park.get('auto'), park.get('note')), (True, ''))

    def test_auto_park_refuses_and_changes_nothing(self):
        self.repo()
        calls = self.fake_herdr()

        def boom(sid):
            raise RuntimeError('card bbbbbbbbbbbb waits for the session, not for the owner')
        for cards, why in (((), 'no open Polar card'), (boom, 'waits for the session')):
            code, msg = self.auto(cards)
            self.assertEqual(code, 3, msg)
            self.assertIn(why, msg)
        with self.c:
            self.c.execute("UPDATE sessions SET pane='w9:p404' WHERE session_id=?", (A,))
        code, msg = self.auto()
        self.assertEqual((code, 'no Herdr tab' in msg), (3, True), msg)
        with self.c:
            self.c.execute("UPDATE sessions SET pane='w4:p1', ended_at='2026-01-01T00:00:00Z' WHERE session_id=?", (A,))
        self.assertEqual(self.auto()[0], 3)
        with self.c:
            self.c.execute("UPDATE sessions SET ended_at=NULL WHERE session_id=?", (A,))
        code, msg = self.auto(pane='w4:p9')              # the caller checked another pane than the bus has
        self.assertEqual((code, 'another pane' in msg), (3, True), msg)
        with self.c:
            self.c.execute("UPDATE sessions SET host='another-machine' WHERE session_id=?", (A,))
        code, msg = self.auto()  # a host that is not the laptop or server is an agent machine
        self.assertEqual((code, 'runs on agent machine another-machine' in msg), (3, True), msg)
        self.assertIsNone(self.parked())
        self.assertEqual(self.c.execute('SELECT count(*) FROM waits').fetchone()[0], 0)
        self.assertFalse([c for c in calls if c[0] == 'close'])

    def test_auto_park_closes_the_tab_with_the_short_delay(self):
        self.repo()
        self.fake_herdr()
        delays = []
        bus.schedule_tab_close = lambda tab, delay=15: delays.append((tab, delay))
        self.assertEqual(self.auto(pane='w4:p1')[0], 0)
        self.assertEqual(delays, [('w4:t1', bus.AUTO_PARK_DELAY)])

    def test_auto_park_twice_is_refused(self):
        self.repo()
        self.fake_herdr()
        self.assertEqual(self.auto()[0], 0)
        self.assertEqual(self.auto()[0], 3)
        self.assertEqual(self.c.execute('SELECT count(*) FROM waits').fetchone()[0], 1)

    def test_a_plain_park_still_needs_a_wait(self):
        self.repo()
        self.fake_herdr()
        code, msg = bus.park(self.c, A, [], 'x', 'n', polar_fn=lambda sid: ['aaaaaaaaaaaa'])
        self.assertEqual(code, 2, msg)

    def test_auto_park_wake_text_names_no_note(self):
        self.repo()
        self.fake_herdr()
        self.assertEqual(self.auto()[0], 0)
        with self.c:
            self.c.execute("UPDATE waits SET met_at='2026-01-01T00:00:00Z', met_by=?", (json.dumps({'summary': 'Go'}),))
        text, summ = bus.wake_text(self.c, self.c.execute('SELECT * FROM waits').fetchall())
        self.assertIn('there is no handoff note', text)
        self.assertNotIn('agent-bus note', text)
        self.assertEqual(summ, 'Go')

    def test_polar_owner_ids_only_cards_that_wait_for_the_owner(self):
        d = os.path.join(self.tmp.name, 'bin')
        os.makedirs(d)
        out = os.path.join(self.tmp.name, 'polar.out')
        with open(os.path.join(d, 'polar'), 'w') as fh:
            fh.write('#!/bin/sh\ncat "%s"\n' % out)
        os.chmod(os.path.join(d, 'polar'), 0o755)
        rows = [{'id': 'aaaaaaaaaaaa', 'kind': 'decision', 'status': 'pending', 'requester': A + ' w4:p1'},
                {'id': 'bbbbbbbbbbbb', 'kind': 'questions', 'status': 'shown', 'requester': A + ' w4:p1'},
                {'id': 'cccccccccccc', 'kind': 'reply', 'status': 'running', 'requester': A + ' w4:p1'},
                {'id': 'ffffffffffff', 'kind': 'report', 'status': 'shown', 'requester': A + ' w4:p1'},
                {'id': '999999999999', 'status': 'shown', 'requester': A + ' w4:p1'},
                {'id': 'dddddddddddd', 'kind': 'reply', 'status': 'pending', 'requester': B + ' w4:p2'}]
        old = os.environ['PATH']
        os.environ['PATH'] = d + os.pathsep + old
        try:
            open(out, 'w').write('\n'.join(json.dumps(r) for r in rows) + '\nnot json\n')
            self.assertEqual(bus.polar_owner_ids(A), ['aaaaaaaaaaaa', 'bbbbbbbbbbbb'])
            # a final report is no ask: with only a report open the session does not park (exit 3)
            open(out, 'w').write(json.dumps(rows[3]) + '\n')
            self.assertEqual(bus.polar_owner_ids(A), [])
            self.repo()
            r = subprocess.run([sys.executable, str(PATH), 'park', '--session', A, '--auto', '--about', 'x'],
                               capture_output=True, text=True, timeout=10)
            self.assertEqual((r.returncode, 'no open Polar card' in r.stderr), (3, True), r.stderr)
            rows.append({'id': 'eeeeeeeeeeee', 'kind': 'report', 'status': 'revise', 'requester': A + ' w4:p1'})
            open(out, 'w').write('\n'.join(json.dumps(r) for r in rows) + '\n')
            with self.assertRaises(RuntimeError):
                bus.polar_owner_ids(A)
            self.assertEqual(bus.polar_owner_ids(B), ['dddddddddddd'])
            # the command line: a card in «Pedir cambios» means no park (exit 3)
            r = subprocess.run([sys.executable, str(PATH), 'park', '--session', A, '--auto', '--about', 'x'],
                               capture_output=True, text=True, timeout=10)
            self.assertEqual(r.returncode, 3, r.stderr)
            self.assertIn('waits for the session', r.stderr)
        finally:
            os.environ['PATH'] = old
        self.assertIsNone(self.parked())

    def test_park_polar_failure_warns(self):
        self.repo()
        self.fake_herdr()
        def boom(sid):
            raise RuntimeError('ssh down')
        code, msg = bus.park(self.c, A, ['person:Alex'], 'x', 'n', polar_fn=boom)
        self.assertEqual(code, 0)
        self.assertIn('warning', msg)
        self.assertEqual(self.c.execute('SELECT count(*) FROM waits').fetchone()[0], 1)

    def test_meet_marks_wait_and_wake_resumes_with_summary(self):
        calls = self.park(['polar:aaaaaaaaaaaa'])
        self.assertEqual(bus.meet(self.c, 'polar', 'aaaaaaaaaaaa', 'Polar chosen: go', B), 0)  # other session
        self.assertEqual(bus.meet(self.c, 'polar', 'aaaaaaaaaaaa', 'Polar chosen: go', A), 1)
        self.assertEqual(bus.meet(self.c, 'polar', 'aaaaaaaaaaaa', 'again', A), 0)
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='wait-met'").fetchone()[0], 1)
        bus.wake(self.c)
        run = [a for a in calls if a[:2] == ('pane', 'run')]
        self.assertIn('Polar chosen: go', shlex.split(run[0][3])[-1])

    def screen(self, calls, fn):
        orig = bus.herdr
        def fake(*a, timeout=15):
            if a[:2] == ('pane', 'read'):
                return fn(calls)
            if a[:2] == ('agent', 'list'):
                return json.dumps({'result': {'agents': []}})
            return orig(*a, timeout=timeout)
        bus.herdr = fake

    def test_wake_that_does_not_start_claude_keeps_the_waits_met(self):
        # 2026-11-20: a Slack relay opened a tab, Claude never started, and the waits were marked woken anyway.
        calls = self.park(['polar:aaaaaaaaaaaa'])
        bus.meet(self.c, 'polar', 'aaaaaaaaaaaa', 'Polar chosen: go', A)
        self.screen(calls, lambda calls: '➜  work ')
        bus.wake(self.c, ready_timeout=0, poll=0)
        self.assertIn(('tab', 'close', 'w4:t9'), calls)
        self.assertEqual(len(bus.met_waits(self.c, A)), 1)  # a later wake tries again

    def test_command_left_unrun_at_the_prompt_gets_one_more_enter(self):
        calls = self.park(['polar:aaaaaaaaaaaa'])
        bus.meet(self.c, 'polar', 'aaaaaaaaaaaa', 'Polar chosen: go', A)
        bus.ENTER_AGAIN_S = 0
        def read(calls):
            if ('pane', 'send-keys', 'w4:p9', 'Enter') in calls:
                return '❯ '
            ran = [c for c in calls if c[:2] == ('pane', 'run')]
            return ('➜  ' + ran[0][3]) if ran else '➜  '
        self.screen(calls, read)
        try:
            bus.wake(self.c, ready_timeout=5, poll=0)
        finally:
            bus.ENTER_AGAIN_S = 10
        self.assertEqual(calls.count(('pane', 'send-keys', 'w4:p9', 'Enter')), 1)
        self.assertEqual(bus.met_waits(self.c, A), [])

    def screen_agents(self, calls, read, agents):
        """Like screen(), with `agents(n)` as the answer of the n-th `herdr agent list` (a list, or an Exception)."""
        orig, seen = bus.herdr, []
        def fake(*a, timeout=15):
            if a[:2] == ('pane', 'read'):
                return read(calls)
            if a[:2] == ('agent', 'list'):
                seen.append(1)
                got = agents(len(seen))
                if isinstance(got, Exception):
                    raise got
                return json.dumps({'result': {'agents': got}})
            return orig(*a, timeout=timeout)
        bus.herdr = fake
        return seen

    def unrun_then(self, after):
        def read(calls):
            ran = [c for c in calls if c[:2] == ('pane', 'run')]
            return ('➜  ' + ran[0][3] + after) if ran else '➜  '
        return read

    def test_sits_unrun_ignores_wrapping_and_sees_output_after_the_command(self):
        cmd = "claude --resume abc 'a long text that wraps over two lines of the screen'"
        self.assertTrue(bus.sits_unrun('➜  work ' + cmd[:40] + '\n' + cmd[40:] + '  \n', cmd))
        self.assertFalse(bus.sits_unrun('➜  work ' + cmd + '\n Claude Code v2 …', cmd))
        self.assertFalse(bus.sits_unrun('➜  work ', cmd))

    def test_no_second_enter_for_a_claude_that_loads_slowly(self):
        # The command ran and Claude prints its start screen: an Enter now could answer a start question.
        calls = self.park(['polar:aaaaaaaaaaaa'])
        bus.meet(self.c, 'polar', 'aaaaaaaaaaaa', 'Polar chosen: go', A)
        bus.ENTER_AGAIN_S = 0
        self.screen(calls, self.unrun_then('\n\n Claude Code\n loading the session…'))
        try:
            bus.wake(self.c, ready_timeout=0, poll=0)
        finally:
            bus.ENTER_AGAIN_S = 10
        self.assertNotIn(('pane', 'send-keys', 'w4:p9', 'Enter'), calls)
        self.assertEqual(len(bus.met_waits(self.c, A)), 1)

    def test_no_second_enter_while_a_claude_process_runs_in_the_pane(self):
        # The command is still the last thing on the screen (Claude has drawn nothing yet), but its process runs: an
        # Enter now could answer the question that Claude draws next. With only the shell there, the Enter goes.
        for procs, enters in ((['node', 'claude'], 0), (['zsh'], 1)):
            with self.subTest(procs=procs):
                calls = self.park(['polar:aaaaaaaaaaaa'])
                bus.meet(self.c, 'polar', 'aaaaaaaaaaaa', 'Polar chosen: go', A)
                bus.ENTER_AGAIN_S = 0
                self.screen(calls, self.unrun_then(''))
                base = bus.herdr
                bus.herdr = lambda *a, timeout=15: (proc_info(procs) if a[:2] == ('pane', 'process-info')
                                                    else base(*a, timeout=timeout))
                try:
                    bus.wake(self.c, ready_timeout=0, poll=0)
                finally:
                    bus.ENTER_AGAIN_S = 10
                self.assertEqual(calls.count(('pane', 'send-keys', 'w4:p9', 'Enter')), enters)

    def test_shell_prompt_with_the_claude_arrow_is_not_ready(self):
        calls = self.park(['polar:aaaaaaaaaaaa'])
        bus.meet(self.c, 'polar', 'aaaaaaaaaaaa', 'Polar chosen: go', A)
        bus.ENTER_AGAIN_S = 0
        def read(calls):
            ran = [c for c in calls if c[:2] == ('pane', 'run')]
            if ('pane', 'send-keys', 'w4:p9', 'Enter') in calls:
                return '❯ ' + ran[0][3] + '\n ? for shortcuts'
            return ('❯ ' + ran[0][3]) if ran else '❯ '
        self.screen(calls, read)
        try:
            bus.wake(self.c, ready_timeout=5, poll=0)
        finally:
            bus.ENTER_AGAIN_S = 10
        self.assertEqual(calls.count(('pane', 'send-keys', 'w4:p9', 'Enter')), 1)
        self.assertEqual(bus.met_waits(self.c, A), [])

    def test_herdr_with_no_answer_leaves_the_tab_and_keeps_the_waits_met(self):
        calls = self.park(['polar:aaaaaaaaaaaa'])
        bus.meet(self.c, 'polar', 'aaaaaaaaaaaa', 'Polar chosen: go', A)
        seen = self.screen_agents(calls, self.unrun_then('\n loading…'), lambda n: RuntimeError('herdr away'))
        res = bus.wake(self.c, ready_timeout=0, poll=0)
        self.assertEqual(len(seen), 4)  # the check before the tab opens, then 3 reads
        self.assertNotIn(('tab', 'close', 'w4:t9'), calls)
        self.assertIn('not known', res[0])
        self.assertEqual(len(bus.met_waits(self.c, A)), 1)

    def test_agent_that_registers_late_counts_as_started(self):
        calls = self.park(['polar:aaaaaaaaaaaa'])
        bus.meet(self.c, 'polar', 'aaaaaaaaaaaa', 'Polar chosen: go', A)
        agent = [{'pane_id': 'w4:p9', 'agent_session': {'value': A}}]
        # the first `agent list` is the check before the tab opens (the session does not run yet)
        self.screen_agents(calls, self.unrun_then('\n loading…'), lambda n: agent if n >= 3 else [])
        bus.wake(self.c, ready_timeout=0, poll=0)
        self.assertNotIn(('tab', 'close', 'w4:t9'), calls)
        self.assertEqual(bus.met_waits(self.c, A), [])

    def test_session_from_a_claude_folder_resumes_from_work(self):
        calls = self.park(['polar:aaaaaaaaaaaa'])
        odd = os.path.join(os.path.expanduser('~'), '.claude', 'projects', 'x', 'memory')
        with self.c:
            self.c.execute('UPDATE sessions SET cwd=? WHERE session_id=?', (odd, A))
        bus.meet(self.c, 'polar', 'aaaaaaaaaaaa', 'Polar chosen: go', A)
        bus.wake(self.c)
        run = [c for c in calls if c[:2] == ('pane', 'run')][0][3]
        self.assertTrue(run.startswith('cd ') and '/work &&' in run.split(' claude ')[0], run)

    def test_wake_prompt_is_one_line_and_capped(self):
        out = bus.wake_prompt('a\nb ' + 'x' * 3000)
        self.assertNotIn('\n', out)
        self.assertLessEqual(len(out), 1500)
        self.assertTrue(out.endswith('Run agent-bus note for the full handoff.'))

    def test_wake_trust_question_notifies_and_types_nothing(self):
        calls = self.park(['person:Alex'])
        bus.match_slack(self.c, [self.msg(text='approved')])
        base = bus.herdr
        def fake(*a, timeout=15):
            if a[:2] == ('pane', 'read'):
                calls.append(a)
                return TRUST_SCREEN
            return base(*a, timeout=timeout)
        bus.herdr = fake
        polar_calls = []
        from unittest import mock
        with mock.patch.object(bus.subprocess, 'run', lambda cmd, *a, **k: polar_calls.append(cmd) or mock.Mock(returncode=0, stdout='', stderr='')):
            bus.wake(self.c, 2)
        self.assertEqual([c for c in calls if c[:2] == ('pane', 'send-text')], [])
        self.assertEqual([c for c in calls if c[:2] == ('pane', 'send-keys')], [])
        self.assertEqual([c for c in calls if c[0] == 'notification'], [])
        self.assertEqual(len(polar_calls), 1)
        card = polar_calls[0]
        self.assertEqual([os.path.basename(card[0])] + card[1:3], ['polar', 'ask', 'decision'])
        self.assertTrue(card[card.index('--title') + 1].startswith('Confirma la carpeta en la pestaña '))
        self.assertIn('ok:Listo', card)
        self.assertIn('Yes, I trust this folder', card[card.index('--context') + 1])

    def test_wake_sends_no_resumed_notification(self):
        calls = self.park(['person:Alex'])
        bus.match_slack(self.c, [self.msg(text='approved')])
        bus.wake(self.c, 2)
        self.assertEqual([c for c in calls if c[0] == 'notification'], [])

    def test_wake_from_home_resumes_in_work(self):
        calls = self.park(['person:Alex'])
        with self.c:
            self.c.execute('UPDATE sessions SET cwd=? WHERE session_id=?', (os.path.expanduser('~'), A))
        bus.match_slack(self.c, [self.msg(text='approved')])
        bus.wake(self.c, 2)
        run = [c for c in calls if c[:2] == ('pane', 'run')][0][3]
        self.assertTrue(run.startswith(f"cd {os.path.expanduser('~/work')} && claude --resume {A} "))

    def test_meet_add_only_for_parked(self):
        self.assertEqual(bus.meet(self.c, 'polar', 'aaaaaaaaaaaa', 's', A, add=True), 0)  # not parked
        self.park(['person:Alex'])
        self.assertEqual(bus.meet(self.c, 'polar', 'aaaaaaaaaaaa', 's', A, add=True), 1)
        self.assertEqual(self.c.execute("SELECT count(*) FROM waits WHERE kind='polar' AND met_at IS NOT NULL").fetchone()[0], 1)

    def test_meet_cli(self):
        self.park(['polar:aaaaaaaaaaaa'])
        self.assertEqual(self.cli('meet', 'polar', 'aaaaaaaaaaaa', '--session', A, '--summary', 'x').strip(), 'met 1')

    def test_match_slack_thread_exact_and_person(self):
        self.park(['thread:C9:1.5', 'person:Alex'])
        self.assertEqual(bus.match_slack(self.c, [self.msg(channel='C9', thread_ts='1.6', sender='Ana')]), 0)
        hits = []
        self.assertEqual(bus.match_slack(self.c, [self.msg(channel='C9', thread_ts='1.5', sender='Ana')], hits), 1)
        self.assertEqual(hits[0]['kind'], 'thread')
        self.assertEqual(bus.match_slack(self.c, [self.msg(sender='ALEX')]), 1)  # case-insensitive
        self.assertEqual(len(bus.open_waits(self.c)), 0)

    def test_match_slack_thread_from_permalink(self):
        self.park(['thread:D9:1795070915.693709'])
        link = 'https://x.slack.com/archives/D9/p1795096369256619?thread_ts=1795070915.693709'
        self.assertEqual(bus.match_slack(self.c, [self.msg(channel='D9', sender='Ana', permalink=link)]), 1)

    def test_match_slack_dm_top_level_answer_meets_the_question(self):
        # People answer in the DM, not in the thread of the question (a plain «300.» reached no session, 2026-11-25).
        self.park(['thread:D9:1.5'])
        self.assertEqual(bus.match_slack(self.c, [self.msg(channel='C9', sender='Ana')]), 0)   # other channel
        self.assertEqual(bus.match_slack(self.c, [self.msg(channel='D8', sender='Ana')]), 0)   # other DM
        link = 'https://x.slack.com/archives/D9/p2?thread_ts=7.7&cid=D9'
        self.assertEqual(bus.match_slack(self.c, [self.msg(channel='D9', sender='Ana', permalink=link)]), 0)  # other thread
        hits = []
        self.assertEqual(bus.match_slack(self.c, [self.msg(channel='D9', sender='a.rivera', text='300.')], hits), 1)
        self.assertEqual(hits[0]['kind'], 'thread')
        self.assertEqual(len(bus.open_waits(self.c)), 0)

    def test_match_slack_dm_rule_not_for_channels(self):
        self.park(['thread:C9:1.5'])
        self.assertEqual(bus.match_slack(self.c, [self.msg(channel='C9', sender='Ana')]), 0)
        self.assertEqual(len(bus.open_waits(self.c)), 1)

    def test_match_slack_dm_answer_goes_to_the_newest_question(self):
        self.park(['thread:D9:1.5', 'thread:D9:2.5', 'thread:D8:3.5'])
        self.assertEqual(bus.match_slack(self.c, [self.msg(channel='D9', sender='Ana')]), 1)
        self.assertEqual(sorted(w['key'] for w in bus.open_waits(self.c)), ['D8:3.5', 'D9:1.5'])

    def test_person_hit_by_name_words(self):
        self.assertTrue(bus.person_hit('alex', 'a.rivera', 'U1', 'Alex Rivera'))
        self.assertTrue(bus.person_hit('pérez', 'j.p', 'U1', 'Jorge Perez Rubio'))
        self.assertTrue(bus.person_hit('rivera', 'a.rivera', 'U1', None))
        self.assertTrue(bus.person_hit('u1', 'a.rivera', 'U1', None))
        self.assertTrue(bus.person_hit('a.rivera', 'A.Rivera', '', None))
        self.assertFalse(bus.person_hit('bob', 'r.smith', 'U1', 'Robert Smith'))  # a nickname: the DM rule covers it
        self.assertFalse(bus.person_hit('a', 'a.rivera', 'U1', None))
        self.assertFalse(bus.person_hit('', 'a.rivera', 'U1', 'Alex Rivera'))

    def test_match_slack_person_by_real_name(self):
        self.park(['person:Alex'])
        self.assertEqual(bus.match_slack(self.c, [self.msg(channel='C9', sender='a.rivera', sender_name='Other Person')]), 0)
        self.assertEqual(bus.match_slack(self.c, [self.msg(channel='C9', sender='a.rivera', sender_name='Alex Rivera')]), 1)

    def test_match_slack_met_by_has_permalink_and_capped_text(self):
        self.park(['thread:D9:1795070915.693709', 'person:Alex'])
        link = 'https://x.slack.com/archives/D9/p1795096369256619?thread_ts=1795070915.693709'
        text = 'a' * 700
        n = bus.match_slack(self.c, [self.msg(channel='D9', sender='Alex', permalink=link, text=text)])
        self.assertEqual(n, 2)
        for r in self.c.execute('SELECT met_by FROM waits WHERE met_at IS NOT NULL').fetchall():
            summary = json.loads(r['met_by'])['summary']
            self.assertIn(link, summary)
            self.assertIn('a' * 600, summary)
            self.assertNotIn('a' * 601, summary)

    def test_match_slack_ignores_owner_and_old(self):
        self.park(['person:Alex'])
        self.assertEqual(bus.match_slack(self.c, [self.msg(ts='1.0')]), 0)
        self.assertEqual(len(bus.open_waits(self.c)), 1)

    # -- mail lines (`polar mail inbox`, slice 9)
    TID = '1a1f09ce900b6f9c'

    def mail(self, **kw):
        m = {'source': 'mail', 'ts': str(__import__('time').time() + 5), 'channel': 'mail', 'thread_ts': self.TID,
             'message_id': 'm77', 'sender': 'Ana Pérez', 'sender_id': 'ana@client.example', 'is_dm': True,
             'text': 'Re: REGLAS — va la regla', 'permalink': 'https://mail.google.com/mail/u/0/#all/' + self.TID,
             'to_owner': True, 'auth_ok': True, 'internal': False}
        m.update(kw)
        return m

    def test_mail_person_wait_needs_a_proven_sender(self):
        # «From» is free text: without Google's check of the From domain, neither the address nor the name counts.
        self.park(['person:ana@client.example', 'person:Ana'])
        self.assertEqual(bus.match_slack(self.c, [self.mail(auth_ok=False, internal=True)]), 0)
        self.assertEqual(bus.match_slack(self.c, [self.mail(auth_ok=False)]), 0)
        self.assertEqual(len(bus.open_waits(self.c)), 2)

    def test_mail_summary_has_no_control_characters_and_says_when_the_sender_is_not_verified(self):
        self.park(['thread:mail:' + self.TID])
        hits = []
        bus.match_slack(self.c, [self.mail(auth_ok=False, sender='Bob\x1b[2J\x03\r\nX', text='uno\x1b\x03\rdos')], hits)
        self.assertEqual(hits[0]['message_id'], 'm77')
        by = json.loads(self.c.execute('SELECT met_by FROM waits WHERE met_at IS NOT NULL').fetchone()['met_by'])
        self.assertTrue(all(ch.isprintable() for ch in by['summary']), by['summary'])
        self.assertIn('the sender is not verified', by['summary'])
        self.assertTrue(by['summary'].endswith(': uno dos'), by['summary'])

    def test_slack_hit_has_no_message_id(self):
        self.park(['person:Alex'])
        hits = []
        bus.match_slack(self.c, [self.msg()], hits)
        self.assertEqual(sorted(hits[0]), ['kind', 'session_id', 'ts'])

    def test_mail_thread_wait_is_met_and_keeps_the_message_id(self):
        self.park(['thread:mail:' + self.TID])
        hits = []
        self.assertEqual(bus.match_slack(self.c, [self.mail(thread_ts='other')]), 0)
        self.assertEqual(bus.match_slack(self.c, [self.mail()], hits), 1)
        self.assertEqual(hits[0]['kind'], 'thread')
        by = json.loads(self.c.execute('SELECT met_by FROM waits WHERE met_at IS NOT NULL').fetchone()['met_by'])
        self.assertEqual((by['message_id'], by['channel']), ('m77', 'mail'))
        self.assertIn('Ana Pérez wrote by email at ', by['summary'])
        self.assertIn('mail.google.com', by['summary'])

    def test_mail_thread_wait_with_a_16_digit_id_is_not_rewritten(self):
        self.assertEqual(bus.parse_wait('thread:mail:1795056443203239'), ('thread', 'mail:1795056443203239'))
        self.assertEqual(bus.parse_wait('thread:D1:p1795056443203239'), ('thread', 'D1:1795056443.203239'))

    def test_mail_person_wait_by_address_matches_any_sender(self):
        self.park(['person:Ana@Client.example'])
        self.assertEqual(bus.match_slack(self.c, [self.mail()]), 1)

    def test_mail_person_wait_by_name_needs_an_internal_sender(self):
        # A display name is free text: only a sender of the owner's own domain (Polar checked it) matches by name.
        self.park(['person:Ana', 'person:perez'])
        self.assertEqual(bus.match_slack(self.c, [self.mail()]), 0)
        self.assertEqual(bus.match_slack(self.c, [self.mail(internal=True, sender_id='ana@corp.example')]), 2)

    def test_claim_no_touch_goes_to_the_handoff_successor_and_follow_keeps_the_primary(self):
        C = 'c' * 8 + '-0000-0000-0000-' + '0' * 12
        with self.c:
            bus.touch(self.c, NEW)
            self.c.execute('UPDATE sessions SET handoff_from=? WHERE session_id=?', (A, C))
        self.cli('claim', 'thread', 'mail:T1', '--session', A, '--no-touch')
        self.assertEqual([(o['session_id'], o['role']) for o in bus.owners(self.c, 'thread', 'mail:T1')], [(C, 'primary')])
        self.cli('claim', 'thread', 'mail:T1', '--session', B, '--no-touch', '--role', 'follow')
        roles = {o['session_id']: o['role'] for o in bus.owners(self.c, 'thread', 'mail:T1')}
        self.assertEqual(roles, {C: 'primary', B: 'also'})
        self.cli('claim', 'thread', 'mail:T2', '--session', B, '--no-touch', '--role', 'follow')
        self.assertEqual(bus.owners(self.c, 'thread', 'mail:T2')[0]['role'], 'primary')

    def test_mail_person_wait_does_not_match_a_piece_of_a_word(self):
        self.park(['person:wall'])
        self.assertEqual(bus.match_slack(self.c, [self.mail(internal=True)]), 0)

    def test_slack_person_wait_matches_a_whole_word_of_the_name(self):
        # Until 2026-11-26 a Slack person wait needed the exact username.
        self.park(['person:wall'])
        self.assertEqual(bus.match_slack(self.c, [self.msg(channel='C9', sender='Waller Pérez')]), 0)  # a piece of a word
        self.park(['person:Waller'])
        self.assertEqual(bus.match_slack(self.c, [self.msg(channel='C9', sender='Waller Pérez')]), 1)

    def test_due_time_and_prod(self):
        self.park(['time:+1h', 'prod:sales#5', 'prod:sales#6'])
        self.c.execute("UPDATE waits SET key='2020-01-01T00:00:00Z' WHERE kind='time'")
        self.c.commit()
        fol = json.dumps({'repo': 'sales', 'pr': 5, 'at': '2026-11-18T10:00:00Z'}) + '\nbad\n'
        self.assertEqual(bus.due(self.c, followups=fol), 2)
        left = bus.open_waits(self.c)
        self.assertEqual([w['key'] for w in left], ['sales#6'])

    def test_deliveries_table_for_one_session(self):
        """11-25: `deliveries --session X` (no --json) failed with «Incorrect number of bindings»."""
        bus.delivery_add(self.c, A, 'for a', ref='r1')
        bus.delivery_add(self.c, B, 'for b', ref='r2')
        out = self.cli('deliveries', '--session', A)
        self.assertIn(A[:8], out)
        self.assertNotIn(B[:8], out)

    def test_delivery_channel_and_kind(self):
        d, _ = bus.delivery_add(self.c, A, 'x', ref='slack:C1:1', source='router', channel='#ops-fleet')
        r = self.c.execute('SELECT channel, kind FROM deliveries WHERE id=?', (d,)).fetchone()
        self.assertEqual((r['channel'], r['kind']), ('#ops-fleet', 'slack'))
        d2, _ = bus.delivery_add(self.c, A, 'y', ref='p1', source='polar-notify')
        self.assertEqual(self.c.execute('SELECT kind FROM deliveries WHERE id=?', (d2,)).fetchone()['kind'], 'polar')
        d3, _ = bus.delivery_add(self.c, A, 'z', ref='r1', source='router', kind='task')
        self.assertEqual(self.c.execute('SELECT kind FROM deliveries WHERE id=?', (d3,)).fetchone()['kind'], 'task')
        self.assertEqual(bus.delivery_kind('server-tasks'), 'task')
        self.assertEqual(bus.delivery_kind('router'), 'router')
        self.assertEqual(bus.delivery_kind(None), 'other')

    def test_old_deliveries_table_gets_the_new_columns(self):
        path = os.path.join(self.tmp.name, 'old.db')
        o = sqlite3.connect(path)
        o.execute('CREATE TABLE deliveries(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, host TEXT, text TEXT, '
                  'ref TEXT, wait TEXT, source TEXT, created_at TEXT, tries INTEGER DEFAULT 0, lease_at TEXT, done_at TEXT, '
                  'outcome TEXT, place TEXT)')
        o.commit()
        o.close()
        os.environ['AGENT_BUS_DB'] = path
        c = bus.connect()
        cols = {r['name'] for r in c.execute('PRAGMA table_info(deliveries)')}
        self.assertTrue({'channel', 'kind'} <= cols)
        c.close()

    def test_router_log_cli_and_prune(self):
        self.cli('router-log', '--outcome', 'sin dueño', '--channel', '#ops', '--who', 'Alex', '--text', 'x' * 300)
        r = self.c.execute('SELECT * FROM router_log').fetchall()
        self.assertEqual(len(r), 1)
        self.assertEqual((r[0]['channel'], r[0]['who'], r[0]['outcome'], len(r[0]['text'])), ('#ops', 'Alex', 'sin dueño', 200))
        with self.c:
            self.c.execute("UPDATE router_log SET at='2020-01-01T00:00:00Z'")
        self.cli('router-log', '--outcome', 'rechazado', '--text', 'spam')
        self.assertEqual([x['outcome'] for x in self.c.execute('SELECT outcome FROM router_log')], ['rechazado'])
        r = subprocess.run([sys.executable, str(PATH), 'router-log', '--outcome', 'bad', '--text', 'a'],
                           capture_output=True, text=True, timeout=5)
        self.assertNotEqual(r.returncode, 0)

    def test_notmine_writes_a_router_log_line(self):
        self.cli('notmine', 'thread', 'C99:123.4', '--session', A)
        r = self.c.execute('SELECT channel, outcome, text FROM router_log').fetchone()
        self.assertEqual((r['channel'], r['outcome'], r['text']), ('C99', 'no es mío', 'thread C99:123.4'))

    # ---- short session ids (11-26): the CLI prints 8 characters, and others copy them into `deliver` ----
    def run_cli(self, *argv):
        """bus.cli in this process with deliver and wake faked; returns (calls, exit message or None)."""
        calls = []
        orig = (bus.deliver, bus.wake)
        bus.deliver = lambda c, sid, text, *a, **k: calls.append((sid, text)) or 'queued'
        bus.wake = lambda c, n, sid=None: calls.append(('wake', sid)) or []
        try:
            with mock.patch.object(bus, 'connect', return_value=self.c):
                bus.cli(list(argv))
            err = None
        except SystemExit as e:
            err = str(e.code)
        finally:
            bus.deliver, bus.wake = orig
        return calls, err

    def test_deliver_with_a_unique_short_prefix_uses_the_full_id(self):
        calls, err = self.run_cli('deliver', A[:8], '--text', 'hi')
        self.assertEqual(calls, [(A, 'hi')])

    def test_deliver_with_a_full_id_router_and_unknown_id_is_unchanged(self):
        self.assertEqual(self.run_cli('deliver', A, '--text', 'x')[0], [(A, 'x')])
        self.assertEqual(self.run_cli('deliver', 'router', '--text', 'x')[0], [('', 'x')])
        self.assertEqual(self.run_cli('deliver', 'deadbeef', '--text', 'x')[0], [('deadbeef', 'x')])
        self.assertEqual(self.run_cli('deliver', 'zz', '--text', 'x')[0], [('zz', 'x')])

    def test_deliver_with_an_ambiguous_prefix_errors_with_the_candidates(self):
        other = A[:8] + '-1111-0000-0000-' + '1' * 12
        with self.c:
            bus.touch(self.c, other)
        calls, err = self.run_cli('deliver', A[:8], '--text', 'hi')
        self.assertEqual(calls, [])
        self.assertIn('ambiguous', err)
        self.assertIn(A, err)
        self.assertIn(other, err)

    def test_a_prefix_shorter_than_six_characters_is_not_resolved(self):
        self.assertEqual(bus.resolve_session(self.c, A[:5]), A[:5])

    def test_a_percent_sign_is_not_a_wildcard(self):
        self.assertEqual(bus.resolve_session(self.c, 'aaaa%'), 'aaaa%')
        self.assertEqual(bus.resolve_session(self.c, 'aaaaaa%'), 'aaaaaa%')

    def test_resume_with_a_short_id_finds_the_session(self):
        with self.c:
            self.c.execute("UPDATE sessions SET ended_at='2026-11-25T00:00:00Z' WHERE session_id=?", (A,))
        orig = bus.meet
        bus.meet = lambda *a, **k: 1
        try:
            calls, err = self.run_cli('resume', A[:8], '--text', 'go on')
        finally:
            bus.meet = orig
        self.assertIsNone(err)
        self.assertEqual(calls, [('wake', A)])
        calls, err = self.run_cli('resume', 'deadbeef', '--text', 'go on')
        self.assertIn('unknown session deadbeef', err)

    def test_who_and_note_take_a_short_id(self):
        self.cli('claim', 'pr', 'supply#7', '--session', A)
        self.assertEqual(json.loads(self.cli('who', A[:8]))[0]['key'], 'supply#7')

    def test_session_and_deliveries_take_a_short_id(self):
        """The Slack router and machine-watch call `agent-bus session <id>`."""
        self.assertEqual(json.loads(self.cli('session', A[:8]))['session_id'], A)
        bus.delivery_add(self.c, A, 'for a', ref='r1')
        self.assertIn(A[:8], self.cli('deliveries', '--session', A[:8]))

    def test_due_prod_by_the_desk_comment_when_the_file_has_no_line(self):
        """11-25 01:03Z: the desk commented «in production via» on 3 PRs and wrote no line in followups.jsonl;
        their parked session waited 25 h. The PR's own comment closes the wait now."""
        self.park(['prod:repo-a#2092', 'prod:sales#6'])
        asked = []

        def fn(repo, n):
            asked.append(f'{repo}#{n}')
            return repo == 'repo-a'
        self.assertEqual(bus.due(self.c, followups='', prod_fn=fn, prod_ttl=0), 1)
        self.assertEqual([w['key'] for w in bus.open_waits(self.c)], ['sales#6'])
        met = self.c.execute("SELECT met_by FROM waits WHERE key='repo-a#2092'").fetchone()['met_by']
        self.assertIn('is in production (release desk comment on the PR)', met)
        self.assertEqual(sorted(asked), ['repo-a#2092', 'sales#6'])

    def test_due_prod_reads_github_once_per_ttl_and_not_for_a_file_line(self):
        self.park(['prod:sales#8', 'prod:sales#5'])
        asked = []
        fn = lambda r, n: asked.append(f'{r}#{n}') or False
        fol = '{"repo": "sales", "pr": 5}\n'
        self.assertEqual(bus.due(self.c, followups=fol, prod_fn=fn), 1)  # sales#5: the file, no gh read
        bus.due(self.c, followups='', prod_fn=fn)
        self.assertEqual(asked, ['sales#8'])  # cached PROD_TTL
        self.assertEqual(bus.due(self.c, followups='', prod_fn=lambda r, n: True), 0)  # still cached
        self.assertEqual(bus.due(self.c, followups='', prod_fn=lambda r, n: True, prod_ttl=0), 1)

    def test_one_failed_github_read_stops_the_reads_for_the_tick(self):
        self.park(['prod:sales#10', 'prod:sales#11', 'prod:sales#12'])
        asked = []
        bus.due(self.c, followups='', prod_fn=lambda r, n: asked.append(n) and None, prod_ttl=0)
        self.assertEqual(asked, ['10'])  # not three timeouts in one tick
        self.assertEqual(bus.due(self.c, followups='', prod_fn=lambda r, n: True, prod_ttl=0), 3)  # next tick

    def test_github_is_read_only_for_parked_sessions(self):
        """Most open prod waits were left by sessions that are not parked; no gh read for those."""
        self.park(['prod:sales#20'])
        with self.c:
            self.c.execute("UPDATE sessions SET parked_at=NULL")
        asked = []
        self.assertEqual(bus.due(self.c, followups='', prod_fn=lambda r, n: asked.append(n) or True, prod_ttl=0), 0)
        self.assertEqual(asked, [])
        self.assertEqual(bus.due(self.c, followups='{"repo": "sales", "pr": 20}\n', prod_fn=None), 1)  # the file

    def test_a_failed_github_read_keeps_the_wait_open(self):
        self.park(['prod:sales#9'])
        self.assertEqual(bus.due(self.c, followups='', prod_fn=lambda r, n: None, prod_ttl=0), 0)
        self.assertEqual(bus.prod_comment('sales', 9), None)  # tests: AGENT_BUS_PROD_GH=off, no gh

    def test_due_ci_cached(self):
        self.park(['ci:sales#7'])
        n = []
        def ci(repo, num):
            n.append(1)
            return 'pending'
        bus.due(self.c, ci_fn=ci)
        bus.due(self.c, ci_fn=ci)
        self.assertEqual(len(n), 1)  # cached 5 min
        os.remove(os.path.join(os.path.dirname(bus.db_path()), 'ci-cache.json'))
        self.assertEqual(bus.due(self.c, ci_fn=lambda r, x: 'done'), 1)

    def test_ci_status_of_a_repo_gh_cannot_see_is_unknown(self):
        # gh exits 1 for a repo it cannot see, which was «done».
        run = lambda rc, err: mock.patch.object(bus.subprocess, 'run', lambda *a, **k: mock.Mock(
            returncode=rc, stdout='', stderr=err))
        with run(1, "GraphQL: Could not resolve to a Repository with the name 'your-org/app'. (repository)"):
            self.assertIsNone(bus.ci_status('app', 1))
        with run(1, 'some checks failed'):
            self.assertEqual(bus.ci_status('liveops', 1), 'done')
        with run(8, ''):
            self.assertEqual(bus.ci_status('liveops', 1), 'pending')

    def test_wake_resumes_with_trigger(self):
        calls = self.park(['person:Alex'])
        bus.match_slack(self.c, [self.msg(text='approved')])
        res = bus.wake(self.c, 2)
        self.assertTrue(res[0].startswith('ok'))
        run = [c for c in calls if c[:2] == ('pane', 'run')][0]
        self.assertTrue(run[3].startswith(f'claude --resume {A} '))
        self.assertEqual([c for c in calls if c[:2] == ('pane', 'send-text')], [])
        sent = shlex.split(run[3])[-1]
        self.assertIn('Alex wrote in DM', sent)
        self.assertIn('approved', sent)
        self.assertLessEqual(len(sent), 600)
        self.assertIsNone(self.c.execute('SELECT parked_at FROM sessions WHERE session_id=?', (A,)).fetchone()[0])
        self.assertEqual(bus.wake(self.c, 2), [])  # not woken twice

    def test_wake_max_two(self):
        self.repo()
        calls = self.fake_herdr()
        ids = []
        for i in range(3):
            sid = f'{i}' * 8 + '-0000-0000-0000-' + '0' * 12
            ids.append(sid)
            with self.c:
                bus.touch(self.c, sid)
            bus.park(self.c, sid, [f'prod:r#{i}'], 'a', 'n', allow_dirty=True)
        bus.due(self.c, followups='\n'.join(json.dumps({'repo': 'r', 'pr': i}) for i in range(3)))
        self.assertEqual(len(bus.wake(self.c, 2)), 2)
        self.assertEqual(len(bus.wake(self.c, 2)), 1)

    def test_wake_person_with_two_candidates_goes_to_inbox(self):
        self.park(['person:Alex'])
        with self.c:
            bus.touch(self.c, B)
        bus.park(self.c, B, ['person:alex'], 'other', 'n', allow_dirty=True)
        inbox = os.path.join(self.tmp.name, 'inbox.md')
        bus.append_inbox = lambda line: open(inbox, 'a').write(line + '\n')
        bus.match_slack(self.c, [self.msg()])
        self.assertEqual(bus.wake(self.c, 2), [])
        self.assertIn('Alex'.lower(), open(inbox).read())
        self.assertEqual(bus.wake(self.c, 2), [])
        self.assertEqual(open(inbox).read().count('\n'), 2)  # one line per session, not repeated
        self.assertTrue(bus.wake(self.c, 2, only=A)[0].startswith('ok'))

    def test_unpark(self):
        self.park(['time:+1h'])
        self.cli('unpark', A)
        self.assertEqual(bus.open_waits(self.c), [])
        self.assertIsNone(self.c.execute('SELECT parked_at FROM sessions WHERE session_id=?', (A,)).fetchone()[0])


class SessionNameTest(BusBase):
    repo = ParkTest.repo

    def setUp(self):
        super().setUp()
        self.repo()

    def test_name_is_stored_and_stable(self):
        with self.c:
            n = bus.session_name(self.c, A)
        self.assertIn(n, bus.NAMES)
        self.assertEqual(bus.session_name(self.c, A), n)
        self.assertEqual(self.cli('name', A).strip(), n)

    def test_unique_among_live_sessions(self):
        ids = [f'{i:08x}-0000-0000-0000-000000000000' for i in range(30)]
        with self.c:
            for i in ids:
                bus.touch(self.c, i)
                bus.session_name(self.c, i)
        names = [bus.session_name(self.c, i) for i in ids]
        self.assertEqual(len(set(names)), 30)

    def test_set_renames(self):
        self.cli('name', A)
        self.assertEqual(self.cli('name', A, '--set', 'Zoe').strip(), 'Zoe')
        self.assertEqual(self.cli('name', A).strip(), 'Zoe')
        self.assertEqual(self.cli('name', A, '--set', '  ' + 'x' * 30).strip(), 'x' * 16)

    def test_handoff_successor_inherits(self):
        with self.c:
            n = bus.session_name(self.c, A)
        code, msg = bus.handoff(self.c, A, 'x', 'next', new_sid=NEW, spawn=False)
        self.assertEqual(code, 0, msg)
        self.assertEqual(bus.session_name(self.c, NEW, create=False), n)
        n2 = 'd' * 8 + '-0000-0000-0000-' + '0' * 12
        bus.handoff(self.c, NEW, 'x', 'n2', new_sid=n2, allow_dirty=True, spawn=False)
        self.assertEqual(bus.session_name(self.c, n2), n)

    def test_late_named_successor_inherits_by_lineage(self):
        with self.c:
            n = bus.session_name(self.c, A)
        with self.c:
            bus.touch(self.c, NEW)
            self.c.execute('UPDATE sessions SET handoff_from=? WHERE session_id=?', (A, NEW))
        self.assertEqual(bus.session_name(self.c, NEW), n)

    def test_old_db_without_table_is_migrated(self):
        self.c.execute('DROP TABLE session_names')
        self.c.commit()
        c2 = bus.connect()
        self.assertIn(bus.session_name(c2, A), bus.NAMES)


class TextTableTest(unittest.TestCase):
    """AGENT_BUS_LANG picks the few fixed owner-facing texts; the server name comes from AGENT_BUS_SERVER_HOST."""
    def setUp(self):
        self.addCleanup(setattr, bus, 'LANG', bus.LANG)

    def test_default_is_english(self):
        bus.LANG = 'en'
        self.assertIn('Where: its', bus.attach_line('task-w1'))
        self.assertIn('tmux attach -t task-w1', bus.attach_line('task-w1'))

    def test_spanish_text_and_server_name(self):
        bus.LANG = 'es'
        self.assertIn('Dónde: su pestaña', bus.attach_line('task-w1'))
        self.assertIn(bus.SERVER_HOST, bus.attach_line('task-w1'))
        self.assertIn(bus.SERVER_LABEL, bus.txt('took_over_title'))
        self.assertEqual(bus.txt('tz_note'), 'hora de Ciudad de México')

    def test_unknown_language_is_english(self):
        bus.LANG = 'fr'
        self.assertEqual(bus.txt('copy_closed_title'), 'Laptop copy closed: ')

    def test_copy_closed_body_names_the_folder(self):
        bus.LANG = 'es'
        self.assertIn('~/work/x', bus.txt('closed_used', where='~/work/x'))
        self.assertIn(bus.SERVER_LABEL, bus.txt('closed_tail'))

    def test_every_language_has_every_key(self):
        self.assertEqual(set(bus.TEXTS['en']), set(bus.TEXTS['es']))


if __name__ == '__main__':
    unittest.main()


class MoveToServerTest(BusBase):
    """move_plan / move_to_server: a closed laptop session moves to server only when its work is safe there."""

    def setUp(self):
        super().setUp()
        self.root = self.tmp.name
        g = lambda *a, cwd=None: subprocess.run(['git', *a], cwd=cwd, check=True, capture_output=True)
        self.origin = os.path.join(self.root, 'gh', 'your-org', 'demo.git')
        os.makedirs(os.path.dirname(self.origin))
        g('init', '-q', '--bare', self.origin)
        self.repo = os.path.join(self.root, 'demo')
        g('clone', '-q', self.origin, self.repo)
        for k, v in (('user.email', 't@t'), ('user.name', 't')):
            g('config', k, v, cwd=self.repo)
        Path(self.repo, 'a.txt').write_text('a')
        g('add', '.', cwd=self.repo); g('commit', '-qm', 'a', cwd=self.repo); g('push', '-q', 'origin', 'HEAD:main', cwd=self.repo)
        g('branch', '-q', '--set-upstream-to=origin/main', cwd=self.repo)
        g('config', 'remote.origin.pushurl', self.origin, cwd=self.repo)  # only a GitHub origin moves; a push stays local
        g('remote', 'set-url', 'origin', 'https://github.com/your-org/demo.git', cwd=self.repo)
        self.g = g
        self.ssh_calls = []
        self.saved = (bus.ssh, bus.copy_transcript, bus.live_agent_sessions)
        bus.ssh = lambda cmd, timeout=40: (self.ssh_calls.append(cmd) or (0, 'READY\n'))
        bus.copy_transcript = lambda sid: True
        bus.live_agent_sessions = lambda: set()
        os.environ.pop('AGENT_BUS_NO_MOVE', None)

    def tearDown(self):
        bus.ssh, bus.copy_transcript, bus.live_agent_sessions = self.saved
        super().tearDown()

    def row(self, cwd, host='local'):
        with self.c:
            self.c.execute("UPDATE sessions SET cwd=?, host=?, ended_at='2026-11-19T00:00:00Z' WHERE session_id=?", (cwd, host, A))
        return self.c.execute("SELECT * FROM sessions WHERE session_id=?", (A,)).fetchone()

    def test_clean_pushed_product_repo_moves(self):
        plan, why = bus.move_plan(self.repo)
        self.assertIsNone(why)
        self.assertEqual(plan['slug'], 'your-org/demo')
        ok, cwd = bus.move_to_server(self.c, A, self.row(self.repo))
        self.assertTrue(ok, cwd)
        r = self.c.execute("SELECT host FROM sessions WHERE session_id=?", (A,)).fetchone()
        self.assertEqual(r['host'], bus.SERVER_HOST)
        self.assertTrue(any('READY' in c for c in self.ssh_calls))

    def test_dirty_or_unpushed_stays(self):
        Path(self.repo, 'b.txt').write_text('b')
        self.assertEqual(bus.move_plan(self.repo), (None, 'uncommitted changes'))
        self.g('add', '.', cwd=self.repo); self.g('commit', '-qm', 'b', cwd=self.repo)
        self.assertEqual(bus.move_plan(self.repo), (None, 'commits not pushed'))
        ok, why = bus.move_to_server(self.c, A, self.row(self.repo))
        self.assertFalse(ok)
        self.assertEqual(self.c.execute("SELECT host FROM sessions WHERE session_id=?", (A,)).fetchone()['host'], 'local')

    def test_personal_repo_moves_with_its_own_origin(self):
        # The repos of an extra owner (AGENT_BUS_MOVE_OWNERS) move too. Here only the ssh alias of that owner reads them.
        url = 'git@github-alt:me-dev/app.git'
        for origin in (url, 'ssh://git@github-alt/me-dev/app.git', 'https://github.com/Me-Dev/app'):
            self.g('remote', 'set-url', 'origin', origin, cwd=self.repo)
            plan, why = bus.move_plan(self.repo)
            self.assertIsNone(why)
            self.assertEqual((plan['slug'], plan['url'], plan['gmail']), ('me-dev/app', url, 't@t'))
        ok, cwd = bus.move_to_server(self.c, A, self.row(self.repo))
        self.assertTrue(ok, cwd)
        self.assertTrue(any(url in c for c in self.ssh_calls))
        self.assertTrue(any('$HOME/personal' in c for c in self.ssh_calls))

    def test_unknown_owner_or_no_origin_stays(self):
        self.g('remote', 'set-url', 'origin', 'git@github.com:someone/agent-harness.git', cwd=self.repo)
        plan, why = bus.move_plan(self.repo)
        self.assertIsNone(plan)
        self.assertIn('the origin belongs to someone', why)
        self.assertIn('your-org, me-dev', why)
        self.assertEqual(bus.move_fix(why), '')  # the reason says the fix
        self.g('remote', 'remove', 'origin', cwd=self.repo)
        plan, why = bus.move_plan(self.repo)
        self.assertIsNone(plan)
        self.assertIn('no origin remote', why)
        self.assertEqual(bus.move_fix(why), '')

    def test_move_url(self):
        pr, me = 'your-org/liveops', 'me-dev/site'
        https, ssh_pr, ssh_me = f'https://github.com/{pr}.git', f'git@github.com:{pr}.git', f'git@github-alt:{me}.git'
        for url, slug, want in (
                (f'https://github.com/{pr}.git', pr, https), (f'https://github.com/{pr}', pr, https),
                (f'https://github.com/{pr}/', pr, https), (f'git@github.com:{pr}.git', pr, ssh_pr),
                (f'ssh://git@github.com/{pr}', pr, ssh_pr),
                # letter case: GitHub reads the owner and the host without it
                ('https://GitHub.com/YOUR-ORG/liveops.git', pr, https), ('git@github.com:Me-Dev/site', me, ssh_me),
                (f'https://github.com/{me}.git', me, ssh_me), (ssh_me, me, ssh_me),
                (f'ssh://git@github-alt/{me}.git', me, ssh_me),
                # a credential never goes into the stage
                (f'https://bot:s3cret@github.com/{pr}.git', pr, https), (f'https://s3cret@github.com/{pr}.git', pr, https),
                (f'https://u:p@s3cret@github.com/{pr}.git', pr, https), (f'ssh://git:s3cret@github.com/{pr}.git', pr, ssh_pr),
                (f'{bus.SERVER_LABEL}:git/tool.git', 'server:git/tool.git', '')):
            self.assertEqual(bus.move_slug(url), slug, url)
            self.assertEqual(bus.move_url(url, slug), want, url)

    def test_an_owner_name_on_another_host_does_not_move(self):
        for url in ('git@gitlab.com:me-dev/x', 'https://evil.com/a/me-dev/x', 'git@h:evil/your-org/x',
                    '/tmp/me-dev/x', 'https://github.com.evil.com/me-dev/x', 'https://evil.com/@github.com/me-dev/x',
                    'https://evil.com?@github.com/me-dev/x', 'http://github.com/me-dev/x', 'file:///x/me-dev/x',
                    'https://github.com/evil/me-dev/x', 'https://github.com/me-dev/..', 'https://github.com/me-dev/x\n',
                    'https://u:s3cret@gitlab.com/me-dev/x', 'ext::sh -c x me-dev/x'):
            self.assertIsNone(bus.move_slug(url), url)
            why = bus.move_refusal(url)
            self.assertNotIn('s3cret', why)
            self.assertEqual(bus.move_fix(why), '')
        self.assertIn('belongs to someone,', bus.move_refusal('https://u:s3cret@github.com/someone/x'))
        self.g('remote', 'set-url', 'origin', 'git@gitlab.com:me-dev/x.git', cwd=self.repo)
        self.assertIn('not a GitHub URL', bus.move_plan(self.repo)[1])

    def server(self):
        """A fake server home; bus.ssh runs its commands there. Returns (home, git output function)."""
        home = os.path.join(self.root, 'srv')
        os.makedirs(home)
        env = {**os.environ, 'HOME': home, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_TERMINAL_PROMPT': '0', 'GIT_ALLOW_PROTOCOL': 'file'}

        def ssh(cmd, timeout=40):
            self.ssh_calls.append(cmd)
            p = subprocess.run(['/bin/sh', '-c', cmd], capture_output=True, text=True, env=env, timeout=60, cwd=home)
            self.err = p.stderr
            return p.returncode, p.stdout
        bus.ssh = ssh
        return home, lambda d, *a: subprocess.run(['git', '-C', d, *a], capture_output=True, text=True).stdout.rstrip('\n')

    def plan(self, main, **kw):
        sha = subprocess.run(['git', '-C', self.repo, 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
        return {'main': main, 'top': main, 'slug': 'your-org/demo', 'url': 'file://' + self.origin, 'branch': 'main',
                'sha': sha, 'gname': 'T User', 'gmail': 't@t', **kw}

    def test_clone_source_order(self):
        home, out = self.server()
        desk, desk_url = os.path.join(home, 'release-desk', 'demo'), os.path.join(self.root, 'desk', 'your-org', 'demo.git')
        self.g('clone', '-q', '--bare', self.origin, desk_url)
        self.g('clone', '-q', desk_url, desk)
        origin = lambda n, **kw: (bus.prepare_repos([self.plan(os.path.join(home, n, 'demo'), **kw)]),
                                  out(os.path.join(home, n, 'demo'), 'remote', 'get-url', 'origin'))
        self.assertEqual(origin('a'), ((True, None), desk_url))  # 1: the desk's origin
        self.g('remote', 'set-url', 'origin', '/nowhere/your-org/demo.git', cwd=desk)
        self.assertEqual(origin('b'), ((True, None), 'file://' + self.origin))  # 2: the built URL
        self.g('remote', 'set-url', 'origin', '/nowhere/your-org/other.git', cwd=desk)  # a desk clone of another repo
        self.assertEqual(origin('c'), ((True, None), 'file://' + self.origin))
        self.assertFalse(origin('d', url='')[0][0])  # 3: git@github.com, which this test does not allow
        self.assertIn("transport 'ssh' not allowed", self.err)

    def test_a_live_server_session_keeps_the_branch_of_its_checkout(self):
        home, out = self.server()
        main = os.path.join(home, 'demo')
        self.g('clone', '-q', self.origin, main)
        self.g('checkout', '-q', '-b', 'other', cwd=main)
        os.makedirs(os.path.join(main, 'src'))
        with self.c:
            self.c.execute("UPDATE sessions SET host=?, cwd=? WHERE session_id=?", (bus.SERVER_LABEL, os.path.join(main, 'src'), B))
        self.assertEqual(bus.live_server_dirs(self.c, B), [])
        live = bus.live_server_dirs(self.c, A)
        self.assertEqual(live, [os.path.join(main, 'src')])
        ok, why = bus.prepare_repos([self.plan(main)], live=live)
        self.assertFalse(ok)
        self.assertIn('is on other and a live session works in it (use a worktree for main)', why)
        self.assertEqual(bus.move_fix(why), '')
        self.assertEqual(out(main, 'branch', '--show-current'), 'other')
        with self.c:  # move_to_server and the staged move ask the bus themselves
            self.c.execute("UPDATE sessions SET cwd=? WHERE session_id=?", (self.repo, B))
        self.g('fetch', '-q', self.origin, 'main:refs/remotes/origin/main', cwd=self.repo)
        self.g('checkout', '-q', '-b', 'mine', cwd=self.repo)
        s = self.row(self.repo)
        plan = dict(bus.move_plan(self.repo)[0], branch='main')
        with mock.patch.object(bus, 'move_checks', lambda *a, **k: (plan, [plan], None)):
            self.assertIn('a live session works in it', bus.move_to_server(self.c, A, s)[1], self.err)
        # the bus cannot say who is live: refused before any command
        self.ssh_calls.clear()
        self.assertEqual(bus.prepare_repos([self.plan(main)], live=bus.live_server_dirs(None, A)), (False, bus.LIVE_UNKNOWN))
        self.assertEqual(self.ssh_calls, [])
        # a session in a worktree inside that folder has its own checkout: the main one may switch
        wt = os.path.join(main, '.worktrees', 'x')
        self.g('worktree', 'add', '-q', '-b', 'x', wt, cwd=main)
        self.g('config', 'core.excludesFile', os.path.join(home, 'ign'), cwd=main)
        Path(home, 'ign').write_text('.worktrees\n')
        self.assertEqual(bus.prepare_repos([self.plan(main)], live=[wt]), (True, None), self.err)
        self.assertEqual(out(main, 'branch', '--show-current'), 'main')
        self.assertEqual(bus.prepare_repos([self.plan(main)], live=[main]), (True, None))  # the same branch: no switch

    def test_hostile_values_stay_text(self):
        home, out = self.server()
        bad = '$(touch PWNED) `touch PWNED` \'; touch PWNED; \' " \\ \n touch PWNED\n&& touch PWNED; %s ${x}'
        pwned = lambda: [d for d, _, f in os.walk(self.root) if 'PWNED' in f]
        main = os.path.join(home, bad, 'demo')
        self.assertEqual(bus.prepare_repos([self.plan(main, gname=bad, gmail=bad)], live=[bad, home + bad]), (True, None), self.err)
        self.assertEqual((out(main, 'config', 'user.name'), out(main, 'config', 'user.email')), (bad, bad))
        self.g('checkout', '-q', '-b', 'other', cwd=main)
        r0 = self.plan(main)
        for change in ({'branch': bad}, {'sha': bad}, {'slug': bad}, {'slug': 'your-org/' + bad, 'main': home + '/n1', 'url': ''},
                       {'url': bad, 'main': home + '/n2'}, {'url': '--upload-pack=touch PWNED', 'main': home + '/n3', 'slug': 'me-dev/x'},
                       {'slug': 'server:' + bad, 'main': home + '/n4'}, {'main': bad}, {'top': home + '/t/' + bad, 'branch': bad},
                       {'snap': {'bundle': bad, 'wip': bad, 'ref': bad}}):
            with self.subTest(change):
                r = {**r0, **change}
                if 'main' in change:
                    r['top'] = r['main']
                bus.prepare_repos([r], live=[bad, main + bad])  # refused, or a bad branch or slug that nothing uses
                self.assertEqual(pwned(), [])
        self.assertEqual(pwned(), [])

    def test_the_moved_session_reads_what_stayed_on_the_laptop(self):
        self.g('fetch', '-q', self.origin, 'main:refs/remotes/origin/main', cwd=self.repo)
        plan = bus.move_plan(self.repo)[0]
        self.assertEqual(bus.left_behind([plan]), '')
        with self.c:
            self.c.execute("UPDATE sessions SET stage='{}' WHERE session_id=?", (A,))
        self.assertEqual(bus.move_note(self.c, A), bus.MOVE_NOTE)
        Path(self.repo, 'a.txt').write_text('stashed')
        self.g('stash', cwd=self.repo)
        self.g('branch', 'pushed', cwd=self.repo)
        self.g('checkout', '-q', '-b', 'side', cwd=self.repo)
        self.g('commit', '-q', '--allow-empty', '-m', 'side', cwd=self.repo)
        self.g('checkout', '-q', plan['branch'], cwd=self.repo)
        Path(self.repo, '.git', 'info', 'exclude').write_text('.env.local\nnode_modules\nnotes.txt\n*.log\n')
        os.makedirs(os.path.join(self.repo, 'node_modules', 'x'))
        for f in ('.env.local', 'notes.txt', 'a.log', 'node_modules/x/i.js'):
            Path(self.repo, f).write_text('SECRET=1')
        want = f"1 stash, 1 branch with unpushed commits (side), ignored files (.env.local, notes.txt) in {plan['top']}"
        self.assertEqual(bus.left_behind([plan]), want)
        wt = os.path.join(self.root, 'other-wt')
        self.g('worktree', 'add', '-q', '-b', 'other-wt', wt, cwd=self.repo)
        self.assertEqual(bus.left_behind([plan]), want)  # a clean worktree is nothing to name
        Path(wt, 'b.txt').write_text('x')
        want = want.replace(', ignored', ', uncommitted changes in 1 other worktree (other-wt), ignored')
        self.assertEqual(bus.left_behind([plan]), want)
        self.assertNotIn('worktree', bus.left_behind([plan, bus.move_plan(wt, snap=True)[0]]))  # it moves too
        ok, why = bus.move_to_server(self.c, A, self.row(self.repo))
        self.assertTrue(ok, why)
        self.assertEqual(bus.move_note(self.c, A), f'{bus.MOVE_NOTE}On the laptop remain, not moved: {want}. ')

    def test_personal_folder_resumes_in_personal(self):
        personal = os.path.join(os.path.expanduser('~'), 'personal')
        self.assertEqual(bus.move_plan(personal), ({'cwd': personal, 'top': None}, None))

    def test_server_private_repo_moves(self):
        # A private repo kept only on the server has a server origin and moves like a product repo.
        home = os.path.expanduser('~')
        h = bus.SERVER_LABEL
        for url in (h + ':git/tool.git', 'user@' + h + ':git/tool.git', h + ':~/git/tool.git',
                    'ssh://' + h + '/~/git/tool.git', h + ':git/tool.git/', home + '/git/tool.git'):
            self.assertEqual(bus.move_slug(url), 'server:git/tool.git', url)
        for url in ('git@github.com:someone/tool.git', 'other-host:git/tool.git', h + ':git/../etc.git',
                    '/tmp/git/tool.git', ''):
            self.assertIsNone(bus.move_slug(url), url)
        self.assertEqual(bus.move_slug('git@github.com:your-org/demo.git'), 'your-org/demo')
        self.g('remote', 'set-url', 'origin', h + ':git/tool.git', cwd=self.repo)
        self.g('update-ref', 'refs/remotes/origin/main', 'HEAD', cwd=self.repo)
        # The main checkout is shared on the server: it stays; a worktree of it moves.
        self.assertEqual(bus.move_plan(self.repo), (None, 'works in the main checkout of a server repo (use a worktree)'))
        # A session that only used that checkout (a merge, a read): clean and pushed, so nothing has to move.
        work = os.path.join(os.path.expanduser('~'), 'work')
        with mock.patch.object(bus, 'laptop_only_use', lambda sid: ''), \
                mock.patch.object(bus, 'used_repo_dirs', lambda sid, key='dirs': [self.repo] if key == 'dirs' else []):
            self.assertEqual(bus.move_checks(work, A, snap=True), ({'cwd': work, 'top': None}, [], None))
            self.assertEqual(bus.move_checks(self.repo, A, snap=True)[2], bus.SHARED_CHECKOUT)  # as the cwd it stays
            Path(self.repo, 'dirty.txt').write_text('x')
            self.assertEqual(bus.move_checks(work, A, snap=True)[2], f'{self.repo}: {bus.SHARED_CHECKOUT}'.replace(
                os.path.expanduser('~'), '~'))
            os.remove(os.path.join(self.repo, 'dirty.txt'))
        wt = os.path.join(self.root, 'demo-wt')
        self.g('worktree', 'add', '-q', '-b', 'feat', wt, cwd=self.repo)
        self.g('update-ref', 'refs/remotes/origin/feat', 'HEAD', cwd=self.repo)
        plan, why = bus.move_plan(wt)
        self.assertIsNone(why)
        self.assertEqual(plan['slug'], 'server:git/tool.git')
        self.assertEqual((plan['top'], plan['main'], plan['branch']), (os.path.realpath(wt), os.path.realpath(self.repo), 'feat'))

    def test_prepare_clones_a_server_private_repo(self):
        # The server half: PREPARE_SH clones a "server:" slug from $HOME/<path>, not from GitHub.
        fake_home = os.path.join(self.root, 'srv')
        bare = os.path.join(fake_home, 'git', 'tool.git')
        os.makedirs(os.path.dirname(bare))
        self.g('clone', '-q', '--bare', self.origin, bare)
        sha = subprocess.run(['git', '-C', self.repo, 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
        main = os.path.join(fake_home, 'tool')
        q = {k: bus.shlex_quote(v) for k, v in bus.prepare_vars({
            'main': main, 'top': main, 'slug': 'server:git/tool.git', 'branch': 'main', 'sha': sha}).items()}
        env = {**os.environ, 'HOME': fake_home, 'GIT_CONFIG_NOSYSTEM': '1'}
        p = subprocess.run(['bash', '-c', bus.PREPARE_SH % q], capture_output=True, text=True, env=env, timeout=60)
        self.assertIn('READY', p.stdout, p.stderr)
        url = subprocess.run(['git', '-C', main, 'remote', 'get-url', 'origin'], capture_output=True, text=True).stdout.strip()
        self.assertEqual(url, bare)

    def test_prepare_clones_a_personal_repo_from_its_url(self):
        # Not from GitHub by the slug, and not from a release-desk clone with the same folder name.
        fake_home = os.path.join(self.root, 'srv')
        desk = os.path.join(fake_home, 'release-desk', 'demo')
        self.g('clone', '-q', self.origin, desk)
        self.g('remote', 'set-url', 'origin', '/nowhere/wrong.git', cwd=desk)
        sha = subprocess.run(['git', '-C', self.repo, 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
        main = os.path.join(fake_home, 'personal', 'demo')
        r = {'main': main, 'top': main, 'slug': 'me-dev/demo', 'url': 'file://' + self.origin, 'branch': 'main',
             'sha': sha, 'gname': 'T User', 'gmail': 't@t'}
        env = {**os.environ, 'HOME': fake_home, 'GIT_CONFIG_NOSYSTEM': '1'}

        def prepare(**kw):
            q = {k: bus.shlex_quote(v) for k, v in bus.prepare_vars({**r, **kw}).items()}
            return subprocess.run(['bash', '-c', bus.PREPARE_SH % q], capture_output=True, text=True, env=env, timeout=60)
        self.assertNotEqual(prepare(url='').returncode, 0)  # no URL: refused, never a guess
        self.assertFalse(os.path.exists(main))
        p = prepare()
        self.assertIn('READY', p.stdout, p.stderr)
        conf = lambda k: subprocess.run(['git', '-C', main, 'config', '--local', k], capture_output=True, text=True).stdout.strip()
        self.assertEqual((conf('remote.origin.url'), conf('user.name'), conf('user.email')), (r['url'], 'T User', 't@t'))

    def test_home_resumes_in_work(self):
        plan, why = bus.move_plan(os.path.expanduser('~'))
        self.assertEqual(plan['cwd'], os.path.expanduser('~/work'))
        self.assertIsNone(plan['top'])

    def test_running_session_never_moves(self):
        bus.live_agent_sessions = lambda: {A}
        self.assertEqual(bus.move_to_server(self.c, A, self.row(self.repo)), (False, 'the session runs now'))

    def test_switch_off(self):
        os.environ['AGENT_BUS_NO_MOVE'] = '1'
        try:
            self.assertFalse(bus.move_to_server(self.c, A, self.row(self.repo))[0])
        finally:
            os.environ.pop('AGENT_BUS_NO_MOVE')


class ResumeCommandTest(BusBase):
    def test_running_session_exits_3(self):
        r = subprocess.run([sys.executable, str(PATH), 'resume', A, '--text', 'hola'], capture_output=True, text=True,
                           env=dict(os.environ), timeout=10)
        self.assertEqual(r.returncode, 3)

    def test_closed_session_gets_a_met_wait(self):
        with self.c:
            self.c.execute("UPDATE sessions SET ended_at='2026-11-19T00:00:00Z' WHERE session_id=?", (A,))
        n = bus.meet(self.c, 'task', 'resume-x', 'hola', A, add=True, resume=True)
        self.assertEqual(n, 1)
        s = self.c.execute("SELECT parked_at FROM sessions WHERE session_id=?", (A,)).fetchone()
        self.assertTrue(s['parked_at'])


SESS = 'd' * 8 + '-0000-0000-0000-' + '0' * 12


class RemoteBusTest(unittest.TestCase):
    """Client role against a local `agent-bus dbd` (no ssh, no real server)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        self.server_db = os.path.join(t, 'server.db')
        self.good = f"env AGENT_BUS_ROLE=server AGENT_BUS_DB={self.server_db} {sys.executable} {PATH} dbd"
        self.env = dict(os.environ, AGENT_BUS_ROLE='client', AGENT_BUS_CLIENT_DIR=t, AGENT_BUS_REMOTE_CMD=self.good,
                        CLAUDE_SESSION_ID=SESS, HERDR_PANE_ID='w1:p1')
        self.env.pop('AGENT_BUS_DB', None)
        self.saved = {k: os.environ.get(k) for k in ('AGENT_BUS_ROLE', 'AGENT_BUS_CLIENT_DIR', 'AGENT_BUS_REMOTE_CMD')}

    def tearDown(self):
        if bus._REMOTE is not None:
            bus._REMOTE.close()
        bus._REMOTE = None
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def run_cli(self, *a, cmd=None, stdin=None):
        env = dict(self.env)
        if cmd is not None:
            env['AGENT_BUS_REMOTE_CMD'] = cmd
        return subprocess.run([sys.executable, str(PATH), *a], input=stdin, capture_output=True, text=True, env=env, timeout=60)

    def outbox(self):
        out = []
        for n in ('client-outbox.sending', 'client-outbox.jsonl'):  # a failed flush moves lines to .sending
            p = os.path.join(self.tmp.name, n)
            if os.path.exists(p):
                with open(p) as fh:
                    out += [x for x in fh.read().splitlines() if x.strip()]
        return out

    def test_rollback_applies_queued_lines_to_the_local_bus(self):
        # server away: a claim and a hook queue. After a rollback the laptop is local again and
        # `agent-bus flush` applies the queued lines to the laptop bus.db.
        r = self.run_cli('claim', 'topic', 'rolled', cmd='false')
        self.assertIn('queued', r.stdout)
        hook = json.dumps({'session_id': SESS, 'hook_event_name': 'Stop'})
        self.run_cli('hook', stdin=hook, cmd='false')
        laptop_db = os.path.join(self.tmp.name, 'laptop.db')
        env = dict(self.env, AGENT_BUS_ROLE='local', AGENT_BUS_DB=laptop_db)
        r = subprocess.run([sys.executable, str(PATH), 'flush'], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('sent 2', r.stdout)
        import sqlite3
        c = sqlite3.connect(laptop_db)
        try:
            self.assertEqual(c.execute("SELECT key FROM claims WHERE session_id=?", (SESS,)).fetchall(), [('rolled',)])
        finally:
            c.close()
        self.assertEqual(self.outbox(), [])

    def test_laptop_hook_runs_on_server_with_laptop_fields_and_its_time(self):
        hook = json.dumps({'session_id': SESS, 'hook_event_name': 'SessionStart', 'cwd': self.tmp.name})
        self.run_cli('hook', stdin=hook, cmd='false')  # queued: server away
        rec = json.loads(self.outbox()[0])
        self.assertEqual(rec['pre']['pane'], 'w1:p1')
        r = self.run_cli('flush')
        self.assertEqual(r.returncode, 0, r.stderr)
        row = self.server_rows("SELECT pane, host, last_seen FROM sessions WHERE session_id=?", SESS)[0]
        self.assertEqual(row, ('w1:p1', 'local', rec['time']))  # a laptop session; the time it fired

    def test_agent_machine_hook_registers_under_its_name(self):
        # a VM's hooks sent no --host, so server stored its sessions as laptop sessions.
        self.env['AGENT_BUS_HOST'] = 'agent-box'
        cwd = os.path.join(self.tmp.name, 'gateway-app')
        os.makedirs(cwd)
        for a in (['init', '-q', '-b', 'main'], ['checkout', '-q', '-b', 'fix/gate']):
            subprocess.run(['git', '-C', cwd, *a], check=True, capture_output=True)
        hook = json.dumps({'session_id': SESS, 'hook_event_name': 'SessionStart', 'cwd': cwd})
        self.run_cli('hook', stdin=hook, cmd='false')  # queued: server away
        rec = json.loads(self.outbox()[0])
        self.assertEqual(rec['pre'], {'branch': 'fix/gate', 'repo': 'gateway-app'})  # git read there, no Herdr pane
        self.assertEqual(bus.flag(rec['args'], '--host'), 'agent-box')
        r = self.run_cli('flush')
        self.assertEqual(r.returncode, 0, r.stderr)
        row = self.server_rows("SELECT pane, host, cwd, branch, repo FROM sessions WHERE session_id=?", SESS)[0]
        self.assertEqual(row, ('', 'agent-box', cwd, 'fix/gate', 'gateway-app'))
        self.assertEqual(self.server_rows("SELECT kind, key FROM claims WHERE session_id=? AND released_at IS NULL", SESS),
                         [('branch', 'gateway-app:fix/gate')])
        stop = json.dumps({'session_id': SESS, 'hook_event_name': 'Stop'})
        self.assertEqual(self.run_cli('hook', stdin=stop).returncode, 0)
        self.assertEqual(self.server_rows("SELECT host, branch FROM sessions WHERE session_id=?", SESS),
                         [('agent-box', 'fix/gate')])

    def test_killed_flush_repeats_no_applied_line(self):
        # A flush killed after 2 of 3 lines left .sending and .sending.done=2: only the third line is applied.
        lines = [json.dumps({'kind': 'cli', 'argv': ['claim', 'topic', f't{i}', '--session', SESS]}) for i in range(3)]
        with open(os.path.join(self.tmp.name, 'client-outbox.sending'), 'w') as fh:
            fh.write('\n'.join(lines) + '\n')
        with open(os.path.join(self.tmp.name, 'client-outbox.sending.done'), 'w') as fh:
            fh.write('2')
        r = self.run_cli('flush')
        self.assertIn('sent 1', r.stdout)
        self.assertEqual(self.server_rows("SELECT key FROM claims"), [('t2',)])
        self.assertEqual(self.outbox(), [])
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, 'client-outbox.sending.done')))

    def test_busy_bus_keeps_the_line(self):
        os.environ.update(AGENT_BUS_ROLE='client', AGENT_BUS_CLIENT_DIR=self.tmp.name, AGENT_BUS_REMOTE_CMD=self.good)
        bus.outbox_append({'kind': 'cli', 'argv': ['claim', 'topic', 'busy', '--session', SESS]})
        orig = bus.cli
        def locked(argv):
            raise sqlite3.OperationalError('database is locked')
        bus.cli = locked
        try:
            with self.assertRaises(bus.BusOffline):
                bus.flush()
        finally:
            bus.cli = orig
        self.assertEqual(len(self.outbox()), 1)
        self.assertEqual(bus.flush(), 1)
        self.assertEqual(self.server_rows("SELECT key FROM claims"), [('busy',)])

    def test_dbd_ends_a_transaction_that_waits_too_long(self):
        env = dict(os.environ, AGENT_BUS_ROLE='server', AGENT_BUS_DB=self.server_db, AGENT_BUS_DBD_TXN_LIMIT='1')
        p = subprocess.Popen([sys.executable, str(PATH), 'dbd'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             env=env, text=True)
        try:
            self.assertIn('hello', p.stdout.readline())
            p.stdin.write(json.dumps({'op': 'execute', 'sql': "INSERT INTO events VALUES('t','s','x','{}')",
                                      'params': []}) + '\n')
            p.stdin.flush()
            self.assertIn('rowcount', p.stdout.readline())
            self.assertEqual(p.wait(timeout=5), 0)  # no next line within 1 s: rolled back and ended
        finally:
            if p.poll() is None:
                p.kill()
        c = sqlite3.connect(self.server_db, timeout=0.2)
        try:
            c.execute("INSERT INTO events VALUES('t2','s','y','{}')")  # the lock is free
            c.commit()
            self.assertEqual(c.execute("SELECT count(*) FROM events WHERE type='x'").fetchone()[0], 0)
        finally:
            c.close()

    def server_rows(self, sql, *params):
        import sqlite3
        c = sqlite3.connect(self.server_db)
        try:
            return c.execute(sql, params).fetchall()
        finally:
            c.close()

    def hook_line(self, event='SessionStart'):
        return json.dumps({'session_id': SESS, 'hook_event_name': event, 'cwd': '/tmp'})

    def test_claim_then_owners_and_who(self):
        r = self.run_cli('claim', 'topic', 'Algo')
        self.assertEqual(r.returncode, 0, r.stderr)
        o = json.loads(self.run_cli('owners', 'topic', 'Algo').stdout)
        self.assertEqual([x['session_id'] for x in o], [SESS])
        w = self.run_cli('who', SESS)
        self.assertEqual(w.returncode, 0, w.stderr)
        self.assertIn('Algo', w.stdout)

    def test_hook_is_queued_then_flushed(self):
        r = self.run_cli('hook', stdin=self.hook_line())
        self.assertEqual(r.returncode, 0)
        import time
        for _ in range(50):  # the hook may start a background flush
            if not self.outbox():
                break
            time.sleep(0.1)
        f = self.run_cli('flush')
        self.assertEqual(f.returncode, 0, f.stderr)
        self.assertEqual(len(self.server_rows('SELECT 1 FROM sessions WHERE session_id=?', SESS)), 1)

    def test_hook_queues_with_pane_when_server_away(self):
        self.run_cli('hook', stdin=self.hook_line(), cmd='false')
        lines = [json.loads(x) for x in self.outbox()]
        self.assertEqual((lines[0]['kind'], lines[0]['pre']['pane']), ('hook', 'w1:p1'))

    def test_order_is_kept(self):
        self.run_cli('hook', stdin=self.hook_line(), cmd='false')
        q = self.run_cli('claim', 'topic', 'Orden', cmd='false')
        self.assertIn('queued', q.stdout)
        self.assertEqual(len(self.outbox()), 2)
        f = self.run_cli('flush')
        self.assertEqual(f.returncode, 0, f.stderr)
        self.assertEqual(self.outbox(), [])
        self.assertEqual(len(self.server_rows("SELECT 1 FROM claims WHERE key='Orden' AND session_id=?", SESS)), 1)
        self.assertEqual(len(self.server_rows('SELECT 1 FROM sessions WHERE session_id=?', SESS)), 1)

    def test_server_away(self):
        c = self.run_cli('claim', 'topic', 'Offline', cmd='false')
        self.assertEqual(c.returncode, 0)
        self.assertIn('queued', c.stdout)
        o = self.run_cli('owners', 'topic', 'Offline', cmd='false')
        self.assertEqual((o.returncode, o.stdout.strip()), (0, '[]'))
        self.assertEqual(self.run_cli('park', '--wait', 'person:A', '--note-file', '-', stdin='n', cmd='false').returncode, 3)
        self.assertEqual(self.run_cli('waits', cmd='false').returncode, 3)
        # the next call with a good server sends the queued claim first
        ok = self.run_cli('owners', 'topic', 'Offline')
        self.assertEqual([x['session_id'] for x in json.loads(ok.stdout)], [SESS])
        self.assertEqual(self.outbox(), [])

    def test_dbd_refuses_when_not_server(self):
        bad = f"env AGENT_BUS_ROLE=local AGENT_BUS_DB={self.server_db} {sys.executable} {PATH} dbd"
        r = self.run_cli('owners', 'topic', 'x', cmd=bad)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, '[]'))
        self.assertIn('unreachable', r.stderr)
        self.assertEqual(self.run_cli('waits', cmd=bad).returncode, 3)

    def connect_inproc(self):
        os.environ.update(AGENT_BUS_ROLE='client', AGENT_BUS_CLIENT_DIR=self.tmp.name, AGENT_BUS_REMOTE_CMD=self.good)
        bus._REMOTE = None
        return bus.connect()

    def test_remote_row_forms_and_errors(self):
        c = self.connect_inproc()
        with c:
            bus.touch(c, SESS)
        row = c.execute('SELECT session_id, pane FROM sessions WHERE session_id=?', (SESS,)).fetchone()
        self.assertEqual((row['session_id'], row[0], row[1]), (SESS, SESS, None))
        self.assertEqual(set(dict(row)), {'session_id', 'pane'})
        sid, pane = row
        self.assertEqual(sid, SESS)
        self.assertEqual(dict(c.execute('SELECT session_id, 1 FROM sessions')), {SESS: 1})
        import sqlite3
        with self.assertRaises(sqlite3.OperationalError):
            c.execute('SELECT * FROM no_such_table')

    def test_exception_in_with_rolls_back(self):
        c = self.connect_inproc()
        with self.assertRaises(RuntimeError):
            with c:
                bus.touch(c, SESS)
                raise RuntimeError('x')
        self.assertEqual(c.execute('SELECT COUNT(*) FROM sessions').fetchone()[0], 0)
        self.assertEqual(self.server_rows('SELECT COUNT(*) FROM sessions')[0][0], 0)


class ServerRoleTest(unittest.TestCase):
    """AGENT_BUS_ROLE=server in this process; every outside effect is replaced."""
    PATCHED = ('end_task_tmux', 'tmux_name', 'git', 'git_status', 'herdr', 'schedule_tab_close')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved_env = {k: os.environ.get(k) for k in ('AGENT_BUS_ROLE', 'AGENT_BUS_DB', 'AGENT_BUS_PARKED_DIR')}
        os.environ.update(AGENT_BUS_ROLE='server', AGENT_BUS_DB=os.path.join(self.tmp.name, 'bus.db'),
                          AGENT_BUS_PARKED_DIR=os.path.join(self.tmp.name, 'parked'))
        self.saved = {k: getattr(bus, k) for k in self.PATCHED}
        self.herdr_calls, self.ended, self.dirty = [], [], ''
        bus.herdr = lambda *a, timeout=15: self.herdr_calls.append(a) or ''
        bus.schedule_tab_close = lambda tab, delay=15: self.herdr_calls.append(('close', tab))
        bus.tmux_name = lambda: 'task-wdddddddd'
        bus.end_task_tmux = lambda name, sid, delay=15: self.ended.append(name) or True
        bus.git = lambda cwd, *a: self.dirty if a[:1] == ('status',) else ''
        bus.git_status = lambda cwd: self.dirty
        self.c = bus.connect()

    def tearDown(self):
        self.c.close()
        for k, v in self.saved.items():
            setattr(bus, k, v)
        for k, v in self.saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def test_hook_records_host_and_tmux(self):
        bus.hook(json.dumps({'session_id': SESS, 'hook_event_name': 'SessionStart', 'cwd': self.tmp.name}))
        r = self.c.execute('SELECT host, tmux FROM sessions WHERE session_id=?', (SESS,)).fetchone()
        self.assertEqual((r['host'], r['tmux']), ('server', 'task-wdddddddd'))

    def test_park_ends_task_tmux_without_herdr(self):
        bus.hook(json.dumps({'session_id': SESS, 'hook_event_name': 'SessionStart', 'cwd': self.tmp.name}))
        code, msg = bus.park(self.c, SESS, ['person:Ana'], 'x', 'note')
        self.assertEqual(code, 0, msg)
        self.assertEqual(self.ended, ['task-wdddddddd'])
        self.assertEqual(self.herdr_calls, [])

    def test_auto_park_ends_the_task_tmux_named_in_the_bus_row(self):
        bus.hook(json.dumps({'session_id': SESS, 'hook_event_name': 'SessionStart', 'cwd': self.tmp.name}))
        bus.tmux_name = lambda: None   # the coordinator runs outside the session's tmux
        self.dirty = ' M f'            # the session could not commit first: no worktree check
        code, msg = bus.park(self.c, SESS, [], 'tu respuesta en Polar', '', polar_fn=lambda sid: ['aaaaaaaaaaaa'], auto=True)
        self.assertEqual(code, 0, msg)
        self.assertEqual(self.ended, ['task-wdddddddd'])
        self.assertEqual(self.herdr_calls, [])
        self.assertTrue(self.c.execute('SELECT parked_at FROM sessions WHERE session_id=?', (SESS,)).fetchone()[0])

    def test_auto_park_never_ends_another_tmux_session(self):
        bus.hook(json.dumps({'session_id': SESS, 'hook_event_name': 'SessionStart', 'cwd': self.tmp.name}))
        with self.c:
            self.c.execute("UPDATE sessions SET tmux='release-desk' WHERE session_id=?", (SESS,))
        code, msg = bus.park(self.c, SESS, [], 'x', '', polar_fn=lambda sid: ['aaaaaaaaaaaa'], auto=True)
        self.assertEqual(code, 3, msg)
        self.assertEqual(self.ended, [])
        self.assertIsNone(self.c.execute('SELECT parked_at FROM sessions WHERE session_id=?', (SESS,)).fetchone()[0])

    def test_park_dirty_worktree_refused(self):
        bus.hook(json.dumps({'session_id': SESS, 'hook_event_name': 'SessionStart', 'cwd': self.tmp.name}))
        self.dirty = ' M file'
        code, msg = bus.park(self.c, SESS, ['person:Ana'], 'x', 'note')
        self.assertEqual(code, 2)
        self.assertIn('uncommitted', msg)
        self.assertEqual(self.ended, [])

    def test_tool_leftovers_do_not_refuse_a_park(self):
        left = '?? .test-build/\n?? .worktrees/\n?? supabase/.temp/linked-project.json'
        for status, dirty in ((left, False), ('?? supabase/.temp/', False), (left + '\n?? src/new.ts', True),
                              ('M supabase/.temp/x', True), ('(git status timed out)', True)):
            with mock.patch.object(bus, 'git_status', lambda d, s=status: s):
                self.assertEqual(bus.dirty_dir(self.tmp.name) is not None, dirty, status)

    def test_uncommitted_work_in_a_nested_worktree_refuses_a_park(self):
        with tempfile.TemporaryDirectory() as top:
            top = os.path.realpath(top)
            inner = os.path.join(top, '.worktrees', 'x')
            os.makedirs(os.path.join(inner, '.git'))
            for inside, want in (('', None), ('?? .test-build/', None), ('?? new.txt', inner)):
                with mock.patch.object(bus, 'git_status', lambda d, s=inside: s if d == inner else '?? .worktrees/'), \
                        mock.patch.object(bus, 'git', lambda d, *a: top):
                    self.assertEqual(bus.dirty_dir(top), want, inside)

    def test_ssh_runs_locally(self):
        calls = []
        orig = bus.subprocess.run
        bus.subprocess.run = lambda argv, **kw: calls.append(argv) or subprocess.CompletedProcess(argv, 0, 'out', '')
        try:
            self.assertEqual(bus.ssh('echo hi'), (0, 'out'))
        finally:
            bus.subprocess.run = orig
        self.assertEqual(calls, [['/bin/sh', '-c', 'echo hi']])

    def test_wake_laptop_session_returns_false(self):
        with self.c:
            bus.touch(self.c, SESS)
        ok, why = bus.wake_one(self.c, SESS, [])
        self.assertFalse(ok)
        self.assertIn('laptop', why)
        self.assertEqual(self.herdr_calls, [])
        self.assertIsNone(self.c.execute('SELECT ended_at FROM sessions WHERE session_id=?', (SESS,)).fetchone()[0])


NEWSID = 'c' * 8 + '-0000-0000-0000-' + '0' * 12


# ---- deliveries --------------------------------------------------------------------------------------------------
def minutes_ago(n):
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(minutes=n)).strftime('%Y-%m-%dT%H:%M:%SZ')


class DeliverBase(BusBase):
    """In-process deliveries: every outside effect (type into a pane or tmux, ssh, herdr, inbox, wake) is a stub."""
    PATCHED = ('deliver_tmux', 'deliver_pane', 'ssh', 'herdr', 'append_inbox', 'wake', '_wake_one', 'wake_remote',
               'write_retry')

    def setUp(self):
        super().setUp()
        self.saved = {k: getattr(bus, k) for k in self.PATCHED}
        self.saved_env = os.environ.get('AGENT_BUS_ROLE')
        self.rc, self.rc_tmux = 0, 0
        self.wake_res = ['ok: woke']
        self.saved_cdir = os.environ.get('AGENT_BUS_CLIENT_DIR')
        os.environ['AGENT_BUS_CLIENT_DIR'] = os.path.join(self.tmp.name, 'client')  # the done journal
        self.pane_calls, self.tmux_calls, self.inbox, self.wake_calls, self.ssh_calls = [], [], [], [], []
        self.stashes = []
        self.panes = ['w4:p1']  # panes the fake Herdr lists
        self.agents = [A, B]    # sessions that the fake Herdr shows as running
        self.tmux_alive = 'Y'
        bus.deliver_pane = lambda pane, text, stash=False: self.pane_calls.append((pane, text)) or self.stashes.append(stash) or self.rc
        bus.deliver_tmux = lambda name, text, stash=False: self.tmux_calls.append((name, text)) or self.stashes.append(stash) or self.rc_tmux
        bus.append_inbox = lambda line: self.inbox.append(line)
        bus.herdr = lambda *a, timeout=15: json.dumps({'result': {
            'panes': [{'pane_id': p} for p in self.panes],
            'agents': [{'agent_session': {'value': s}} for s in self.agents]}})
        bus.ssh = lambda cmd, timeout=40: self.ssh_calls.append(cmd) or (0, self.tmux_alive)
        bus.wake = self.fake_wake

    def fake_wake(self, c, n=2, only=None, **kw):
        """Like a real wake: when the result starts with «ok: », the session's met waits reach it (woken_at)."""
        self.wake_calls.append((n, only))
        if self.wake_res and self.wake_res[0].startswith('ok: '):
            with c:
                c.execute('UPDATE waits SET woken_at=? WHERE session_id=? AND met_at IS NOT NULL AND woken_at IS NULL',
                          (bus.now(), only))
        return self.wake_res

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(bus, k, v)
        if self.saved_cdir is None:
            os.environ.pop('AGENT_BUS_CLIENT_DIR', None)
        else:
            os.environ['AGENT_BUS_CLIENT_DIR'] = self.saved_cdir
        if self.saved_env is None:
            os.environ.pop('AGENT_BUS_ROLE', None)
        else:
            os.environ['AGENT_BUS_ROLE'] = self.saved_env
        super().tearDown()

    def set_session(self, sid=A, **cols):
        with self.c:
            for k, v in cols.items():
                self.c.execute(f'UPDATE sessions SET {k}=? WHERE session_id=?', (v, sid))

    def row(self, did):
        return self.c.execute('SELECT * FROM deliveries WHERE id=?', (did,)).fetchone()

    def rows(self):
        return self.c.execute('SELECT * FROM deliveries ORDER BY id').fetchall()

    def add_wait(self, sid, kind, key, met=False, delivery=None, woken=False):
        with self.c:
            cur = self.c.execute('INSERT INTO waits(session_id, kind, key, about, created_at, met_at, delivery_id, woken_at) '
                                 'VALUES(?,?,?,?,?,?,?,?)',
                                 (sid, kind, key, f'{kind} {key}', bus.now(), bus.now() if met else None, delivery,
                                  bus.now() if woken else None))
        return cur.lastrowid

    def outcome_id(self, outcome):
        return int(outcome.split()[1].rstrip(':')) if outcome.startswith('queued') else None


LIMIT_MENU = """  Ran 1 shell command
  ⎿  You've hit your Fable limit · resets Nov 30 at 10am (America/Mexico_City)
▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔
  What do you want to do?
  ❯ 1. Stop and wait for limit to reset
    2. Wait here, then continue automatically at Nov 30 at 10am
    3. Switch to usage credits
  Enter to confirm · Esc to cancel
"""
LIMIT_MENU_GONE = """  ⎿  You've hit your Fable limit · resets Nov 30 at 10am (America/Mexico_City)
────────────────────────────────────────
❯ 
────────────────────────────────────────
  ⏵⏵ auto mode on (shift+tab to cycle)
"""


class LimitMenuTest(DeliverBase):
    """The menu after a model limit has no input box and waits for a key: the bus presses Escape, and no other key."""
    PATCHED = DeliverBase.PATCHED + ('place_screen',)

    def test_the_real_screen_is_the_menu_and_a_quote_or_another_menu_is_not(self):
        self.assertTrue(bus.limit_menu(LIMIT_MENU))
        self.assertFalse(bus.limit_menu(LIMIT_MENU + '[task-59d20:2.1.331*            "x" 17:31 23-Nov-26\n'))  # no bar in -p
        self.assertFalse(bus.limit_menu(LIMIT_MENU_GONE))
        self.assertFalse(bus.limit_menu(''))
        self.assertFalse(bus.limit_menu(None))
        quoted = '⏺ The screen said:\n' + LIMIT_MENU + LIMIT_MENU_GONE   # a message quotes it above a live input box
        self.assertFalse(bus.limit_menu(quoted))
        no_cursor = LIMIT_MENU.replace('❯ 1.', '  1.')
        self.assertFalse(bus.limit_menu(no_cursor))
        other = LIMIT_MENU.replace('What do you want to do?', 'Do you want to proceed?')
        self.assertFalse(bus.limit_menu(other))
        prose = '⏺ Options: Stop and wait for limit to reset, or switch.\n  What do you want to do?\n  ❯ 1. Yes\n  Esc to cancel\n'
        self.assertFalse(bus.limit_menu(prose))

    def test_a_failed_laptop_try_logs_the_herdr_deliver_exit_code_and_its_meaning(self):
        self.set_session(host='local', pane='w4:p1')
        logged = []
        bus.place_screen = lambda host, place: ''
        self.rc = 5
        with mock.patch.object(bus, 'log_line', lambda m: logged.append(m)):
            bus.deliver(self.c, A, 'continue')
        self.assertTrue(any('herdr-deliver exit 5' in m and 'no Claude Code input box' in m for m in logged), logged)

    def test_a_delivery_closes_the_menu_on_the_laptop_and_the_next_try_types_the_text(self):
        self.set_session(host='local', pane='w4:p1')
        screens, keys = [LIMIT_MENU], []
        bus.place_screen = lambda host, place: screens[-1]
        herdr = bus.herdr
        bus.herdr = lambda *a, timeout=15: keys.append(a) or '{}' if a[:2] == ('pane', 'send-keys') else herdr(*a)
        self.rc = 5
        out = bus.deliver(self.c, A, 'continue')
        self.assertTrue(out.startswith('queued'), out)
        self.assertIn('Escape closed it', out)
        self.assertEqual(keys, [('pane', 'send-keys', 'w4:p1', 'Escape')])
        self.assertEqual(self.inbox, [])
        screens.append(LIMIT_MENU_GONE)
        self.rc = 0
        bus.pull(self.c)
        self.assertIsNotNone(self.rows()[0]['done_at'])
        self.assertEqual(len(keys), 1)  # one Escape, no more

    def test_a_delivery_closes_the_menu_in_a_server_tmux(self):
        self.set_session(host='server', tmux='task-wx')
        bus.place_screen = lambda host, place: LIMIT_MENU
        self.rc_tmux = 5
        out = bus.deliver(self.c, A, 'continue')
        self.assertIn('Escape closed it', out)
        sent = [c for c in self.ssh_calls if 'send-keys' in c]
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].endswith(' Escape') and 'task-wx' in sent[0], sent[0])

    def test_another_screen_with_no_input_box_gets_no_key(self):
        self.set_session(host='local', pane='w4:p1')
        keys = []
        bus.place_screen = lambda host, place: LIMIT_MENU.replace('What do you want to do?', 'Do you trust this folder?')
        herdr = bus.herdr
        bus.herdr = lambda *a, timeout=15: keys.append(a) or '{}' if a[:2] == ('pane', 'send-keys') else herdr(*a)
        self.rc = 5
        out = bus.deliver(self.c, A, 'x')
        self.assertIn('no free input box', out)
        self.assertEqual(keys, [])


class DeliverIfLiveTest(DeliverBase):
    def assert_not_delivered(self, out, word):
        self.assertTrue(out.startswith('not delivered:'), out)
        self.assertIn(word, out)
        self.assertEqual(self.pane_calls, [])
        self.assertEqual(self.tmux_calls, [])
        self.assertEqual(self.wake_calls, [])
        self.assertEqual(self.inbox, [])
        self.assertEqual(self.c.execute('SELECT count(*) FROM waits').fetchone()[0], 0)

    def test_live_laptop_session_is_typed(self):
        self.set_session(host='local', pane='w4:p1')
        out = bus.deliver(self.c, A, 'hi', live_only=True)
        self.assertTrue(out.startswith('delivered'), out)
        self.assertEqual(self.pane_calls, [('w4:p1', 'hi')])
        r = self.rows()[0]
        self.assertIsNotNone(r['done_at'])
        self.assertEqual(r['live_only'], 1)

    def test_live_server_session_is_typed_into_tmux(self):
        self.set_session(host='server', tmux='task-wx', pane='w9:p9')
        out = bus.deliver(self.c, A, 'hello', live_only=True)
        self.assertTrue(out.startswith('delivered'), out)
        self.assertEqual(self.tmux_calls, [('task-wx', 'hello')])
        self.assertEqual(self.pane_calls, [])

    def test_parked_session_is_not_delivered_and_not_woken(self):
        self.set_session(host='local', pane='w4:p1', parked_at=minutes_ago(60))
        out = bus.deliver(self.c, A, 'hi', live_only=True)
        self.assert_not_delivered(out, 'parked')
        self.assertIsNotNone(self.rows()[0]['done_at'])

    def test_closed_session_is_not_delivered_and_not_woken(self):
        self.set_session(host='local', pane='w4:p1', ended_at=minutes_ago(60))
        out = bus.deliver(self.c, A, 'hi', live_only=True)
        self.assert_not_delivered(out, 'closed')
        self.assertIsNotNone(self.rows()[0]['done_at'])

    def test_owner_typing_queues_then_a_parked_session_drops_it_on_pull(self):
        self.set_session(host='local', pane='w4:p1')
        self.rc = 3
        out = bus.deliver(self.c, A, 'hi', live_only=True)
        self.assertTrue(out.startswith('queued'), out)
        self.assertIsNone(self.rows()[0]['done_at'])
        self.set_session(parked_at=minutes_ago(60))
        with self.c:
            self.c.execute('UPDATE deliveries SET lease_at=NULL')
        self.pane_calls.clear()
        res = bus.pull(self.c)
        self.assertTrue(any('not delivered' in x for x in res), res)
        r = self.rows()[0]
        self.assertIsNotNone(r['done_at'])
        self.assertTrue(r['outcome'].startswith('not delivered'), r['outcome'])
        self.assertEqual(self.pane_calls, [])
        self.assertEqual(self.wake_calls, [])
        self.assertEqual(self.inbox, [])

    def test_handoff_successor_live_gets_the_text(self):
        code, msg = bus.handoff(self.c, A, 'x', 'n', new_sid=NEWSID, allow_dirty=True, spawn=False)
        self.assertEqual(code, 0, msg)
        self.set_session(NEWSID, pane='w4:p77', host='local')
        out = bus.deliver(self.c, A, 'for the old id', live_only=True)
        self.assertTrue(out.startswith('delivered'), out)
        self.assertEqual(self.pane_calls, [('w4:p77', 'for the old id')])

    def test_without_if_live_a_parked_session_is_woken(self):
        self.set_session(host='local', pane='w4:p1', parked_at=minutes_ago(60))
        bus.deliver(self.c, A, 'hi')
        self.assertEqual(len(self.wake_calls), 1)
        self.assertEqual(self.rows()[0]['live_only'], 0)


class DeliverSlackWaitTest(DeliverBase):
    REF = 'slack:C123:1700000000.000100'

    def met_wait(self, ts='1700000000.000100', woken=False, cancelled=False, kind='thread'):
        wid = self.add_wait(A, kind, 'C123:1700000000.000001', met=True, woken=woken)
        with self.c:
            self.c.execute('UPDATE waits SET met_by=?, cancelled_at=? WHERE id=?',
                           (json.dumps({'ts': ts, 'channel': 'C123', 'sender': 'U1', 'summary': 's'}),
                            bus.now() if cancelled else None, wid))
        return wid

    def test_parked_session_whose_wait_took_it_is_not_typed(self):
        self.set_session(host='local', pane='w4:p1', parked_at=minutes_ago(60))
        self.met_wait()
        out = bus.deliver(self.c, A, 'hi', ref=self.REF)
        self.assertTrue(out.startswith('not typed: wait'), out)
        self.assertEqual((self.pane_calls, self.wake_calls, self.inbox), ([], [], []))
        self.assertIsNotNone(self.rows()[0]['done_at'])
        self.assertEqual(self.c.execute('SELECT count(*) FROM waits').fetchone()[0], 1)

    def test_live_session_whose_wait_was_woken_is_not_typed(self):
        self.set_session(host='local', pane='w4:p1')
        self.met_wait(woken=True, kind='person')
        out = bus.deliver(self.c, A, 'hi', ref=self.REF)
        self.assertTrue(out.startswith('not typed: wait'), out)
        self.assertEqual((self.pane_calls, self.wake_calls, self.inbox), ([], [], []))

    def test_different_ts_still_delivers(self):
        self.set_session(host='local', pane='w4:p1')
        self.met_wait(ts='1700000000.000999', woken=True)
        out = bus.deliver(self.c, A, 'hi', ref=self.REF)
        self.assertTrue(out.startswith('delivered'), out)
        self.assertEqual(self.pane_calls, [('w4:p1', 'hi')])

    def test_cancelled_wait_does_not_count(self):
        self.set_session(host='local', pane='w4:p1')
        self.met_wait(woken=True, cancelled=True)
        out = bus.deliver(self.c, A, 'hi', ref=self.REF)
        self.assertTrue(out.startswith('delivered'), out)
        self.assertEqual(self.pane_calls, [('w4:p1', 'hi')])

    def test_ref_that_is_not_slack_is_not_affected(self):
        self.set_session(host='local', pane='w4:p1')
        self.met_wait(woken=True)
        out = bus.deliver(self.c, A, 'hi', ref='other:C123:1700000000.000100')
        self.assertTrue(out.startswith('delivered'), out)
        self.assertEqual(self.pane_calls, [('w4:p1', 'hi')])

    def mail_wait(self, message_id='m77', woken=True):
        wid = self.add_wait(A, 'thread', 'mail:1a1f09ce900b6f9c', met=True, woken=woken)
        with self.c:
            self.c.execute('UPDATE waits SET met_by=? WHERE id=?',
                           (json.dumps({'ts': '1700000000.000', 'channel': 'mail', 'message_id': message_id,
                                        'sender': 'Ana', 'summary': 's'}), wid))

    def test_mail_ref_whose_wait_took_it_is_not_typed(self):
        self.set_session(host='local', pane='w4:p1')
        self.mail_wait()
        out = bus.deliver(self.c, A, 'hi', ref='mail:m77')
        self.assertTrue(out.startswith('not typed: wait'), out)
        self.assertEqual(self.pane_calls, [])

    def test_mail_ref_of_another_message_still_delivers(self):
        self.set_session(host='local', pane='w4:p1')
        self.mail_wait(message_id='m78')
        out = bus.deliver(self.c, A, 'hi', ref='mail:m77')
        self.assertTrue(out.startswith('delivered'), out)


MODEL_LIMIT_MENU = """  Continue the task.
  You've reached your Fable limit
  You've used your included Fable usage for this week. Continuing on Fable 5.2 uses usage credits, purchased separately from your plan.
  Learn more: https://support.claude.com/en/articles/12429409-extra-usage-for-paid-claude-plans
  ❯ Switch to Opus 5.5 and continue
    Continue with Fable 5.2
  Enter to confirm · Esc to cancel
"""


MODEL_LIMIT_FABLE_CURSOR = MODEL_LIMIT_MENU.replace('  ❯ Switch to Opus 5.5 and continue\n    Continue with Fable 5.2',
                                                   '    Switch to Opus 5.5 and continue\n  ❯ Continue with Fable 5.2')




class ModelLimitMenuTest(DeliverBase):
    """«You've reached your Fable limit»: no key, on any cursor row and on any machine (owner, 2026-12-24: no automatic
    change to Opus). The message waits and the owner gets one card."""
    PATCHED = DeliverBase.PATCHED + ('place_screen', 'polar_wake_card')

    def setUp(self):
        super().setUp()
        self.cards = []
        bus.polar_wake_card = lambda title, ctx, plain, body=None: self.cards.append((title, body)) or True

    def test_reader(self):
        self.assertTrue(bus.model_limit_menu(MODEL_LIMIT_MENU))
        self.assertFalse(bus.model_limit_menu(MODEL_LIMIT_MENU + LIMIT_MENU_GONE))  # quoted above a live box
        self.assertFalse(bus.model_limit_menu(MODEL_LIMIT_MENU.replace('Enter to confirm · Esc to cancel', '')))
        self.assertFalse(bus.model_limit_menu(LIMIT_MENU))
        self.assertFalse(bus.limit_menu(MODEL_LIMIT_MENU))
        self.assertFalse(bus.model_limit_menu(None))
        self.assertEqual(bus.model_limit_cursor(MODEL_LIMIT_MENU), 'Switch to Opus 5.5 and continue')
        self.assertEqual(bus.model_limit_cursor(MODEL_LIMIT_FABLE_CURSOR), 'Continue with Fable 5.2')
        self.assertIsNone(bus.model_limit_cursor(MODEL_LIMIT_MENU + LIMIT_MENU_GONE))

    def test_the_stop_menu_with_the_credits_row_of_an_org_is_still_closed_with_escape(self):
        org = LIMIT_MENU.replace('3. Switch to usage credits', '3. Your organization is out of usage credits · ask an admin')
        self.assertTrue(bus.limit_menu(org))
        self.set_session(host='server', tmux='task-wx')
        bus.place_screen = lambda host, place: org
        self.rc_tmux = 5
        self.assertIn('Escape closed it', bus.deliver(self.c, A, 'continue'))

    def test_no_delivery_switches_to_opus_on_any_machine(self):
        """The cursor is on «Switch to Opus»: no key goes and the row stays open."""
        herdr = bus.herdr
        for host, place in (('server', {'tmux': 'task-wx'}), ('local', {'tmux': '', 'pane': 'w4:p1'})):
            with self.subTest(host=host):
                self.set_session(host=host, title='Caso Ejemplo', **place)
                keys, before = [], len(self.ssh_calls)
                bus.herdr = lambda *a, timeout=15: keys.append(a) or '{}' if a[:2] == ('pane', 'send-keys') else herdr(*a)
                bus.place_screen = lambda host, place: MODEL_LIMIT_MENU
                self.rc = self.rc_tmux = 5
                self.assertIn('no key', bus.deliver(self.c, A, 'continue ' + host))
                bus.pull(self.c)
                self.assertEqual(keys + [c for c in self.ssh_calls[before:] if 'send-keys' in c], [])
                row = self.c.execute('SELECT * FROM deliveries ORDER BY rowid DESC LIMIT 1').fetchone()
                self.assertIsNone(row['done_at'])

    def test_the_cursor_on_continue_with_fable_gets_no_key_and_one_card(self):
        self.set_session(host='server', tmux='task-wx', title='Caso Ejemplo')
        bus.place_screen = lambda host, place: MODEL_LIMIT_FABLE_CURSOR
        self.rc_tmux = 5
        out = bus.deliver(self.c, A, 'continue')
        self.assertIn('no key; the owner has a Polar card', out)
        bus.pull(self.c)
        self.assertEqual([c for c in self.ssh_calls if 'send-keys' in c], [])
        self.assertEqual(len(self.cards), 1)
        self.assertIn('tmux attach -t task-wx', self.cards[0][1])
        self.assertTrue(bus.wake_held(self.c, A))

    def test_the_pull_presses_no_key_when_no_message_waits(self):
        role = mock.patch.dict(os.environ, {'AGENT_BUS_ROLE': 'server'})  # the sweeps of the pull run only there
        role.start()
        self.addCleanup(role.stop)
        self.set_session(host='server', tmux='task-wx')
        bus.place_screen = lambda host, place: MODEL_LIMIT_MENU
        def ssh(cmd, timeout=40):
            self.ssh_calls.append(cmd)
            return (0, 'task-wx\n') if 'list-sessions' in cmd else (0, '')
        bus.ssh = ssh
        bus.pull(self.c)
        self.assertEqual([c for c in self.ssh_calls if 'send-keys' in c], [])


class OpenModelTest(unittest.TestCase):
    """Fable at its weekly limit: a session the harness starts gets --model opus (owner, 2026-11-24)."""

    def setUp(self):
        self.saved = dict(bus._FULL)

    def tearDown(self):
        bus._FULL.clear()
        bus._FULL.update(self.saved)

    def test_fable_full_gives_opus_and_open_keeps_fable(self):
        bus._FULL.clear(); bus._FULL['fable'] = True
        self.assertEqual(bus.flag_of('fable'), '--model opus ')
        self.assertEqual(bus.flag_of('opus'), '--model opus ')
        self.assertEqual(bus.flag_of(''), '')
        bus._FULL['fable'] = False
        self.assertEqual(bus.flag_of('fable'), '--model fable ')


class WakeRemoteLimitTest(DeliverBase):
    """wake_remote: Escape on «Stop and wait», a card (no key) on the model menu, and a clear line when the resume
    closed at once."""
    PATCHED = DeliverBase.PATCHED + ('place_screen', 'open_cloud_tab', 'mark_woken', 'wake_no_box_note', 'time',
                                     'polar_wake_card')

    def setUp(self):
        super().setUp()
        bus.wake_remote = self.saved['wake_remote']
        bus.open_cloud_tab = lambda label, name, poll=2: ('t1', 'p1')
        bus.mark_woken = lambda *a, **k: None
        bus.wake_no_box_note = lambda *a, **k: None
        self.cards = []
        bus.polar_wake_card = lambda title, ctx, plain, body=None: self.cards.append(title) or True
        clock = [1000.0]
        class T:
            @staticmethod
            def time():
                clock[0] += 1
                return clock[0]
            @staticmethod
            def sleep(s):
                clock[0] += s
        bus.time = T
        self.s = {'cwd': None, 'title': 'x'}
        self.w = [{'id': 1, 'about': 'a', 'kind': 'time', 'key': 'k'}]

    def test_stop_menu_on_wake_gets_escape_then_text_goes(self):
        screens = [LIMIT_MENU, LIMIT_MENU, LIMIT_MENU_GONE]  # the look, the second look before the key, then gone
        bus.place_screen = lambda host, place: screens.pop(0) if len(screens) > 1 else screens[0]
        ok, line = bus.wake_remote(self.c, A, self.s, self.w, poll=0)
        self.assertTrue(ok, line)
        sent = [c for c in self.ssh_calls if 'send-keys' in c]
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].endswith(' Escape'))

    def wake_events(self):
        return {r['type']: json.loads(r['data']) for r in self.c.execute(
            "SELECT type, data FROM events WHERE session_id=? AND type IN ('limit-menu-closed','model-switched')", (A,))}

    def test_start_loop_escape_logs_no_model_switched(self):
        screens = [LIMIT_MENU, LIMIT_MENU, LIMIT_MENU_GONE]
        bus.place_screen = lambda host, place: screens.pop(0) if len(screens) > 1 else screens[0]
        bus.wake_remote(self.c, A, self.s, self.w, poll=0)
        self.assertEqual(sorted(self.wake_events()), ['limit-menu-closed'])

    def after_deliver_menu(self, menu):
        """The ready look sees nothing; the menu comes up after the first typing try (the second wake_remote block)."""
        typed = []
        orig = bus.deliver_tmux
        bus.deliver_tmux = lambda name, text, stash=False: typed.append(1) or (5 if len(typed) < 4 else 0)
        bus.place_screen = lambda host, place: menu if typed else ''
        self.rc_tmux = 5
        bus.wake_remote(self.c, A, self.s, self.w, poll=0)
        bus.deliver_tmux = orig

    def test_model_menu_after_typing_on_wake_gets_no_key(self):
        self.after_deliver_menu(MODEL_LIMIT_MENU)
        self.assertEqual(self.wake_events(), {})
        self.assertEqual([c for c in self.ssh_calls if 'send-keys' in c], [])

    def test_deliver_block_escape_logs_no_model_switched(self):
        self.after_deliver_menu(LIMIT_MENU)
        self.assertEqual(sorted(self.wake_events()), ['limit-menu-closed'])

    def test_new_server_session_starts_with_chrome_off(self):
        # 2026-12-03: «Claude in Chrome extension detected» stopped two wakes; --no-chrome is the native switch.
        bus.place_screen = lambda host, place: LIMIT_MENU_GONE
        bus.ssh = lambda cmd, timeout=40: self.ssh_calls.append(cmd) or (1 if 'has-session' in cmd else 0, '')
        ok, line = bus.wake_remote(self.c, A, self.s, self.w, poll=0)
        news = [c for c in self.ssh_calls if 'new-session' in c]
        self.assertEqual(len(news), 1, self.ssh_calls)
        self.assertIn('.local/bin/claude" --no-chrome --resume ' + A, news[0].replace("'\\''", "'"))

    def test_new_mac_server_resume_names_the_permission_mode(self):
        bus.place_screen = lambda host, place: LIMIT_MENU_GONE
        bus.ssh = lambda cmd, timeout=40: self.ssh_calls.append(cmd) or (1 if 'has-session' in cmd else 0, '')
        for model, tail in (('', ''), ('sonnet', ' --model sonnet')):
            with self.subTest(model=model), mock.patch.dict(os.environ, {'AGENT_TASK_MODEL': model}):
                self.ssh_calls.clear()
                ok, line = bus.wake_remote(self.c, A, self.s, self.w, poll=0)
                self.assertTrue(ok, line)
                inner = shlex.split([c for c in self.ssh_calls if 'new-session' in c][0])[-1]
                # no prompt argument: the command ends with the flags, with no double or trailing space
                self.assertTrue(inner.endswith(f'claude" --no-chrome --resume {A} --permission-mode auto{tail}'), inner)
                self.assertEqual(inner.count('--permission-mode auto'), 1)

    def test_model_menu_on_wake_is_a_card_and_no_key(self):
        bus.place_screen = lambda host, place: MODEL_LIMIT_MENU
        ok, line = bus.wake_remote(self.c, A, self.s, self.w, poll=0)
        self.assertFalse(ok)
        self.assertIn('model limit menu; the owner has a card', line)
        self.assertEqual([c for c in self.ssh_calls if 'send-keys' in c], [])
        self.assertEqual(len(self.cards), 1)
        self.assertEqual(self.tmux_calls, [])

    def test_resume_that_closed_says_so(self):
        bus.place_screen = lambda host, place: ''
        calls = []
        def ssh(cmd, timeout=40):
            calls.append(cmd)
            if 'has-session' in cmd:
                return (0, '') if len([c for c in calls if 'has-session' in c]) == 1 else (1, '')
            if cmd.startswith('ls '):
                return (2, '')
            return (0, '')
        bus.ssh = ssh
        self.rc_tmux = 5
        ok, line = bus.wake_remote(self.c, A, self.s, self.w, poll=0)
        self.assertFalse(ok)
        self.assertIn('closed at once', line)
        self.assertIn('no transcript', line)
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='resume-exited'").fetchone()[0], 1)


class GoneSessionTest(DeliverBase):
    """A parked server session with no tmux, no transcript and no process: the row closes once to the router and
    its own wait is cancelled (delivery 1341, 2026-11-24)."""

    def gone_ssh(self, out):
        bus.ssh = lambda cmd, timeout=40: self.ssh_calls.append(cmd) or ((0, out) if 'gone-check' in cmd else (0, ''))

    def setup_row(self):
        self.set_session(host='server', parked_at=minutes_ago(120))
        self.wake_res = []
        out = bus.deliver(self.c, A, 'ok')
        self.assertTrue(out.startswith('queued'), out)
        with self.c:
            self.c.execute('UPDATE deliveries SET created_at=?', (minutes_ago(45),))

    def test_gone_closes_the_row_and_cancels_its_wait(self):
        self.setup_row()
        self.gone_ssh('gone-check\n')
        bus.pull(self.c)
        r = self.rows()[0]
        self.assertIsNotNone(r['done_at'])
        self.assertIn('no session to wake', r['outcome'])
        self.assertEqual(len(self.inbox), 1)
        self.assertEqual(self.c.execute('SELECT count(*) FROM waits WHERE cancelled_at IS NULL AND woken_at IS NULL '
                                        'AND delivery_id IS NOT NULL').fetchone()[0], 0)
        self.assertEqual(self.c.execute('SELECT count(*) FROM waits WHERE cancelled_at IS NOT NULL').fetchone()[0], 1)

    def test_a_transcript_or_no_answer_keeps_the_row(self):
        self.setup_row()
        for out in ('gone-check\nfile\n', 'gone-check\nproc\n', ''):
            self.gone_ssh(out)
            bus.pull(self.c)
            self.assertIsNone(self.rows()[0]['done_at'], out)
        self.assertEqual(self.inbox, [])


class LaptopNowTest(DeliverBase):
    """«Entregar ahora» for laptop rows: the laptop pull tries them at once and stamps them (review 2026-12-08)."""
    PATCHED = DeliverBase.PATCHED + ('place_screen', 'polar_wake_card', '_backoff_load')

    def setUp(self):
        super().setUp()
        self.cards = []
        bus.polar_wake_card = lambda title, ctx, plain, body=None, **k: self.cards.append((title, body)) or 'res1'
        bus.place_screen = lambda host, place: ''
        self.set_session(host='local', pane='w4:p1')
        with self.c:
            for txt in ('uno', 'dos'):
                self.c.execute("INSERT INTO deliveries(session_id, host, text, ref, created_at, tries, now_card, now_at) "
                               "VALUES(?,?,?,?,?,9,'card1',?)", (A, 'local', txt, txt, minutes_ago(50), bus.now()))
            bus.event(self.c, A, 'delivery-alarm-pending', {'card': 'card1', 'at': bus.now()})
        ids = [r[0] for r in self.c.execute('SELECT id FROM deliveries')]
        bus._backoff_load = lambda: {str(i): {'n': 1, 'at': time.time()} for i in ids}  # every row is in back-off

    def test_pull_skips_the_backoff_takes_the_lease_and_stamps_the_row(self):
        self.rc = 5
        bus.pull(self.c)
        self.assertEqual(self.pane_calls[0][1], 'uno')
        r = self.c.execute("SELECT * FROM deliveries ORDER BY id").fetchall()
        self.assertEqual(r[0]['tries'], 10)  # the lease/try counter moved: the row was tried
        self.assertTrue(r[0]['now_tried_at'])

    def test_a_second_marked_row_that_is_never_tried_does_not_give_a_false_no_answer_card(self):
        self.rc = 5
        bus.pull(self.c)
        self.assertEqual(len(self.pane_calls), 1)  # the second row waits behind the first
        rows = self.c.execute("SELECT now_tried_at, outcome FROM deliveries ORDER BY id").fetchall()
        self.assertTrue(all(r['now_tried_at'] for r in rows))
        self.assertEqual(rows[0]['outcome'], rows[1]['outcome'])
        bus.delivery_alarm_answers(self.c)
        self.assertEqual(len(self.cards), 1)
        self.assertTrue(self.cards[0][0].startswith('No pude entregar'), self.cards)
        self.assertNotIn('no respondió', self.cards[0][0])


class DeliveryAlarmTest(DeliverBase):
    """A message not typed after 30 min: one Polar card per session and oldest message, whatever the reason."""
    PATCHED = DeliverBase.PATCHED + ('place_screen', 'polar_wake_card', 'delivery_try', 'polar_card_row')

    def setUp(self):
        super().setUp()
        self.saved_pwc = bus.polar_wake_card
        self.cards = []
        bus.polar_wake_card = lambda title, ctx, plain, body=None, **k: self.cards.append((title, ctx, body)) or 'card1'
        bus.place_screen = lambda host, place: MODEL_LIMIT_MENU

    def add(self, sid, text, mins, srv=False):
        with self.c:
            self.c.execute("INSERT INTO deliveries(session_id, host, text, ref, created_at, tries, outcome, place) "
                           "VALUES(?,?,?,?,?,?,?,?)", (sid, 'server', text, text, bus.ago_s(mins * 60), 9,
                                                       'queued: box is not free', 'task-wx'))
            if srv:  # the session runs on the server (else its test row is a laptop row, as before)
                self.c.execute("UPDATE sessions SET host='server' WHERE session_id=?", (sid,))

    def test_one_card_per_session_then_quiet(self):
        self.set_session(title='Caso Ejemplo')
        self.add(A, 'ok', 45, srv=True)
        self.add(A, 'otra', 40)
        self.add(B, 'nuevo', 5)  # younger than 30 min: no card
        self.assertEqual(bus.delivery_alarm(self.c), [A])
        self.assertEqual(len(self.cards), 1)
        title, ctx, body = self.cards[0]
        self.assertIn('Caso Ejemplo', title)
        self.assertIn('«ok»', body)
        self.assertIn('Switch to Opus', body)
        self.assertIn('tmux attach -t task-wx', body)
        self.assertEqual(bus.delivery_alarm(self.c), [])  # same oldest message: no second card
        self.assertEqual(len(self.cards), 1)

    def test_a_card_polar_did_not_take_is_tried_again_later(self):
        bus.polar_wake_card = lambda *a, **k: False
        self.add(A, 'ok', 45)
        self.assertEqual(bus.delivery_alarm(self.c), [A])
        self.assertEqual(bus.delivery_alarm(self.c), [])  # before CARD_RETRY_S
        with self.c:
            self.c.execute("UPDATE events SET at=? WHERE type='delivery-alarm'", (bus.ago_s(bus.CARD_RETRY_S + 5),))
        self.assertEqual(bus.delivery_alarm(self.c), [A])

    def test_pull_runs_it_only_on_the_server(self):
        self.add(A, 'ok', 45)
        bus.pull(self.c)  # role local in tests
        self.assertEqual(self.cards, [])

    # ---- causes of a card that fired for nothing (2026-12-08 audit of 61 cards) ----
    def laptop_row(self, sid=A, text='ok', mins=45, outcome='queued 1: A runs on the laptop; the laptop types it'):
        with self.c:
            self.c.execute("INSERT INTO deliveries(session_id, host, text, ref, created_at, tries, outcome) "
                           "VALUES(?,?,?,?,?,?,?)", (sid, 'local', text, text, bus.ago_s(mins * 60), 3, outcome))
            self.c.execute("UPDATE sessions SET host='local' WHERE session_id=?", (sid,))

    def heartbeat(self, seen_s_ago=5, present_min=None):
        since = bus.ago_s((present_min if present_min is not None else 600) * 60)
        with self.c:
            self.c.execute("INSERT OR REPLACE INTO machines(name, seen, data) VALUES('laptop', ?, ?)",
                           (bus.ago_s(seen_s_ago), json.dumps({'present_since': since})))

    def test_laptop_away_gets_no_card(self):
        self.laptop_row()
        self.heartbeat(seen_s_ago=bus.LAPTOP_AWAY_S + 60)
        self.assertEqual(bus.delivery_alarm(self.c), [])
        self.assertEqual(self.cards, [])

    def test_laptop_back_for_less_than_the_alarm_time_gets_no_card_then_one(self):
        self.laptop_row(mins=300)
        self.heartbeat(present_min=5)
        self.assertEqual(bus.delivery_alarm(self.c), [])
        self.heartbeat(present_min=bus.DELIVERY_ALARM_MIN + 1)
        self.assertEqual(bus.delivery_alarm(self.c), [A])

    def test_laptop_row_older_than_24_hours_gets_a_card_even_when_the_laptop_is_away(self):
        self.laptop_row(mins=bus.DELIVERY_ALARM_LAPTOP_MAX_H * 60 + 5)
        self.heartbeat(seen_s_ago=bus.LAPTOP_AWAY_S + 60)
        self.assertEqual(bus.delivery_alarm(self.c), [A])

    def test_server_rows_keep_the_plain_rule_even_when_the_laptop_is_away(self):
        self.heartbeat(seen_s_ago=bus.LAPTOP_AWAY_S + 60)
        self.add(A, 'ok', 45, srv=True)
        self.assertEqual(bus.delivery_alarm(self.c), [A])

    def test_heartbeat_records_when_the_laptop_came_back(self):
        bus.laptop_heartbeat(self.c)
        first = json.loads(self.c.execute("SELECT data FROM machines WHERE name='laptop'").fetchone()[0])['present_since']
        bus.laptop_heartbeat(self.c)
        self.assertEqual(json.loads(self.c.execute("SELECT data FROM machines WHERE name='laptop'").fetchone()[0])['present_since'], first)
        with self.c:
            self.c.execute("UPDATE machines SET seen=? WHERE name='laptop'", (bus.ago_s(bus.LAPTOP_AWAY_S + 100),))
        self.assertIsNone(bus.laptop_present_for_s(self.c))
        bus.laptop_heartbeat(self.c)
        self.assertIsNotNone(bus.laptop_present_for_s(self.c))
        self.assertLess(bus.laptop_present_for_s(self.c), 30)

    def test_stale_session_id_is_retargeted_and_judged_at_the_successor(self):
        self.add(A, 'ok', 45, srv=True)
        with self.c:
            self.c.execute("UPDATE sessions SET handoff_from=? WHERE session_id=?", (A, B))
            self.c.execute("UPDATE sessions SET host='server' WHERE session_id=?", (B,))
        self.assertEqual(bus.delivery_alarm(self.c), [])  # the age counts from the re-target: new
        r = self.c.execute("SELECT session_id, retargeted_at FROM deliveries").fetchone()
        self.assertEqual(r['session_id'], B)
        self.assertTrue(r['retargeted_at'])
        with self.c:
            self.c.execute("UPDATE deliveries SET retargeted_at=?", (bus.ago_s(45 * 60),))
        self.assertEqual(bus.delivery_alarm(self.c), [B])  # the card names the live session, not the stale one

    def test_try_retargets_the_row(self):
        with self.c:
            self.c.execute("UPDATE sessions SET handoff_from=? WHERE session_id=?", (A, B))
        self.add(A, 'ok', 5, srv=True)
        d = dict(self.c.execute("SELECT * FROM deliveries").fetchone())
        self.assertEqual(bus.retarget_delivery(self.c, d), B)
        self.assertEqual(self.c.execute("SELECT session_id FROM deliveries").fetchone()[0], B)

    def test_later_outcome_waits_60_minutes(self):
        self.add(A, 'ok', 45, srv=True)
        with self.c:
            self.c.execute("UPDATE deliveries SET outcome=?", ('queued 1: met task:x of aaaaaaaa; later: aaaaaaaa: the resume '
                                                              'budget is full (4 resumes in 10 min)',))
        self.assertEqual(bus.delivery_alarm(self.c), [])
        with self.c:
            self.c.execute("UPDATE deliveries SET created_at=?", (bus.ago_s(65 * 60),))
        self.assertEqual(bus.delivery_alarm(self.c), [A])

    def test_gone_server_session_is_closed_to_the_router_with_no_card(self):
        self.add(A, 'ok', 45, srv=True)
        bus.ssh = lambda cmd, timeout=40: (0, 'gone-check\n')
        inbox = []
        with mock.patch.object(bus, 'append_inbox', lambda line: inbox.append(line)):
            self.assertEqual(bus.delivery_alarm(self.c), [])
        self.assertEqual(self.cards, [])
        r = self.c.execute("SELECT done_at, outcome FROM deliveries").fetchone()
        self.assertIsNotNone(r['done_at'])
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='delivery-no-session'").fetchone()[0], 1)

    def test_a_server_session_that_answers_ssh_with_a_tmux_is_not_gone(self):
        self.add(A, 'ok', 45, srv=True)
        bus.ssh = lambda cmd, timeout=40: (0, 'gone-check\ntmux\n')
        self.assertEqual(bus.delivery_alarm(self.c), [A])

    def test_new_rows_make_no_second_card_while_one_is_open(self):
        self.add(A, 'uno', 45, srv=True)
        self.assertEqual(bus.delivery_alarm(self.c), [A])
        self.add(A, 'dos', 40, srv=True)
        with self.c:  # the oldest row delivered: the key «oldest open row» changes
            self.c.execute("UPDATE deliveries SET done_at=? WHERE text='uno'", (bus.now(),))
        self.assertEqual(bus.delivery_alarm(self.c), [])
        self.assertEqual(len(self.cards), 1)

    def test_answered_later_means_quiet_for_6_hours_then_a_new_card(self):
        self.add(A, 'uno', 45, srv=True)
        bus.delivery_alarm(self.c)
        with self.c:
            bus.event(self.c, A, 'delivery-alarm-answer', {'card': 'card1', 'choice': 'none', 'status': 'chosen'})
        self.add(A, 'dos', 40, srv=True)
        self.assertEqual(bus.delivery_alarm(self.c), [])
        with self.c:
            self.c.execute("UPDATE events SET at=? WHERE type='delivery-alarm-answer'", (bus.ago_s(bus.ALARM_COOLDOWN_S + 60),))
        self.assertEqual(bus.delivery_alarm(self.c), [A])

    def test_a_card_closed_because_rows_delivered_does_not_block_a_later_episode(self):
        self.add(A, 'uno', 45, srv=True)
        bus.delivery_alarm(self.c)
        with self.c:
            bus.event(self.c, A, 'delivery-alarm-closed', {'card': 'card1', 'why': 'no open message for the session'})
            self.c.execute("UPDATE deliveries SET done_at=?", (bus.now(),))
        self.add(A, 'dos', 40, srv=True)
        self.assertEqual(bus.delivery_alarm(self.c), [A])

    def test_a_late_press_on_a_card_closed_because_rows_delivered_starts_no_cooldown(self):
        self.add(A, 'uno', 45)
        bus.delivery_alarm(self.c)
        with self.c:
            bus.event(self.c, A, 'delivery-alarm-closed', {'card': 'card1', 'why': 'no open message for the session'})
            bus.event(self.c, A, 'delivery-alarm-answer', {'card': 'card1', 'choice': 'deliver', 'status': 'chosen'})
            self.c.execute("UPDATE deliveries SET done_at=?", (bus.now(),))
        self.add(A, 'dos', 40)
        self.assertEqual(bus.delivery_alarm(self.c), [A])

    def test_a_gone_session_is_closed_to_the_router_even_while_a_card_blocks_it(self):
        self.add(A, 'uno', 45, srv=True)
        self.assertEqual(bus.delivery_alarm(self.c), [A])  # card open: blocks new cards
        self.add(A, 'dos', 40)
        bus.ssh = lambda cmd, timeout=40: (0, 'gone-check\n')
        with mock.patch.object(bus, 'append_inbox', lambda line: None):
            bus.delivery_alarm(self.c)
        self.assertEqual(self.c.execute("SELECT count(*) FROM deliveries WHERE done_at IS NULL").fetchone()[0], 0)

    def test_every_decision_is_one_log_line(self):
        logged = []
        self.laptop_row()
        self.heartbeat(seen_s_ago=bus.LAPTOP_AWAY_S + 60)
        with mock.patch.object(bus, 'log_line', lambda m: logged.append(m)):
            bus.delivery_alarm(self.c)
            self.assertTrue(any('no card' in m and 'laptop is away' in m for m in logged), logged)
            logged.clear()
            self.heartbeat(present_min=bus.DELIVERY_ALARM_MIN + 5)
            bus.delivery_alarm(self.c)
        self.assertTrue(any(': card: ' in m for m in logged), logged)

    # ---- the owner's answer on the card: «Entregar ahora» ----
    def answer_setup(self, row):
        """One alarm card for A (and B), Polar answers `row`; delivery_try is a fake that records the rows tried."""
        self.opts, self.tried, self.row = [], [], row
        self.cards.clear()
        bus.polar_wake_card = lambda title, ctx, plain, body=None, options=None: (
            self.cards.append((title, ctx, body)) or self.opts.append(options) or 'card%d' % len(self.cards))
        self.add(A, 'uno', 45)
        self.add(A, 'dos', 44)
        self.add(B, 'otro', 50)
        self.set_session(title='Caso Angélica')
        bus.delivery_alarm(self.c)
        self.cards.clear()
        bus.polar_card_row = lambda card: dict(self.row) if card == 'card1' else {'status': 'shown'}  # card1 is A's

        def fake_try(c, d):
            self.tried.append(d['text'])
            with c:
                c.execute('UPDATE deliveries SET done_at=? WHERE id=?', (bus.now(), d['id']))
            return True, 'delivered'
        bus.delivery_try = fake_try

    def test_card_has_deliver_first_and_later_and_no_ok(self):
        self.answer_setup({'status': 'shown'})
        self.assertEqual(self.opts[0], (('deliver', 'Entregar ahora'), ('later', 'Lo veo después')))
        card = self.c.execute("SELECT data FROM events WHERE type='delivery-alarm' AND session_id=?", (A,)).fetchone()[0]
        self.assertIn('"card": "card1"', card)

    def test_deliver_tries_only_the_open_rows_of_that_session_then_one_result_card(self):
        self.answer_setup({'status': 'shown'})
        self.assertEqual(bus.delivery_alarm_answers(self.c), [])  # still open: nothing
        self.row = {'status': 'chosen', 'chosen_option': 'deliver'}
        out = bus.delivery_alarm_answers(self.c)
        self.assertEqual(self.tried, ['uno', 'dos'])  # B's row (its card is still open) is not touched
        self.assertEqual(len(out), 1)
        self.assertEqual(len(self.cards), 1)
        self.assertIn('Entregué 2', self.cards[0][2])

    def test_answer_runs_once(self):
        self.answer_setup({'status': 'chosen', 'chosen_option': 'deliver'})
        bus.delivery_alarm_answers(self.c)
        n = len(self.tried)
        self.assertEqual(bus.delivery_alarm_answers(self.c), [])
        self.assertEqual(len(self.tried), n)

    def test_result_card_is_plain_spanish_with_no_ids(self):
        self.answer_setup({'status': 'chosen', 'chosen_option': 'deliver'})
        bus.delivery_alarm_answers(self.c)
        titles = [t for t, _, _ in self.cards]
        self.assertTrue(all(t.startswith('Entregado: ') for t in titles), titles)
        for _, ctx, body in self.cards:
            self.assertNotIn(A, body)
            self.assertNotIn('_', body)

    def test_failure_names_the_reason_in_one_plain_line(self):
        self.answer_setup({'status': 'chosen', 'chosen_option': 'deliver'})
        bus.delivery_try = lambda c, d: (False, 'queued 7: no free input box in task-wx for 10 min; the router knows')
        bus.delivery_alarm_answers(self.c)
        title, ctx, body = self.cards[0]
        self.assertTrue(title.startswith('No pude entregar'))
        self.assertIn('caja de entrada', body)
        self.assertNotIn('task-wx', body)

    def test_session_with_nothing_open_gives_a_clean_result(self):
        self.answer_setup({'status': 'chosen', 'chosen_option': 'deliver'})
        with self.c:
            self.c.execute('UPDATE deliveries SET done_at=?', (bus.now(),))
        bus.delivery_alarm_answers(self.c)
        self.assertEqual(self.tried, [])
        self.assertTrue(all(t.startswith('Nada que entregar') for t, _, _ in self.cards), self.cards)

    def test_only_the_deliver_button_is_a_go_never_free_text(self):
        yes = bus.alarm_wants_delivery
        self.assertTrue(yes({'status': 'chosen', 'chosen_option': 'deliver'}))
        self.assertFalse(yes({'status': 'revise', 'instructions': 'corre'}))
        self.assertFalse(yes({'status': 'answered', 'respond_note': 'Entrégalo ya'}))
        self.assertFalse(yes({'status': 'answered', 'respond_note': 'ya lo arreglé'}))
        self.assertFalse(yes({'status': 'chosen', 'chosen_option': 'later', 'respond_note': 'corre'}))
        self.assertFalse(yes({'status': 'chosen', 'chosen_option': 'ok'}))  # an old card
        self.assertFalse(yes({'status': 'discarded'}))

    def test_free_text_ya_lo_arregle_types_nothing(self):
        self.answer_setup({'status': 'answered', 'respond_note': 'ya lo arreglé'})
        self.assertEqual(bus.delivery_alarm_answers(self.c), [])
        self.assertEqual(self.tried, [])
        self.assertEqual(self.cards, [])

    def test_result_card_options_fit_a_result(self):
        self.answer_setup({'status': 'chosen', 'chosen_option': 'deliver'})
        self.opts.clear()
        bus.delivery_alarm_answers(self.c)
        self.assertEqual(self.opts, [bus.RESULT_OPTIONS])
        self.assertNotIn('Lo veo después', json.dumps(self.opts, ensure_ascii=False))
        res = self.c.execute("SELECT count(*) FROM events WHERE type='delivery-alarm-result'").fetchone()[0]
        self.assertEqual(res, 1)

    def test_unknown_status_is_logged_once_and_skipped(self):
        self.answer_setup({'status': 'weird'})
        logged = []
        with mock.patch.object(bus, 'log_change', lambda key, msg: logged.append(key)):
            bus.delivery_alarm_answers(self.c)
            bus.delivery_alarm_answers(self.c)
        self.assertEqual(self.tried, [])
        self.assertEqual(set(logged), {'alarm-status:card1'})
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='delivery-alarm-answer'").fetchone()[0], 0)

    def test_no_card_id_from_polar_stores_no_card(self):
        bus.polar_wake_card = lambda *a, **k: True
        self.add(A, 'ok', 45)
        bus.delivery_alarm(self.c)
        data = json.loads(self.c.execute("SELECT data FROM events WHERE type='delivery-alarm'").fetchone()[0])
        self.assertNotIn('card', data)
        self.assertTrue(data['sent'])

    def test_polar_wake_card_logs_a_missing_id(self):
        bus.polar_wake_card = self.saved_pwc
        logged = []
        ok = mock.Mock(returncode=0, stdout='{"ok": true}\n', stderr='')
        with mock.patch.object(bus.subprocess, 'run', return_value=ok), \
                mock.patch.object(bus, 'log_line', lambda m: logged.append(m)):
            self.assertIs(bus.polar_wake_card('T', 'ctx', 'plain', 'body'), True)
        self.assertTrue(any('no card id' in m for m in logged), logged)

    def test_card_of_a_session_with_no_open_row_is_closed_once_and_not_polled(self):
        self.answer_setup({'status': 'shown'})
        with self.c:
            self.c.execute("UPDATE deliveries SET done_at=? WHERE session_id=?", (bus.now(), B))
        polled = []
        bus.polar_card_row = lambda card: polled.append(card) or {'status': 'shown'}
        bus.delivery_alarm_answers(self.c)
        bus.delivery_alarm_answers(self.c)
        # live cards first; a closed card is still read (for 24 h) so a late «Entregar ahora» press gets its answer
        self.assertEqual(polled, ['card1', 'card2', 'card1', 'card2'])
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='delivery-alarm-closed'").fetchone()[0], 1)

    def many_cards(self, n=25):
        self.tried = []
        bus.delivery_try = lambda c, d: self.tried.append(d['text']) or (True, 'delivered')
        bus.polar_wake_card = lambda *a, **k: 'res'
        with self.c:
            for i in range(n):
                sid = 'c%02d' % i + A[3:]
                self.c.execute("INSERT INTO deliveries(session_id, host, text, ref, created_at, tries, place) "
                               "VALUES(?,?,?,?,?,?,?)", (sid, 'server', 't%d' % i, 'r', bus.now(), 9, 'p'))
                bus.event(self.c, sid, 'delivery-alarm', {'card': 'k%02d' % i, 'sent': True})  # k00 oldest

    def ticks_until_answered(self, answered):
        polls = []
        def row(card):
            polls.append(card)
            return {'status': 'chosen', 'chosen_option': 'deliver'} if card == answered else {'status': 'shown'}
        bus.polar_card_row = row
        for tick in range(1, 6):
            polls.clear()
            bus.delivery_alarm_answers(self.c, limit=10)
            self.assertLessEqual(len(polls), 10)
            if self.tried:
                return tick
        return None

    def test_25_cards_answered_newest_is_read_on_the_first_tick(self):
        self.many_cards()
        self.assertEqual(self.ticks_until_answered('k24'), 1)

    def test_25_cards_answered_oldest_is_read_within_three_ticks(self):
        self.many_cards()
        self.assertEqual(self.ticks_until_answered('k00'), 3)

    def test_a_second_runner_skips_while_the_lock_is_held(self):
        self.answer_setup({'status': 'chosen', 'chosen_option': 'deliver'})
        fd = bus._state_flock('deliver-now.lock')
        try:
            self.assertEqual(bus.delivery_alarm_answers(self.c), [])
            self.assertEqual(self.tried, [])
        finally:
            bus._unlock(fd)
        bus.delivery_alarm_answers(self.c)
        self.assertEqual(self.tried, ['uno', 'dos'])

    def test_deliver_now_stops_between_rows_at_the_budget(self):
        self.answer_setup({'status': 'shown'})
        t = [0.0]
        def slow_try(c, d):
            self.tried.append(d['text'])
            t[0] += 100
            with c:
                c.execute('UPDATE deliveries SET done_at=? WHERE id=?', (bus.now(), d['id']))
            return True, 'delivered'
        bus.delivery_try = slow_try
        n, left, line, cut = bus.deliver_now(self.c, A, 'card1', budget=60, clock=lambda: t[0])
        self.assertEqual((n, left, cut), (1, 1, True))
        self.assertEqual(self.tried, ['uno'])
        self.assertLess(bus.DELIVER_NOW_BUDGET_S, 300)

    def test_budget_cut_result_says_pending_next_tick(self):
        self.answer_setup({'status': 'chosen', 'chosen_option': 'deliver'})
        with mock.patch.object(bus, 'DELIVER_NOW_BUDGET_S', -1):
            bus.delivery_alarm_answers(self.c)
        title, ctx, body = self.cards[0]
        self.assertTrue(title.startswith('Entrega a medias'), title)
        self.assertIn('próximo ciclo', body)

    def test_cut_run_gets_one_interrupted_card_and_no_second_try(self):
        self.answer_setup({'status': 'chosen', 'chosen_option': 'deliver'})
        def killed(c, d):  # the pull dies inside the first try: no deliver-now-tried, no result card
            self.tried.append(d['text'])
            raise KeyboardInterrupt
        bus.delivery_try = killed
        with self.assertRaises(KeyboardInterrupt):
            bus.delivery_alarm_answers(self.c)
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='delivery-alarm-answer'").fetchone()[0], 1)
        self.assertEqual(self.cards, [])
        self.tried.clear()
        bus.delivery_try = lambda c, d: self.tried.append(d['text']) or (True, 'x')
        bus.delivery_alarm_answers(self.c)
        bus.delivery_alarm_answers(self.c)
        self.assertEqual(self.tried, [])  # never a second try
        self.assertEqual(len(self.cards), 1)
        title, ctx, body = self.cards[0]
        self.assertTrue(title.startswith('Entrega interrumpida'), title)
        self.assertIn('«uno»', body)
        r = self.c.execute("SELECT done_at, outcome FROM deliveries WHERE text='uno'").fetchone()
        self.assertIsNotNone(r['done_at'])
        self.assertIn('not tried again', r['outcome'])
        self.assertIsNone(self.c.execute("SELECT done_at FROM deliveries WHERE text='dos'").fetchone()[0])

    def cut_run(self):
        """A «Entregar ahora» run killed inside the try of «uno»: the row is half typed, its lease still runs."""
        self.answer_setup({'status': 'chosen', 'chosen_option': 'deliver'})
        def killed(c, d):
            self.tried.append(d['text'])
            raise KeyboardInterrupt
        bus.delivery_try = killed
        with self.assertRaises(KeyboardInterrupt):
            bus.delivery_alarm_answers(self.c)
        self.tried.clear()
        bus.delivery_try = lambda c, d: self.tried.append(d['text']) or (False, 'queued: box is not free')

    def server_pull(self):
        with mock.patch.object(bus, 'bus_role', lambda: 'server'), mock.patch.object(bus, 'machine_label', lambda: ''), \
                mock.patch.object(bus, 'runs_here', lambda h: True), mock.patch.object(bus, 'laptop_away', lambda c: False):
            return bus.pull(self.c, max_n=10)

    def test_pull_recovers_a_cut_row_before_its_row_tries(self):
        self.cut_run()
        order = []
        real = bus.deliver_now_recover_locked
        with mock.patch.object(bus, 'deliver_now_recover_locked', lambda c: order.append('recover') or real(c)):
            bus.delivery_try = lambda c, d: order.append(d['text']) or (False, 'queued: box is not free')
            self.server_pull()
        self.assertEqual(order[0], 'recover')
        self.assertNotIn('uno', order)  # closed by the recovery: never typed a second time
        self.assertIn('dos', order)
        r = self.c.execute("SELECT done_at, outcome FROM deliveries WHERE text='uno'").fetchone()
        self.assertIsNotNone(r['done_at'])
        self.assertIn('not tried again', r['outcome'])

    def test_without_the_first_recovery_pull_would_type_the_cut_row_again(self):
        self.cut_run()
        with mock.patch.object(bus, 'deliver_now_recover_locked', lambda c: []), \
                mock.patch.object(bus, 'delivery_alarm_answers', lambda *a, **k: []):
            self.server_pull()
        self.assertIn('uno', self.tried)  # the risk the first step closes

    def test_laptop_session_seen_from_the_server_is_handed_to_the_laptop(self):
        """«Entregar ahora» for a laptop session: the server cannot type; it marks the rows, the laptop tries them."""
        self.answer_setup({'status': 'chosen', 'chosen_option': 'deliver'})
        bus.delivery_try = lambda c, d: (False, f'queued 7: {A[:8]} runs on the laptop; the laptop types it')
        out = bus.delivery_alarm_answers(self.c)
        self.assertEqual(self.cards, [])  # no false result card now
        self.assertTrue(any('handed to the laptop' in l for l in out), out)
        rows = self.c.execute("SELECT now_card, now_at, now_tried_at FROM deliveries WHERE session_id=?", (A,)).fetchall()
        self.assertTrue(all(r['now_card'] == 'card1' and r['now_at'] and not r['now_tried_at'] for r in rows))
        self.assertIsNone(self.c.execute("SELECT now_card FROM deliveries WHERE session_id=?", (B,)).fetchone()[0])
        self.assertEqual(bus.delivery_alarm_answers(self.c), [])  # still waiting: no card, no second run
        self.assertEqual(self.cards, [])
        # the laptop pull tries the rows at once and stamps them
        with self.c:
            self.c.execute("UPDATE deliveries SET done_at=?, now_tried_at=? WHERE session_id=?", (bus.now(), bus.now(), A))
        bus.delivery_alarm_answers(self.c)
        self.assertEqual(len(self.cards), 1)
        self.assertTrue(self.cards[0][0].startswith('Entregado'), self.cards)
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='delivery-alarm-result'").fetchone()[0], 1)
        bus.delivery_alarm_answers(self.c)
        self.assertEqual(len(self.cards), 1)  # once

    def test_laptop_result_says_why_when_the_laptop_could_not_type(self):
        self.answer_setup({'status': 'chosen', 'chosen_option': 'deliver'})
        bus.delivery_try = lambda c, d: (False, f'queued 7: {A[:8]} runs on the laptop; the laptop types it')
        bus.delivery_alarm_answers(self.c)
        with self.c:
            self.c.execute("UPDATE deliveries SET now_tried_at=?, outcome=? WHERE session_id=?",
                           (bus.now(), 'queued 7: no free input box in w4:p1 (a menu or a question?); next try soon', A))
        bus.delivery_alarm_answers(self.c)
        self.assertTrue(self.cards[0][0].startswith('No pude entregar'), self.cards)
        self.assertIn('caja de entrada', self.cards[0][2])

    def test_laptop_that_never_answers_gets_one_honest_card(self):
        self.answer_setup({'status': 'chosen', 'chosen_option': 'deliver'})
        bus.delivery_try = lambda c, d: (False, f'queued 7: {A[:8]} runs on the laptop; the laptop types it')
        bus.delivery_alarm_answers(self.c)
        with self.c:
            self.c.execute("UPDATE events SET data=replace(data, '\"at\": \"', '\"at\": \"2020-01-01T00:00:00Z\", \"x\": \"') "
                           "WHERE type='delivery-alarm-pending'")
        bus.delivery_alarm_answers(self.c)
        self.assertTrue(self.cards[0][0].startswith('La laptop no respondió'), self.cards)

    def test_pull_on_the_laptop_tries_a_requested_row_at_once_and_stamps_it(self):
        self.add(A, 'uno', 45)
        with self.c:
            self.c.execute("UPDATE deliveries SET now_card='card1', now_at=?, tries=9", (bus.now(),))
        d = dict(self.c.execute("SELECT * FROM deliveries").fetchone())
        with mock.patch.object(bus, '_backoff_load', lambda: {str(d['id']): {'n': 1, 'at': time.time()}}):
            self.assertFalse(bus.delivery_backoff_skip(self.c, d))  # requested: no back-off wait
            d['now_at'] = None
            self.assertTrue(bus.delivery_backoff_skip(self.c, d))

    def test_answer_on_a_card_that_closed_first_still_gets_an_answer_event(self):
        """15 of 19 «Entregar ahora» presses left no event: the rows had delivered themselves and the card was closed."""
        self.answer_setup({'status': 'shown'})
        with self.c:
            self.c.execute("UPDATE deliveries SET done_at=? WHERE session_id=?", (bus.now(), A))
        bus.delivery_alarm_answers(self.c)  # closes card1
        self.row = {'status': 'chosen', 'chosen_option': 'deliver'}
        bus.delivery_alarm_answers(self.c)
        ans = self.c.execute("SELECT data FROM events WHERE type='delivery-alarm-answer' AND session_id=?", (A,)).fetchall()
        self.assertEqual(len(ans), 1)
        self.assertTrue(self.cards[0][0].startswith('Nada que entregar'), self.cards)

    def test_result_card_polar_did_not_take_gives_one_interrupted_card_later(self):
        self.answer_setup({'status': 'chosen', 'chosen_option': 'deliver'})
        bus.polar_wake_card = lambda *a, **k: False
        bus.delivery_alarm_answers(self.c)
        self.assertEqual(self.tried, ['uno', 'dos'])
        bus.polar_wake_card = lambda title, ctx, plain, body=None, options=None: self.cards.append((title, ctx, body)) or 'r2'
        bus.delivery_alarm_answers(self.c)
        bus.delivery_alarm_answers(self.c)
        self.assertEqual(self.tried, ['uno', 'dos'])
        self.assertEqual([t.split(':')[0] for t, _, _ in self.cards], ['Entrega interrumpida'])

    def test_cut_run_card_that_polar_did_not_take_keeps_the_rows(self):
        self.cut_run()
        bus.polar_wake_card = lambda *a, **k: False
        bus.delivery_alarm_answers(self.c)
        r = self.c.execute("SELECT done_at, lease_at FROM deliveries WHERE text='uno'").fetchone()
        self.assertIsNone(r['done_at'])  # not lost: still open
        self.assertIsNotNone(r['lease_at'])  # and held away from a normal try
        with mock.patch.object(bus, 'delivery_alarm_answers', lambda *a, **k: []):
            self.server_pull()
        self.assertNotIn('uno', self.tried)  # never typed a second time
        bus.polar_wake_card = lambda title, ctx, plain, body=None, options=None: self.cards.append((title, ctx, body)) or 'r2'
        bus.delivery_alarm_answers(self.c)
        self.assertEqual([t.split(':')[0] for t, _, _ in self.cards], ['Entrega interrumpida'])
        self.assertIn('«uno»', self.cards[0][2])
        r = self.c.execute("SELECT done_at, outcome FROM deliveries WHERE text='uno'").fetchone()
        self.assertIsNotNone(r['done_at'])
        self.assertIn('not tried again', r['outcome'])

    def test_cut_run_rows_close_only_after_the_card(self):
        self.cut_run()
        seen = []

        def card(title, ctx, plain, body=None, options=None):
            seen.append(self.c.execute("SELECT done_at FROM deliveries WHERE text='uno'").fetchone()[0])
            return 'r2'
        bus.polar_wake_card = card
        bus.delivery_alarm_answers(self.c)
        self.assertEqual(seen, [None])  # the row was still open when the card went out
        self.assertIsNotNone(self.c.execute("SELECT done_at FROM deliveries WHERE text='uno'").fetchone()[0])

    def test_failure_text_says_when_the_backoff_stopped_the_row(self):
        self.answer_setup({'status': 'chosen', 'chosen_option': 'deliver'})
        bus.delivery_try = lambda c, d: (False, 'queued 7: no free input box in task-wx for 10 min')
        ids = [r[0] for r in self.c.execute("SELECT id FROM deliveries WHERE session_id=?", (A,))]
        stop = {str(i): {'n': len(bus.DELIVERY_BACKOFF) + 1, 'at': 0, 'sig': 'x'} for i in ids}
        with mock.patch.object(bus, '_backoff_load', lambda: dict(stop)):
            bus.delivery_alarm_answers(self.c)
        body = self.cards[0][2]
        self.assertNotIn('Sigo intentando solo', body)
        self.assertIn('dejó de reintentar solo 2', body)

    def test_failure_text_says_it_keeps_trying_when_the_backoff_did_not_stop(self):
        self.answer_setup({'status': 'chosen', 'chosen_option': 'deliver'})
        bus.delivery_try = lambda c, d: (False, 'queued 7: no free input box in task-wx for 10 min')
        with mock.patch.object(bus, '_backoff_load', lambda: {}):
            bus.delivery_alarm_answers(self.c)
        self.assertIn('Sigo intentando solo', self.cards[0][2])

    def test_interrupted_card_says_when_the_backoff_stopped_the_rows_left(self):
        self.cut_run()
        dos = self.c.execute("SELECT id FROM deliveries WHERE text='dos'").fetchone()[0]
        stop = {str(dos): {'n': len(bus.DELIVERY_BACKOFF) + 1, 'at': 0, 'sig': 'x'}}
        with mock.patch.object(bus, '_backoff_load', lambda: dict(stop)):
            bus.delivery_alarm_answers(self.c)
        body = self.cards[0][2]
        self.assertIn('Quedan 1 mensaje(s)', body)
        self.assertIn('dejó de reintentar solo 1', body)
        self.assertNotIn('sigue intentando solo', body)

    def test_pull_killed_after_the_answer_and_before_the_first_try_runs_it_next_tick(self):
        self.answer_setup({'status': 'chosen', 'chosen_option': 'deliver'})
        real = bus.deliver_now
        calls = []

        def killed_once(c, sid, card='', **k):
            calls.append(sid)
            if len(calls) == 1:
                raise KeyboardInterrupt  # after the answer event, before any deliver-now-try
            return real(c, sid, card, **k)
        with mock.patch.object(bus, 'deliver_now', killed_once):
            with self.assertRaises(KeyboardInterrupt):
                bus.delivery_alarm_answers(self.c)
            self.assertEqual((self.tried, self.cards), ([], []))
            bus.delivery_alarm_answers(self.c)  # the answer event is the durable request
            bus.delivery_alarm_answers(self.c)
        self.assertEqual(self.tried, ['uno', 'dos'])
        self.assertEqual([t.split(':')[0] for t, _, _ in self.cards], ['Entregado'])

    def test_old_ok_later_discarded_and_expired_do_nothing(self):
        for row in ({'status': 'chosen', 'chosen_option': 'ok'}, {'status': 'chosen', 'chosen_option': 'later'},
                    {'status': 'discarded'}, {'status': 'expired'}):
            self.answer_setup(row)
            self.assertEqual(bus.delivery_alarm_answers(self.c), [], row)
            self.assertEqual(self.tried, [], row)
            self.assertEqual(self.cards, [], row)
            with self.c:
                self.c.execute('DELETE FROM events')
                self.c.execute('DELETE FROM deliveries')




class DeliverTest(DeliverBase):
    def test_live_laptop_session_is_typed_into_its_pane(self):
        self.set_session(host='local', pane='w4:p1')
        out = bus.deliver(self.c, A, 'hi')
        self.assertTrue(out.startswith('delivered'), out)
        self.assertEqual(self.pane_calls, [('w4:p1', 'hi')])
        r = self.rows()[0]
        self.assertIsNotNone(r['done_at'])
        self.assertIsNone(r['lease_at'])
        self.assertEqual(r['tries'], 1)

    def live_herdr(self, live):
        """The fake Herdr lists the Claude sessions of `live` ({session id: pane}) with their panes."""
        bus.herdr = lambda *a, timeout=15: json.dumps({'result': {
            'panes': [{'pane_id': p} for p in self.panes],
            'agents': [{'agent_session': {'value': s}, 'pane_id': p} for s, p in live.items()]}})

    def test_stale_pane_after_a_tab_move_is_typed_into_the_live_pane(self):
        self.set_session(host='local', pane='w4:p1')  # the owner moved the tab: Herdr gave it a new pane id
        self.panes = ['w4:p1', 'w7:p3']
        self.live_herdr({A: 'w7:p3'})
        out = bus.deliver(self.c, A, 'hi')
        self.assertTrue(out.startswith('delivered'), out)
        self.assertEqual(self.pane_calls, [('w7:p3', 'hi')])
        pane = self.c.execute('SELECT pane FROM sessions WHERE session_id=?', (A,)).fetchone()['pane']
        self.assertEqual(pane, 'w7:p3')

    def test_no_live_pane_keeps_the_stored_pane(self):
        self.set_session(host='local', pane='w4:p1')
        self.live_herdr({B: 'w7:p3'})  # Herdr lists another session only
        out = bus.deliver(self.c, A, 'hi')
        self.assertTrue(out.startswith('delivered'), out)
        self.assertEqual(self.pane_calls, [('w4:p1', 'hi')])
        pane = self.c.execute('SELECT pane FROM sessions WHERE session_id=?', (A,)).fetchone()['pane']
        self.assertEqual(pane, 'w4:p1')

    def test_row_place_gives_the_live_pane(self):
        self.set_session(host='local', pane='w4:p1')
        self.live_herdr({A: 'w7:p3'})
        self.assertEqual(bus._row_place(self.c, {'session_id': A, 'host': 'local', 'place': ''}), ('local', 'w7:p3'))
        self.live_herdr({})
        self.assertEqual(bus._row_place(self.c, {'session_id': A, 'host': 'local', 'place': ''}), ('local', 'w7:p3'))

    def test_live_server_session_is_typed_into_its_tmux(self):
        self.set_session(host='server', tmux='task-wx', pane='w9:p9')
        out = bus.deliver(self.c, A, 'hello')
        self.assertTrue(out.startswith('delivered'), out)
        self.assertEqual(self.tmux_calls, [('task-wx', 'hello')])
        self.assertEqual(self.pane_calls, [])
        self.assertIsNotNone(self.rows()[0]['done_at'])

    def test_text_in_box_is_set_aside_after_five_minutes(self):
        self.set_session(host='local', pane='w4:p1')
        self.rc = 3
        bus.deliver(self.c, A, 'hi')
        self.assertEqual(self.stashes, [False])  # a fresh message waits for the owner
        with self.c:
            self.c.execute('UPDATE deliveries SET lease_at=NULL, created_at=?', (minutes_ago(6),))
        self.rc = 0
        bus.pull(self.c)
        self.assertEqual(self.stashes[-1], True)
        self.assertIsNotNone(self.rows()[0]['done_at'])

    def test_owner_typing_queues_and_keeps_order(self):
        self.set_session(host='local', pane='w4:p1')
        self.rc = 3
        out1 = bus.deliver(self.c, A, 'first')
        self.assertTrue(out1.startswith('queued'), out1)
        r1 = self.rows()[0]
        self.assertIsNone(r1['done_at'])
        self.assertIsNone(r1['lease_at'])
        out2 = bus.deliver(self.c, A, 'second')
        self.assertTrue(out2.startswith(f"queued {r1['id'] + 1}: after {r1['id']} "), out2)
        self.assertEqual(self.pane_calls, [('w4:p1', 'first'), ('w4:p1', 'first')])  # the second never typed 'second'
        self.rc = 0
        self.pane_calls.clear()
        res = bus.pull(self.c)
        self.assertEqual(len(res), 2, res)
        self.assertEqual(self.pane_calls, [('w4:p1', 'first'), ('w4:p1', 'second')])
        self.assertTrue(all(r['done_at'] for r in self.rows()))

    def test_left_in_input_box_is_done(self):
        self.set_session(host='local', pane='w4:p1')
        self.rc = 4
        out = bus.deliver(self.c, A, 'x')
        self.assertIn('left in the input box', out)
        self.assertIsNotNone(self.rows()[0]['done_at'])

    def test_no_input_box_young_row_and_alive_place_stays_queued(self):
        self.set_session(host='local', pane='w4:p1')
        self.rc = 5
        out = bus.deliver(self.c, A, 'x')
        self.assertTrue(out.startswith('queued'), out)
        self.assertIsNone(self.rows()[0]['done_at'])
        self.assertEqual(self.inbox, [])

    def test_no_input_box_and_place_gone_goes_to_router(self):
        self.set_session(host='local', pane='w4:p1')
        self.rc = 5
        self.panes = ['w4:p2']
        out = bus.deliver(self.c, A, 'the text')
        self.assertIn('no live input box', out)
        self.assertEqual(len(self.inbox), 1)
        self.assertIn('agent-bus deliver', self.inbox[0])
        self.assertIn('the text', self.inbox[0])
        self.assertIsNotNone(self.rows()[0]['done_at'])

    def test_no_input_box_alive_but_old_row_tells_the_router_and_stays_queued(self):
        # Until 2026-11-23 the row was closed here, and the router had to send the text again. It did not: six
        # messages were lost for 3 hours. Now the row stays queued (StartQuestionDeliverTest has the whole cycle).
        self.set_session(host='local', pane='w4:p1')
        self.rc = 5
        out = bus.deliver(self.c, A, 'old text')
        self.assertTrue(out.startswith('queued'), out)
        with self.c:
            self.c.execute('UPDATE deliveries SET created_at=?', (minutes_ago(31),))
        res = bus.pull(self.c)
        self.assertEqual(len(res), 1)
        self.assertEqual(len(self.inbox), 1)
        self.assertIn('old text', self.inbox[0])
        self.assertIsNone(self.rows()[0]['done_at'])

    def test_no_input_box_server_session_checks_tmux_over_ssh(self):
        # the tmux is gone and the session is not marked ended: it is ended now, then resumed (see the dead-tmux tests)
        self.set_session(host='server', tmux='task-wx')
        self.rc_tmux = 5
        self.tmux_alive = 'N'
        out = bus.deliver(self.c, A, 'x')
        self.assertTrue(any('has-session' in s for s in self.ssh_calls))
        self.assertTrue(out.startswith('met'), out)

    def dead_tmux(self, **cols):
        self.set_session(host='server', tmux='task-wx', **cols)
        self.rc_tmux = 5
        self.tmux_alive = 'N'

    def ended_at(self):
        return self.c.execute('SELECT ended_at FROM sessions WHERE session_id=?', (A,)).fetchone()[0]

    def test_dead_tmux_of_a_live_server_session_marks_it_ended_and_resumes_it(self):
        self.dead_tmux()
        out = bus.deliver(self.c, A, 'the text')
        self.assertTrue(out.startswith('met'), out)
        self.assertIsNotNone(self.ended_at())
        self.assertEqual(len(self.tmux_calls), 1)  # one type try; the second pass takes the closed-session path
        self.assertEqual(self.wake_calls, [(1, A)])
        waits = self.c.execute('SELECT * FROM waits WHERE session_id=?', (A,)).fetchall()
        self.assertEqual(len(waits), 1)
        self.assertIsNotNone(waits[0]['met_at'])
        self.assertEqual(waits[0]['delivery_id'], self.rows()[0]['id'])
        self.assertEqual(self.inbox, [])

    def test_dead_tmux_with_live_only_is_not_delivered_and_not_resumed(self):
        self.dead_tmux()
        out = bus.deliver(self.c, A, 'x', live_only=True)
        self.assertTrue(out.startswith('not delivered:'), out)
        self.assertIn('closed', out)
        self.assertIsNotNone(self.ended_at())
        self.assertEqual(self.wake_calls, [])
        self.assertEqual(self.c.execute('SELECT count(*) FROM waits').fetchone()[0], 0)

    def test_dead_place_that_is_only_a_hint_goes_to_the_router(self):
        self.set_session(host='server', tmux='')
        self.rc_tmux = 5
        self.tmux_alive = 'N'
        out = bus.deliver(self.c, A, 'x', place='task-hint')
        self.assertIn('no live input box', out)
        self.assertEqual(len(self.inbox), 1)
        self.assertIsNone(self.ended_at())
        self.assertEqual(self.wake_calls, [])

    def test_laptop_session_with_a_dead_pane_goes_to_the_router(self):
        self.set_session(host='local', pane='w4:p1')
        self.rc = 5
        self.panes = ['w4:p2']
        out = bus.deliver(self.c, A, 'x')
        self.assertIn('no live input box', out)
        self.assertEqual(len(self.inbox), 1)
        self.assertIsNone(self.ended_at())
        self.assertEqual(self.wake_calls, [])

    def test_dead_tmux_when_the_write_fails_goes_to_the_router_without_a_second_try(self):
        self.dead_tmux()
        bus.write_retry = lambda c, fn, tries=4: False
        out = bus.deliver(self.c, A, 'x')
        self.assertIn('no live input box', out)
        self.assertEqual(len(self.tmux_calls), 1)  # no recursion
        self.assertEqual(len(self.inbox), 1)
        self.assertIsNone(self.ended_at())
        self.assertEqual(self.wake_calls, [])

    def test_server_session_with_a_live_tmux_and_a_young_row_stays_queued(self):
        self.set_session(host='server', tmux='task-wx')
        self.rc_tmux = 5
        self.tmux_alive = 'Y'
        out = bus.deliver(self.c, A, 'x')
        self.assertTrue(out.startswith('queued'), out)
        self.assertIn('no free input box', out)
        self.assertIsNone(self.ended_at())
        self.assertEqual(self.inbox, [])
        self.assertEqual(self.wake_calls, [])

    def test_same_ref_is_a_duplicate(self):
        self.set_session(host='local', pane='w4:p1')
        o1 = bus.deliver(self.c, A, 'hi', ref='r1')
        o2 = bus.deliver(self.c, A, 'hi', ref='r1')
        self.assertTrue(o1.startswith('delivered'), o1)
        did = self.rows()[0]['id']
        self.assertTrue(o2.startswith(f'duplicate of {did}'), o2)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(len(self.pane_calls), 1)

    def test_parked_session_meets_the_given_wait_and_wakes(self):
        self.set_session(parked_at=minutes_ago(5), host='local', pane='w4:p1')
        wid = self.add_wait(A, 'polar', 'a1b2c3d4e5f6')
        out = bus.deliver(self.c, A, 'the answer', wait='polar:a1b2c3d4e5f6')
        self.assertTrue(out.startswith('met polar:a1b2c3d4e5f6 of'), out)
        self.assertIn('ok: woke', out)
        w = self.c.execute('SELECT * FROM waits WHERE id=?', (wid,)).fetchone()
        self.assertIsNotNone(w['met_at'])
        self.assertIn('the answer', w['met_by'])
        self.assertEqual(self.wake_calls, [(1, A)])
        self.assertEqual(self.pane_calls, [])
        self.assertIsNotNone(self.rows()[0]['done_at'])

    def test_session_parked_just_now_waits(self):
        self.set_session(parked_at=bus.now())
        self.add_wait(A, 'polar', 'a1b2c3d4e5f6')
        out = bus.deliver(self.c, A, 'x', wait='polar:a1b2c3d4e5f6')
        self.assertTrue(out.startswith('queued'), out)
        self.assertIn('parked just now', out)
        self.assertIsNone(self.rows()[0]['done_at'])
        self.assertEqual(self.c.execute('SELECT count(*) FROM waits WHERE met_at IS NOT NULL').fetchone()[0], 0)
        self.assertEqual(self.wake_calls, [])

    def test_ended_session_without_wait_is_parked_and_resumed(self):
        self.set_session(ended_at=minutes_ago(10), host='local')
        out = bus.deliver(self.c, A, 'resume me')
        did = self.rows()[0]['id']
        self.assertTrue(out.startswith(f'met task:deliver-{did} of'), out)
        s = self.c.execute('SELECT parked_at FROM sessions WHERE session_id=?', (A,)).fetchone()
        self.assertTrue(s['parked_at'])
        w = self.c.execute("SELECT * FROM waits WHERE session_id=?", (A,)).fetchone()
        self.assertEqual((w['kind'], w['key']), ('task', f'deliver-{did}'))
        self.assertIsNotNone(w['met_at'])
        self.assertEqual(self.wake_calls, [(1, A)])

    def test_handoff_successor_gets_the_message(self):
        code, msg = bus.handoff(self.c, A, 'x', 'n', new_sid=NEWSID, allow_dirty=True, spawn=False)
        self.assertEqual(code, 0, msg)
        self.set_session(NEWSID, pane='w4:p77', host='local')
        out = bus.deliver(self.c, A, 'for the old id')
        self.assertTrue(out.startswith('delivered'), out)
        self.assertEqual(self.pane_calls, [('w4:p77', 'for the old id')])

    def test_unknown_session_goes_to_router(self):
        out = bus.deliver(self.c, 'f' * 8 + '-0000-0000-0000-' + '0' * 12, 'lost')
        self.assertIn('unknown session', out)
        self.assertEqual(len(self.inbox), 1)
        self.assertIn('lost', self.inbox[0])
        self.assertIsNotNone(self.rows()[0]['done_at'])

    def test_a_successor_that_starts_now_keeps_the_row_until_its_pane_is_set(self):
        # 2026-12-07..08: a handoff writes the successor row 19 to 71 s before its pane; 6 messages came in that gap
        code, msg = bus.handoff(self.c, A, 'x', 'n', new_sid=NEWSID, allow_dirty=True, spawn=False)
        self.assertEqual(code, 0, msg)
        out = bus.deliver(self.c, A, 'the answer', source='polar-notify')
        self.assertTrue(out.startswith('queued'), out)
        self.assertIn(f'successor {NEWSID[:8]} starts now and has no pane yet', out)
        self.assertEqual(self.inbox, [])
        self.assertIsNone(self.rows()[0]['done_at'])
        self.set_session(NEWSID, pane='w4:p77', host='local')
        bus.pull(self.c)
        self.assertEqual(self.pane_calls, [('w4:p77', 'the answer')])
        self.assertIsNotNone(self.rows()[0]['done_at'])
        self.assertEqual(self.inbox, [])

    def test_a_successor_that_never_starts_goes_to_the_router(self):
        code, msg = bus.handoff(self.c, A, 'x', 'n', new_sid=NEWSID, allow_dirty=True, spawn=False)
        self.assertEqual(code, 0, msg)
        self.set_session(NEWSID, started_at=minutes_ago(11))
        out = bus.deliver(self.c, A, 'the answer')
        self.assertIn(f'the bus has no pane for {NEWSID[:8]}', out)
        self.assertEqual(len(self.inbox), 1)
        self.assertIsNotNone(self.rows()[0]['done_at'])

    def test_a_session_with_no_pane_that_is_not_a_successor_goes_to_the_router(self):
        self.set_session(pane='', host='local')
        out = bus.deliver(self.c, A, 'the answer')
        self.assertIn('the bus has no pane for', out)
        self.assertEqual(len(self.inbox), 1)

    def lost_row(self, sid=A, text='x' * 600, outcome='router inbox: the bus has no pane for aaaaaaaa', done=True, **cols):
        """A row that ended in the router inbox (or another state): the first try found no place."""
        with self.c:
            cur = self.c.execute("INSERT INTO deliveries(session_id, host, text, ref, source, created_at, done_at, outcome, "
                                 "wait, channel, kind) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                 (sid, 'local', text, 'polar:abc:%s' % uuid.uuid4().hex[:6], 'polar-notify', '2026-12-09T10:00:00Z',
                                  '2026-12-09T10:00:01Z' if done else None, outcome, cols.get('wait'),
                                  cols.get('channel'), cols.get('kind', 'polar')))
        return cur.lastrowid

    def test_redeliver_sends_the_full_text_to_a_closed_session(self):
        self.set_session(ended_at=minutes_ago(10), host='local')
        did = self.lost_row()
        code, out = bus.redeliver(self.c, did)
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith('met'), out)
        new = [r for r in self.rows() if r['id'] != did][0]
        self.assertEqual(new['ref'], f'inbox:{did}')
        self.assertEqual(new['source'], 'router')
        self.assertEqual(new['kind'], 'polar')
        self.assertTrue(new['text'].startswith('x' * 600))  # not cut at 400 characters
        self.assertTrue(new['text'].endswith('[Sent again by the router: the first try at 2026-12-09T10:00:00Z found '
                                             'no place for the session.]'))
        self.assertEqual(self.wake_calls, [(1, A)])
        self.assertEqual(self.inbox, [])

    def test_redeliver_twice_is_a_duplicate(self):
        self.set_session(host='local', pane='w4:p1')
        did = self.lost_row()
        self.assertTrue(bus.redeliver(self.c, did)[1].startswith('delivered'))
        code, out = bus.redeliver(self.c, did)
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith('duplicate of'), out)
        self.assertEqual(len(self.pane_calls), 1)

    def test_redeliver_goes_to_the_handoff_successor_and_a_second_call_is_a_duplicate(self):
        code, msg = bus.handoff(self.c, A, 'x', 'n', new_sid=NEWSID, allow_dirty=True, spawn=False)
        self.assertEqual(code, 0, msg)
        self.set_session(NEWSID, pane='w4:p77', host='local')
        did = self.lost_row()
        self.assertTrue(bus.redeliver(self.c, did)[1].startswith('delivered'))
        self.assertEqual([p for p, _ in self.pane_calls], ['w4:p77'])
        self.assertTrue(bus.redeliver(self.c, did)[1].startswith('duplicate of'))
        self.assertEqual(self.c.execute("SELECT session_id FROM deliveries WHERE ref=?", (f'inbox:{did}',)).fetchone()[0],
                         NEWSID)

    def test_redeliver_needs_nothing_for_a_queued_row_or_another_outcome(self):
        queued = self.lost_row(done=False, outcome=None)
        code, out = bus.redeliver(self.c, queued)
        self.assertEqual((code, out), (0, f'not needed: delivery {queued} is still queued; the bus tries it'))
        other = self.lost_row(outcome='delivered to aaaaaaaa in w4:p1')
        code, out = bus.redeliver(self.c, other)
        self.assertEqual((code, out), (0, f'not needed: delivery {other} ended as: delivered to aaaaaaaa in w4:p1'))
        self.assertEqual(len(self.rows()), 2)  # no new row

    def test_redeliver_refuses_a_row_that_must_not_go_again(self):
        # typed or not (a second copy), the owner cancelled its wait (unpark), past its 3 days
        self.set_session(ended_at=minutes_ago(10), host='local')
        whys = ('herdr-deliver timed out for aaaaaaaa in w4:p1; the text may be there',
                'its wait polar:x of aaaaaaaa was cancelled (unpark, or no transcript on this machine)',
                'not delivered in 3 days', 'aaaaaaaa runs on agent machine lab; the bus cannot type into it or resume it',
                'unknown session', 'no session to wake: no transcript, no tmux and no process of it on the server')
        for why in whys:
            did = self.lost_row(outcome='router inbox: ' + why)
            code, out = bus.redeliver(self.c, did)
            self.assertEqual(code, 0)
            self.assertTrue(out.startswith(f'not needed: delivery {did} must not go again: router inbox'), out)
        self.assertEqual(len(self.rows()), len(whys))  # no new row
        self.assertEqual(self.wake_calls, [])

    def test_redeliver_refuses_a_live_only_row(self):
        # a plain «ok» goes --if-live: Polar does not want a closed session resumed for it
        self.set_session(ended_at=minutes_ago(10), host='local')
        did = self.lost_row()
        with self.c:
            self.c.execute("UPDATE deliveries SET live_only=1 WHERE id=?", (did,))
        self.assertEqual(bus.redeliver(self.c, did), (0, f'not needed: delivery {did} was for a live box only (--if-live)'))
        self.assertEqual(self.wake_calls, [])

    def test_redeliver_after_a_second_handoff_is_still_a_duplicate(self):
        code, msg = bus.handoff(self.c, A, 'x', 'n', new_sid=NEWSID, allow_dirty=True, spawn=False)
        self.assertEqual(code, 0, msg)
        self.set_session(NEWSID, pane='w4:p77', host='local')
        did = self.lost_row()
        self.assertTrue(bus.redeliver(self.c, did)[1].startswith('delivered'))
        third = '9' * 8 + '-9999-9999-9999-' + '9' * 12
        code, msg = bus.handoff(self.c, NEWSID, 'x', 'n', new_sid=third, allow_dirty=True, spawn=False)
        self.assertEqual(code, 0, msg)
        self.set_session(third, pane='w4:p78', host='local')
        out = bus.redeliver(self.c, did)[1]
        self.assertTrue(out.startswith('duplicate of'), out)
        self.assertEqual([p for p, _ in self.pane_calls], ['w4:p77'])

    def test_redeliver_fails_for_an_unknown_id_and_a_router_note(self):
        self.assertEqual(bus.redeliver(self.c, 9999)[0], 1)
        self.assertIn('unknown delivery 9999', bus.redeliver(self.c, 9999)[1])
        note = self.lost_row(sid='', outcome='router inbox')
        code, out = bus.redeliver(self.c, note)
        self.assertEqual(code, 1)
        self.assertIn('router note', out)

    GONE = 'f' * 8 + '-0000-0000-0000-' + '0' * 12
    ANSWER = 'Polar (respuesta): on card 3cd374d8bd38 «Liberar la semana 49» the owner chose aprobar.'

    def router_alarms(self, **kw):
        alarms = []
        with mock.patch.object(bus, 'harness_alarm', lambda k, t, x='', wait=True: alarms.append((k, t, x, wait))):
            out = bus.deliver(self.c, self.GONE, **kw)
        self.assertIn('router inbox', out)
        return alarms

    def test_owner_answer_that_goes_to_the_router_inbox_tells_the_owner(self):
        # 2026-12-06..09: 4 answers of the owner ended in the router inbox and he got no notice
        alarms = self.router_alarms(text=self.ANSWER, ref='polar:3cd374d8bd38:chosen', source='polar-notify')
        self.assertEqual(len(alarms), 1)
        key, title, text, wait = alarms[0]
        self.assertEqual(key, f"polar-answer-no-session:{self.rows()[0]['id']}")
        self.assertIn('no llegó', title)
        self.assertIn('«Liberar la semana 49»: su sesión no tiene dónde recibirla', text)
        self.assertIn('Si no ves respuesta', text)
        # an unknown session: `redeliver` refuses it (NO_REDELIVER), so the notice promises no second try
        self.assertIn('Quedó en la bandeja del enrutador. Si no ves respuesta', text)
        self.assertFalse(wait)  # the delivery does not wait for the alarm
        self.assertEqual(len(self.inbox), 1)  # the inbox line is still written

    def test_owner_reply_on_a_task_that_goes_to_the_router_inbox_tells_the_owner(self):
        alarms = self.router_alarms(text='Cambia el título', ref='polar-steer:77', source='Polar')
        self.assertEqual(len(alarms), 1)
        self.assertIn('«Cambia el título»', alarms[0][2])
        # the same ref again is the same row (the bus keeps one row for a ref): no second notice
        self.assertEqual(self.router_alarms(text='Cambia el título', ref='polar-steer:77', source='polar'), [])

    def test_owner_notice_gives_the_reason_and_never_raises(self):
        said = []
        d = {'id': 9, 'source': 'polar-notify', 'text': self.ANSWER, 'ref': 'polar:3cd374d8bd38:chosen', 'live_only': 0}
        with mock.patch.object(bus, 'harness_alarm', lambda k, t, x='', wait=True: said.append(x)):
            bus.owner_answer_lost(d, 'herdr-deliver timed out for aaaaaaaa in w1:p1; the text may be there')
            bus.owner_answer_lost(d, 'its wait polar:x of aaaaaaaa was cancelled (unpark)')
            bus.owner_answer_lost(d, 'not delivered in 3 days')
        self.assertIn('puede que el texto sí haya llegado', said[0])
        self.assertIn('ya no esperaba esa respuesta', said[1])
        self.assertIn('pasaron varios días', said[2])
        with mock.patch.object(bus, 'harness_alarm', lambda k, t, x='', wait=True: said.append(x)):
            bus.owner_answer_lost(d, 'the bus has no pane for aaaaaaaa')  # a live session with no pane
        self.assertIn('no tiene dónde recibirla', said[3])
        self.assertIn('que la pasa otra vez en unos minutos', said[3])  # the router tries this one again
        self.assertFalse(any('pasa otra vez' in x for x in said[:3]), said[:3])  # `redeliver` refuses these three
        self.assertTrue(all(len(x) <= 300 for x in said), [len(x) for x in said])

        def boom(*a, **k):
            raise OSError('no alarm')
        with mock.patch.object(bus, 'harness_alarm', boom):
            bus.owner_answer_lost(d, 'unknown session')
            bus.owner_answer_lost({}, 'unknown session')
        with mock.patch.dict(os.environ, {'HARNESS_ALARM': '1', 'HARNESS_ALARM_BIN': '/nonexistent/alarm'}):
            self.assertFalse(bus.harness_alarm('k', 't', 'x', wait=False))

    def test_other_messages_that_go_to_the_router_inbox_tell_nobody(self):
        self.assertEqual(self.router_alarms(text='lost'), [])
        self.assertEqual(self.router_alarms(text='x is in production', ref='gh:r#1', source='coord-tick'), [])
        self.assertEqual(self.router_alarms(text='m', ref='slack:C1:5.1', source='router'), [])
        # a plain «ok» on a report asks nothing of the session (polar-notify sends it --if-live)
        self.assertEqual(self.router_alarms(text=self.ANSWER, ref='polar:3cd374d8bd38:chosen', source='polar-notify',
                                            live_only=True), [])

    def test_session_without_pane_goes_to_router(self):
        self.set_session(host='local', pane=None)
        out = bus.deliver(self.c, A, 'x')
        self.assertIn('no pane', out)
        self.assertEqual(len(self.inbox), 1)

    def test_empty_session_is_a_router_note_without_row(self):
        out = bus.deliver(self.c, '', 'note for the router')
        self.assertEqual(self.inbox, ['note for the router'])
        self.assertIn('router inbox', out)
        self.assertEqual(self.rows(), [])

    def test_bad_wait_queues_nothing(self):
        with self.assertRaises(ValueError):
            bus.deliver(self.c, A, 'x', wait='bad')
        self.assertEqual(self.rows(), [])

    def test_fresh_lease_is_not_tried(self):
        self.set_session(host='local', pane='w4:p1')
        self.rc = 3
        bus.deliver(self.c, A, 'x')
        self.rc = 0
        self.pane_calls.clear()
        with self.c:
            self.c.execute('UPDATE deliveries SET lease_at=?', (bus.now(),))
        self.assertEqual(bus.pull(self.c), [])
        d = dict(self.rows()[0])
        done, line = bus.delivery_try(self.c, d)
        self.assertFalse(done)
        self.assertIn('another try runs now', line)
        self.assertEqual(self.pane_calls, [])
        self.assertIsNone(self.rows()[0]['done_at'])

    def test_old_row_expires_with_router_note(self):
        self.set_session(host='local', pane='w4:p1')
        self.rc = 3
        bus.deliver(self.c, A, 'stale text')
        with self.c:
            self.c.execute('UPDATE deliveries SET created_at=?', (minutes_ago(4 * 24 * 60),))
        self.pane_calls.clear()
        res = bus.pull(self.c)
        self.assertEqual(len(res), 1)
        self.assertIn('expired', res[0])
        r = self.rows()[0]
        self.assertEqual((r['outcome'], bool(r['done_at'])), ('expired', True))
        self.assertEqual(len(self.inbox), 1)
        self.assertIn('stale text', self.inbox[0])
        self.assertEqual(self.pane_calls, [])


class DeliverServerRoleTest(DeliverBase):
    def test_laptop_session_waits_for_the_laptop(self):
        self.set_session(host='local', pane='w4:p1')
        os.environ['AGENT_BUS_ROLE'] = 'server'
        out = bus.deliver(self.c, A, 'x')
        self.assertTrue(out.startswith('queued'), out)
        self.assertIn('the laptop types it', out)
        self.assertEqual(self.pane_calls, [])
        r = self.rows()[0]
        self.assertEqual((r['host'], r['done_at']), ('local', None))
        self.assertEqual(bus.pull(self.c), [])  # server pull does not try a laptop row
        self.assertEqual(self.pane_calls, [])
        os.environ['AGENT_BUS_ROLE'] = 'local'  # the laptop comes back
        res = bus.pull(self.c)
        self.assertEqual(len(res), 1)
        self.assertEqual(self.pane_calls, [('w4:p1', 'x')])
        self.assertIsNotNone(self.rows()[0]['done_at'])

    def test_parked_laptop_session_is_left_to_the_laptop(self):
        self.set_session(host='local', parked_at=minutes_ago(5))
        self.add_wait(A, 'polar', 'a1b2c3d4e5f6')
        os.environ['AGENT_BUS_ROLE'] = 'server'
        out = bus.deliver(self.c, A, 'x', wait='polar:a1b2c3d4e5f6')
        self.assertTrue(out.startswith('queued'), out)
        self.assertIn('the laptop resumes it', out)
        self.assertEqual(self.wake_calls, [])
        w = self.c.execute('SELECT met_at FROM waits').fetchone()
        self.assertIsNotNone(w['met_at'])
        self.assertIsNone(self.rows()[0]['done_at'])
        os.environ['AGENT_BUS_ROLE'] = 'local'  # the laptop pulls: it wakes the session, the met wait is not added twice
        res = bus.pull(self.c)
        self.assertEqual(len(res), 1, res)
        self.assertEqual(self.wake_calls, [(1, A)])
        self.assertEqual(self.c.execute('SELECT count(*) FROM waits').fetchone()[0], 1)
        self.assertIsNotNone(self.rows()[0]['done_at'])

    def test_router_note_waits_for_the_laptop_router(self):
        os.environ['AGENT_BUS_ROLE'] = 'server'
        out = bus.deliver(self.c, '', 'x')
        self.assertIn('queued for local', out)
        r = self.rows()[0]
        self.assertEqual((r['session_id'], r['host']), ('', 'local'))
        self.assertEqual(self.inbox, [])
        self.assertEqual(bus.pull(self.c), [])
        os.environ['AGENT_BUS_ROLE'] = 'local'
        res = bus.pull(self.c)
        self.assertEqual(len(res), 1)
        self.assertEqual(self.inbox, ['x'])
        r = self.rows()[0]
        self.assertEqual((bool(r['done_at']), r['outcome']), (True, 'router inbox'))

    def test_server_session_is_typed_by_the_server(self):
        self.set_session(host='server', tmux='task-wx')
        os.environ['AGENT_BUS_ROLE'] = 'server'
        out = bus.deliver(self.c, A, 'x')
        self.assertTrue(out.startswith('delivered'), out)
        self.assertEqual(self.tmux_calls, [('task-wx', 'x')])


class WakeLeaseTest(DeliverBase):
    def parked(self, sid, host='local', met=True):
        self.set_session(sid, parked_at=minutes_ago(5), host=host)
        return self.add_wait(sid, 'task', 't-' + sid[:1], met=met)

    def test_take_and_release(self):
        self.parked(A)
        self.assertTrue(bus.take_wake_lease(self.c, A))
        self.assertFalse(bus.take_wake_lease(self.c, A))
        bus.release_wake_lease(self.c, A)
        self.assertTrue(bus.take_wake_lease(self.c, A))

    def test_no_lease_without_a_met_wait(self):
        self.parked(A, met=False)
        self.assertFalse(bus.take_wake_lease(self.c, A))

    def test_wake_skips_a_session_with_a_fresh_lease(self):
        calls = []
        bus._wake_one = lambda *a, **k: calls.append(a) or (True, 'x')
        wid = self.parked(A)
        with self.c:
            self.c.execute('UPDATE waits SET waking_at=? WHERE id=?', (bus.now(), wid))
        self.saved_wake = None
        bus.wake = self.saved['wake']
        self.assertEqual(bus.wake(self.c), [])
        self.assertEqual(calls, [])

    def test_server_wake_skips_laptop_session_without_counting_it(self):
        woken = []
        bus.wake = self.saved['wake']
        bus._wake_one = lambda c, sid, s, ws, *a, **k: woken.append(sid) or (True, 'x')
        self.parked(A, host='local')
        self.parked(B, host='server')
        with self.c:  # the laptop session waited first
            self.c.execute('UPDATE waits SET met_at=? WHERE session_id=?', (minutes_ago(9), A))
        os.environ['AGENT_BUS_ROLE'] = 'server'
        res = bus.wake(self.c, max_n=1)
        self.assertEqual(woken, [B])
        self.assertEqual(res, ['ok: x'])
        self.assertIsNone(self.c.execute('SELECT waking_at FROM waits WHERE session_id=?', (A,)).fetchone()[0])

    def test_server_wake_with_only_may_wake_a_laptop_session_check(self):
        # `only` skips the laptop filter in wake(); wake_one still refuses a laptop session in server role.
        bus.wake = self.saved['wake']
        self.parked(A, host='local')
        os.environ['AGENT_BUS_ROLE'] = 'server'
        res = bus.wake(self.c, 1, A)
        self.assertEqual(len(res), 1)
        self.assertTrue(res[0].startswith('failed:'), res)
        self.assertIn('laptop', res[0])

    def test_failed_wake_releases_the_lease(self):
        bus._wake_one = lambda *a, **k: (False, 'boom')
        wid = self.parked(A)
        ws = self.c.execute('SELECT * FROM waits WHERE id=?', (wid,)).fetchall()
        ok, msg = bus.wake_one(self.c, A, ws)
        self.assertEqual((ok, msg), (False, 'boom'))
        self.assertIsNone(self.c.execute('SELECT waking_at FROM waits WHERE id=?', (wid,)).fetchone()[0])

    def test_ok_wake_keeps_the_lease_until_woken(self):
        bus._wake_one = lambda *a, **k: (True, 'fine')
        wid = self.parked(A)
        ws = self.c.execute('SELECT * FROM waits WHERE id=?', (wid,)).fetchall()
        self.assertEqual(bus.wake_one(self.c, A, ws), (True, 'fine'))
        self.assertIsNotNone(self.c.execute('SELECT waking_at FROM waits WHERE id=?', (wid,)).fetchone()[0])
        ok, msg = bus.wake_one(self.c, A, ws)
        self.assertFalse(ok)
        self.assertIn('another wake runs', msg)


class FakeDeliverMixin:
    """A fake herdr-deliver: appends its argv and stdin to files; exits with FAKE_RC (default 0)."""

    def make_fake(self, d):
        self.fake_out = os.path.join(d, 'fake.out')
        self.fake_in = os.path.join(d, 'fake.in')
        script = os.path.join(d, 'fake-deliver')
        with open(script, 'w') as fh:
            fh.write(f'#!/bin/sh\necho "$@" >> {shlex.quote(self.fake_out)}\ncat >> {shlex.quote(self.fake_in)}\n'
                     'exit "${FAKE_RC:-0}"\n')
        os.chmod(script, 0o755)
        return script

    def fake_calls(self):
        try:
            with open(self.fake_out) as fh:
                return fh.read().splitlines()
        except OSError:
            return []

    def fake_stdin(self):
        try:
            with open(self.fake_in) as fh:
                return fh.read()
        except OSError:
            return ''


class DeliverCliTest(BusBase, FakeDeliverMixin):
    def setUp(self):
        super().setUp()
        self.script = self.make_fake(self.tmp.name)
        self.env = dict(os.environ, AGENT_BUS_ROLE='local', HERDR_BIN='/usr/bin/false', AGENT_BUS_NO_MOVE='1',
                        AGENT_BUS_CLIENT_DIR=os.path.join(self.tmp.name, 'client'),
                        AGENT_BUS_SERVER_HOST='nohost.invalid', HERDR_DELIVER_BIN=self.script,
                        AGENT_BUS_INBOX=os.path.join(self.tmp.name, 'inbox.md'))

    def run_cli(self, *a, stdin=None):
        return subprocess.run([sys.executable, str(PATH), *a], input=stdin, capture_output=True, text=True,
                              env=self.env, timeout=30)

    def test_register_deliver_duplicate_and_errors(self):
        S = 'e' * 8 + '-0000-0000-0000-' + '0' * 12
        self.assertEqual(self.run_cli('register', '--session', S, '--pane', 'w4:p1').returncode, 0)
        r = self.run_cli('deliver', S, '--text-file', '-', '--ref', 'r1', stdin='hi')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith('delivered'), r.stdout)
        self.assertEqual(self.fake_calls(), ['w4:p1 -'])
        self.assertEqual(self.fake_stdin(), 'hi')
        r = self.run_cli('deliver', S, '--text-file', '-', '--ref', 'r1', stdin='hi')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith('duplicate of'), r.stdout)
        self.assertEqual(self.fake_calls(), ['w4:p1 -'])
        self.assertNotEqual(self.run_cli('deliver', S).returncode, 0)
        n = self.c.execute('SELECT count(*) FROM deliveries').fetchone()[0]
        r = self.run_cli('deliver', S, '--text', 'x', '--wait', 'bad')
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.c.execute('SELECT count(*) FROM deliveries').fetchone()[0], n)
        r = self.run_cli('deliveries', '--open')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith('id'), r.stdout)
        r = self.run_cli('pull')
        self.assertEqual(r.stdout.strip(), 'nothing to deliver')

    def test_if_live_closed_session_is_not_delivered(self):
        S = 'e' * 8 + '-0000-0000-0000-' + '0' * 12
        self.run_cli('register', '--session', S, '--pane', 'w4:p1')
        with self.c:
            self.c.execute('UPDATE sessions SET ended_at=? WHERE session_id=?', (minutes_ago(60), S))
        r = self.run_cli('deliver', S, '--text', 'x', '--if-live')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith('not delivered:'), r.stdout)
        self.assertEqual(self.fake_calls(), [])
        self.assertFalse(os.path.exists(self.env['AGENT_BUS_INBOX']))

    def test_deliver_to_router_writes_the_inbox(self):
        r = self.run_cli('deliver', 'router', '--text-file', '-', stdin='for the router\n')
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.env['AGENT_BUS_INBOX']) as fh:
            self.assertEqual(fh.read(), 'for the router\n')

    def test_owner_typing_exit_code_queues(self):
        S = 'e' * 8 + '-0000-0000-0000-' + '0' * 12
        self.run_cli('register', '--session', S, '--pane', 'w4:p1')
        self.env['FAKE_RC'] = '3'
        r = self.run_cli('deliver', S, '--text', 'x')
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.stdout.startswith('queued'), r.stdout)
        self.env['FAKE_RC'] = '0'
        r = self.run_cli('pull')
        self.assertIn('delivered', r.stdout)


class DeliverClientRoleTest(FakeDeliverMixin, unittest.TestCase):
    # borrow the fixture of RemoteBusTest without inheriting (and re-running) its tests
    setUp, tearDown, run_cli, server_rows = (RemoteBusTest.setUp, RemoteBusTest.tearDown, RemoteBusTest.run_cli,
                                             RemoteBusTest.server_rows)

    def test_client_delivers_and_the_server_db_has_the_row(self):
        script = self.make_fake(self.tmp.name)
        self.env.update(AGENT_BUS_CLIENT_DIR=os.path.join(self.tmp.name, 'client'), HERDR_DELIVER_BIN=script, HERDR_BIN='/usr/bin/false', AGENT_BUS_NO_MOVE='1',
                        AGENT_BUS_SERVER_HOST='nohost.invalid', AGENT_BUS_INBOX=os.path.join(self.tmp.name, 'inbox.md'))
        r = self.run_cli('register', '--session', SESS, '--pane', 'w4:p1')
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_cli('deliver', SESS, '--text-file', '-', '--ref', 'c1', stdin='from client')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith('delivered'), r.stdout)
        self.assertEqual(self.fake_calls(), ['w4:p1 -'])
        self.assertEqual(self.fake_stdin(), 'from client')
        rows = self.server_rows('SELECT session_id, host, done_at IS NOT NULL, tries FROM deliveries')
        self.assertEqual(rows, [(SESS, 'local', 1, 1)])


class DeliverReviewTest(DeliverBase):
    """Changes after the review: wake result, claimed waits, rc 6/7, done journal, --place, wake text, park, meet."""

    def live_with_wait(self, key='a1b2c3d4e5f6', **cols):
        self.set_session(host='local', pane='w4:p1', **cols)
        return self.add_wait(A, 'polar', key)

    # 1. the row is done only when the wake says "ok: "
    def test_failed_wake_keeps_the_row_queued(self):
        self.set_session(parked_at=minutes_ago(5), host='local')
        self.add_wait(A, 'polar', 'a1b2c3d4e5f6')
        self.wake_res = ['failed: herdr tab create failed']
        out = bus.deliver(self.c, A, 'x', wait='polar:a1b2c3d4e5f6')
        self.assertTrue(out.startswith('queued'), out)
        self.assertIn('met polar:a1b2c3d4e5f6', out)
        self.assertIn('failed: herdr tab create failed', out)
        self.assertIsNone(self.rows()[0]['done_at'])
        self.wake_res = []
        res = bus.pull(self.c)  # nothing woke: the same row, no second wait
        self.assertIn('nothing to wake', res[0])
        self.assertEqual(self.c.execute('SELECT count(*) FROM waits').fetchone()[0], 1)
        self.wake_res = ['ok: woke']
        self.pane_calls.clear()
        res = bus.pull(self.c)
        self.assertTrue(res and 'ok: woke' in res[0], res)
        self.assertEqual(self.c.execute('SELECT count(*) FROM waits').fetchone()[0], 1)  # no second wait
        self.assertIsNotNone(self.rows()[0]['done_at'])

    def test_a_woken_own_wait_closes_the_row_without_typing(self):
        self.set_session(host='local', pane='w4:p1')
        self.rc = 3
        bus.deliver(self.c, A, 'x', wait='polar:a1b2c3d4e5f6')
        did = self.rows()[0]['id']
        self.add_wait(A, 'polar', 'a1b2c3d4e5f6', met=True, delivery=did, woken=True)  # a resume carried its text
        self.rc = 0
        self.pane_calls.clear()
        res = bus.pull(self.c)
        self.assertIn('with its resume text', res[0])
        self.assertEqual(self.pane_calls, [])
        self.assertIsNotNone(self.rows()[0]['done_at'])

    def test_own_wait_is_found_by_delivery_id(self):
        a = self.add_wait(A, 'task', 'k', met=True, delivery=7)
        b = self.add_wait(A, 'task', 'k', met=True, delivery=7)
        self.add_wait(A, 'task', 'k', met=True, delivery=8)
        self.assertEqual(bus.own_wait(self.c, 7)['id'], b)
        self.assertIsNone(bus.own_wait(self.c, 9))

    def test_meet_with_delivery_sets_delivery_id_on_marked_and_inserted_waits(self):
        self.set_session(parked_at=minutes_ago(5))
        w = self.add_wait(A, 'task', 'k')
        bus.meet(self.c, 'task', 'k', 's', A, add=True, delivery=5)
        self.assertEqual(self.c.execute('SELECT delivery_id FROM waits WHERE id=?', (w,)).fetchone()[0], 5)
        bus.meet(self.c, 'task', 'new', 's', A, add=True, delivery=6)
        self.assertEqual(bus.own_wait(self.c, 6)['key'], 'new')

    def test_done_row_wakes_its_own_waits_in_the_same_write(self):
        self.set_session(host='local', pane='w4:p1')
        self.rc = 3
        bus.deliver(self.c, A, 'x')
        did = self.rows()[0]['id']
        wid = self.add_wait(A, 'task', 'k', met=True, delivery=did)
        with self.c:
            self.c.execute('UPDATE waits SET waking_at=? WHERE id=?', (bus.now(), wid))
        self.rc = 0
        bus.pull(self.c)
        w = self.c.execute('SELECT * FROM waits WHERE id=?', (wid,)).fetchone()
        self.assertIsNotNone(w['woken_at'])
        self.assertIsNone(w['waking_at'])

    # 2. live session: type first, then cancel the open waits of the same kind:key
    def test_live_delivery_cancels_the_open_wait_of_the_same_key(self):
        wid = self.live_with_wait()
        other = self.add_wait(A, 'polar', 'ffffffffffff')
        met = self.add_wait(A, 'polar', 'a1b2c3d4e5f6', met=True)
        for rc in (0, 4, 7):
            self.c.execute('UPDATE waits SET cancelled_at=NULL')
            self.c.execute('DELETE FROM deliveries')
            self.c.commit()
            self.rc = rc
            bus.deliver(self.c, A, 'the answer', wait='polar:a1b2c3d4e5f6', ref=f'r{rc}')
            q = lambda i: self.c.execute('SELECT cancelled_at FROM waits WHERE id=?', (i,)).fetchone()[0]
            self.assertIsNotNone(q(wid), rc)
            self.assertIsNone(q(other), rc)  # another key stays open
            self.assertIsNone(q(met), rc)    # a met wait is not touched

    def test_failed_type_leaves_the_open_wait(self):
        for rc in (3, 5, 6):
            self.c.execute('DELETE FROM deliveries')
            self.c.execute('DELETE FROM waits')
            self.c.commit()
            wid = self.live_with_wait()
            self.rc = rc
            out = bus.deliver(self.c, A, 'x', wait='polar:a1b2c3d4e5f6', ref=f'r{rc}')
            self.assertTrue(out.startswith('queued'), (rc, out))
            w = self.c.execute('SELECT * FROM waits WHERE id=?', (wid,)).fetchone()
            self.assertEqual((w['cancelled_at'], w['woken_at']), (None, None), rc)

    def test_rc6_queues_and_rc7_goes_to_router(self):
        self.set_session(host='local', pane='w4:p1')
        self.rc = 6
        out = bus.deliver(self.c, A, 'x')
        self.assertTrue(out.startswith('queued') and 'herdr-deliver did not run' in out, out)
        self.assertIsNone(self.rows()[0]['done_at'])
        self.rc = 7
        bus.pull(self.c)
        r = self.rows()[0]
        self.assertIsNotNone(r['done_at'])
        self.assertIn('timed out', r['outcome'])
        self.assertEqual(len(self.inbox), 1)
        self.assertIn('the text may be there', self.inbox[0])

    def test_run_deliver_maps_oserror_and_timeout(self):
        from unittest import mock
        with mock.patch.object(bus.subprocess, 'run', side_effect=OSError('no such file')):
            self.assertEqual(self.saved['deliver_pane']('w4:p1', 'x'), 6)
            self.assertEqual(self.saved['deliver_tmux']('task-x', 'x'), 6)
        with mock.patch.object(bus.subprocess, 'run', side_effect=subprocess.TimeoutExpired('x', 1)):
            self.assertEqual(self.saved['deliver_pane']('w4:p1', 'x'), 7)
            self.assertEqual(self.saved['deliver_tmux']('task-x', 'x'), 7)
        with mock.patch.object(bus.subprocess, 'run', return_value=subprocess.CompletedProcess([], 5)):
            self.assertEqual(self.saved['deliver_pane']('w4:p1', 'x'), 5)

    # 4. done journal
    def test_failed_final_write_goes_to_the_journal_and_pull_applies_it(self):
        self.set_session(host='local', pane='w4:p1')
        bus.write_retry = lambda c, fn, tries=4: False
        out = bus.deliver(self.c, A, 'once')
        self.assertTrue(out.startswith('delivered'), out)
        self.assertIsNone(self.rows()[0]['done_at'])
        path = os.path.join(os.environ['AGENT_BUS_CLIENT_DIR'], 'deliveries-done.jsonl')
        with open(path) as fh:
            recs = [json.loads(l) for l in fh]
        self.assertEqual([(r['id'], r['outcome'].startswith('delivered')) for r in recs], [(1, True)])
        self.assertIn('at', recs[0])
        bus.write_retry = self.saved['write_retry']
        with self.c:
            self.c.execute('UPDATE deliveries SET lease_at=NULL')  # even with the lease gone it is not typed again
        self.assertEqual(bus.pull(self.c), [])
        self.assertEqual(len(self.pane_calls), 1)
        self.assertIsNotNone(self.rows()[0]['done_at'])
        self.assertFalse(os.path.exists(path))

    def test_failed_write_of_a_queued_row_writes_no_journal(self):
        self.set_session(host='local', pane='w4:p1')
        self.rc = 3
        bus.write_retry = lambda c, fn, tries=4: False
        bus.deliver(self.c, A, 'x')
        self.assertFalse(os.path.exists(os.path.join(os.environ['AGENT_BUS_CLIENT_DIR'], 'deliveries-done.jsonl')))

    # 5. --place
    def test_place_is_used_only_when_the_bus_has_none(self):
        self.set_session(host='local', pane=None)
        out = bus.deliver(self.c, A, 'x', place='w4:p9')
        self.assertTrue(out.startswith('delivered'), out)
        self.assertEqual(self.pane_calls, [('w4:p9', 'x')])
        self.set_session(pane='w4:p1')
        bus.deliver(self.c, A, 'y', place='w4:p9')
        self.assertEqual(self.pane_calls[-1], ('w4:p1', 'y'))

    def test_place_must_fit_the_machine(self):
        self.set_session(host='local', pane=None)
        out = bus.deliver(self.c, A, 'x', place='task-x')
        self.assertIn('no pane', out)
        self.assertEqual(self.pane_calls, [])
        self.set_session(host='server', tmux=None)
        out = bus.deliver(self.c, A, 'y', place='task-wabc')
        self.assertTrue(out.startswith('delivered'), out)
        self.assertEqual(self.tmux_calls, [('task-wabc', 'y')])
        self.assertIn('no tmux', bus.deliver(self.c, A, 'z', place='bad name;rm'))
        self.assertEqual(bus.place_hint('server', 'w4:p1'), '')
        self.assertEqual(bus.place_hint('local', 'w4:p1'), 'w4:p1')
        self.assertEqual(bus.place_hint('local', 'task-x'), '')

    def test_cli_place_flag(self):
        env = dict(os.environ, AGENT_BUS_ROLE='local', HERDR_BIN='/usr/bin/false', AGENT_BUS_NO_MOVE='1',
                   AGENT_BUS_INBOX=os.path.join(self.tmp.name, 'inbox.md'), HERDR_DELIVER_BIN='/usr/bin/false')
        subprocess.run([sys.executable, str(PATH), 'register', '--session', A, '--host', 'server'], env=env, timeout=30)
        p = subprocess.run([sys.executable, str(PATH), 'deliver', A, '--text', 'x', '--place', 'task-wabc'],
                           capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.c.execute('SELECT place FROM deliveries').fetchone()[0], 'task-wabc')

    # 6. wake text, mark_woken, lease
    def test_wake_text_one_wait_and_many(self):
        a = self.add_wait(A, 'polar', 'aaaaaaaaaaaa', met=True)
        b = self.add_wait(A, 'task', 'two', met=True)
        with self.c:
            self.c.execute("UPDATE waits SET met_by=? WHERE id=?", (json.dumps({'summary': 'one'}), a))
            self.c.execute("UPDATE waits SET met_by=? WHERE id=?", (json.dumps({'summary': 'two'}), b))
        rows = self.c.execute('SELECT * FROM waits ORDER BY id').fetchall()
        one, summ = bus.wake_text(self.c, rows[:1])
        self.assertTrue(one.startswith('Resumed by agent-bus: your wait «polar aaaaaaaaaaa'.replace('aaaaaaaaaaa', 'aaaaaaaaaaaa')), one)
        self.assertEqual(summ, 'one')
        many, _ = bus.wake_text(self.c, rows)
        self.assertTrue(many.startswith('Resumed by agent-bus: 2 of your waits were met — «polar aaaaaaaaaaaa» polar aaaaaaaaaaaa: one | '), many)
        self.assertIn('task two: two', many)

    def test_met_waits_and_mark_woken_only_mark_the_given_ids(self):
        self.set_session(parked_at=minutes_ago(5))
        a = self.add_wait(A, 'task', 'one', met=True)
        b = self.add_wait(A, 'task', 'two', met=True)
        rows = self.c.execute('SELECT * FROM waits WHERE id=?', (a,)).fetchall()
        self.assertEqual([w['id'] for w in bus.met_waits(self.c, A)], [a, b])
        bus.mark_woken(self.c, A, rows, {'pane': 'w4:p2'}, {})
        self.assertEqual([w['id'] for w in bus.met_waits(self.c, A)], [b])  # b stays met
        s = self.c.execute('SELECT parked_at, pane FROM sessions WHERE session_id=?', (A,)).fetchone()
        self.assertEqual((s['parked_at'], s['pane']), (None, 'w4:p2'))

    def test_mark_woken_cancels_the_open_waits_of_the_old_park(self):
        self.set_session(parked_at=minutes_ago(5))
        a = self.add_wait(A, 'task', 'one', met=True)
        o = self.add_wait(A, 'person', 'ana')  # open: ends with the resume
        rows = self.c.execute('SELECT * FROM waits WHERE id=?', (a,)).fetchall()
        bus.mark_woken(self.c, A, rows, {'pane': 'w4:p2'}, {})
        self.assertIsNotNone(self.c.execute('SELECT cancelled_at FROM waits WHERE id=?', (o,)).fetchone()[0])
        self.assertIsNone(self.c.execute('SELECT cancelled_at FROM waits WHERE id=?', (a,)).fetchone()[0])

    def test_mark_woken_raises_when_the_write_fails(self):
        bus.write_retry = lambda c, fn, tries=4: False
        with self.assertRaises(bus.BusOffline) as cm:
            bus.mark_woken(self.c, A, [], {'pane': 'x'}, {})
        self.assertTrue(cm.exception.after_start)

    def test_lease_is_kept_only_when_the_session_started(self):
        self.assertEqual(bus.WAKE_LEASE, 900)
        self.set_session(parked_at=minutes_ago(5), host='local')
        wid = self.add_wait(A, 'task', 'k', met=True)
        ws = self.c.execute('SELECT * FROM waits').fetchall()
        lease = lambda: self.c.execute('SELECT waking_at FROM waits WHERE id=?', (wid,)).fetchone()[0]

        def after_start(*a, **k):
            e = bus.BusOffline('write failed')
            e.after_start = True
            raise e
        bus._wake_one = after_start
        with self.assertRaises(bus.BusOffline):
            bus.wake_one(self.c, A, ws)
        self.assertIsNotNone(lease())
        with self.c:
            self.c.execute('UPDATE waits SET waking_at=NULL')

        def plain(*a, **k):
            raise RuntimeError('before the start')
        bus._wake_one = plain
        with self.assertRaises(RuntimeError):
            bus.wake_one(self.c, A, ws)
        self.assertIsNone(lease())
        bus._wake_one = lambda *a, **k: (False, 'no')
        self.assertEqual(bus.wake_one(self.c, A, ws), (False, 'no'))
        self.assertIsNone(lease())

    def test_laptop_wake_reads_the_met_waits_again(self):
        # A wait met while the wake starts goes into the resume text, and mark_woken marks both.
        self.set_session(parked_at=minutes_ago(5), host='server', tmux='task-wa', cwd=self.tmp.name)
        a = self.add_wait(A, 'task', 'one', met=True)
        ws = self.c.execute('SELECT * FROM waits').fetchall()  # the caller's list has only `a`
        b = self.add_wait(A, 'task', 'two', met=True)
        saved_tab = bus.open_cloud_tab
        bus.open_cloud_tab = lambda *a, **k: ('w4:t9', 'w4:p9')
        try:
            ok, msg = bus.wake_remote(self.c, A, self.c.execute('SELECT * FROM sessions WHERE session_id=?', (A,)).fetchone(),
                                      ws, ready_timeout=0, poll=0)
        finally:
            bus.open_cloud_tab = saved_tab
        self.assertTrue(ok, msg)
        self.assertEqual(len(self.tmux_calls), 1)
        self.assertIn('2 of your waits were met', self.tmux_calls[0][1])
        self.assertEqual(bus.met_waits(self.c, A), [])  # both marked woken

    # 8. meet resume parks an ended session even with an open matching wait
    def test_meet_resume_parks_an_ended_session_with_an_open_wait(self):
        self.set_session(ended_at=minutes_ago(10))
        wid = self.add_wait(A, 'task', 'k')
        self.assertEqual(bus.meet(self.c, 'task', 'k', 's', A, add=True, resume=True), 1)
        self.assertTrue(self.c.execute('SELECT parked_at FROM sessions WHERE session_id=?', (A,)).fetchone()[0])
        self.assertIsNotNone(self.c.execute('SELECT met_at FROM waits WHERE id=?', (wid,)).fetchone()[0])

    # 9. the same-person note goes through router_note
    def test_two_sessions_for_one_person_note_is_a_router_row_in_server_role(self):
        bus.wake = self.saved['wake']
        for sid in (A, B):
            self.set_session(sid, parked_at=minutes_ago(5), host='server')
            self.add_wait(sid, 'person', 'ana')
        with self.c:
            self.c.execute("UPDATE waits SET met_at=?, met_by=? WHERE session_id=?",
                           (bus.now(), json.dumps({'summary': 'hola'}), A))
        os.environ['AGENT_BUS_ROLE'] = 'server'
        res = bus.wake(self.c, 2)
        self.assertEqual(res, [])
        self.assertEqual(self.inbox, [])
        r = self.rows()[0]
        self.assertEqual((r['session_id'], r['host']), ('', 'local'))
        self.assertIn('ana', r['text'])


class DeliverRound3Test(DeliverBase):
    def test_park_settle_does_not_hold_back_an_ended_session(self):
        self.set_session(parked_at=bus.now(), ended_at=bus.now(), host='local')
        out = bus.deliver(self.c, A, 'x')
        self.assertNotIn('parked just now', out)
        self.assertTrue(out.startswith('met task:deliver-'), out)
        self.assertEqual(self.wake_calls, [(1, A)])

    def test_pull_laptop_fallback_for_server_rows_is_ten_minutes(self):
        self.set_session(host='server', tmux='task-wx')
        self.rc_tmux = 3
        bus.deliver(self.c, A, 'x')
        self.rc_tmux = 0
        os.environ['AGENT_BUS_ROLE'] = 'client'
        with self.c:
            self.c.execute('UPDATE deliveries SET created_at=?', (minutes_ago(5),))
        self.assertEqual(bus.pull(self.c), [])
        with self.c:
            self.c.execute('UPDATE deliveries SET created_at=?', (minutes_ago(11),))
        self.assertEqual(len(bus.pull(self.c)), 1)
        self.assertIsNotNone(self.rows()[0]['done_at'])

    def test_wake_waits_for_the_settle_time_unless_the_session_ended(self):
        bus.wake = self.saved['wake']
        woken = []
        bus._wake_one = lambda c, sid, s, ws, *a, **k: woken.append(sid) or (True, 'x')
        old = os.environ.get('AGENT_BUS_WAKE_SETTLE')
        os.environ['AGENT_BUS_WAKE_SETTLE'] = '30'
        try:
            self.set_session(A, parked_at=minutes_ago(0), host='local')
            self.add_wait(A, 'task', 'k', met=True)
            self.assertEqual(bus.wake(self.c), [])
            self.set_session(B, parked_at=minutes_ago(0), ended_at=bus.now(), host='local')
            self.add_wait(B, 'task', 'k', met=True)
            self.assertEqual(bus.wake(self.c), ['ok: x'])
            self.assertEqual(woken, [B])
        finally:
            if old is None:
                os.environ.pop('AGENT_BUS_WAKE_SETTLE', None)
            else:
                os.environ['AGENT_BUS_WAKE_SETTLE'] = old

    def test_wait_summary_is_whole_for_a_message_and_marked_when_cut(self):
        for kind, did, whole in (('polar', None, True), ('task', None, True), ('thread', 7, True),
                                 ('thread', None, False), ('person', None, False)):
            w = {'id': 5, 'kind': kind, 'delivery_id': did, 'met_by': json.dumps({'summary': 'x' * 2000})}
            self.assertEqual(bus.wait_summary(w), 'x' * 2000 if whole else 'x' * 300 +
                             ' [cut at 300 of 2,000 characters. Full text: agent-bus full-text wait 5]', kind)
        w = {'id': 5, 'kind': 'polar', 'met_by': json.dumps({'summary': 'x' * (bus.WAIT_TEXT_MAX + 1)})}
        self.assertTrue(bus.wait_summary(w).endswith('Full text: agent-bus full-text wait 5]'))

    ANSWER = ('palabra ' * 800)[:5996] + ' FIN'  # 6,000 characters

    def answer_wait(self, sid=A):
        """A parked session, and its 6,000-character Polar answer through the real deliver path."""
        self.set_session(sid, parked_at=minutes_ago(5), host=bus.SERVER_LABEL, tmux='task-wa', cwd=self.tmp.name)
        self.add_wait(sid, 'polar', '0123456789ab')
        bus.deliver(self.c, sid, self.ANSWER, wait='polar:0123456789ab')
        return self.c.execute('SELECT * FROM waits WHERE key=?', ('0123456789ab',)).fetchone()

    def test_a_long_answer_to_a_parked_session_is_typed_whole(self):
        w = self.answer_wait()
        self.assertEqual(json.loads(w['met_by'])['summary'], self.ANSWER)
        saved = (bus.open_cloud_tab, bus.time.sleep, bus.ssh, bus.mark_woken)
        bus.open_cloud_tab = lambda *a, **k: ('w4:t9', 'w4:p9')
        bus.time.sleep = lambda n: None
        bus.mark_woken = lambda *a, **k: None
        bus.ssh = lambda cmd, timeout=40: (0, '')
        rcs = [3, 0]
        bus.deliver_tmux = lambda name, text, stash=False: self.tmux_calls.append(text) or rcs.pop(0)
        try:
            s = self.c.execute('SELECT * FROM sessions WHERE session_id=?', (A,)).fetchone()
            first = bus.wake_remote(self.c, A, s, [w], ready_timeout=0, poll=0)
            second = bus.wake_remote(self.c, A, s, [w], ready_timeout=0, poll=0)
        finally:
            bus.open_cloud_tab, bus.time.sleep, bus.ssh, bus.mark_woken = saved
        self.assertFalse(first[0], first)  # not delivered: the next wake types the same text
        self.assertTrue(second[0], second)
        self.assertIn(self.ANSWER, self.tmux_calls[0])
        self.assertEqual(self.tmux_calls[0], self.tmux_calls[1])

    def test_a_long_answer_with_a_cap_is_cut_with_the_command_that_prints_it(self):
        w = self.answer_wait()
        for cap in (3000, 2500):
            bus.ITEM_BACK_LINES[A] = 'back ' * 100
            text, _, rows = bus.fitted_wake_text(self.c, [w], cap)
            out = bus.with_date_tail(self.c, A, text, cap)
            self.assertLessEqual(len(out), cap)
            self.assertRegex(out, r'\[cut at [\d,]+ of 6,000 characters\. Full text: agent-bus full-text wait %d\]' % w['id'])
            self.assertNotIn('for the full handoff', out)  # wake_prompt did not cut again
        self.assertIn(self.ANSWER, bus.fitted_wake_text(self.c, [w], 3000, whole=True)[0])
        self.assertEqual(self.full_text('wait', w['id']), self.ANSWER)
        self.assertEqual(self.full_text('delivery', w['delivery_id']), self.ANSWER)

    def cli_out(self, *argv):
        out = io.StringIO()
        with mock.patch('sys.stdout', out):
            bus.cli(list(argv))
        return out.getvalue().rstrip('\n')

    def full_text(self, what, n):
        return self.cli_out('full-text', what, str(n))

    def test_resume_keeps_the_whole_text(self):
        self.set_session(parked_at=minutes_ago(5))
        self.cli_out('resume', A, '--text', self.ANSWER)
        self.assertEqual([x[1] for x in self.wake_calls], [A])
        w = self.c.execute("SELECT * FROM waits WHERE key LIKE 'resume-%'").fetchone()
        self.assertEqual(bus.wait_summary(w), self.ANSWER)

    def test_the_router_note_of_a_cancelled_wait_is_one_line(self):
        self.add_wait(A, 'task', 'one')
        bus.meet(self.c, 'task', 'one', 'first\nsecond\n' + 'x' * 900)
        s = self.c.execute('SELECT * FROM sessions WHERE session_id=?', (A,)).fetchone()
        with mock.patch.object(bus, 'router_note', lambda c, line: self.inbox.append(line)):
            bus.resume_stop(self.c, A, s, 'resume-skipped', 'test')
        self.assertEqual(len(self.inbox), 1)
        self.assertNotIn('\n', self.inbox[0])
        self.assertIn('first second x', self.inbox[0])
        self.assertIn('Full text: agent-bus full-text wait', self.inbox[0])

    def wake_remote_run(self, rcs, existed=False, cwd=None, folder=''):
        """`folder`: the answer of the start-folder step on the server («here», «made» or '')."""
        self.set_session(parked_at=minutes_ago(5), host='server', tmux='task-wa', cwd=cwd or self.tmp.name)
        self.add_wait(A, 'task', 'one', met=True)
        ws = self.c.execute('SELECT * FROM waits').fetchall()
        rcs = list(rcs)
        sleeps, marked = [], []
        bus.deliver_tmux = lambda name, text, stash=False: self.tmux_calls.append((name, text)) or rcs.pop(0)
        saved = (bus.open_cloud_tab, bus.mark_woken, bus.time.sleep, bus.ssh)
        self.tabs = []
        bus.open_cloud_tab = lambda *a, **k: self.tabs.append(a) or ('w4:t9', 'w4:p9')
        bus.mark_woken = lambda c, sid, rows, sets, ev, t0=None: marked.append([r['id'] for r in rows])
        bus.time.sleep = lambda n: sleeps.append(n)
        bus.ssh = lambda cmd, timeout=40: self.ssh_calls.append(cmd) or (
            (0 if existed else 1, '') if 'has-session' in cmd else (0, folder + '\n') if 'mkdir -p' in cmd else (0, ''))
        try:
            s = self.c.execute('SELECT * FROM sessions WHERE session_id=?', (A,)).fetchone()
            res = bus.wake_remote(self.c, A, s, ws, ready_timeout=0, poll=2)
        finally:
            bus.open_cloud_tab, bus.mark_woken, bus.time.sleep, bus.ssh = saved
        return res, sleeps, marked

    def test_wake_remote_retries_a_busy_box_then_marks_the_wait_woken(self):
        (ok, msg), sleeps, marked = self.wake_remote_run([5, 6, 0])
        self.assertTrue(ok, msg)
        self.assertEqual(len(self.tmux_calls), 3)
        self.assertEqual(sleeps.count(30), 2)
        self.assertEqual(len(marked[0]), 1)

    def test_wake_remote_that_never_typed_records_nothing(self):
        (ok, msg), sleeps, marked = self.wake_remote_run([5, 5, 5])
        self.assertFalse(ok, msg)  # the lease goes back; the session still counts as parked
        self.assertEqual(len(self.tmux_calls), 3)  # one try and two retries at most
        self.assertEqual(marked, [])
        self.assertEqual(self.tabs, [])  # no ☁️ tab before the text is in

    def test_wake_remote_into_an_existing_tmux_tries_once(self):
        (ok, msg), sleeps, marked = self.wake_remote_run([5], existed=True)
        self.assertFalse(ok, msg)
        self.assertEqual(len(self.tmux_calls), 1)
        self.assertEqual(sleeps.count(30), 0)

    def test_wake_remote_types_into_an_existing_tmux(self):
        (ok, msg), sleeps, marked = self.wake_remote_run([0], existed=True)
        self.assertTrue(ok, msg)
        self.assertEqual(len(self.tmux_calls), 1)
        self.assertEqual(len(marked[0]), 1)

    def test_wake_remote_rc7_counts_as_typed(self):
        (ok, msg), sleeps, marked = self.wake_remote_run([7])
        self.assertEqual(len(self.tmux_calls), 1)
        self.assertEqual(len(marked[0]), 1)

    def test_wake_remote_into_a_removed_worktree_remakes_it_and_says_so(self):
        """11-25: a cleanup removed the worktree; tmux started in ~ and Claude asked the trust question there."""
        saved_home = os.environ['HOME']
        os.environ['HOME'] = os.path.realpath(self.tmp.name)
        self.addCleanup(os.environ.__setitem__, 'HOME', saved_home)
        for folder, note in (('empty', True), ('here', False), ('worktree claude/fix-x', True)):
            self.c.execute('DELETE FROM waits')
            self.tmux_calls.clear()
            self.ssh_calls.clear()
            gone = os.path.join(os.environ['HOME'], 'work', 'repo-a-wt', 'fix x')
            (ok, msg), sleeps, marked = self.wake_remote_run([0], cwd=gone, folder=folder)
            self.assertTrue(ok, msg)
            new = [c for c in self.ssh_calls if 'new-session' in c]
            self.assertIn(f"-c {shlex.quote(gone)} ", new[0])
            text = self.tmux_calls[0][1]
            self.assertEqual(text.startswith(f'Nota del bus: tu carpeta {gone} ya no existía'), note, text[:120])
            self.assertIn('Resumed by agent-bus', text)

    def test_wake_remote_from_home_starts_in_work_with_no_folder_step(self):
        (ok, msg), sleeps, marked = self.wake_remote_run([0], cwd=os.path.expanduser('~'))
        self.assertTrue(ok, msg)
        self.assertEqual([c for c in self.ssh_calls if 'mkdir -p' in c or ' trust ' in c], [])
        self.assertIn('-c "$HOME/work" ', [c for c in self.ssh_calls if 'new-session' in c][0])
        self.assertNotIn('Nota del bus', self.tmux_calls[0][1])

    def test_laptop_wake_types_into_a_session_that_runs_already(self):
        self.set_session(parked_at=minutes_ago(5), host='local')
        self.add_wait(A, 'task', 'k', met=True)
        ws = self.c.execute('SELECT * FROM waits').fetchall()
        saved = bus.live_agent_panes
        bus.live_agent_panes = lambda: {A: 'w4:p5'}
        try:
            s = self.c.execute('SELECT * FROM sessions WHERE session_id=?', (A,)).fetchone()
            ok, msg = self.saved['_wake_one'](self.c, A, s, ws)
            self.assertTrue(ok, msg)
            self.assertEqual(len(self.pane_calls), 1)
            self.assertEqual(self.pane_calls[0][0], 'w4:p5')
            self.assertIn('your wait', self.pane_calls[0][1])
            row = self.c.execute('SELECT parked_at, pane FROM sessions WHERE session_id=?', (A,)).fetchone()
            self.assertEqual((row['parked_at'], row['pane']), (None, 'w4:p5'))
            self.assertEqual(bus.met_waits(self.c, A), [])
            self.set_session(parked_at=minutes_ago(5))
            self.add_wait(A, 'task', 'k2', met=True)
            self.rc = 3  # the box is not free: not ok, still parked
            ok, msg = self.saved['_wake_one'](self.c, A, s, self.c.execute('SELECT * FROM waits WHERE key="k2"').fetchall())
            self.assertFalse(ok)
            self.assertTrue(self.c.execute('SELECT parked_at FROM sessions WHERE session_id=?', (A,)).fetchone()[0])
        finally:
            bus.live_agent_panes = saved


class DeliverRound4Test(DeliverBase):
    """The final review: own waits that were cancelled or belong to another session, the resume text, t0, the cap."""

    def test_a_cancelled_own_wait_sends_the_row_to_the_router(self):
        self.set_session(parked_at=minutes_ago(5), host='local')
        self.wake_res = []  # nothing woke: the row stays queued
        did = self.outcome_id(bus.deliver(self.c, A, 'x', wait='polar:abcdef012345'))
        self.assertIsNotNone(did)
        with self.c:  # the owner runs agent-bus unpark
            self.c.execute('UPDATE waits SET cancelled_at=? WHERE delivery_id=?', (bus.now(), did))
        bus.pull(self.c)
        self.assertEqual(len(self.inbox), 1)
        self.assertIn('cancelled', self.row(did)['outcome'])
        self.assertIsNotNone(self.row(did)['done_at'])
        self.assertEqual(len(self.wake_calls), 1)  # no second resume for it

    def test_an_own_wait_of_another_session_is_met_again_on_this_one(self):
        self.set_session(parked_at=minutes_ago(5), host='local')
        self.wake_res = []
        did = self.outcome_id(bus.deliver(self.c, A, 'x', wait='polar:abcdef012345'))
        with self.c:  # met on the old id before a handoff
            self.c.execute("UPDATE waits SET session_id='old' WHERE delivery_id=?", (did,))
        self.wake_res = ['ok: woke']
        bus.pull(self.c)
        self.assertIsNotNone(self.row(did)['done_at'])
        mine = self.c.execute('SELECT * FROM waits WHERE delivery_id=? AND session_id=?', (did, A)).fetchall()
        self.assertEqual(len(mine), 1)
        self.assertIsNotNone(mine[0]['woken_at'])

    def test_resume_text_names_the_waits_that_end(self):
        a = self.add_wait(A, 'polar', 'x', met=True)
        self.add_wait(A, 'prod', 'repo#12')
        text, _ = bus.wake_text(self.c, self.c.execute('SELECT * FROM waits WHERE id=?', (a,)).fetchall())
        self.assertIn('prod:repo#12', text)
        self.assertIn('declare again', text)
        with self.c:
            self.c.execute("UPDATE waits SET cancelled_at=? WHERE kind='prod'", (bus.now(),))
        text, _ = bus.wake_text(self.c, self.c.execute('SELECT * FROM waits WHERE id=?', (a,)).fetchall())
        self.assertNotIn('declare again', text)

    def test_mark_woken_keeps_a_park_made_after_the_wake_started(self):
        a = self.add_wait(A, 'task', 'one', met=True)
        old = self.add_wait(A, 'person', 'ana')
        with self.c:
            self.c.execute('UPDATE waits SET created_at=? WHERE id IN (?,?)', (minutes_ago(10), a, old))
        t0 = minutes_ago(1)
        new = self.add_wait(A, 'time', 'later')  # the session parked again while the resume ran
        self.set_session(parked_at=bus.now())
        bus.mark_woken(self.c, A, self.c.execute('SELECT * FROM waits WHERE id=?', (a,)).fetchall(), {'pane': 'w4:p2'},
                       {}, t0)
        cancelled = lambda i: self.c.execute('SELECT cancelled_at FROM waits WHERE id=?', (i,)).fetchone()[0]
        self.assertIsNotNone(cancelled(old))
        self.assertIsNone(cancelled(new))
        row = self.c.execute('SELECT parked_at, pane FROM sessions WHERE session_id=?', (A,)).fetchone()
        self.assertIsNotNone(row['parked_at'])
        self.assertEqual(row['pane'], 'w4:p2')

    def test_fitted_wake_text_leaves_out_waits_that_do_not_fit(self):
        ids = [self.add_wait(A, 'polar', k, met=True) for k in ('x', 'y')]
        with self.c:
            self.c.execute('UPDATE waits SET met_by=?', (json.dumps({'summary': 's' * 1500}),))
        rows = self.c.execute('SELECT * FROM waits ORDER BY id').fetchall()
        text, _, used = bus.fitted_wake_text(self.c, rows, 3000)
        self.assertEqual([r['id'] for r in used], ids[:1])
        self.assertLessEqual(len(text), 3000)
        _, _, used = bus.fitted_wake_text(self.c, rows, 10000)
        self.assertEqual([r['id'] for r in used], ids)


class RemoteLinkTest(FakeDeliverMixin, unittest.TestCase):
    setUp, tearDown, run_cli, server_rows = (RemoteBusTest.setUp, RemoteBusTest.tearDown, RemoteBusTest.run_cli,
                                             RemoteBusTest.server_rows)

    def connect(self):
        os.environ.update(AGENT_BUS_ROLE='client', AGENT_BUS_CLIENT_DIR=self.tmp.name, AGENT_BUS_REMOTE_CMD=self.good)
        bus._REMOTE = None
        c = bus.connect()
        self.assertIsInstance(c, bus.RemoteConnection)
        return c

    def test_a_closed_link_is_opened_again_between_transactions(self):
        c = self.connect()
        self.assertEqual(c.execute('SELECT 1').fetchone()[0], 1)
        old = c.p
        c._kill()
        self.assertTrue(c.closed)
        self.assertEqual(c.execute('SELECT 1').fetchone()[0], 1)  # same object, new link
        self.assertIsNot(c.p, old)
        self.assertFalse(c.closed)

    def test_a_request_outside_a_transaction_is_sent_again_when_the_link_breaks_during_it(self):
        c = self.connect()
        c.p.stdin.close()  # the next write fails inside _send, the link is not marked closed yet
        self.assertFalse(c.closed)
        self.assertEqual(c.execute('SELECT 2').fetchone()[0], 2)

    def test_inside_a_transaction_a_lost_link_fails(self):
        c = self.connect()
        c.execute("INSERT INTO events VALUES('t','s','x','{}')")
        self.assertTrue(c._txn)
        c._kill()
        with self.assertRaises(bus.BusOffline):
            c.execute('SELECT 1')
        c.rollback()  # sends nothing on a closed link
        self.assertFalse(c._txn)
        self.assertEqual(c.execute('SELECT count(*) FROM events WHERE type=?', ('x',)).fetchone()[0], 0)

    def test_a_failed_first_write_still_sends_the_rollback(self):
        c = self.connect()
        c.execute("INSERT INTO deliveries(session_id, ref) VALUES('s', 'r')")
        c.commit()
        with self.assertRaises(Exception):
            c.execute("INSERT INTO deliveries(session_id, ref) VALUES('s', 'r')")  # sqlite3 sent BEGIN first
        self.assertTrue(c._txn)
        c.rollback()
        self.assertFalse(c._txn)
        c.execute("INSERT INTO deliveries(session_id, ref) VALUES('s', 'r2')")
        c.commit()
        self.assertEqual(c.execute("SELECT count(*) FROM deliveries WHERE session_id='s'").fetchone()[0], 2)

    def test_commit_without_a_write_sends_nothing(self):
        c = self.connect()
        c.execute('SELECT 1')
        self.assertFalse(c._txn)
        c._kill()
        c.commit()  # a no-op: no link needed
        c.execute("INSERT INTO events VALUES('t','s','y','{}')")
        c.commit()
        self.assertFalse(c._txn)
        self.assertEqual(self.server_rows("SELECT count(*) FROM events WHERE type='y'"), [(1,)])


# ---- slice 3b: router host, sessions --json, resume budget ---------------------------------------------------------
class RouterHostTest(DeliverBase):
    def setUp(self):
        super().setUp()
        self.saved_rh = (os.environ.get('AGENT_BUS_ROUTER_HOST'), os.environ.get('AGENT_BUS_RESUME_BUDGET'),
                         bus.ROUTER_HOST_FILE, bus.wake_one)

    def tearDown(self):
        rh, budget, bus.ROUTER_HOST_FILE, bus.wake_one = self.saved_rh
        for k, v in (('AGENT_BUS_ROUTER_HOST', rh), ('AGENT_BUS_RESUME_BUDGET', budget)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        super().tearDown()

    def host_file(self, text):
        p = os.path.join(self.tmp.name, 'router-host')
        if text is not None:
            Path(p).write_text(text)
        bus.ROUTER_HOST_FILE = p
        os.environ.pop('AGENT_BUS_ROUTER_HOST', None)

    def test_router_host_from_env(self):
        os.environ['AGENT_BUS_ROUTER_HOST'] = 'server'
        self.assertEqual(bus.router_host(), 'server')
        os.environ['AGENT_BUS_ROUTER_HOST'] = 'bogus'
        self.assertEqual(bus.router_host(), 'local')

    def test_router_host_from_file(self):
        self.host_file('server\n')
        self.assertEqual(bus.router_host(), 'server')
        self.host_file('nonsense')
        self.assertEqual(bus.router_host(), 'local')

    def test_router_host_without_env_or_file_is_local(self):
        self.host_file(None)
        self.assertEqual(bus.router_host(), 'local')

    def test_env_wins_over_file(self):
        self.host_file('server')
        os.environ['AGENT_BUS_ROUTER_HOST'] = 'local'
        self.assertEqual(bus.router_host(), 'local')

    def test_router_host_cli(self):
        os.environ['AGENT_BUS_ROUTER_HOST'] = 'server'
        self.assertEqual(self.cli('router-host').strip(), 'server')

    def test_router_row_moves_with_the_router(self):
        os.environ['AGENT_BUS_ROUTER_HOST'] = 'local'
        os.environ['AGENT_BUS_ROLE'] = 'server'
        out = bus.deliver(self.c, '', 'note')
        self.assertIn('queued for local', out)
        self.assertEqual(self.inbox, [])
        os.environ['AGENT_BUS_ROUTER_HOST'] = 'server'  # the cutover
        res = bus.pull(self.c)
        self.assertEqual(len(res), 1, res)
        self.assertEqual(self.inbox, ['note'])
        self.assertIsNotNone(self.rows()[0]['done_at'])

    def test_machine_without_the_router_does_not_pull_its_row(self):
        os.environ['AGENT_BUS_ROUTER_HOST'] = 'local'
        os.environ['AGENT_BUS_ROLE'] = 'server'
        bus.deliver(self.c, '', 'note')
        os.environ['AGENT_BUS_ROUTER_HOST'] = 'server'
        os.environ['AGENT_BUS_ROLE'] = 'client'  # the laptop: the router is not here
        self.assertEqual(bus.pull(self.c), [])
        self.assertEqual(self.inbox, [])
        self.assertIsNone(self.rows()[0]['done_at'])

    def test_sessions_json(self):
        self.set_session(A, host=None, pane='w1:p1', tmux='t', cwd='/x')
        self.set_session(B, host='server', parked_at=minutes_ago(5))
        c3 = 'c' * 8 + '-0000-0000-0000-' + '0' * 12
        d4 = 'd' * 8 + '-0000-0000-0000-' + '0' * 12
        with self.c:
            bus.touch(self.c, c3)
            bus.touch(self.c, d4)
        self.set_session(c3, ended_at=bus.now())
        self.set_session(d4, last_seen=bus.ago(10))
        rows = {r['session_id']: r for r in map(json.loads, self.cli('sessions', '--json').splitlines())}
        self.assertEqual(set(rows), {A, B, c3})  # d4 is older than the default 3 days
        self.assertEqual((rows[A]['state'], rows[A]['host']), ('live', 'local'))
        self.assertEqual((rows[A]['pane'], rows[A]['tmux'], rows[A]['cwd']), ('w1:p1', 't', '/x'))
        self.assertEqual((rows[B]['state'], rows[B]['host']), ('parked', 'server'))
        self.assertEqual(rows[c3]['state'], 'closed')
        for k in ('title', 'repo', 'branch', 'last_seen', 'handoff_from', 'parked_at', 'ended_at'):
            self.assertIn(k, rows[A])
        rows = {json.loads(l)['session_id'] for l in self.cli('sessions', '--json', '--days', '30').splitlines()}
        self.assertIn(d4, rows)
        self.set_session(d4, last_seen=minutes_ago(2 * 24 * 60))
        rows = {json.loads(l)['session_id'] for l in self.cli('sessions', '--json', '--days', '1').splitlines()}
        self.assertNotIn(d4, rows)

    # -- resume budget
    def parked_wait(self, sid=A):
        self.set_session(sid, parked_at=minutes_ago(5), host='local')
        return self.add_wait(sid, 'task', 't-' + sid[:1], met=True)

    def wake_event(self, at, live=None):
        data = {} if live is None else {'live': live}
        with self.c:
            self.c.execute('INSERT INTO events VALUES(?,?,?,?)', (at, B, 'wake', json.dumps(data)))

    def run_wake(self):
        calls = []
        bus.wake_one = lambda c, sid, ws, **k: calls.append(sid) or (True, 'woke')
        return self.saved['wake'](self.c, 2), calls

    def test_budget_reached_gives_a_later_line(self):
        os.environ['AGENT_BUS_RESUME_BUDGET'] = '2'
        self.parked_wait()
        self.wake_event(minutes_ago(2))
        self.wake_event(minutes_ago(8))
        res, calls = self.run_wake()
        self.assertEqual(calls, [])
        self.assertEqual(len(res), 1, res)
        self.assertTrue(res[0].startswith('later:'), res)
        self.assertIn('the resume budget is full (2 resumes for all sessions in 10 min)', res[0])
        self.assertIsNone(self.c.execute('SELECT woken_at FROM waits').fetchone()[0])

    def test_default_budget_is_8(self):
        os.environ.pop('AGENT_BUS_RESUME_BUDGET', None)
        self.assertEqual(bus.resume_budget(), 8)
        os.environ['AGENT_BUS_RESUME_BUDGET'] = 'x'
        self.assertEqual(bus.resume_budget(), 8)

    def test_eight_recent_resumes_fill_the_default_budget(self):
        os.environ.pop('AGENT_BUS_RESUME_BUDGET', None)
        self.parked_wait()
        for i in range(7):
            self.wake_event(minutes_ago(1))
        res, calls = self.run_wake()
        self.assertEqual(calls, [A])  # 7 of 8 used: one more wake fits
        self.wake_event(minutes_ago(1))
        res, calls = self.run_wake()
        self.assertEqual(calls, [])
        self.assertIn('the resume budget is full (8 resumes', res[0])

    def test_polar_answer_wakes_before_older_task_wake(self):
        self.parked_wait(A)  # older met wait, no owner answer
        self.set_session(B, parked_at=minutes_ago(5), host='local')
        self.add_wait(B, 'polar', 'card-b', met=True)
        res, calls = self.run_wake()
        self.assertEqual(calls, [B, A])

    def test_live_wake_events_do_not_count(self):
        os.environ['AGENT_BUS_RESUME_BUDGET'] = '2'
        self.parked_wait()
        self.wake_event(minutes_ago(2), live=True)
        self.wake_event(minutes_ago(3), live=True)
        res, calls = self.run_wake()
        self.assertEqual((calls, res), ([A], ['ok: woke']))

    def test_old_wake_events_do_not_count(self):
        os.environ['AGENT_BUS_RESUME_BUDGET'] = '2'
        self.parked_wait()
        self.wake_event(minutes_ago(11))
        self.wake_event(minutes_ago(30))
        res, calls = self.run_wake()
        self.assertEqual((calls, res), ([A], ['ok: woke']))

    def test_one_below_the_budget_wakes(self):
        os.environ['AGENT_BUS_RESUME_BUDGET'] = '2'
        self.parked_wait()
        self.wake_event(minutes_ago(1))
        self.wake_event(minutes_ago(2), live=True)
        self.assertEqual(bus.recent_resumes(self.c), 1)
        res, calls = self.run_wake()
        self.assertEqual(calls, [A])

    def test_budget_zero_is_no_limit(self):
        os.environ['AGENT_BUS_RESUME_BUDGET'] = '0'
        self.parked_wait()
        for i in range(6):
            self.wake_event(minutes_ago(1))
        res, calls = self.run_wake()
        self.assertEqual(calls, [A])

    def test_ignore_budget_wakes_over_the_budget(self):
        os.environ['AGENT_BUS_RESUME_BUDGET'] = '1'
        self.parked_wait()
        self.wake_event(minutes_ago(2))
        calls = []
        bus.wake_one = lambda c, sid, ws, **k: calls.append(sid) or (True, 'x')
        res = self.saved['wake'](self.c, 1, A, ignore_budget=True)
        self.assertEqual((calls, res), ([A], ['ok: x']))
        calls.clear()
        res = self.saved['wake'](self.c, 1, A)
        self.assertEqual(calls, [])
        self.assertTrue(res[0].startswith('later:'), res)

    def test_wake_session_cli_passes_ignore_budget(self):
        # Code path: cli() `wake --session` calls wake(..., ignore_budget=bool(wsid)); the CLI run itself is not done.
        self.assertIn('ignore_budget=bool(wsid)', Path(PATH).read_text())

    # -- slack_wait_took
    REF = 'slack:C123:1700000000.000100'

    def met_by(self, wid, ts='1700000000.000100'):
        with self.c:
            self.c.execute('UPDATE waits SET met_by=? WHERE id=?',
                           (json.dumps({'ts': ts, 'channel': 'C123', 'sender': 'U1', 'summary': 's'}), wid))

    def test_handoff_chain_wait_took_the_message(self):
        self.set_session(B, host='local', pane='w4:p1', handoff_from=A)
        self.set_session(A, ended_at=bus.now())
        wid = self.add_wait(A, 'thread', 'C123:1700000000.000001', met=True, woken=True)
        self.met_by(wid)
        self.assertEqual(bus.handoff_chain(self.c, B), [B, A])
        out = bus.deliver(self.c, B, 'hi', ref=self.REF)
        self.assertTrue(out.startswith('not typed: wait'), out)
        self.assertEqual(self.pane_calls, [])

    def test_deferred_person_wait_on_parked_session_does_not_skip(self):
        self.set_session(A, host='local', pane='w4:p1', parked_at=minutes_ago(60))
        wid = self.add_wait(A, 'person', 'Alex', met=True)
        self.met_by(wid)
        with self.c:
            self.c.execute('UPDATE waits SET deferred_at=? WHERE id=?', (bus.now(), wid))
        out = bus.deliver(self.c, A, 'hi', ref=self.REF)
        self.assertFalse(out.startswith('not typed'), out)
        self.assertEqual(self.wake_calls, [(1, A)])

    def test_met_not_woken_wait_on_live_session_does_not_skip(self):
        self.set_session(A, host='local', pane='w4:p1')
        wid = self.add_wait(A, 'thread', 'C123:1700000000.000001', met=True)
        self.met_by(wid)
        out = bus.deliver(self.c, A, 'hi', ref=self.REF)
        self.assertTrue(out.startswith('delivered'), out)
        self.assertEqual(self.pane_calls, [('w4:p1', 'hi')])


# ---- slice 5: stage, move_staged, server wake of staged laptop sessions -------------------------------------------
import types
from unittest import mock


class StageBase(BusBase):
    """A real bare origin + clean clone, a fake HOME with a transcript, and stubbed ssh / copy / live sessions."""

    def setUp(self):
        super().setUp()
        self.root = self.tmp.name
        g = lambda *a, cwd=None: subprocess.run(['git', *a], cwd=cwd, check=True, capture_output=True)
        self.origin = os.path.join(self.root, 'gh', 'your-org', 'demo.git')
        os.makedirs(os.path.dirname(self.origin))
        g('init', '-q', '--bare', self.origin)
        self.repo = os.path.join(self.root, 'demo')
        g('clone', '-q', self.origin, self.repo)
        for k, v in (('user.email', 't@t'), ('user.name', 't')):
            g('config', k, v, cwd=self.repo)
        Path(self.repo, 'a.txt').write_text('a')
        g('add', '.', cwd=self.repo); g('commit', '-qm', 'a', cwd=self.repo); g('push', '-q', 'origin', 'HEAD:main', cwd=self.repo)
        g('branch', '-q', '--set-upstream-to=origin/main', cwd=self.repo)
        g('config', 'remote.origin.pushurl', self.origin, cwd=self.repo)  # only a GitHub origin moves; a push stays local
        g('remote', 'set-url', 'origin', 'https://github.com/your-org/demo.git', cwd=self.repo)
        self.g = g
        self.home = os.path.join(self.root, 'home')
        os.makedirs(os.path.join(self.home, '.claude', 'projects', 'p'))
        self.transcript = os.path.join(self.home, '.claude', 'projects', 'p', f'{A}.jsonl')
        Path(self.transcript).write_text('{"type":"user"}\n')
        self.ssh_calls, self.ssh_rc = [], (0, 'READY\n')
        self.copy_ok = True
        self.live = [set()]
        self.sleeps = []
        saved = (bus.ssh, bus.copy_transcript, bus.live_agent_sessions, bus.time.sleep, os.environ.get('HOME'),
                 os.environ.get('AGENT_BUS_ROLE'))

        def restore():
            bus.ssh, bus.copy_transcript, bus.live_agent_sessions, bus.time.sleep = saved[:4]
            for k, v in (('HOME', saved[4]), ('AGENT_BUS_ROLE', saved[5])):
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.addCleanup(restore)
        bus.ssh = lambda cmd, timeout=40: self.ssh_calls.append(cmd) or self.ssh_rc
        bus.copy_transcript = lambda sid: self.copy_ok
        self.addCleanup(setattr, bus, 'stage_transcript', bus.stage_transcript)
        bus.stage_transcript = lambda sid, f, sub=True: os.path.getsize(f) if self.copy_ok else None
        self.bundle_ok, self.bundles = True, []
        self.addCleanup(setattr, bus, 'copy_bundle', bus.copy_bundle)
        bus.copy_bundle = lambda path: self.bundles.append(path) or self.bundle_ok
        bus.live_agent_sessions = lambda: self.live.pop(0) if len(self.live) > 1 else self.live[0]
        bus.time.sleep = lambda s: self.sleeps.append(s)
        os.environ['HOME'] = self.home
        with self.c:
            self.c.execute("UPDATE sessions SET cwd=?, host='local', last_seen='2026-01-01T00:00:00Z' WHERE session_id=?",
                           (self.repo, A))

    def srow(self, sid=A):
        return self.c.execute("SELECT * FROM sessions WHERE session_id=?", (sid,)).fetchone()

    def stage(self, sid=A):
        return json.loads(self.srow(sid)['stage'])

    def events(self, typ, sid=A):
        return self.c.execute("SELECT * FROM events WHERE session_id=? AND type=?", (sid, typ)).fetchall()


class StageSessionTest(StageBase):
    def test_ok(self):
        before = self.srow()['last_seen']
        ok, cwd = bus.stage_session(self.c, A)
        self.assertTrue(ok, cwd)
        st = self.stage()
        self.assertTrue(st['ok'])
        self.assertEqual(st['cwd'], cwd)
        self.assertEqual(st['path'], self.transcript)
        self.assertEqual(st['size'], os.path.getsize(self.transcript))
        self.assertGreaterEqual(st['seen'], before)
        self.assertEqual(len(st['repos']), 1)
        r = st['repos'][0]
        self.assertEqual(set(r), set(bus.PLAN_KEYS))
        self.assertEqual(r['slug'], 'your-org/demo')
        self.assertEqual(len(self.events('stage')), 1)

    def test_dirty_repo_gets_a_snapshot(self):
        Path(self.repo, 'b.txt').write_text('b')
        ok, why = bus.stage_session(self.c, A)
        self.assertTrue(ok, why)
        snap = self.stage()['repos'][0]['snap']
        self.assertTrue(snap['wip'] and snap['bundle'])

    def test_browser_use(self):
        Path(self.transcript).write_text(json.dumps({'type': 'assistant', 'message': {'content': [
            {'type': 'tool_use', 'id': 't', 'name': 'mcp__claude-in-chrome__navigate', 'input': {}}]},
            'timestamp': bus.now()}) + '\n')
        ok, why = bus.stage_session(self.c, A)
        self.assertFalse(ok)  # the caller does not move it now
        self.assertIn('browser', why)
        st = self.stage()
        # The stage is ok and keeps the end of the tie: a parked session whose laptop sleeps can move after it.
        self.assertTrue(st['ok'])
        self.assertTrue(bus.ago_s(-7100) < st['browser_until'] <= bus.ago_s(-7202))
        s = dict(self.c.execute('SELECT * FROM sessions WHERE session_id=?', (A,)).fetchone())
        self.assertFalse(bus.staged_ok(s))
        self.assertIn('browser', bus.stage_browser_wait(st))
        s['stage'] = json.dumps({**st, 'browser_until': bus.ago_s(5)})
        self.assertTrue(bus.staged_ok(s))
        self.assertEqual(bus.stage_browser_wait(bus.stage_of(s)), '')

    def test_laptop_files_still_refuse_the_stage(self):
        Path(self.transcript).write_text(json.dumps({'type': 'assistant', 'timestamp': bus.ago_s(9 * 86400), 'message': {
            'content': [{'type': 'tool_use', 'id': 't', 'name': 'Read',
                         'input': {'file_path': f'{self.home}/Downloads/a.pdf'}}]}}) + '\n')
        ok, why = bus.stage_session(self.c, A)
        self.assertFalse(ok)
        self.assertFalse(self.stage()['ok'])
        self.assertIn('Downloads', self.stage()['why'])

    def test_a_refused_stage_still_copies_the_transcript_at_the_end_only(self):
        sent, orig = [], bus.stage_transcript
        self.addCleanup(setattr, bus, 'stage_transcript', orig)
        bus.stage_transcript = lambda sid, f, sub=True: sent.append((f, sub)) or 1
        plain = os.path.join(self.home, 'plain')  # a folder that is not a repo
        os.makedirs(plain)
        with self.c:
            self.c.execute('UPDATE sessions SET cwd=? WHERE session_id=?', (plain, A))
        self.assertEqual(bus.stage_session(self.c, A, live=True), (False, 'not a git repo'))
        self.assertEqual(sent, [])
        self.assertEqual(bus.stage_session(self.c, A), (False, 'not a git repo'))
        self.assertEqual(sent, [(self.transcript, False)])
        self.assertFalse(self.stage()['ok'])

    def test_copy_failure(self):
        self.copy_ok = False
        self.assertEqual(bus.stage_session(self.c, A), (False, 'the transcript copy failed'))
        self.assertFalse(self.stage()['ok'])

    def test_no_transcript(self):
        os.remove(self.transcript)
        self.assertEqual(bus.stage_session(self.c, A), (False, 'no transcript'))

    def test_wait_close_then_stages(self):
        self.live = [{A}, {A}, set()]
        ok, cwd = bus.stage_session(self.c, A, wait_close=60, poll=3)
        self.assertTrue(ok, cwd)
        self.assertEqual(self.sleeps, [3, 3])
        self.assertTrue(self.stage()['ok'])

    def test_still_running_writes_nothing(self):
        self.live = [{A}]
        self.assertEqual(bus.stage_session(self.c, A, wait_close=0), (False, 'the session still runs'))
        self.assertIsNone(self.srow()['stage'])
        self.assertEqual(self.events('stage'), [])

    def test_refused_in_server_role(self):
        os.environ['AGENT_BUS_ROLE'] = 'server'
        ok, why = bus.stage_session(self.c, A)
        self.assertFalse(ok)
        self.assertIsNone(self.srow()['stage'])

    def test_refused_for_server_session(self):
        with self.c:
            self.c.execute("UPDATE sessions SET host='server' WHERE session_id=?", (A,))
        self.assertEqual(bus.stage_session(self.c, A), (False, 'not a laptop session'))
        self.assertIsNone(self.srow()['stage'])

    def test_host_changes_before_the_copy(self):
        copies = []
        bus.copy_transcript = lambda sid: copies.append(sid) or True
        real = bus.transcript_file

        def tf(sid):
            with self.c:
                self.c.execute("UPDATE sessions SET host='server' WHERE session_id=?", (sid,))
            return real(sid)
        with mock.patch.object(bus, 'transcript_file', tf):
            self.assertEqual(bus.stage_session(self.c, A), (False, 'not a laptop session'))
        self.assertEqual(copies, [])
        self.assertIsNone(self.srow()['stage'])
        self.assertEqual(self.events('stage'), [])

    def test_stage_lock_is_taken(self):
        locks = []
        real_lock, real_unlock = bus._lock, bus._unlock
        with mock.patch.object(bus, '_lock', lambda name, wait=None: locks.append(name) or real_lock(name, wait)), \
                mock.patch.object(bus, '_unlock', real_unlock), \
                mock.patch.dict(os.environ, {'AGENT_BUS_CLIENT_DIR': self.root}):
            bus.stage_session(self.c, A)
        self.assertEqual(locks, [f'stage-{A}.lock'])

    def test_cli_stage(self):
        out = self.cli('stage', 'nonexistent-session')
        self.assertTrue(out.startswith('laptop only: '), out)

    def test_move_to_server_still_uses_checks(self):
        os.environ.pop('AGENT_BUS_NO_MOVE', None)
        with self.c:
            self.c.execute("UPDATE sessions SET ended_at='2026-11-19T00:00:00Z' WHERE session_id=?", (A,))
        ok, cwd = bus.move_to_server(self.c, A, self.srow())
        self.assertTrue(ok, cwd)
        self.assertEqual(self.srow()['host'], bus.SERVER_HOST)
        self.assertTrue(any('READY' in c for c in self.ssh_calls))


class StageTranscriptTest(unittest.TestCase):
    """S1: the laptop copies the transcript to a stage file on server (append-style, cut at the last newline);
    move_staged copies the staged size to the live path."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.srv = os.path.join(self.tmp.name, 'srv')  # the home of server
        os.makedirs(self.srv)
        self.f = os.path.join(self.tmp.name, 'laptop', 'p', A + '.jsonl')
        os.makedirs(os.path.dirname(self.f))
        self.cmds, self.sent = [], []

        def ssh(cmd, timeout=40):
            self.cmds.append(cmd)
            p = subprocess.run(['/bin/sh', '-c', cmd], cwd=self.srv, capture_output=True, text=True)
            return p.returncode, p.stdout

        def ssh_stream(cmd, path, start, end):
            with open(path, 'rb') as fh:
                fh.seek(start)
                data = fh.read(end - start)
            self.sent.append((start, end))
            p = subprocess.run(['/bin/sh', '-c', cmd], cwd=self.srv, input=data, capture_output=True)
            return int(p.stdout.split()[0]) if p.returncode == 0 else None
        for k, v in (('ssh', ssh), ('ssh_stream', ssh_stream)):
            p = mock.patch.object(bus, k, v)
            p.start()
            self.addCleanup(p.stop)

    def staged(self):
        return Path(self.srv, bus.stage_rel(A)).read_bytes()

    def test_append_only_the_new_lines_and_cut_at_the_last_newline(self):
        Path(self.f).write_bytes(b'{"a":1}\n{"b":2}\n{"c":')  # the writer is in the middle of a line
        self.assertEqual(bus.stage_transcript(A, self.f), 16)
        self.assertEqual(self.staged(), b'{"a":1}\n{"b":2}\n')
        with open(self.f, 'ab') as fh:
            fh.write(b'3}\n{"d":4}\n')
        self.assertEqual(bus.stage_transcript(A, self.f), 32)
        self.assertEqual(self.sent, [(0, 16), (16, 32)])  # the second copy sends only the tail
        self.assertEqual(self.staged(), Path(self.f).read_bytes())
        self.assertEqual(bus.stage_transcript(A, self.f), 32)
        self.assertEqual(len(self.sent), 2)  # nothing new: nothing sent

    def test_a_rewritten_file_goes_again_whole(self):
        Path(self.f).write_bytes(b'{"a":1}\n{"b":2}\n')
        bus.stage_transcript(A, self.f)
        Path(self.f).write_bytes(b'{"x":9}\n{"b":2}\n{"c":3}\n')  # same size prefix, other bytes
        self.assertEqual(bus.stage_transcript(A, self.f), 24)
        self.assertEqual(self.sent[-1], (0, 24))
        self.assertEqual(self.staged(), Path(self.f).read_bytes())
        Path(self.f).write_bytes(b'{"y":1}\n')  # shorter
        self.assertEqual(bus.stage_transcript(A, self.f), 8)
        self.assertEqual(self.staged(), b'{"y":1}\n')

    def test_the_transcript_grows_during_the_stage_and_the_takeover_still_works(self):
        Path(self.f).write_bytes(b'{"a":1}\n')
        size = bus.stage_transcript(A, self.f)
        with open(self.f, 'ab') as fh:  # the turn goes on; a later stage appends more to the stage file
            fh.write(b'{"b":2}\n{"c":')
        bus.stage_transcript(A, self.f)
        live = os.path.join(self.srv, 'live', A + '.jsonl')
        Path(live).parent.mkdir()
        Path(live).write_bytes(b'old server copy\n')
        st = {'path': live, 'size': size, 'stage_path': bus.stage_rel(A)}
        with mock.patch.dict(os.environ, {'HOME': self.srv}):
            self.assertIsNone(bus.install_staged_transcript(st))
            self.assertEqual(Path(live).read_bytes(), b'{"a":1}\n')  # exactly the staged size
            self.assertIn('shorter', bus.install_staged_transcript(dict(st, size=10 ** 6)))
            self.assertIn('no staged transcript', bus.install_staged_transcript(dict(st, stage_path='x/none.jsonl')))

    def test_the_copy_is_refused_when_the_size_on_the_server_differs(self):
        Path(self.f).write_bytes(b'{"a":1}\n')
        with mock.patch.object(bus, 'ssh_stream', lambda cmd, path, start, end: 3):
            self.assertIsNone(bus.stage_transcript(A, self.f))


class TranscriptScanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = os.path.realpath(self.tmp.name)
        for k, v in (('HOME', home), ('AGENT_BUS_CLIENT_DIR', os.path.join(home, 'client'))):
            p = mock.patch.dict(os.environ, {k: v})
            p.start()
            self.addCleanup(p.stop)
        os.makedirs(os.path.join(home, '.claude', 'projects', 'p'))
        os.makedirs(os.path.join(home, 'demo', '.git'))
        self.home, self.f = home, os.path.join(home, '.claude', 'projects', 'p', A + '.jsonl')

    def line(self, text):
        with open(self.f, 'a') as fh:
            fh.write(json.dumps({'type': 'tool_use', 'input': text}) + '\n')

    def test_finds_repos_and_worktrees_below_the_first_level(self):
        # The first real move-all (2026-12-04) left a worktree behind: only ~/<repo> and ~/<repo>/.worktrees/<wt>
        # were found, so ~/<repo>-wt/<wt> and ~/work/<repo> were not.
        home = self.home
        for d in ('work/shop/.git', 'work/shop/.worktrees/feat', 'demo-wt/fix', '.claude/plugins/x/.git', 'notes/a'):
            os.makedirs(os.path.join(home, d))
        for d in ('work/shop/.worktrees/feat', 'demo-wt/fix'):
            Path(home, d, '.git').write_text('gitdir: x\n')  # a worktree has a .git file
        self.line(f'git -C {home}/demo-wt/fix status; cat {home}/work/shop/.worktrees/feat/src/app/deep/a.ts')
        self.line(f'cat {home}/.claude/plugins/x/README.md {home}/notes/a/b.txt')
        self.assertEqual(bus.used_repo_dirs(A), [f'{home}/demo-wt/fix', f'{home}/work/shop/.worktrees/feat'])
        self.line(f'ls {home}/work/shop/src')  # the main clone counts only when the session used it
        self.assertEqual(bus.used_repo_dirs(A), [f'{home}/demo-wt/fix', f'{home}/work/shop',
                                                 f'{home}/work/shop/.worktrees/feat'])
        # A worktree that the session made after the scan read its line is found when it exists.
        self.line(f'git worktree add {home}/demo-wt/later')
        self.assertNotIn(f'{home}/demo-wt/later', bus.used_repo_dirs(A))
        os.makedirs(os.path.join(home, 'demo-wt', 'later', '.git'))
        self.assertIn(f'{home}/demo-wt/later', bus.used_repo_dirs(A))

    def test_finds_a_repo_named_by_a_shell_path(self):
        # `git -C ~/demo-wt/fix` in a tool call: the old scan read ~/ only below ~/personal, so that worktree stayed.
        for d in ('fix', 'b', 'c'):
            os.makedirs(os.path.join(self.home, 'demo-wt', d, '.git'))
        self.line('git -C ~/demo-wt/fix status; ls "$HOME/demo-wt/b" ${HOME}/demo-wt/c/src ~/.claude/x')
        self.assertEqual(bus.used_repo_dirs(A), [f'{self.home}/demo-wt/{d}' for d in ('b', 'c', 'fix')])

    def test_a_loose_name_with_a_space_keeps_the_session(self):
        # The scan reads a path up to the first space, so it sees personal/Tax: a name that does not exist.
        os.makedirs(os.path.join(self.home, 'personal', 'Tax 2026'))
        os.makedirs(os.path.join(self.home, 'personal', 'Taxes', '.git'))
        self.line('cat ~/personal/gone/a.md ~/personal/Ta')  # nothing there, and «Taxes» does not go on with a space
        self.assertEqual(bus.loose_personal(A), '')
        self.line('cat "$HOME/personal/x" "~/personal/Tax 2026/a.md"')
        self.assertEqual(bus.loose_personal(A), '~/personal/Tax 2026')
        self.assertIn('it used ~/personal/Tax 2026,', bus.move_checks(os.path.join(self.home, 'work'), A, snap=True)[2])

    def test_a_session_in_personal_stays_with_what_changed_there(self):
        # A relative path in a command names no folder: `python3 gen.py > notes/out.csv`.
        personal = os.path.join(self.home, 'personal')
        for d in ('notes', 'app/.git', '.cache'):
            os.makedirs(os.path.join(personal, d))
        for name in ('old.md', 'notes/old.md'):
            Path(personal, name).write_text('x')
        time.sleep(0.05)
        start = time.time()
        stamp = bus.datetime.fromtimestamp(start, bus.timezone.utc).isoformat().replace('+00:00', 'Z')
        with open(self.f, 'a') as fh:
            fh.write(json.dumps({'type': 'user', 'timestamp': stamp}) + '\n')
        self.assertAlmostEqual(bus.transcript_start(self.f), start, places=3)
        time.sleep(0.05)
        for name in ('app/a.ts', '.cache/x'):  # a repo, and a hidden folder
            Path(personal, name).write_text('x')
        self.assertIsNone(bus.move_checks(personal, A, snap=True)[2])
        out = Path(personal, 'notes', 'out.csv')
        out.write_text('x')
        os.utime(out, (start - 60, start - 60))  # a file that is copied in keeps its old time
        self.assertEqual(bus.move_checks(personal, A, snap=True)[2],
                         'it runs in ~/personal and ~/personal/notes changed after it started, which is in no git repo '
                         'and would stay behind')
        self.assertIsNone(bus.move_checks(os.path.join(self.home, 'work'), A, snap=True)[2])  # it runs elsewhere

    def test_loose_files_in_personal_keep_the_session(self):
        # Most of ~/personal is in no repo. A file there does not move, so the session stays with it.
        for d in ('personal/app/.git', 'personal/wts/a/.git', 'personal/drafts', 'personal/bare'):
            os.makedirs(os.path.join(self.home, d))
        Path(self.home, 'personal/drafts/a.md').write_text('x')
        self.line(f'ls {self.home}/personal {self.home}/personal/wts {self.home}/personal/bare ~/personal/app/src')
        self.assertEqual(bus.loose_personal(A), '')
        self.assertEqual(bus.used_repo_dirs(A), [f'{self.home}/personal/app'])
        self.line('cat ~/personal/drafts/a.md')
        self.assertEqual(bus.loose_personal(A), '~/personal/drafts')
        plan, _, why = bus.move_checks(os.path.join(self.home, 'work'), A, snap=True)
        self.assertIsNone(plan)
        self.assertEqual(why, 'it used ~/personal/drafts, which is in no git repo and would stay behind')
        self.assertIn('put that folder in a git repo', bus.move_fix(why))
        os.makedirs(os.path.join(self.home, 'personal/drafts/.git'))  # it is a repo now
        self.assertEqual(bus.loose_personal(A), '')

    def test_a_loose_file_from_before_a_clear_keeps_the_session(self):
        new, work = 'bbbbbbbb-1111-0000-0000-000000000000', os.path.join(self.home, 'work')
        os.makedirs(os.path.join(self.home, 'personal/drafts'))
        Path(self.home, 'personal/drafts/a.md').write_text('x')
        self.line('cat ~/personal/drafts/a.md')
        Path(os.path.dirname(self.f), new + '.jsonl').write_text('')
        c = bus.sqlite3.connect(':memory:')
        self.addCleanup(c.close)
        c.row_factory = bus.sqlite3.Row
        c.execute('CREATE TABLE events(session_id, type, at, data)')
        c.execute("INSERT INTO events VALUES(?, 'cleared-from', '1', ?)", (new, json.dumps({'from': A})))
        c.execute("INSERT INTO events VALUES(?, 'cleared-into', '1', ?)", (A, json.dumps({'to': new, 'source': 'compact'})))
        self.assertIsNone(bus.move_checks_all(c, work, new, snap=True)[2])     # a compact can name another session
        c.execute("UPDATE events SET data=? WHERE type='cleared-into'", (json.dumps({'to': new, 'source': 'clear'}),))
        c.execute("INSERT INTO events VALUES(?, 'cleared-from', '2', ?)", (new, json.dumps({'from': 'other'})))
        c.execute("INSERT INTO events VALUES('other', 'cleared-into', '2', ?)",
                  (json.dumps({'to': new, 'source': 'compact'}),))              # a later compact does not hide the clear
        plan, _, why = bus.move_checks_all(c, work, new, snap=True)
        self.assertIsNone(plan)
        self.assertEqual(why, 'before its /clear, it used ~/personal/drafts, which is in no git repo and would stay behind')
        self.assertIn('put that folder in a git repo', bus.move_fix(why))

    def start_line(self):
        """The first line of the transcript, with the time now."""
        stamp = bus.datetime.fromtimestamp(time.time(), bus.timezone.utc).isoformat().replace('+00:00', 'Z')
        with open(self.f, 'a') as fh:
            fh.write(json.dumps({'type': 'user', 'timestamp': stamp}) + '\n')
        time.sleep(0.05)

    def why(self):
        return bus.move_checks(os.path.join(self.home, 'work'), A, snap=True)[2]

    def test_a_folder_of_worktrees_does_not_keep_the_session(self):
        # 2026-12-24: a loose results folder in ~/personal/app-worktrees kept each session that had listed the
        # folder, or used a worktree that is gone now.
        wts = os.path.join(self.home, 'personal', 'wts')
        for d in ('a', 'results'):
            os.makedirs(os.path.join(wts, d))
        Path(wts, 'a', '.git').write_text('gitdir: x\n')
        Path(wts, 'results', 'old.md').write_text('x')
        time.sleep(0.05)
        self.start_line()
        self.line(f'ls {wts}; cat {wts}/gone/x.ts')
        self.assertIsNone(self.why())
        # `cd ~/personal/wts && ./gen > results/new.md` names no file: what is new there keeps the session
        Path(wts, 'results', 'new.md').write_text('x')
        self.assertEqual(self.why(), '~/personal/wts/results changed after it started, which is in no git repo and '
                                     'would stay behind')
        self.assertIn('put that folder in a git repo', bus.move_fix(self.why()))
        os.remove(os.path.join(wts, 'results', 'new.md'))
        Path(wts, 'a', 'new.ts').write_text('x')  # in a worktree
        self.assertIsNone(self.why())
        Path(wts, 'loose.txt').write_text('x')
        self.assertIn('~/personal/wts/loose.txt changed', self.why())
        os.remove(os.path.join(wts, 'loose.txt'))
        os.makedirs(os.path.join(wts, '.drafts'))
        Path(wts, '.drafts', 'n.md').write_text('x')
        self.assertIn('~/personal/wts/.drafts changed', self.why())
        os.remove(os.path.join(wts, '.drafts', 'n.md'))
        Path(self.home, 'new.txt').write_text('x')
        self.line(f'ls {wts}/../../demo')  # out of ~/personal
        self.assertIsNone(self.why())
        # `cd ~/personal/wts && echo x > a/new.ts`: no path names the worktree, so the moved session reads of it
        with mock.patch.object(bus, 'git_clean_pushed', lambda d: False):
            self.assertEqual(bus.left_behind([], A), 'work not committed or not pushed in a in ~/personal/wts')
        with mock.patch.object(bus, 'git_clean_pushed', lambda d: True):
            self.assertEqual(bus.left_behind([], A), '')
        # The session named the loose file itself: it stays, and the reason names the loose folder
        self.line(f'cat {wts}/results/old.md')
        self.assertEqual(self.why(), 'it used ~/personal/wts/results, which is in no git repo and would stay behind')

    def test_what_a_subagent_used_counts(self):
        # A subagent has its own transcript: the old scan did not read it, so its worktree stayed behind unnamed.
        notes, work = os.path.join(self.home, 'personal', 'notes'), os.path.join(self.home, 'work')
        fix = os.path.join(self.home, 'demo-wt', 'fix')
        for d in (notes, os.path.join(fix, '.git')):
            os.makedirs(d)
        Path(notes, 'old.md').write_text('x')
        time.sleep(0.05)
        self.start_line()
        sub = Path(self.f[:-len('.jsonl')], 'subagents', 'agent-1.jsonl')
        sub.parent.mkdir(parents=True)

        def call(text):
            with open(sub, 'a') as fh:
                fh.write(json.dumps({'type': 'tool_use', 'input': text}) + '\n')
        call(f'cat {notes}/old.md')
        self.assertIsNone(self.why())  # it only read a loose file
        call(f'ls {fix}')  # a later line of the same file
        self.assertEqual((bus.used_repo_dirs(A), bus.used_repo_dirs(A, 'sub_dirs')), ([], [fix]))
        ok = ({'top': None, 'cwd': work}, None)
        with mock.patch.object(bus, 'move_plan', lambda d, snap=False: ok if d == work else ({'top': d, 'cwd': d}, None)):
            _, repos, why = bus.move_checks(work, A, snap=True)
        self.assertEqual((why, [r['top'] for r in repos]), (None, [fix]))  # the move carries it
        with mock.patch.object(bus, 'git_clean_pushed', lambda d: True):
            self.assertEqual(bus.move_checks(work, A, snap=True)[1], [])  # clean and pushed: not prepared
        with mock.patch.object(bus, 'move_plan', lambda d, snap=False: ok if d == work else (None, 'no')):
            with mock.patch.object(bus, 'git_clean_pushed', lambda d: False):
                self.assertEqual(self.why(), '~/demo-wt/fix: no')
            with mock.patch.object(bus, 'git_clean_pushed', lambda d: True):
                self.assertIsNone(self.why())  # nothing there could stay behind
                Path(notes, 'new.md').write_text('x')
                call(f'cat {notes}/new.md')
                self.assertIn('~/personal/notes/new.md changed after it started', self.why())

    def test_an_old_cache_is_scanned_again(self):
        os.makedirs(os.path.join(self.home, 'demo-wt', 'fix', '.git'))
        self.line(f'ls {self.home}/demo-wt/fix')
        cache = os.path.join(self.home, 'client', 'scan-cache', A + '.json')
        os.makedirs(os.path.dirname(cache))
        Path(cache).write_text(json.dumps({'path': self.f, 'offset': os.path.getsize(self.f), 'tied': '',
                                           'dirs': [f'{self.home}/demo-wt']}))  # written by the old scan
        self.assertEqual(bus.used_repo_dirs(A), [f'{self.home}/demo-wt/fix'])

    def test_scans_only_the_new_tail(self):
        self.line(f'ls {self.home}/demo/src')
        self.assertEqual((bus.laptop_only_use(A), bus.used_repo_dirs(A)), ('', [f'{self.home}/demo']))
        reads = []
        real = open

        def counting_open(path, *a, **k):
            fh = real(path, *a, **k)
            if path == self.f:
                reads.append(fh)
            return fh
        self.line(f'cat {self.home}/Downloads/x.pdf')
        with mock.patch('builtins.open', counting_open):
            self.assertEqual(bus.laptop_only_use(A), 'it used files in ~/Downloads')
        self.assertEqual(len(reads), 1)
        cache = json.load(open(os.path.join(self.home, 'client', 'scan-cache', A + '.json')))
        self.assertEqual(cache['offset'], os.path.getsize(self.f))
        Path(self.f).write_text('')  # rewritten shorter: a full scan
        self.line('nothing')
        self.assertEqual((bus.laptop_only_use(A), bus.used_repo_dirs(A)), ('', []))

    def call(self, name, ago_s=None, tool_input=None):
        """One assistant line with a text block and one tool call, made `ago_s` seconds ago (None: no time)."""
        d = {'type': 'assistant', 'message': {'role': 'assistant', 'content': [
            {'type': 'text', 'text': 'x'}, {'type': 'tool_use', 'id': 't', 'name': name, 'input': tool_input or {}}]}}
        if ago_s is not None:
            d['timestamp'] = bus.ago_s(ago_s).replace('Z', '.123Z')
        with open(self.f, 'a') as fh:
            fh.write(json.dumps(d) + '\n')

    def test_a_line_that_repeats_old_calls_is_not_a_call(self):
        # «api-request-blob» lines repeat old tool calls and have no time; so can a line of a new kind.
        call = {'type': 'tool_use', 'id': 't', 'name': 'mcp__claude-in-chrome__navigate', 'input': {}}
        for kind in ('api-request-blob', 'progress', None):
            with open(self.f, 'a') as fh:
                fh.write(json.dumps({'type': kind, 'hash': 'h', 'message': {'role': 'assistant', 'content': [call]}}) + '\n')
        self.assertEqual(bus.transcript_scan(A)['browser_at'], 0)
        self.assertEqual(bus.laptop_only_use(A), '')

    def test_an_old_browser_call_does_not_tie_the_session(self):
        # The first real move-all (2026-12-04) refused two sessions that used Chrome once, days before.
        self.call('mcp__claude-in-chrome__navigate', ago_s=3 * 86400)
        self.call('mcp__computer-use__screenshot', ago_s=7200 + 60)
        self.assertEqual(bus.laptop_only_use(A), '')
        self.assertTrue(bus.transcript_scan(A)['browser_at'])

    def test_a_recent_browser_call_ties_the_session_for_a_time(self):
        self.call('mcp__claude-in-chrome__navigate', ago_s=630)
        self.assertEqual(bus.laptop_only_use(A), 'it used the browser or the desktop 10 min ago (it can move in 110 min)')
        with mock.patch.dict(os.environ, {'AGENT_BUS_BROWSER_RECENT_S': '300'}):
            self.assertEqual(bus.laptop_only_use(A), '')
        with mock.patch.dict(os.environ, {'AGENT_BUS_BROWSER_RECENT_S': 'x'}):
            self.assertIn('browser', bus.laptop_only_use(A))

    def test_the_last_browser_call_counts(self):
        self.call('mcp__claude-in-chrome__navigate', ago_s=86400)
        self.assertEqual(bus.laptop_only_use(A), '')
        self.call('mcp__computer-use__left_click', ago_s=90)  # read from the new tail, after the cached scan
        self.assertIn('the browser or the desktop 1 min ago', bus.laptop_only_use(A))

    def test_a_tool_name_in_text_or_in_another_input_is_not_a_call(self):
        self.line('grep mcp__claude-in-chrome__ ~/x')
        self.call('Agent', ago_s=10, tool_input={'prompt': 'tools named mcp__claude-in-chrome__* and "tool_use"',
                                                 'x': {'type': 'tool_use', 'name': 'mcp__computer-use__key'}})
        self.assertEqual(bus.laptop_only_use(A), '')
        self.assertEqual(bus.transcript_scan(A)['browser_at'], 0)

    def test_a_browser_call_with_no_time_counts_as_made_now(self):
        self.call('mcp__claude-in-chrome__navigate')
        self.assertIn('browser or the desktop 0 min ago', bus.laptop_only_use(A))
        with open(self.f, 'a') as fh:
            fh.write('{"tool_use" mcp__computer-use__ broken\n')  # not JSON
        self.assertIn('browser', bus.laptop_only_use(A))

    def test_laptop_files_tie_the_session_for_good(self):
        self.call('mcp__claude-in-chrome__file_upload', ago_s=5 * 86400,
                  tool_input={'path': f'{self.home}/Downloads/x.pdf'})
        self.assertEqual(bus.laptop_only_use(A), 'it used files in ~/Downloads')


class SnapshotTest(StageBase):
    """Slice 2: a dirty or unpushed laptop tree moves as a WIP commit in a git bundle; the laptop tree stays as it is."""

    def out(self, *a, cwd=None):
        return self.g(*a, cwd=cwd or self.repo).stdout.decode().strip()

    def laptop_state(self):
        idx = Path(self.out('rev-parse', '--path-format=absolute', '--git-path', 'index')).read_bytes()
        return (self.out('status', '--porcelain'), self.out('rev-parse', 'HEAD'), idx, self.out('stash', 'list'),
                self.out('for-each-ref', 'refs/agent-bus'))

    def dirty(self):
        Path(self.repo, 'a.txt').write_text('a2')               # tracked, changed
        Path(self.repo, 'c.txt').write_text('c')                # untracked
        Path(self.repo, 'd.txt').write_text('d')
        self.g('add', 'd.txt', cwd=self.repo)                   # staged in the real index

    def test_dirty_tree_snapshot_leaves_the_laptop_tree_as_it_is(self):
        self.dirty()
        before = self.laptop_state()
        ok, why = bus.stage_session(self.c, A, live=True)
        self.assertTrue(ok, why)
        self.assertEqual(self.laptop_state(), before)
        r = self.stage()['repos'][0]
        snap = r['snap']
        self.assertEqual(snap['head'], r['sha'])
        self.assertEqual(self.out('rev-parse', snap['wip'] + '^'), r['sha'])
        files = self.out('ls-tree', '--name-only', snap['wip']).split()
        self.assertEqual(sorted(files), ['a.txt', 'c.txt', 'd.txt'])
        self.assertEqual(self.out('show', snap['wip'] + ':a.txt'), 'a2')
        self.assertEqual(self.bundles, [snap['bundle']])
        self.g('bundle', 'verify', snap['bundle'], cwd=self.repo)

    def test_unpushed_commits_only_bundle_the_head(self):
        Path(self.repo, 'e.txt').write_text('e')
        self.g('add', '.', cwd=self.repo); self.g('commit', '-qm', 'e', cwd=self.repo)
        ok, why = bus.stage_session(self.c, A)
        self.assertTrue(ok, why)
        r = self.stage()['repos'][0]
        self.assertEqual((r['snap']['head'], r['snap']['wip']), (r['sha'], ''))
        self.assertEqual(r['sha'], self.out('rev-parse', 'HEAD'))

    def test_untracked_secret_is_refused_unless_ignored(self):
        Path(self.repo, '.env.local').write_text('TOKEN=x')
        ok, why = bus.stage_session(self.c, A)
        self.assertFalse(ok)
        self.assertIn('.env.local', why)
        self.assertIn('.env.local', self.stage()['why'])
        Path(self.repo, '.gitignore').write_text('.env*\n')
        ok, why = bus.stage_session(self.c, A)
        self.assertTrue(ok, why)
        self.assertNotIn('.env.local', self.out('ls-tree', '--name-only', self.stage()['repos'][0]['snap']['wip']))

    def test_other_secret_names(self):
        for name in ('server.pem', 'tls.key', 'id_rsa', 'credentials.json', 'cert.p12'):
            self.assertTrue(bus.SECRET_NAME_RE.match(name), name)
        for name in ('keys.md', 'notes.txt', 'environment.ts'):
            self.assertFalse(bus.SECRET_NAME_RE.match(name), name)

    def test_too_many_or_too_big_untracked_is_refused(self):
        for i in range(3):
            Path(self.repo, f'u{i}.txt').write_text('x' * 10)
        with mock.patch.object(bus, 'SNAP_MAX_FILES', 2):
            ok, why = bus.stage_session(self.c, A)
        self.assertFalse(ok)
        self.assertIn('3 untracked files', why)
        with mock.patch.object(bus, 'SNAP_MAX_BYTES', 20):
            ok, why = bus.stage_session(self.c, A)
        self.assertFalse(ok)
        self.assertIn('untracked files of', why)

    def test_bundle_copy_failure_is_refused(self):
        self.dirty()
        self.bundle_ok = False
        self.assertEqual(bus.stage_session(self.c, A), (False, 'the snapshot copy failed'))

    def test_prepare_script_restores_the_tree_on_the_server(self):
        self.dirty()
        Path(self.repo, 'f.txt').write_text('f')
        self.g('add', 'f.txt', cwd=self.repo); self.g('commit', '-qm', 'f', cwd=self.repo)  # unpushed
        ok, why = bus.stage_session(self.c, A)
        self.assertTrue(ok, why)
        r = self.stage()['repos'][0]
        srv = os.path.join(self.root, 'srv')
        self.g('clone', '-q', self.origin, srv)
        q = {k: shlex.quote(v) for k, v in bus.prepare_vars(dict(r, main=srv, top=srv)).items()}
        p = subprocess.run(['bash', '-c', bus.PREPARE_SH % q], capture_output=True, text=True)
        self.assertIn('READY', p.stdout, p.stderr)
        self.assertEqual(self.out('rev-parse', 'HEAD', cwd=srv), r['sha'])
        self.assertEqual(self.out('branch', '--show-current', cwd=srv), r['branch'])
        status = {x.strip() for x in self.out('status', '--porcelain', cwd=srv).splitlines()}
        self.assertEqual(status, {'M a.txt', '?? c.txt'})  # d.txt was staged, so the unpushed commit holds it
        self.assertEqual(Path(srv, 'f.txt').read_text(), 'f')
        self.assertEqual(Path(srv, 'a.txt').read_text(), 'a2')
        self.assertEqual(self.out('for-each-ref', 'refs/agent-bus', cwd=srv), '')
        # a second run on a server copy with changes refuses (it never overwrites work there)
        p = subprocess.run(['bash', '-c', bus.PREPARE_SH % q], capture_output=True, text=True)
        self.assertNotIn('READY', p.stdout)

    def prepare(self, r, srv, **kw):
        q = {k: shlex.quote(v) for k, v in bus.prepare_vars(dict(r, main=srv, top=srv, **kw)).items()}
        return subprocess.run(['bash', '-c', bus.PREPARE_SH % q], capture_output=True, text=True)

    def test_prepare_refuses_a_wip_of_another_head(self):
        self.dirty()
        ok, why = bus.stage_session(self.c, A)
        self.assertTrue(ok, why)
        r = self.stage()['repos'][0]
        srv = os.path.join(self.root, 'srv')
        self.g('clone', '-q', self.origin, srv)
        Path(self.repo, 'x.txt').write_text('x')
        self.g('add', 'x.txt', cwd=self.repo); self.g('commit', '-qm', 'x', cwd=self.repo)
        other = self.out('rev-parse', 'HEAD')  # not the WIP parent
        self.g('push', '-q', 'origin', f'HEAD:refs/heads/other', cwd=self.repo)
        p = self.prepare(r, srv, sha=other)
        self.assertNotIn('READY', p.stdout)

    def test_prepare_refuses_when_the_server_branch_has_its_own_commits(self):
        self.dirty()
        ok, why = bus.stage_session(self.c, A)
        self.assertTrue(ok, why)
        r = self.stage()['repos'][0]
        srv = os.path.join(self.root, 'srv')
        self.g('clone', '-q', self.origin, srv)
        self.g('checkout', '-qB', r['branch'], r['sha'], cwd=srv)
        Path(srv, 's.txt').write_text('server work')
        self.g('add', 's.txt', cwd=srv)
        self.g('-c', 'user.email=t@t', '-c', 'user.name=t', 'commit', '-qm', 'server only', cwd=srv)  # a new clone: no identity
        self.g('checkout', '-q', '--detach', cwd=srv)
        p = self.prepare(r, srv)
        self.assertNotIn('READY', p.stdout)
        self.assertIn('has its own commits', p.stderr)
        self.assertEqual(self.out('log', '-1', '--format=%s', r['branch'], cwd=srv), 'server only')

    def test_bundle_name_is_new_per_stage_and_old_ones_go(self):
        self.dirty()
        bus.stage_session(self.c, A)
        first = self.stage()['repos'][0]['snap']['bundle']
        bus.stage_session(self.c, A)
        second = self.stage()['repos'][0]['snap']['bundle']
        self.assertNotEqual(first, second)
        self.assertFalse(os.path.exists(first))
        self.assertTrue(os.path.exists(second))

    def test_secret_name_list(self):
        for name in ('.env', '.env.local', '.env.production', 'id_rsa', 'id_ed25519', 'id_ed25519.pub', 'id_ecdsa',
                     'a.pem', 'a.key', 'a.p12', 'a.pfx', 'a.keystore', 'prod.tfvars', '.npmrc', '.netrc',
                     'credentials', 'credentials.json', 'service-account.json', 'service-account-prod.json'):
            self.assertTrue(bus.SECRET_NAME_RE.match(name), name)
        for name in ('.env.example', '.env.sample', '.env.template', 'credentials.ts', 'credentials.py',
                     'keys.ts', 'README.md', 'service-account.ts'):
            self.assertFalse(bus.SECRET_NAME_RE.match(name), name)

    def row(self, stage, last_seen):
        with self.c:
            self.c.execute("UPDATE sessions SET stage=?, last_seen=? WHERE session_id=?",
                           (json.dumps(stage) if stage is not None else None, last_seen, A))
        return self.c.execute("SELECT * FROM sessions WHERE session_id=?", (A,)).fetchone()

    def test_cases(self):
        self.assertFalse(bus.staged_ok(self.row(None, '2026-01-01T00:00:00Z')))
        self.assertFalse(bus.staged_ok(self.row({'ok': False, 'seen': '2026-02-01T00:00:00Z'}, '2026-01-01T00:00:00Z')))
        self.assertFalse(bus.staged_ok(self.row({'ok': True, 'seen': '2026-01-01T00:00:00Z'}, '2026-01-02T00:00:00Z')))
        self.assertTrue(bus.staged_ok(self.row({'ok': True, 'seen': '2026-01-02T00:00:00Z'}, '2026-01-02T00:00:00Z')))
        self.assertTrue(bus.staged_ok(self.row({'ok': True, 'seen': '2026-03-02T00:00:00Z'}, '2026-01-02T00:00:00Z')))

    def test_bad_json(self):
        with self.c:
            self.c.execute("UPDATE sessions SET stage='{not json' WHERE session_id=?", (A,))
        s = self.c.execute("SELECT * FROM sessions WHERE session_id=?", (A,)).fetchone()
        self.assertEqual(bus.stage_of(s), {})
        self.assertFalse(bus.staged_ok(s))


class MoveStagedTest(StageBase):
    def setUp(self):
        super().setUp()
        os.environ['AGENT_BUS_ROLE'] = 'server'
        self.ok_stage = {'ok': True, 'seen': '9999', 'cwd': self.repo, 'path': self.transcript,
                         'size': os.path.getsize(self.transcript),
                         'repos': [{'main': 'main', 'top': self.repo, 'slug': 'your-org/demo', 'branch': 'main', 'sha': 'abc'}]}

    def put(self, st):
        with self.c:
            self.c.execute("UPDATE sessions SET stage=? WHERE session_id=?", (json.dumps(st), A))
        return self.srow()

    def failed(self, why_part):
        ok, why = bus.move_staged(self.c, A, self.srow())
        self.assertFalse(ok)
        self.assertIn(why_part, why)
        st = self.stage()
        self.assertFalse(st['ok'])
        self.assertIn(why_part, st['why'])
        self.assertIn('failed_at', st)
        self.assertEqual(len(self.events('stage-failed')), 1)
        self.assertEqual(self.srow()['host'], 'local')

    def test_ok(self):
        s = self.put(self.ok_stage)
        self.assertEqual(bus.move_staged(self.c, A, s), (True, self.repo))
        r = self.srow()
        self.assertEqual((r['host'], r['cwd']), (bus.SERVER_LABEL, self.repo))
        ev = self.events('moved')
        self.assertEqual(len(ev), 1)
        self.assertTrue(json.loads(ev[0]['data'])['staged'])
        self.assertTrue(any('READY' in c for c in self.ssh_calls))

    def test_activity_after_the_stage_blocks_the_move(self):
        s = self.put(dict(self.ok_stage, seen='2026-01-01T00:00:00Z'))
        with self.c:
            self.c.execute("UPDATE sessions SET last_seen='2026-02-01T00:00:00Z' WHERE session_id=?", (A,))
        self.assertEqual(bus.move_staged(self.c, A, self.srow()), (False, 'it is not a laptop session any more'))
        self.assertEqual(self.srow()['host'], 'local')
        self.assertEqual(self.events('moved'), [])

    def test_size_mismatch(self):
        self.put(dict(self.ok_stage, size=self.ok_stage['size'] + 5))
        self.failed('differs')

    def test_missing_file(self):
        self.put(dict(self.ok_stage, path=os.path.join(self.root, 'nope.jsonl')))
        self.failed('no transcript on server')

    def test_prepare_failure_retries_then_gives_up(self):
        self.put(self.ok_stage)
        self.ssh_rc = (1, 'boom')
        for n in (1, 2):
            ok, why = bus.move_staged(self.c, A, self.srow())
            self.assertFalse(ok)
            self.assertIn('could not prepare', why)
            st = self.stage()
            self.assertTrue(st['ok'])
            self.assertEqual(st['tries'], n)
            self.assertIn('could not prepare', st['last_error'])
            self.assertGreater(st['retry_after'], bus.now())
            self.assertEqual(self.srow()['host'], 'local')
        ok, why = bus.move_staged(self.c, A, self.srow())
        self.assertFalse(ok)
        st = self.stage()
        self.assertFalse(st['ok'])
        self.assertEqual(st['tries'], bus.STAGE_TRIES)
        self.assertIn('could not prepare', st['why'])
        self.assertIn('failed_at', st)
        self.assertEqual(len(self.events('stage-failed')), 3)
        self.assertEqual(self.srow()['host'], 'local')

    def test_staged_ok_false_during_retry_after(self):
        self.put(self.ok_stage)
        self.assertTrue(bus.staged_ok(self.srow()))
        self.ssh_rc = (1, 'boom')
        bus.move_staged(self.c, A, self.srow())
        self.assertFalse(bus.staged_ok(self.srow()))
        st = self.stage()
        st['retry_after'] = '2000-01-01T00:00:00Z'
        self.put(st)
        self.assertTrue(bus.staged_ok(self.srow()))

    def test_prepare_repos_renews_before_each_repo(self):
        calls = []
        r = {'main': 'main', 'top': self.repo, 'slug': 's', 'branch': 'main', 'sha': 'x'}
        bus.ssh = lambda cmd, timeout=40: calls.append('ssh') or (0, 'READY')
        self.assertEqual(bus.prepare_repos([r, r], before_each=lambda: calls.append('renew')), (True, None))
        self.assertEqual(calls, ['ssh', 'renew', 'ssh', 'renew', 'ssh'])

    def test_move_staged_renews_the_wake_lease(self):
        self.put(self.ok_stage)
        with self.c:
            self.c.execute("INSERT INTO waits(session_id, kind, key, about, created_at, met_at, waking_at) "
                           "VALUES(?,?,?,?,?,?,?)", (A, 'task', 't', 'x', bus.now(), bus.now(), '2000-01-01T00:00:00Z'))
        seen = []
        bus.ssh = lambda cmd, timeout=40: seen.append(self.c.execute('SELECT waking_at FROM waits').fetchone()[0]) \
            or (0, 'READY')
        self.assertTrue(bus.move_staged(self.c, A, self.srow())[0])
        self.assertGreater(seen[-1], '2001')

    def test_host_changed_meanwhile(self):
        self.put(self.ok_stage)
        with self.c:
            self.c.execute("UPDATE sessions SET host='server' WHERE session_id=?", (A,))
        s = self.c.execute("SELECT * FROM sessions WHERE session_id=?", (A,)).fetchone()
        self.assertEqual(bus.move_staged(self.c, A, s), (False, 'it is not a laptop session any more'))
        self.assertEqual(self.events('moved'), [])

    def test_staged_session_is_not_staged_ok_after_failure(self):
        self.put(dict(self.ok_stage, size=1))
        bus.move_staged(self.c, A, self.srow())
        self.assertFalse(bus.staged_ok(self.srow()))


class SpawnStageTest(BusBase):
    def setUp(self):
        super().setUp()
        self.role = os.environ.get('AGENT_BUS_ROLE')
        self.addCleanup(lambda: os.environ.pop('AGENT_BUS_ROLE', None) if self.role is None
                        else os.environ.__setitem__('AGENT_BUS_ROLE', self.role))

    def test_no_move_switch(self):
        with mock.patch.object(subprocess, 'Popen') as p:
            bus.spawn_stage(A)
        p.assert_not_called()

    def test_server_role(self):
        os.environ.pop('AGENT_BUS_NO_MOVE')
        os.environ['AGENT_BUS_ROLE'] = 'server'
        with mock.patch.object(subprocess, 'Popen') as p:
            bus.spawn_stage(A)
        p.assert_not_called()

    def test_popen_argv(self):
        os.environ.pop('AGENT_BUS_NO_MOVE')
        with mock.patch.object(subprocess, 'Popen') as p:
            bus.spawn_stage(A, wait_close=30)
            bus.spawn_stage('')
        self.assertEqual(p.call_count, 1)
        argv = p.call_args[0][0]
        self.assertEqual(argv[argv.index('stage') + 1], A)
        self.assertIn('--wait-close', argv)
        self.assertEqual(argv[argv.index('--wait-close') + 1], '30')
        self.assertIn('stage', argv)
        self.assertIn(A, argv)


class ParkStageTest(BusBase):
    def test_park_spawns_stage_for_local_session(self):
        calls = []
        with mock.patch.object(bus, 'spawn_stage', lambda sid, **k: calls.append(sid)):
            with self.c:
                self.c.execute("UPDATE sessions SET host='local', cwd=? WHERE session_id=?", (self.tmp.name, A))
            code, msg = bus.park(self.c, A, ['time:+3h'], 'x', 'n', allow_dirty=True)
        self.assertEqual(code, 0, msg)
        self.assertEqual(calls, [A])

    def test_park_does_not_stage_a_server_session(self):
        calls = []
        with mock.patch.object(bus, 'spawn_stage', lambda sid, **k: calls.append(sid)):
            with self.c:
                self.c.execute("UPDATE sessions SET host='server', cwd=? WHERE session_id=?", (self.tmp.name, A))
            code, msg = bus.park(self.c, A, ['time:+3h'], 'x', 'n', allow_dirty=True)
        self.assertEqual(code, 0, msg)
        self.assertEqual(calls, [])


class ClientHookStageTest(BusBase):
    def run_hook(self, payload, args=()):
        calls = []
        with mock.patch.object(bus, 'spawn_stage', lambda sid, **k: calls.append((sid, k))), \
                mock.patch.object(bus, 'outbox_append', lambda rec: None), \
                mock.patch.object(bus, 'kick_flush', lambda: None), \
                mock.patch.object(bus, 'laptop_fields', lambda p: {'cwd': '/x'}), \
                mock.patch.object(sys, 'stdin', io.StringIO(json.dumps(payload))):
            bus.client_hook(list(args))
        return calls

    def test_session_end_stages(self):
        self.assertEqual(self.run_hook({'hook_event_name': 'SessionEnd', 'session_id': A}), [(A, {'wait_close': 30})])

    def test_stop_stages_live_without_wait(self):
        self.assertEqual(self.run_hook({'hook_event_name': 'Stop', 'session_id': A}), [(A, {'wait_close': 0, 'live': True})])

    def test_post_tool_use_does_not_stage(self):  # the laptop pull stages a working session every 2 min
        p = {'hook_event_name': 'PostToolUse', 'session_id': A, 'tool_name': 'Bash'}
        self.assertEqual(self.run_hook(p), [])

    def test_taken_over_copy_stops_its_turn(self):
        p = mock.patch.dict(os.environ, {'AGENT_BUS_CLIENT_DIR': os.path.join(self.tmp.name, 'client')})
        p.start()
        self.addCleanup(p.stop)
        bus.mark_taken_over(A, 'w1:p1')
        out = io.StringIO()
        with mock.patch.object(bus, 'laptop_fields', lambda p: {'pane': 'w1:p1'}), \
                mock.patch.object(sys, 'stdout', out):
            calls = self.run_hook_raw({'hook_event_name': 'PostToolUse', 'session_id': A})
        self.assertEqual(json.loads(out.getvalue())['continue'], False)
        self.assertEqual(calls, [])  # no stage of a copy that stops
        out = io.StringIO()
        with mock.patch.object(bus, 'laptop_fields', lambda p: {'pane': 'w2:p2'}), \
                mock.patch.object(sys, 'stdout', out):
            self.run_hook_raw({'hook_event_name': 'Stop', 'session_id': A})  # a later resume in another pane
        self.assertEqual(out.getvalue(), '')

    def test_marker_cleared_on_a_laptop_resume(self):
        p = mock.patch.dict(os.environ, {'AGENT_BUS_CLIENT_DIR': os.path.join(self.tmp.name, 'client')})
        p.start()
        self.addCleanup(p.stop)
        bus.mark_taken_over(A, 'w1:p1')
        for source, stops in (('compact', True), ('resume', False)):
            out = io.StringIO()
            with mock.patch.object(bus, 'laptop_fields', lambda p: {'pane': 'w1:p1'}), \
                    mock.patch.object(sys, 'stdout', out):
                self.run_hook_raw({'hook_event_name': 'SessionStart', 'session_id': A, 'source': source})
            self.assertEqual(bool(out.getvalue()), stops, source)
        self.assertFalse(os.path.exists(bus.taken_over_marker(A)))
        out = io.StringIO()
        with mock.patch.object(bus, 'laptop_fields', lambda p: {'pane': 'w1:p1'}), mock.patch.object(sys, 'stdout', out):
            self.run_hook_raw({'hook_event_name': 'Stop', 'session_id': A})  # the resumed copy works
        self.assertEqual(out.getvalue(), '')

    def run_hook_raw(self, payload):
        calls = []
        with mock.patch.object(bus, 'spawn_stage', lambda sid, **k: calls.append((sid, k))), \
                mock.patch.object(bus, 'outbox_append', lambda rec: None), \
                mock.patch.object(bus, 'kick_flush', lambda: None), \
                mock.patch.object(sys, 'stdin', io.StringIO(json.dumps(payload))):
            bus.client_hook([])
        return calls

    def test_replayed_server_line_does_not(self):
        self.assertEqual(self.run_hook({'hook_event_name': 'SessionEnd', 'session_id': A}, ['--host', 'server']), [])
        self.assertEqual(self.run_hook({'hook_event_name': 'Stop', 'session_id': A}, ['--host', 'server']), [])

    def test_agent_machine_does_not_and_sends_its_name(self):
        recs = []
        with mock.patch.dict(os.environ, {'AGENT_BUS_ROLE': 'client', 'AGENT_BUS_HOST': 'agent-box'}), \
                mock.patch.object(bus, 'spawn_stage', lambda sid, **k: recs.append('stage')), \
                mock.patch.object(bus, 'outbox_append', recs.append), \
                mock.patch.object(bus, 'kick_flush', lambda: None), \
                mock.patch.object(bus, 'laptop_fields', lambda p: recs.append('laptop_fields') or {}), \
                mock.patch.object(sys, 'stdin', io.StringIO(json.dumps({'hook_event_name': 'SessionEnd', 'session_id': A}))):
            bus.client_hook([])
        self.assertEqual(len(recs), 1, recs)
        self.assertEqual((recs[0]['pre'], recs[0]['args']), (None, ['--host', 'agent-box']))


class StagedWakeTest(DeliverBase):
    STAGE = json.dumps({'ok': True, 'seen': '9999', 'cwd': '/w', 'path': '/p', 'size': 1, 'repos': []})

    def setUp(self):
        super().setUp()
        bus.wake = self.saved['wake']
        self.woken = []
        bus._wake_one = lambda c, sid, s, ws, *a, **k: self.woken.append(sid) or (True, 'x')
        self.polar, self.polar_rc = [], 0
        self.addCleanup(setattr, subprocess, 'run', subprocess.run)
        real_run = subprocess.run

        def fake_run(cmd, *a, **k):
            if isinstance(cmd, list) and cmd[:2] == ['/bin/sh', '-c'] and 'polar' in cmd[2]:
                self.polar.append((cmd[2], k.get('input')))
                return types.SimpleNamespace(returncode=self.polar_rc, stdout='{"id":1}', stderr='')
            return real_run(cmd, *a, **k)
        subprocess.run = fake_run

    def parked(self, sid, host='local', stage=None, met_min=1):
        self.set_session(sid, parked_at=minutes_ago(5), host=host, stage=stage, last_seen=minutes_ago(10))
        wid = self.add_wait(sid, 'task', 't-' + sid[:1], met=True)
        with self.c:
            self.c.execute('UPDATE waits SET met_at=? WHERE id=?', (minutes_ago(met_min), wid))
        return wid

    def test_server_wakes_staged_session_only(self):
        self.parked(A, stage=self.STAGE)
        self.parked(B, stage=None)
        os.environ['AGENT_BUS_ROLE'] = 'server'
        res = bus.wake(self.c, max_n=5)
        self.assertEqual(self.woken, [A])
        self.assertEqual(res, ['ok: x'])

    def test_activity_after_stage_blocks_wake(self):
        self.parked(A, stage=json.dumps(dict(json.loads(self.STAGE), seen='2000-01-01T00:00:00Z')))
        os.environ['AGENT_BUS_ROLE'] = 'server'
        self.assertEqual(bus.wake(self.c), [])
        self.assertEqual(self.woken, [])

    def test_tell_once_after_wait(self):
        self.parked(A, stage=None, met_min=20)
        self.set_session(A, title='Mi tarea')
        os.environ['AGENT_BUS_ROLE'] = 'server'
        res = bus.wake(self.c)
        self.assertEqual(self.woken, [])
        self.assertEqual(res, [f'told: {A[:8]} waits for the laptop'])
        self.assertEqual(len(self.polar), 1)
        self.assertIn('Mi tarea', self.polar[0][0])
        self.assertEqual(bus.wake(self.c), [])
        self.assertEqual(len(self.polar), 1)
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='laptop-wait'").fetchone()[0], 1)

    def test_no_card_before_the_wait_is_old(self):
        self.parked(A, stage=None, met_min=2)
        os.environ['AGENT_BUS_ROLE'] = 'server'
        self.assertEqual(bus.wake(self.c), [])
        self.assertEqual(self.polar, [])

    def test_stage_not_ok_gives_its_reason(self):
        self.parked(A, stage=json.dumps({'ok': False, 'why': 'it used the browser or the desktop', 'seen': '9999'}), met_min=20)
        os.environ['AGENT_BUS_ROLE'] = 'server'
        bus.wake(self.c)
        self.assertIn('it used the browser', self.polar[0][1])

    def test_failed_card_is_retried_only_after_the_retry_time(self):
        self.parked(A, stage=None, met_min=20)
        self.polar_rc = 1
        os.environ['AGENT_BUS_ROLE'] = 'server'
        self.assertEqual(bus.wake(self.c), [])  # the card failed: no "told"
        self.assertEqual(len(self.polar), 1)
        self.assertEqual(bus.wake(self.c), [])  # too soon
        self.assertEqual(len(self.polar), 1)
        old = minutes_ago(bus.LAPTOP_WAIT_RETRY // 60 + 2)
        with self.c:
            self.c.execute("UPDATE events SET at=? WHERE type='laptop-wait'", (old,))
        self.polar_rc = 0
        self.assertEqual(len(bus.wake(self.c)), 1)
        self.assertEqual(len(self.polar), 2)
        self.assertEqual(bus.wake(self.c), [])
        self.assertEqual(len(self.polar), 2)

    def test_one_card_per_wake(self):
        self.parked(A, stage=None, met_min=20)
        self.parked(B, stage=None, met_min=20)
        os.environ['AGENT_BUS_ROLE'] = 'server'
        self.assertEqual(len(bus.wake(self.c)), 1)
        self.assertEqual(len(self.polar), 1)
        self.assertEqual(len(bus.wake(self.c)), 1)
        self.assertEqual(len(self.polar), 2)

    def test_title_fallback(self):
        self.parked(A, stage=None, met_min=20)
        os.environ['AGENT_BUS_ROLE'] = 'server'
        bus.wake(self.c)
        self.assertIn('sesión sin título', self.polar[0][0])

    def test_wake_select_falls_back_without_stage_column(self):
        self.parked(A, stage=None)
        os.environ['AGENT_BUS_ROLE'] = 'server'
        real = self.c
        sqls = []

        class Proxy:
            first = True

            def execute(self_, sql, *a):
                sqls.append(sql)
                if self_.first:
                    self_.first = False
                    raise sqlite3.OperationalError('no such column: s.stage')
                return real.execute(sql, *a)

            def __getattr__(self_, k):
                return getattr(real, k)

            def __enter__(self_):
                return real.__enter__()

            def __exit__(self_, *a):
                return real.__exit__(*a)
        res = bus.wake(Proxy(), max_n=1)
        self.assertIn('s.stage', sqls[0])
        self.assertIn('NULL AS stage', sqls[1])
        self.assertEqual(self.woken, [])  # no stage: a laptop session stays with the laptop
        self.assertEqual(res, [])

    def test_laptop_role_unchanged(self):
        self.parked(A, stage=None)
        res = bus.wake(self.c)
        self.assertEqual(self.woken, [A])
        self.assertEqual(res, ['ok: x'])
        self.assertEqual(self.polar, [])

    def test_wake_one_gate(self):
        os.environ['AGENT_BUS_ROLE'] = 'server'
        wid = self.parked(A, stage=None)
        ws = self.c.execute('SELECT * FROM waits WHERE id=?', (wid,)).fetchall()
        ok, msg = bus.wake_one(self.c, A, ws)
        self.assertFalse(ok)
        self.assertIn('the laptop wakes it', msg)
        self.set_session(A, stage=self.STAGE)
        self.assertEqual(bus.wake_one(self.c, A, ws), (True, 'x'))
        self.assertEqual(self.woken, [A])


class WakeOneServerBranchTest(DeliverBase):
    def setUp(self):
        super().setUp()
        self.saved_mod = (bus.move_staged, bus.wake_remote)
        self.addCleanup(lambda: (setattr(bus, 'move_staged', self.saved_mod[0]), setattr(bus, 'wake_remote', self.saved_mod[1])))
        self.rem = []
        bus.wake_remote = lambda c, sid, s, ws, rt=60, poll=2, note=None: self.rem.append((sid, s['host'], note)) or (True, 'woke')
        os.environ['AGENT_BUS_ROLE'] = 'server'
        self.set_session(A, host='local', parked_at=minutes_ago(5))
        self.s = self.c.execute('SELECT * FROM sessions WHERE session_id=?', (A,)).fetchone()

    def test_moved_then_wake_remote_with_note(self):
        def mv(c, sid, s):
            self.set_session(sid, host='server')
            return True, '/w'
        bus.move_staged = mv
        self.assertEqual(bus._wake_one(self.c, A, self.s, []), (True, 'woke'))
        self.assertEqual(self.rem, [(A, 'server', bus.MOVE_NOTE)])

    def test_move_failure(self):
        bus.move_staged = lambda c, sid, s: (False, 'nope')
        ok, msg = bus._wake_one(self.c, A, self.s, [])
        self.assertFalse(ok)
        self.assertIn('nope', msg)
        self.assertEqual(self.rem, [])


# ---- slice 5b: laptop away, idle stage, takeover ---------------------------------------------------------------
class LaptopAwayTest(BusBase):
    def test_away_cases(self):
        self.assertFalse(bus.laptop_away(self.c))  # no row: old laptop code
        bus.laptop_heartbeat(self.c)
        self.assertFalse(bus.laptop_away(self.c))
        with self.c:
            self.c.execute("UPDATE machines SET seen=? WHERE name='laptop'", (bus.ago_s(bus.LAPTOP_AWAY_S + 30),))
        self.assertTrue(bus.laptop_away(self.c))
        with self.c:
            self.c.execute("UPDATE machines SET seen=? WHERE name='laptop'", (bus.ago_s(bus.LAPTOP_AWAY_S - 30),))
        self.assertFalse(bus.laptop_away(self.c))

    def test_heartbeat_keeps_one_row(self):
        bus.laptop_heartbeat(self.c)
        bus.laptop_heartbeat(self.c)
        self.assertEqual(self.c.execute("SELECT count(*) FROM machines").fetchone()[0], 1)


class StageIdleTest(BusBase):
    def setUp(self):
        super().setUp()
        self.spawned = []
        p = mock.patch.object(bus, 'spawn_stage', lambda sid, **k: self.spawned.append((sid, k)))
        p.start()
        self.addCleanup(p.stop)
        self.old = bus.ago_s(bus.IDLE_STAGE_S + 60)

    def sess(self, sid, **cols):
        cols = dict({'host': 'local', 'last_seen': self.old}, **cols)
        with self.c:
            bus.touch(self.c, sid)
            for k, v in cols.items():
                self.c.execute(f"UPDATE sessions SET {k}=? WHERE session_id=?", (v, sid))

    def ag(self, sid, status='idle', agent='claude'):
        return {'agent': agent, 'agent_status': status, 'agent_session': {'value': sid}}

    def test_picks_idle_quiet_session_with_live_true(self):
        self.sess(A)
        self.assertEqual(bus.stage_idle(self.c, agents=[self.ag(A)]), [A])
        self.assertEqual(self.spawned, [(A, {'wait_close': 0, 'live': True})])

    def test_done_status_also(self):
        self.sess(A)
        self.assertEqual(bus.stage_idle(self.c, agents=[self.ag(A, 'done')]), [A])

    def test_working_session_every_two_minutes(self):
        self.sess(A, last_seen=bus.now(), stage=json.dumps({'ok': True, 'at': bus.ago_s(30)}))
        self.assertEqual(bus.stage_idle(self.c, agents=[self.ag(A, 'working')]), [])
        self.sess(A, stage=json.dumps({'ok': True, 'at': bus.ago_s(bus.STAGE_TURN_EVERY_S + 5)}))
        self.assertEqual(bus.stage_idle(self.c, agents=[self.ag(A, 'working')]), [A])

    def test_skips(self):
        for sid, cols, ag in ((A, {'stage': json.dumps({'at': bus.now()})}, self.ag(A, 'working')),
                              (B, {}, self.ag(B, agent='codex'))):
            self.sess(sid, **cols)
            self.assertEqual(bus.stage_idle(self.c, agents=[ag]), [], sid)
        self.sess(A, parked_at=self.old)
        self.assertEqual(bus.stage_idle(self.c, agents=[self.ag(A)]), [])
        self.sess(A, parked_at=None, ended_at=self.old)
        self.assertEqual(bus.stage_idle(self.c, agents=[self.ag(A)]), [])
        self.sess(A, ended_at=None, host='server')
        self.assertEqual(bus.stage_idle(self.c, agents=[self.ag(A)]), [])
        self.sess(A, host='local', last_seen=bus.now())  # not quiet yet
        self.assertEqual(bus.stage_idle(self.c, agents=[self.ag(A)]), [])
        self.assertEqual(bus.stage_idle(self.c, agents=[self.ag('c' * 8 + '-x'), {'agent': 'claude', 'agent_status': 'idle'}]), [])
        self.assertEqual(self.spawned, [])

    def test_no_stage_when_activity_is_already_staged(self):
        self.sess(A, stage=json.dumps({'ok': True, 'seen': self.old}))
        self.assertEqual(bus.stage_idle(self.c, agents=[self.ag(A)]), [])
        self.sess(A, stage=json.dumps({'ok': True, 'seen': '2000-01-01T00:00:00Z'}))
        self.assertEqual(bus.stage_idle(self.c, agents=[self.ag(A)]), [A])

    def test_cap(self):
        ids = [f'{i:08d}-0000-0000-0000-' + '0' * 12 for i in range(4)]
        for sid in ids:
            self.sess(sid)
        out = bus.stage_idle(self.c, agents=[self.ag(s) for s in ids])
        self.assertEqual(out, ids[:bus.IDLE_STAGE_MAX])
        self.assertEqual(len(self.spawned), bus.IDLE_STAGE_MAX)


class StageLiveTest(StageBase):
    def test_live_session_stages_without_waiting(self):
        self.live = [{A}]
        ok, cwd = bus.stage_session(self.c, A, live=True)
        self.assertTrue(ok, cwd)
        self.assertEqual(self.sleeps, [])
        self.assertTrue(self.stage()['ok'])

    def test_not_live_still_refuses(self):
        self.live = [{A}]
        self.assertEqual(bus.stage_session(self.c, A), (False, 'the session still runs'))

    def test_live_lock_does_not_wait(self):
        waits = []
        real = bus._lock
        with mock.patch.object(bus, '_lock', lambda name, wait=None: waits.append(wait) or real(name, wait)), \
                mock.patch.dict(os.environ, {'AGENT_BUS_CLIENT_DIR': self.root}):
            bus.stage_session(self.c, A, wait_close=30, live=True)
            bus.stage_session(self.c, A, wait_close=30)
        self.assertEqual(waits, [0, 230])

    def test_live_lock_taken_returns_at_once(self):
        with mock.patch.object(bus, '_lock', lambda name, wait=None: None):
            self.assertEqual(bus.stage_session(self.c, A, live=True), (False, 'another stage of this session runs'))

    def test_cli_passes_live(self):
        seen = []
        with mock.patch.object(bus, 'stage_session', lambda c, sid, wc=0, **k: seen.append((sid, wc, k)) or (True, '/w')), \
                mock.patch.object(bus, 'connect', lambda: self.c):
            bus.cli(['stage', A, '--wait-close', '5', '--live'])
            bus.cli(['stage', A])
        self.assertEqual(seen, [(A, 5.0, {'live': True}), (A, 0.0, {'live': False})])


class SpawnStageLiveTest(BusBase):
    def test_live_adds_flag(self):
        os.environ.pop('AGENT_BUS_NO_MOVE')
        self.addCleanup(os.environ.__setitem__, 'AGENT_BUS_NO_MOVE', '1')
        with mock.patch.object(subprocess, 'Popen') as p:
            bus.spawn_stage(A, wait_close=0, live=True)
            bus.spawn_stage(A, wait_close=0)
        self.assertIn('--live', p.call_args_list[0][0][0])
        self.assertNotIn('--live', p.call_args_list[1][0][0])


class ReapTakenOverTest(BusBase):
    SIZE = 10

    def setUp(self):
        super().setUp()
        self.closed, self.notices, self.tsize = [], [], self.SIZE
        for name, f in (('herdr', lambda *a, **k: self.closed.append(a) or ''),
                        ('tab_of_pane', lambda pane: 't-' + pane),
                        ('laptop_polar_notice', lambda t, b, sid: self.notices.append((t, sid)) or True),
                        ('transcript_file', lambda sid: self.tfile())):
            p = mock.patch.object(bus, name, f)
            p.start()
            self.addCleanup(p.stop)
        self.f = os.path.join(self.tmp.name, 't.jsonl')
        p = mock.patch.dict(os.environ, {'AGENT_BUS_CLIENT_DIR': os.path.join(self.tmp.name, 'client')})
        p.start()
        self.addCleanup(p.stop)

    def tfile(self):
        if self.tsize is None:
            return None
        with open(self.f, 'w') as fh:  # full lines: the stage size is cut at the last newline
            fh.write('x' * (self.tsize - 1) + '\n' if self.tsize else '')
        return self.f

    def test_pull_clears_the_marker_of_a_session_back_on_the_laptop(self):
        bus.mark_taken_over(A, 'w1:p1')
        bus.mark_taken_over(B, 'w1:p2')
        with self.c:
            self.c.execute("UPDATE sessions SET host='local' WHERE session_id=?", (A,))
            self.c.execute("UPDATE sessions SET host='server' WHERE session_id=?", (B,))
        bus.clear_taken_over_markers(self.c)
        self.assertFalse(os.path.exists(bus.taken_over_marker(A)))
        self.assertTrue(os.path.exists(bus.taken_over_marker(B)))

    def taken(self, sid=A, pane='w1:p1', host='server', size=SIZE):
        with self.c:
            self.c.execute("UPDATE sessions SET host=?, stage=? WHERE session_id=?",
                           (host, json.dumps({'ok': True, 'size': size}), sid))
            self.c.execute("INSERT INTO events VALUES(?,?,?,?)",
                           (bus.ago_s(60), sid, 'taken-over', json.dumps({'pane': pane})))

    def ag(self, sid=A, pane='w1:p1', status='idle'):
        return {'agent': 'claude', 'agent_status': status, 'pane_id': pane, 'terminal_title_stripped': 'Mi tarea',
                'agent_session': {'value': sid}}

    def events(self, typ):
        return self.c.execute("SELECT * FROM events WHERE type=?", (typ,)).fetchall()

    def test_match_closes(self):
        self.taken()
        self.assertEqual(bus.reap_taken_over(self.c, agents=[self.ag()]), [A])
        self.assertEqual(self.closed, [('tab', 'close', 't-w1:p1')])
        ev = self.events('laptop-copy-closed')
        self.assertEqual(json.loads(ev[0]['data']), {'pane': 'w1:p1', 'tab': 't-w1:p1'})
        self.assertEqual(self.notices, [])

    def test_done_status_closes(self):
        self.taken()
        self.assertEqual(bus.reap_taken_over(self.c, agents=[self.ag(status='done')]), [A])

    def test_closes_once(self):
        self.taken()
        bus.reap_taken_over(self.c, agents=[self.ag()])
        self.assertEqual(bus.reap_taken_over(self.c, agents=[self.ag()]), [])
        self.assertEqual(len(self.closed), 1)
        self.assertEqual(len(self.events('laptop-copy-closed')), 1)

    def test_other_pane_is_skipped(self):
        self.taken(pane='w1:p1')
        self.assertEqual(bus.reap_taken_over(self.c, agents=[self.ag(pane='w9:p9')]), [])
        self.assertEqual((self.closed, self.notices, self.events('two-copies')), ([], [], []))

    def test_not_taken_over_or_not_server_is_skipped(self):
        self.taken(A, host='server')
        with self.c:
            self.c.execute("DELETE FROM events")
        self.assertEqual(bus.reap_taken_over(self.c, agents=[self.ag()]), [])  # server session, no event
        self.taken(B, host='local')
        self.assertEqual(bus.reap_taken_over(self.c, agents=[self.ag(B)]), [])  # event but host local
        self.assertEqual(bus.reap_taken_over(self.c, agents=[self.ag('z' * 8)]), [])
        self.assertEqual((self.closed, self.notices), ([], []))

    def test_working_copy_is_stopped_with_one_card_that_names_the_folder(self):
        # race 3: server could not reach the laptop, the laptop was fine and went on; at reconnect the bus has
        # a taken-over event: the laptop copy stops, also mid-turn, and its folder stays as it is
        self.taken()
        with self.c:
            self.c.execute("UPDATE sessions SET cwd=?, title='Mi tarea' WHERE session_id=?", ('/w/demo', A))
        self.assertEqual(bus.reap_taken_over(self.c, agents=[self.ag(status='working')]), [A])
        self.assertEqual(self.closed, [('tab', 'close', 't-w1:p1')])
        self.assertEqual(len(self.notices), 1)
        self.assertEqual(self.notices[0][1], A)
        ev = json.loads(self.events('laptop-copy-closed')[0]['data'])
        self.assertTrue(ev['used'])
        self.assertTrue(bus.taken_over_here(A, 'w1:p1'))
        self.assertFalse(bus.taken_over_here(A, 'w9:p9'))
        bus.reap_taken_over(self.c, agents=[self.ag(status='working')])
        self.assertEqual((len(self.notices), len(self.closed)), (1, 1))

    def test_card_names_the_laptop_folder(self):
        self.taken()
        bodies = []
        with mock.patch.object(bus, 'laptop_polar_notice', lambda t, b, sid: bodies.append(b) or True), \
                mock.patch.object(bus, 'stage_of', lambda s: {'size': self.SIZE, 'cwd': '/w/demo'}):
            bus.reap_taken_over(self.c, agents=[self.ag(status='working')])
        self.assertIn('/w/demo', bodies[0])

    def test_size_differs_is_stopped_with_one_card(self):
        self.taken()
        self.tsize = self.SIZE + 5
        self.assertEqual(bus.reap_taken_over(self.c, agents=[self.ag()]), [A])
        self.assertEqual(len(self.closed), 1)
        self.assertEqual(len(self.notices), 1)
        bus.reap_taken_over(self.c, agents=[self.ag()])
        self.assertEqual(len(self.notices), 1)

    def test_missing_transcript_is_stopped_with_one_card(self):
        self.taken()
        self.tsize = None
        bus.reap_taken_over(self.c, agents=[self.ag()])
        self.assertEqual(len(self.notices), 1)
        self.assertEqual(len(self.closed), 1)

    def test_no_tab_found_still_logs_event(self):
        self.taken()
        with mock.patch.object(bus, 'tab_of_pane', lambda pane: None):
            self.assertEqual(bus.reap_taken_over(self.c, agents=[self.ag()]), [A])
        self.assertEqual(self.closed, [])
        self.assertEqual(len(self.events('laptop-copy-closed')), 1)

    def test_panes_filter(self):
        self.taken()
        self.assertEqual(bus.reap_taken_over(self.c, {A: 'w2:p2'}, agents=[self.ag()]), [])
        self.assertEqual(bus.reap_taken_over(self.c, {A: 'w1:p1'}, agents=[self.ag()]), [A])

    def test_lists_herdr_agents_by_default(self):
        self.taken()
        with mock.patch.object(bus, 'herdr_json', lambda *a: {'agents': [self.ag()]}):
            self.assertEqual(bus.reap_taken_over(self.c), [A])


class TakeOverTest(BusBase):
    D = {'id': 7}

    def s(self):
        return self.c.execute("SELECT * FROM sessions WHERE session_id=?", (A,)).fetchone()

    def set(self, **cols):
        with self.c:
            for k, v in cols.items():
                self.c.execute(f"UPDATE sessions SET {k}=? WHERE session_id=?", (v, A))

    def test_takes_a_live_laptop_session_once(self):
        self.set(host='local', pane='w1:p1')
        self.assertTrue(bus.take_over(self.c, A, self.s(), self.D))
        self.assertIsNotNone(self.s()['ended_at'])
        ev = self.c.execute("SELECT data FROM events WHERE type='taken-over'").fetchall()
        self.assertEqual(len(ev), 1)
        self.assertEqual(json.loads(ev[0]['data']), {'delivery': 7, 'pane': 'w1:p1'})
        self.assertFalse(bus.take_over(self.c, A, self.s(), self.D))  # already ended
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='taken-over'").fetchone()[0], 1)

    def test_null_host_counts_as_local(self):
        self.set(host=None)
        self.assertTrue(bus.take_over(self.c, A, self.s(), self.D))

    def test_refuses(self):
        s = self.s()
        for cols in ({'host': 'server'}, {'host': 'local', 'parked_at': bus.now()}, {'parked_at': None, 'ended_at': bus.now()}):
            self.set(**cols)
            self.assertFalse(bus.take_over(self.c, A, s, self.D), cols)
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='taken-over'").fetchone()[0], 0)


class LostTakeoverTest(DeliverBase):
    """Slice 3: with no laptop heartbeat for laptop_lost_s(), server takes over the working staged laptop sessions."""

    def setUp(self):
        super().setUp()
        os.environ['AGENT_BUS_ROLE'] = 'server'
        self.cards = []
        p = mock.patch.object(bus, 'polar_notice', lambda t, b, sid, silent=True: self.cards.append((t, b, sid)) or True)
        p.start()
        self.addCleanup(p.stop)
        self.tfile = os.path.join(self.tmp.name, 't.jsonl')
        Path(self.tfile).write_text('{"type":"user"}\n')
        self.stage = {'ok': True, 'seen': minutes_ago(25), 'cwd': '/w/demo', 'path': self.tfile,
                      'size': os.path.getsize(self.tfile), 'repos': []}
        self.set_session(A, host='local', pane='w4:p1', title='Tarea A', stage=json.dumps(self.stage),
                         last_seen=minutes_ago(20), ended_at=None, parked_at=None)
        self.set_session(B, host='server')
        self.online = True
        p = mock.patch.object(bus, 'server_online', lambda timeout=5: self.online)
        p.start()
        self.addCleanup(p.stop)
        self.moves = True
        self.during_wake = None

        def wake(c, n=2, only=None, **kw):
            if self.during_wake:
                self.during_wake()
            res = self.fake_wake(c, n, only, **kw)
            if self.moves:
                self.set_session(only, host='server')
            return res
        bus.wake = wake
        self.lost()

    def lost(self, minutes=20, status=None, up=60):
        """The last laptop heartbeat `minutes` ago with Herdr status `status` ({sid: status}; default A working),
        server up for `up` minutes."""
        st = {A: 'working'} if status is None else status
        with self.c:
            self.c.execute("DELETE FROM machines")
            self.c.execute("INSERT INTO machines(name, seen, data) VALUES('laptop', ?, ?)",
                           (minutes_ago(minutes), json.dumps({'at': minutes_ago(minutes), 'status': st})))
            self.c.execute("INSERT INTO machines(name, seen, data) VALUES(?, ?, ?)",
                           (bus.SERVER_TICK_NAME, bus.now(), json.dumps({'up_since': minutes_ago(up)})))

    def s(self, sid=A):
        return self.c.execute("SELECT * FROM sessions WHERE session_id=?", (sid,)).fetchone()

    def evs(self, typ, sid=A):
        return [json.loads(r['data'] or '{}') for r in
                self.c.execute("SELECT data FROM events WHERE session_id=? AND type=?", (sid, typ))]

    def test_a_session_with_a_recent_browser_call_moves_when_its_tie_is_over(self):
        self.set_session(A, stage=json.dumps({**self.stage, 'browser_until': bus.ago_s(-3600)}))
        out = bus.take_over_lost(self.c)
        self.assertIn('later: aaaaaaaa', out[0])
        self.assertIn('browser', out[0])
        self.assertEqual((self.s()['host'], self.evs('lost-stay'), self.evs('taken-over')), ('local', [], []))
        # one card: it says that the session moves later, and when
        self.assertEqual(len(self.cards), 1)
        self.assertIn(f'Pasan después:\n- Tarea A: usó el navegador hace poco; pasa a {bus.SERVER_LABEL} después de las', self.cards[0][1])
        bus.take_over_lost(self.c)
        self.assertEqual(len(self.cards), 1)
        # the tie is over: the next tick takes the session over
        self.set_session(A, stage=json.dumps({**self.stage, 'browser_until': bus.ago_s(5)}))
        out = bus.take_over_lost(self.c)
        self.assertIn('moved: ', out[0])
        self.assertEqual(self.s()['host'], 'server')
        self.assertEqual(len(self.cards), 1)

    def assertStaysValid(self):
        s = self.s()
        self.assertEqual((s['host'], s['ended_at'], s['parked_at']), ('local', None, None))
        self.assertEqual(json.loads(s['stage'])['seen'], self.stage['seen'])
        self.assertEqual(self.c.execute("SELECT count(*) FROM waits WHERE session_id=? AND cancelled_at IS NULL",
                                        (A,)).fetchone()[0], 0)

    def test_lost_s_default_env_and_floor(self):
        with mock.patch.dict(os.environ, {'AGENT_BUS_LAPTOP_LOST_S': ''}):
            self.assertEqual(bus.laptop_lost_s(), 900)
        with mock.patch.dict(os.environ, {'AGENT_BUS_LAPTOP_LOST_S': '1200'}):
            self.assertEqual(bus.laptop_lost_s(), 1200)
        with mock.patch.dict(os.environ, {'AGENT_BUS_LAPTOP_LOST_S': '60'}):
            self.assertEqual(bus.laptop_lost_s(), bus.LAPTOP_AWAY_S)
        with mock.patch.dict(os.environ, {'AGENT_BUS_LAPTOP_LOST_S': 'x'}):
            self.assertEqual(bus.laptop_lost_s(), 900)

    def test_mid_turn_session_moves_with_one_card(self):
        out = bus.take_over_lost(self.c)
        self.assertEqual(len(out), 1, out)
        self.assertTrue(out[0].startswith('moved: '), out)
        self.assertEqual(self.s()['host'], 'server')
        self.assertEqual(self.wake_calls, [(1, A)])
        ev = self.evs('taken-over')
        self.assertEqual((ev[0]['reason'], ev[0]['work'], ev[0]['pane']), ('laptop-lost', 'mid-turn', 'w4:p1'))
        w = self.c.execute("SELECT * FROM waits WHERE session_id=?", (A,)).fetchone()
        text = json.loads(w['met_by'])['summary']
        for part in ('The laptop went away at', 'last turn was cut', 'agent-bus note', 'git status', 'polar handoff'):
            self.assertIn(part, text)
        self.assertEqual(len(self.cards), 1)
        self.assertIn('Tarea A', self.cards[0][1])
        self.assertIn('/w/demo', self.cards[0][1])
        self.assertEqual(bus.take_over_lost(self.c), [])
        self.assertEqual(len(self.cards), 1)

    def test_uses_the_real_wake_path(self):
        bus.wake = self.saved['wake']
        moved = []

        def wake_one(c, sid, s, ws, *a, **k):
            self.assertTrue(bus.staged_ok(s))  # the takeover made its stage the last activity
            moved.append(sid)
            self.set_session(sid, host='server')
            return True, 'x'
        bus._wake_one = wake_one
        bus.take_over_lost(self.c)
        self.assertEqual(moved, [A])
        self.assertEqual(self.s()['host'], 'server')

    def test_idle_session_stays(self):
        for status in ({A: 'idle'}, {A: 'done'}, {A: 'blocked'}, {}):  # done: a mid-turn hook came before it
            self.lost(status=status)
            self.assertEqual(bus.take_over_lost(self.c), [], status)
            self.assertEqual((self.wake_calls, self.cards), ([], []))
            self.assertIsNone(self.s()['ended_at'])

    def test_no_status_stays(self):
        with self.c:  # a heartbeat of an older laptop agent-bus: no data
            self.c.execute("UPDATE machines SET data=NULL WHERE name='laptop'")
        self.assertEqual(bus.take_over_lost(self.c), [])
        self.assertEqual(self.wake_calls, [])

    def test_met_wait_or_queued_message_is_work(self):
        self.lost(status={})
        self.add_wait(A, 'task', 't1', met=True)
        bus.take_over_lost(self.c)
        self.assertEqual(self.evs('taken-over')[0]['work'], 'a met wait')
        self.set_session(B, host='local', stage=json.dumps(self.stage), last_seen=minutes_ago(20),
                         ended_at=None, parked_at=None)
        bus.delivery_add(self.c, B, 'hello')
        self.lost(21, status={})  # a new loss
        bus.take_over_lost(self.c)
        self.assertEqual(self.evs('taken-over', B)[0]['work'], 'a queued message')

    def test_not_staged_stays_and_the_card_says_why(self):
        self.set_session(A, stage=json.dumps({'ok': False, 'why': 'browser use'}))
        out = bus.take_over_lost(self.c)
        self.assertIn('stays on the laptop', out[0])
        self.assertEqual(self.wake_calls, [])
        self.assertEqual(len(self.cards), 1)
        self.assertIn('browser use', self.cards[0][1])
        self.assertEqual(self.s()['host'], 'local')

    def test_old_sessions_and_server_sessions_are_not_candidates(self):
        self.set_session(A, last_seen=minutes_ago(9 * 60))
        self.assertEqual(bus.take_over_lost(self.c), [])
        self.assertEqual(self.wake_calls, [])

    def test_race1_laptop_back_just_before_lost_time(self):
        self.lost(14)  # away, not lost
        self.assertEqual(bus.take_over_lost(self.c), [])
        self.assertEqual((self.wake_calls, self.cards), ([], []))

    def test_race1_laptop_back_while_the_tick_runs(self):
        real = bus.lost_work

        def back(c, s, status=None):
            self.lost(0)  # the heartbeat comes between the read and the write
            return real(c, s, status)
        with mock.patch.object(bus, 'lost_work', back):
            out = bus.take_over_lost(self.c)
        self.assertIn('the laptop is back', out[0])
        self.assertStaysValid()
        self.assertEqual(self.wake_calls, [])

    def test_race2_laptop_back_while_move_staged_runs(self):
        bus.wake = self.saved['wake']
        bus._wake_one = self.saved['_wake_one']

        def prepare(repos, before_each=None, live=()):
            # the laptop returns: its hook touches the row (last_seen up, ended_at cleared) during the prepare
            bus.touch(self.c, A, bus.now())
            return True, None
        with mock.patch.object(bus, 'prepare_repos', prepare):
            out = bus.take_over_lost(self.c)
        self.assertTrue(out[0].startswith('failed: '), out)
        s = self.s()
        self.assertEqual((s['host'], s['ended_at'], s['parked_at']), ('local', None, None))
        self.assertEqual(self.tmux_calls, [])
        self.assertEqual(len(self.evs('lost-takeover-failed')), 1)
        self.assertEqual(len(self.cards), 1)
        self.assertIn('No pasaron', self.cards[0][1])

    def test_race4_failed_takeover_keeps_the_session_valid(self):
        self.moves = False
        self.wake_res = ['failed: ssh/tmux failed on server']
        out = bus.take_over_lost(self.c)
        self.assertIn('ssh/tmux failed', out[0])
        self.assertStaysValid()
        self.assertEqual(len(self.evs('lost-takeover-failed')), 1)
        self.assertEqual(len(self.cards), 1)
        self.assertIn('ssh/tmux failed', self.cards[0][1])
        self.assertIn('0 de 1', self.cards[0][0])
        # the laptop copy goes on normally when the laptop returns
        bus.hook(json.dumps({'hook_event_name': 'UserPromptSubmit', 'session_id': A}), pre={'pane': 'w4:p1'}, c=self.c)
        s = self.s()
        self.assertEqual((s['host'], s['ended_at']), ('local', None))
        self.assertIsNotNone(s['last_prompt_at'])
        self.assertEqual(bus.take_over_lost(self.c), [])  # one try per loss

    def test_race4_exception_in_the_wake_goes_back(self):
        def boom():
            raise RuntimeError('disk full')
        self.during_wake = boom
        out = bus.take_over_lost(self.c)
        self.assertIn('disk full', out[0])
        self.assertStaysValid()

    def test_budget_full_waits_for_the_next_tick_and_one_card(self):
        os.environ['AGENT_BUS_RESUME_BUDGET'] = '1'
        self.addCleanup(os.environ.__setitem__, 'AGENT_BUS_RESUME_BUDGET', '0')
        with self.c:
            self.c.execute("INSERT INTO events VALUES(?,?,?,?)", (bus.now(), B, 'wake', '{}'))
        out = bus.take_over_lost(self.c)
        self.assertIn('later:', out[0])
        self.assertEqual((self.wake_calls, self.cards), ([], []))
        self.assertIsNone(self.s()['ended_at'])
        with self.c:
            self.c.execute("DELETE FROM events WHERE type='wake'")
        bus.take_over_lost(self.c)
        self.assertEqual(self.s()['host'], 'server')
        self.assertEqual(len(self.cards), 1)

    def test_hook_records_the_last_prompt(self):
        bus.hook(json.dumps({'hook_event_name': 'Stop', 'session_id': B}), host='server', c=self.c)
        self.assertIsNone(self.s(B)['last_prompt_at'])
        bus.hook(json.dumps({'hook_event_name': 'UserPromptSubmit', 'session_id': B}), host='server', c=self.c)
        at = self.s(B)['last_prompt_at']
        self.assertIsNotNone(at)
        bus.hook(json.dumps({'hook_event_name': 'Stop', 'session_id': B}), host='server', c=self.c)
        self.assertEqual(self.s(B)['last_prompt_at'], at)

    def test_server_restart_with_an_old_heartbeat_waits_for_lost_s_of_uptime(self):
        self.lost(20, up=5)  # server was down: it saw the laptop for 5 min only
        self.assertEqual(bus.take_over_lost(self.c), [])
        self.assertEqual((self.wake_calls, self.cards), ([], []))
        self.lost(20, up=16)
        self.assertTrue(bus.take_over_lost(self.c)[0].startswith('moved: '))

    def test_server_tick_resets_up_since_after_a_gap(self):
        with self.c:
            self.c.execute("DELETE FROM machines WHERE name=?", (bus.SERVER_TICK_NAME,))
        bus.server_tick(self.c)
        up = json.loads(self.c.execute("SELECT data FROM machines WHERE name=?",
                                       (bus.SERVER_TICK_NAME,)).fetchone()['data'])['up_since']
        with self.c:  # a normal tick keeps it
            self.c.execute("UPDATE machines SET seen=?, data=? WHERE name=?",
                           (minutes_ago(1), json.dumps({'up_since': minutes_ago(30)}), bus.SERVER_TICK_NAME))
        bus.server_tick(self.c)
        data = lambda: json.loads(self.c.execute("SELECT data FROM machines WHERE name=?",
                                                 (bus.SERVER_TICK_NAME,)).fetchone()['data'])['up_since']
        self.assertLess(data(), minutes_ago(29))
        with self.c:  # no tick for 10 min (server slept or was down): a new start
            self.c.execute("UPDATE machines SET seen=? WHERE name=?", (minutes_ago(10), bus.SERVER_TICK_NAME))
        bus.server_tick(self.c)
        self.assertGreaterEqual(data(), up)

    def test_a_laptop_hook_inside_the_window_is_not_lost(self):
        self.set_session(B, host='local', last_seen=minutes_ago(3), ended_at=minutes_ago(3))
        self.assertEqual(bus.take_over_lost(self.c), [])
        self.assertEqual(self.wake_calls, [])

    def test_offline_server_does_nothing(self):
        self.online = False
        self.assertEqual(bus.take_over_lost(self.c), [])
        self.assertEqual((self.wake_calls, self.cards), ([], []))
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE session_id=?", (A,)).fetchone()[0],
                         self.c.execute("SELECT count(*) FROM events WHERE session_id=? AND type NOT IN "
                                        "('taken-over', 'lost-stay', 'lost-takeover-failed')", (A,)).fetchone()[0])
        self.online = True
        self.assertTrue(bus.take_over_lost(self.c)[0].startswith('moved: '))

    def test_stage_older_than_the_last_prompt_stays(self):
        self.set_session(A, last_prompt_at=minutes_ago(22))  # the stage is 25 min old
        out = bus.take_over_lost(self.c)
        self.assertIn('stays on the laptop', out[0])
        self.assertEqual(self.wake_calls, [])
        self.assertIn('new message after its last saved point', self.evs('lost-stay')[0]['why'])
        self.assertEqual(len(self.cards), 1)
        self.assertIn('new message after its last saved point', self.cards[0][1])
        self.set_session(A, last_prompt_at=minutes_ago(30))  # older than the stage: it goes
        with self.c:
            self.c.execute("DELETE FROM events WHERE type='lost-stay'")
        self.assertTrue(bus.take_over_lost(self.c)[0].startswith('moved: '))

    def test_one_takeover_per_tick(self):
        C = 'c' * 8 + '-0000-0000-0000-' + '0' * 12
        bus.touch(self.c, C)
        self.set_session(C, host='local', pane='w4:p3', title='Tarea C', stage=json.dumps(self.stage),
                         last_seen=minutes_ago(21), ended_at=None, parked_at=None)
        self.lost(status={A: 'working', C: 'working'})
        out = bus.take_over_lost(self.c)
        self.assertEqual([x.split(':')[0] for x in out], ['moved'], out)
        self.assertEqual(self.wake_calls, [(1, A)])
        self.assertEqual(self.cards, [])  # C is left: no card yet
        out = bus.take_over_lost(self.c)
        self.assertEqual(self.wake_calls, [(1, A), (1, C)])
        self.assertEqual(len(self.cards), 1)
        self.assertEqual(bus.take_over_lost(self.c), [])

    def test_a_stage_that_ends_after_the_takeover_changes_nothing(self):
        st = dict(self.stage, taking=bus.now())
        self.set_session(A, stage=json.dumps(st))
        os.environ['AGENT_BUS_ROLE'] = 'local'
        with mock.patch.object(bus, 'move_checks', lambda cwd, sid, snap=False, browser=True: ({'cwd': '/w/demo'}, [], None)), \
                mock.patch.object(bus, 'transcript_file', lambda sid: self.tfile), \
                mock.patch.object(bus, 'stage_transcript', lambda sid, f: os.path.getsize(f)), \
                mock.patch.object(bus, '_lock', lambda name, wait=None: 1), \
                mock.patch.object(bus.os, 'close', lambda fd: None):
            self.assertEqual(bus._stage_session(self.c, A, 0, 0, live=True), (False, 'not a laptop session'))
        self.assertEqual(json.loads(self.s()['stage']), st)

    def test_snapshot_moves_through_take_over_lost(self):
        """A real temp repo: dirty laptop tree -> snapshot bundle -> takeover -> the same tree at the same path."""
        root = os.path.realpath(self.tmp.name)
        env = dict(os.environ, GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@t', GIT_COMMITTER_NAME='t',
                   GIT_COMMITTER_EMAIL='t@t', GIT_CONFIG_GLOBAL='/dev/null')

        def g(*a, cwd=root):
            return subprocess.run(['git', '-c', 'init.defaultBranch=main', *a], cwd=cwd, env=env, check=True,
                                  capture_output=True, text=True).stdout.strip()
        origin, top = os.path.join(root, 'gh', 'demo.git'), os.path.join(root, 'work', 'demo')
        os.makedirs(os.path.dirname(origin))
        g('init', '-q', '--bare', origin)
        g('clone', '-q', origin, top)
        Path(top, 'a.txt').write_text('a')
        g('add', '.', cwd=top); g('commit', '-qm', 'a', cwd=top); g('push', '-q', 'origin', 'HEAD:main', cwd=top)
        Path(top, 'a.txt').write_text('a2')  # dirty
        Path(top, 'n.txt').write_text('new')  # untracked
        r = {'main': top, 'top': top, 'slug': 'server:gh/demo.git', 'branch': 'main', 'sha': g('rev-parse', 'HEAD', cwd=top)}
        with mock.patch.dict(os.environ, {'AGENT_BUS_CLIENT_DIR': os.path.join(root, 'client')}):
            snap, why = bus.snapshot_repo(A, r, 0)
        self.assertIsNotNone(snap, why)
        os.rename(top, top + '.laptop')  # server has no copy at this path yet
        self.set_session(A, stage=json.dumps(dict(self.stage, cwd=top, repos=[dict(r, snap=snap)])))
        bus.wake, bus._wake_one = self.saved['wake'], self.saved['_wake_one']

        def ssh(cmd, timeout=40):  # server is this machine: the prepare runs for real, tmux is a stub
            self.ssh_calls.append(cmd)
            if cmd.startswith('bash -c'):
                p = subprocess.run(['/bin/sh', '-c', cmd], capture_output=True, text=True, timeout=timeout,
                                   env=dict(env, HOME=root))
                return p.returncode, p.stdout
            return 0, self.tmux_alive
        bus.ssh = ssh
        with mock.patch.object(bus, 'claude_bin', lambda: 'claude', create=True):
            out = bus.take_over_lost(self.c)
        self.assertTrue(out[0].startswith('moved: '), (out, self.evs('stage-failed')))
        self.assertEqual(self.s()['host'], 'server')
        self.assertEqual((Path(top, 'a.txt').read_text(), Path(top, 'n.txt').read_text()), ('a2', 'new'))
        self.assertEqual(g('rev-parse', 'HEAD', cwd=top), r['sha'])

    def test_a_moved_session_keeps_no_taking_and_can_stage_again_on_the_laptop(self):
        bus.wake, bus._wake_one = self.saved['wake'], self.saved['_wake_one']
        with mock.patch.object(bus, 'prepare_repos', lambda repos, before_each=None, live=(): (True, None)):
            out = bus.take_over_lost(self.c)
        self.assertTrue(out[0].startswith('moved: '), out)
        self.assertEqual(self.s()['host'], bus.SERVER_LABEL)
        self.assertNotIn('taking', json.loads(self.s()['stage']))
        self.set_session(A, host='local', ended_at=None)  # a later resume on the laptop
        os.environ['AGENT_BUS_ROLE'] = 'local'
        with mock.patch.object(bus, 'move_checks', lambda cwd, sid, snap=False, browser=True: ({'cwd': '/w/demo'}, [], None)), \
                mock.patch.object(bus, 'transcript_file', lambda sid: self.tfile), \
                mock.patch.object(bus, 'stage_transcript', lambda sid, f: os.path.getsize(f)):
            self.assertEqual(bus._stage_session(self.c, A, 0, 0, live=True), (True, '/w/demo'))
        self.assertTrue(json.loads(self.s()['stage'])['ok'])

    def test_pull_runs_it_on_the_server(self):
        out = bus.pull(self.c)
        self.assertTrue(any(x.startswith('moved: ') for x in out), out)
        self.assertEqual(self.s()['host'], 'server')


class MoveAllTest(DeliverBase):
    """Slice 4: `agent-bus move-all` on the laptop, `take-over` on server."""

    def setUp(self):
        super().setUp()
        self.tfile = os.path.join(self.tmp.name, 't.jsonl')
        Path(self.tfile).write_text('{"type":"user"}\n')
        self.stage = {'ok': True, 'seen': minutes_ago(1), 'cwd': '/w/demo', 'path': self.tfile,
                      'size': os.path.getsize(self.tfile), 'repos': []}
        for sid, title in ((A, 'Tarea A'), (B, 'Tarea B')):
            self.set_session(sid, host='local', pane='w4:p1' if sid == A else 'w4:p2', title=title,
                             stage=json.dumps(self.stage), last_seen=bus.now(), ended_at=None, parked_at=None)

        def wake(c, n=2, only=None, **kw):
            self.wake_kw = kw
            res = self.fake_wake(c, n, only, **kw)
            self.set_session(only, host='server')
            return res
        bus.wake = wake
        self.staged, self.asked = [], []
        p = [mock.patch.object(bus, 'live_agent_sessions', lambda: {A, B}),
             mock.patch.object(bus, 'stage_session', self.fake_stage),
             mock.patch.object(bus, 'laptop_only_use', lambda sid: '')]
        for x in p:
            x.start()
            self.addCleanup(x.stop)
        bus.ssh = self.fake_ssh
        self.refuse = {}

    def fake_stage(self, c, sid, wait_close=0, poll=3, live=False):
        self.assertTrue(live)
        self.staged.append(sid)
        if sid in self.refuse:
            return False, self.refuse[sid]
        return True, '/w/demo'

    def fake_ssh(self, cmd, timeout=40):
        """server answers `take-over SID` in-process."""
        sid = shlex.split(cmd)[-1]
        self.asked.append(sid)
        os.environ['AGENT_BUS_ROLE'] = 'server'
        try:
            ok, msg = bus.take_over_now(self.c, sid, idle=' --idle ' in cmd)
        finally:
            os.environ['AGENT_BUS_ROLE'] = 'local'
        return (0 if ok else 1), ('moved: ' if ok else 'refused: ') + msg + '\n'

    def s(self, sid=A):
        return self.c.execute("SELECT * FROM sessions WHERE session_id=?", (sid,)).fetchone()

    def test_take_over_now_moves_a_fresh_staged_session_at_once(self):
        ok, msg = bus.take_over_now(self.c, A)  # the laptop is here: no lost check; mid-turn after the stage is fine
        self.assertTrue(ok, msg)
        self.assertEqual(self.s()['host'], 'server')
        self.assertTrue(self.wake_kw.get('ignore_budget'))
        ev = json.loads(self.c.execute("SELECT data FROM events WHERE session_id=? AND type='taken-over'",
                                       (A,)).fetchone()[0])
        self.assertEqual(ev['reason'], 'move-all')
        w = self.c.execute("SELECT met_by FROM waits WHERE session_id=?", (A,)).fetchone()
        self.assertIn('move-all', json.loads(w[0])['summary'])
        self.assertEqual(bus.take_over_now(self.c, A), (True, 'already on server (task-waaaaaaaa)'))

    def test_take_over_now_refusals(self):
        self.set_session(A, stage=json.dumps(dict(self.stage, seen=minutes_ago(30))))
        self.assertEqual(bus.take_over_now(self.c, A), (False, 'its stage is old'))
        self.set_session(A, stage=json.dumps({'ok': False, 'why': 'it used the browser or the desktop'}))
        self.assertEqual(bus.take_over_now(self.c, A), (False, 'it used the browser or the desktop'))
        self.set_session(A, ended_at=bus.now())
        self.assertIn('closed or parked', bus.take_over_now(self.c, A)[1])
        self.assertEqual(bus.take_over_now(self.c, 'nope'), (False, 'unknown session'))
        self.assertEqual(self.wake_calls, [])

    def test_take_over_now_failed_wake_keeps_the_laptop_session(self):
        bus.wake = lambda c, n=2, only=None, **kw: ['failed: ssh/tmux failed on server']
        ok, msg = bus.take_over_now(self.c, A)
        self.assertFalse(ok)
        self.assertIn('ssh/tmux failed', msg)
        s = self.s()
        self.assertEqual((s['host'], s['ended_at'], s['parked_at']), ('local', None, None))

    def test_move_all_moves_each_live_session_and_the_caller_last(self):
        self.refuse[B] = 'it used the browser or the desktop'
        rows = bus.move_all(self.c, me=A)
        self.assertEqual(self.staged, [B, A])  # the caller goes last
        self.assertEqual(self.asked, [A])
        self.assertEqual(rows[0], (B[:8], 'Tarea B', 'refused: it used the browser or the desktop. Fix: finish the '
                                   'browser step on the laptop, or give it away with `polar handoff`'))
        self.assertEqual(rows[1], (A[:8], 'Tarea A', 'moved to task-waaaaaaaa'))
        self.assertEqual(self.s()['host'], 'server')
        self.assertEqual(self.s(B)['host'], 'local')

    def test_move_all_server_refusal_reaches_the_table(self):
        self.set_session(B, stage=json.dumps(dict(self.stage, seen=minutes_ago(30))))
        rows = dict((r[0], r[2]) for r in bus.move_all(self.c, [B]))
        self.assertEqual(rows[B[:8]], 'refused: its stage is old. Fix: fix the reason, then run move-all again')

    def test_move_all_named_sessions_that_cannot_move(self):
        self.set_session(B, host='server')
        rows = bus.move_all(self.c, [B, 'feedbeef'])
        self.assertEqual([r[2] for r in rows], ['refused: already on server', 'refused: unknown session'])
        self.assertEqual(self.staged, [])

    def test_dry_run_stages_nothing(self):
        with mock.patch.object(bus, 'laptop_only_use', lambda sid: 'it used files in ~/Downloads' if sid == B else ''):
            rows = bus.move_all(self.c, dry=True, me=A)
        self.assertEqual((self.staged, self.asked), ([], []))
        self.assertEqual([r[2] for r in rows], [
            'refused: it used files in ~/Downloads. Fix: move those files into the repo, or finish that step on the '
            'laptop', 'would stage and move (this session, last)'])

    def test_dry_run_gives_the_answer_of_a_stage(self):
        # The dry run uses the stage checks (repo state too), not only the browser and file check.
        seen = []

        def checks(cwd, sid, snap=False):
            seen.append((sid, snap))
            return (None, None, '~/demo: not a git repo') if sid == B else ({'cwd': cwd}, [], None)
        with mock.patch.object(bus, 'move_checks', checks):
            rows = dict((r[0], r[2]) for r in bus.move_all(self.c, dry=True))
        self.assertEqual(sorted(seen), [(A, True), (B, True)])
        self.assertEqual(rows, {A[:8]: 'would stage and move', B[:8]: 'refused: ~/demo: not a git repo. Fix: start '
                                'the session in a repo folder, in ~/work or in ~/personal'})
        self.assertEqual((self.staged, self.asked), ([], []))

    def test_fix_is_empty_when_the_reason_says_it(self):
        self.assertEqual(bus.move_fix('untracked secret-looking file .env (add it to .gitignore, or move it out of '
                                      'the repo)'), '')
        self.assertEqual(bus.move_fix('uncommitted changes'), 'fix the reason, then run move-all again')

    def test_reap_after_move_all_sends_no_card(self):
        bus.take_over_now(self.c, A)
        cards = []
        Path(self.tfile).write_text('{"type":"user"}\n{"type":"assistant"}\n')  # used after the stage
        with mock.patch.object(bus, 'laptop_polar_notice', lambda *a: cards.append(a)), \
                mock.patch.object(bus, 'transcript_file', lambda sid: self.tfile), \
                mock.patch.object(bus, 'tab_of_pane', lambda p: None):
            out = bus.reap_taken_over(self.c, agents=[{'agent_session': {'value': A}, 'pane_id': 'w4:p1',
                                                      'agent_status': 'working'}])
        self.assertEqual((out, cards), ([A], []))
        self.assertTrue(bus.taken_over_here(A, 'w4:p1'))

    def test_cli_take_over_needs_the_server(self):
        p = subprocess.run([sys.executable, str(PATH), "take-over", A], capture_output=True, text=True,
                           env=dict(os.environ, AGENT_BUS_ROLE='local'))
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('runs on server', p.stderr)


class MoveOverloadTest(MoveAllTest):
    """`agent-bus move-overload`: the laptop is short of memory, one idle session goes to the server."""
    BOX = '────────\n❯ {}\n────────\n'

    def setUp(self):
        super().setUp()
        self.clock = time.time()
        self.swap, self.free, self.level = 80, 50, 2
        self.tmux, self.pages, self.polar, self.room_rc = 3, 400000, {'POLAR_TASK_MAX': '14'}, 0
        self.agents = {x: {'agent': 'claude', 'agent_session': {'value': x}, 'agent_status': 'idle', 'focused': False,
                           'pane_id': p} for x, p in ((A, 'w4:p1'), (B, 'w4:p2'))}
        self.procs = {A: {'status': 'idle', 'prompted': 0, 'mb': 300}, B: {'status': 'idle', 'prompted': 0, 'mb': 900}}
        self.box = {}
        self.checks = {}
        for sid in (A, B):
            self.set_session(sid, last_prompt_at=minutes_ago(30))
        env = mock.patch.dict(os.environ, {'AGENT_BUS_MOVE_OVERLOAD': '1',
                                           'AGENT_BUS_CLIENT_DIR': os.path.join(self.tmp.name, 'client')})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('AGENT_BUS_NO_MOVE', None)  # _isolate sets it; no real move here: every call out is a fake
        for x in (mock.patch.object(bus, 'local_out', self.fake_out),
                  mock.patch.object(bus, 'claude_processes', lambda: {k: dict(v) for k, v in self.procs.items()}),
                  mock.patch.object(bus, 'herdr_json', lambda *a: {'agents': list(self.agents.values())}),
                  mock.patch.object(bus, 'stop_screen', lambda h, p: self.box.get(p, self.BOX.format(''))),
                  mock.patch.object(bus, 'move_checks', lambda cwd, sid, snap=False: (
                      (None, None, self.checks[sid]) if sid in self.checks else ({'cwd': cwd}, [], None))),
                  mock.patch.object(bus.time, 'time', lambda: self.clock)):
            x.start()
            self.addCleanup(x.stop)

    def fake_out(self, *argv):
        return {'vm.swapusage': f'total = 1000.00M  used = {self.swap * 10}.00M  free = 1.00M',
                'memory_pressure': f'System-wide memory free percentage: {self.free}%',
                'kern.memorystatus_vm_pressure_level': f'{self.level}\n'}[argv[-1]]

    def test_room_cmd_reads_a_plist_only_when_set(self):
        self.assertNotIn('plutil', bus.room_cmd())
        with mock.patch.object(bus, 'POLAR_PLIST', '~/Library/LaunchAgents/polar.plist'):
            self.assertIn('- "$HOME"/Library/LaunchAgents/polar.plist', bus.room_cmd())

    def fake_ssh(self, cmd, timeout=40):
        if cmd == bus.room_cmd():
            vm = (f'Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: {self.pages}.\n'
                  'Pages inactive: 0.\nPages speculative: 0.\n')
            names = 'release-desk\n' + ''.join(f'task-{i}\n' for i in range(self.tmux))
            return self.room_rc, f'{names}@@\n{vm}@@\n{json.dumps(self.polar)}\n'
        self.assertIn(' take-over --idle ', cmd)
        return super().fake_ssh(cmd, timeout)

    def tick(self, after=300):
        """One call of the command, as main() runs it."""
        self.clock += after
        due, text = bus.overload_due()
        return ([text] if text else []) + (bus.move_overload(self.c) if due else [])

    def ticks(self, n):
        return [self.tick() for _ in range(n)][-1]

    def assertNoMove(self):
        self.assertEqual((self.asked, self.s()['host'], self.s(B)['host']), ([], 'local', 'local'))

    def test_not_overloaded(self):
        for swap, free, level in ((80, 50, 1), (60, 10, 4)):
            self.swap, self.free, self.level = swap, free, level
            self.assertEqual(self.ticks(4), [])
        self.assertNoMove()

    def test_unreadable_memory_is_no_overload(self):
        with mock.patch.object(bus, 'local_out', lambda *a: ''):
            self.assertEqual(self.ticks(4), [])
        self.assertNoMove()

    def test_overloaded_once_or_not_in_a_row(self):
        self.assertIn('check 1 of 3', self.tick()[0])
        self.assertIn('check 2 of 3', self.tick()[0])
        self.level = 1
        self.assertEqual(self.tick(), [])
        self.level = 2
        self.assertIn('check 1 of 3', self.tick()[0])
        self.tick()
        self.assertIn('check 1 of 3', self.tick(after=3600)[0])  # the Mac slept
        self.assertNoMove()

    def test_overloaded_three_times_moves_the_largest_one(self):
        out = self.ticks(3)
        self.assertEqual(out[-1], f'moved {B[:8]} (900 MB) to task-w{B[:8]}')
        self.assertEqual((self.asked, self.s(B)['host'], self.s()['host']), ([B], bus.SERVER_LABEL, 'local'))
        ev = self.c.execute("SELECT data FROM events WHERE session_id=? AND type='taken-over'", (B,)).fetchone()
        self.assertEqual(json.loads(ev[0])['reason'], 'overload')
        w = self.c.execute("SELECT met_by FROM waits WHERE session_id=?", (B,)).fetchone()
        self.assertIn('short of memory', json.loads(w[0])['summary'])

    def test_one_move_in_ten_minutes(self):
        self.ticks(3)
        del self.agents[B]
        self.assertIn('no other one yet', self.tick()[0])
        self.assertEqual(self.asked, [B])
        self.tick()
        self.assertEqual(self.asked, [B, A])

    def test_no_room_on_the_server(self):
        self.tmux = 14
        self.assertIn('14 of 14 sessions', self.ticks(3)[-1])
        self.tmux, self.pages = 3, 100000  # 1.5 GB
        self.assertIn('1.5 GB free (minimum 2.5)', self.tick()[-1])
        self.pages, self.polar = 400000, {}
        self.tmux = 4
        self.assertIn('4 of 4 sessions', self.tick()[-1])  # Polar's own default
        self.room_rc = 255
        self.assertIn(f'{bus.SERVER_LABEL} did not answer', self.tick()[-1])
        self.assertNoMove()
        self.assertEqual(self.staged, [])

    def test_no_eligible_session_gives_a_reason_for_each(self):
        now_ms = lambda: self.clock + 900
        for change, why in (
                (lambda: self.agents[B].update(agent_status='working'), 'it is working'),
                (lambda: self.agents[B].update(focused=True), "on the owner's screen"),
                (lambda: self.procs[B].update(status='shell'), 'work in the background'),
                (lambda: self.procs.pop(B), 'process was not found'),
                (lambda: self.procs[B].update(prompted=now_ms()), 'a prompt came in the last 10 minutes'),
                (lambda: self.set_session(B, last_prompt_at=bus.now()), 'a prompt came in the last 10 minutes'),
                (lambda: self.set_session(B, stage=json.dumps(dict(self.stage, seen=minutes_ago(40)))),
                 'newer than its last stage'),
                (lambda: self.box.update({'w4:p2': self.BOX.format('a draft')}), 'a text not sent'),
                (lambda: self.box.update({'w4:p2': 'Do you want to proceed?'}), 'no input box'),
                (lambda: self.checks.update({B: 'it used files in ~/Downloads'}), 'it used files in ~/Downloads')):
            with self.subTest(why):
                self.agents[B].update(agent_status='idle', focused=False)
                self.procs[B] = {'status': 'idle', 'prompted': 0, 'mb': 900}
                self.set_session(B, last_prompt_at=minutes_ago(30), stage=json.dumps(self.stage))
                self.box.clear()
                self.checks = {A: '~/demo: not a git repo'}
                change()
                out = self.ticks(3)
                self.assertEqual(out[-1], 'no move: no session may move')
                skips = [x for x in out if x.startswith('skip ')]
                self.assertEqual(len(skips), 2, out)
                self.assertIn(why, next(x for x in skips if B[:8] in x))
        self.assertNoMove()

    def test_a_prompt_during_the_stage_keeps_it_on_the_laptop(self):
        stage = self.fake_stage

        def used(c, sid, *a, **kw):
            self.procs[sid]['prompted'] = self.clock
            return stage(c, sid, *a, **kw)
        with mock.patch.object(bus, 'stage_session', used):
            self.assertIn('it was used during its stage', self.ticks(3)[-1])
        self.assertNoMove()

    def test_the_owner_at_the_tab_during_the_stage_keeps_it_on_the_laptop(self):
        stage = self.fake_stage
        for change, why in ((lambda: self.box.update({'w4:p2': self.BOX.format('a draft')}), 'a text not sent'),
                            (lambda: self.agents[B].update(focused=True), "its tab is the one on the owner's screen"),
                            (lambda: self.agents[B].update(agent_status='working'), 'it is working'),
                            (lambda: self.agents.pop(B), 'its tab is not open any more')):
            with self.subTest(why):
                self.agents[B] = dict(self.agents[A], agent_session={'value': B}, pane_id='w4:p2')
                self.box.clear()
                self.checks = {A: '~/demo: not a git repo'}

                def during(c, sid, *a, **kw):
                    change()
                    return stage(c, sid, *a, **kw)
                with mock.patch.object(bus, 'stage_session', during):
                    self.assertIn(f'after its stage: {why}', self.ticks(3)[-1])
                self.assertNoMove()
                self.clock += 7 * 3600

    def test_no_answer_is_not_a_failure_and_a_late_success_counts(self):
        calls = []
        with mock.patch.object(bus, 'ssh', lambda cmd, timeout=40: (
                self.fake_ssh(cmd, timeout) if cmd == bus.room_cmd() else calls.append(cmd) or (1, ''))):
            self.assertIn('result unknown', self.ticks(3)[-1])
            self.set_session(B, stage=json.dumps(dict(self.stage, taking='x')))
            for _ in range(4):  # it runs on the server still: no try for any session
                self.tick()
        self.assertEqual((len(calls), self.s()['host']), (1, 'local'))
        self.assertNotIn(B, bus.overload_state().get('failed') or {})
        self.set_session(B, host=bus.SERVER_LABEL, stage=json.dumps(self.stage))
        del self.agents[B]
        out = self.tick() + self.tick()
        self.assertIn(f'moved {B[:8]} to task-w{B[:8]} (its result came late)', out)
        self.assertEqual(self.asked, [A])  # then the next one goes
        self.assertNotIn('unknown', bus.overload_state())

    def test_no_answer_then_a_failure_or_nothing(self):
        def lost():
            bus.overload_state(lambda st: st.update(unknown={'sid': B, 'at': minutes_ago(5), 't': self.clock}))
        lost()
        self.assertEqual(bus.overload_unknown(self.c), ([f'the move of {B[:8]} did not happen: it may be tried again'], True))
        self.assertNotIn(B, bus.overload_state().get('failed') or {})
        lost()
        self.set_session(B, stage=json.dumps(dict(self.stage, taking='x')))
        self.clock += bus.OVERLOAD_UNKNOWN_S + 1
        line, go = bus.overload_unknown(self.c)
        self.assertIn('no result for the move', line[0])
        self.assertTrue(go)
        lost()
        self.set_session(B, stage=json.dumps(self.stage))
        with self.c:
            bus.event(self.c, B, 'lost-takeover-failed', {})
        self.assertIn(f'failed on {bus.SERVER_LABEL}', bus.overload_unknown(self.c)[0][0])
        self.assertIn(B, bus.overload_state()['failed'])

    def test_move_all_says_that_a_result_is_unknown(self):
        with mock.patch.object(bus, 'ssh', lambda cmd, timeout=40: (1, '')):
            self.assertEqual(bus.move_one(self.c, A), (False, bus.NO_ANSWER))
        self.assertIn('run move-all again', bus.move_fix(bus.NO_ANSWER))

    def test_the_server_refuses_a_prompt_newer_than_the_stage(self):
        self.set_session(B, last_prompt_at=bus.now())
        self.assertEqual(bus.take_over_now(self.c, B, idle=True), (False, 'it got a prompt after its stage'))
        self.assertTrue(bus.take_over_now(self.c, B)[0])  # move-all: the owner asked

    def test_a_failed_move_goes_to_the_next_session(self):
        self.refuse[B] = 'the snapshot copy failed'
        self.assertIn(f'{B[:8]} stays on the laptop: the snapshot copy failed', self.ticks(3)[-1])
        self.assertNoMove()
        out = self.ticks(2)
        self.assertTrue(any(B[:8] in x and 'last automatic move failed' in x for x in out), out)
        self.assertEqual(self.asked, [A])

    def test_switch_off(self):
        os.environ['AGENT_BUS_MOVE_OVERLOAD'] = '0'
        self.assertEqual(self.ticks(4), [])
        self.assertIsNone(bus.move_overload_cli([]))
        self.assertFalse(os.path.exists(os.path.join(bus.client_dir(), 'move-overload.json')))
        del os.environ['AGENT_BUS_MOVE_OVERLOAD']
        self.assertFalse(bus.move_overload_on())  # the default
        with mock.patch('builtins.print'):
            bus.move_overload_cli(['--on'])
            self.assertTrue(bus.move_overload_on())
            with mock.patch.dict(os.environ, {'AGENT_BUS_NO_MOVE': '1'}):
                self.assertFalse(bus.move_overload_on())
            bus.move_overload_cli(['--off'])
        self.assertFalse(bus.move_overload_on())
        self.assertNoMove()

    def test_the_log_file_gets_each_line(self):
        with mock.patch('builtins.print'):
            bus.overload_log(['skip x: why', 'no move'])
        text = Path(bus.client_dir(), 'move-overload.log').read_text().splitlines()
        self.assertEqual([x.split(' ', 1)[1] for x in text], ['skip x: why', 'no move'])

    def test_reap_of_a_used_copy_sends_the_card(self):
        # Nobody saw a table of this move, so work after the stage must reach the owner.
        bus.take_over_now(self.c, B, idle=True)
        cards = []
        with mock.patch.object(bus, 'laptop_polar_notice', lambda *a: cards.append(a)), \
                mock.patch.object(bus, 'transcript_file', lambda sid: self.tfile), \
                mock.patch.object(bus, 'tab_of_pane', lambda p: None):
            bus.reap_taken_over(self.c, agents=[dict(self.agents[B], agent_status='working')])
        self.assertEqual(len(cards), 1)
        self.assertIn('short of memory', cards[0][1])

    def reap_with_draft(self, idle, draft):
        self.assertTrue(bus.take_over_now(self.c, B, idle=idle)[0])
        self.box['w4:p2'] = self.BOX.format(draft)
        cards, order = [], []
        with mock.patch.object(bus, 'laptop_polar_notice', lambda *a: cards.append(a)), \
                mock.patch.object(bus, 'transcript_file', lambda sid: self.tfile), \
                mock.patch.object(bus, 'stop_screen', lambda h, p: order.append('read') or self.box[p]), \
                mock.patch.object(bus, 'tab_of_pane', lambda p: 't1'), \
                mock.patch.object(bus, 'herdr', lambda *a: order.append(a[1])):
            self.assertEqual(bus.reap_taken_over(self.c, agents=[self.agents[B]]), [B])
        return cards, order

    def test_reap_puts_a_text_not_sent_in_the_card(self):
        cards, order = self.reap_with_draft(True, 'mi idea a medias')
        self.assertEqual((len(cards), order), (1, ['read', 'close']))
        self.assertIn('«mi idea a medias»', cards[0][1])
        self.assertNotIn('siguió trabajando', cards[0][1])

    def test_reap_of_an_idle_copy_sends_no_card(self):
        self.assertEqual(self.reap_with_draft(True, ''), ([], ['read', 'close']))

    def test_reap_after_move_all_does_not_read_the_box(self):
        self.assertEqual(self.reap_with_draft(False, 'mi idea a medias'), ([], ['close']))


for _name in [n for n in dir(MoveAllTest) if n.startswith('test_')]:
    setattr(MoveOverloadTest, _name, None)  # the base class runs its own tests


class ClaudeProcessesTest(unittest.TestCase):
    def test_tree_memory_and_ended_processes(self):
        with tempfile.TemporaryDirectory() as home:
            d = Path(home, '.claude/sessions')
            d.mkdir(parents=True)
            for pid, sid in ((10, 'live'), (20, 'reused'), (30, 'gone')):
                (d / f'{pid}.json').write_text(json.dumps({'pid': pid, 'sessionId': sid, 'status': 'idle',
                                                           'promptedAt': 5000}))
            ps = '10 1 1024 claude\n11 10 2048 /bin/zsh\n12 11 1024 node\n20 1 9999 vim\n'
            with mock.patch.dict(os.environ, {'HOME': home}), mock.patch.object(bus, 'local_out', lambda *a: ps):
                self.assertEqual(bus.claude_processes(), {'live': {'status': 'idle', 'prompted': 5.0, 'mb': 4}})


class TakeoverDeliveryTest(DeliverBase):
    STAGE = json.dumps({'ok': True, 'seen': '9999', 'cwd': '/w', 'path': '/p', 'size': 1, 'repos': []})

    def setUp(self):
        super().setUp()
        self.told = []
        p = mock.patch.object(bus, 'tell_taken_over', lambda c, sid: self.told.append(sid) or True)
        p.start()
        self.addCleanup(p.stop)
        os.environ['AGENT_BUS_ROLE'] = 'server'
        self.set_session(A, host='local', pane='w4:p1', stage=self.STAGE, last_seen=minutes_ago(10))
        self.moves = True  # the fake wake moves the session like a real wake with move_staged

        def wake(c, n=2, only=None, **kw):
            res = self.fake_wake(c, n, only, **kw)
            if self.moves:
                self.set_session(only, host='server')
            return res
        bus.wake = wake
        self.away()

    def away(self, on=True):
        with self.c:
            self.c.execute("DELETE FROM machines")
            self.c.execute("INSERT INTO machines(name, seen) VALUES('laptop', ?)",
                           (minutes_ago(12 if on else 0),))  # away (10 min), not lost (15 min)

    def queue(self, age_s=300, **kw):
        did, _ = bus.delivery_add(self.c, A, 'hello', **kw)
        with self.c:
            self.c.execute("UPDATE deliveries SET created_at=? WHERE id=?", (bus.ago_s(age_s), did))
        return bus.delivery_try(self.c, dict(self.row(did)))

    def assertStays(self, out):
        self.assertFalse(out[0], out)
        self.assertIn('runs on the laptop', out[1])
        self.assertIsNone(self.c.execute("SELECT ended_at FROM sessions WHERE session_id=?", (A,)).fetchone()[0])
        self.assertEqual(self.told, [])
        self.assertEqual(self.wake_calls, [])

    def test_takes_over_and_wakes(self):
        out = self.queue()
        s = self.c.execute("SELECT * FROM sessions WHERE session_id=?", (A,)).fetchone()
        self.assertIsNotNone(s['ended_at'])
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='taken-over'").fetchone()[0], 1)
        w = self.c.execute("SELECT * FROM waits WHERE session_id=?", (A,)).fetchall()
        self.assertEqual(len(w), 1)
        self.assertIsNotNone(w[0]['met_at'])
        self.assertEqual(self.wake_calls, [(1, A)])
        self.assertEqual(self.told, [A])
        self.assertEqual(self.pane_calls, [])
        self.assertTrue(out[0] or 'met' in out[1], out)

    def test_no_card_when_the_move_failed(self):
        self.moves = False
        self.queue()
        self.assertEqual(len(self.wake_calls), 1)
        self.assertEqual(self.told, [])
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='taken-over'").fetchone()[0], 1)

    def test_pull_takes_over_when_away(self):
        did, _ = bus.delivery_add(self.c, A, 'hello')
        with self.c:
            self.c.execute("UPDATE deliveries SET created_at=? WHERE id=?", (bus.ago_s(300), did))
        out = bus.pull(self.c)
        self.assertEqual(len(out), 1, out)
        self.assertEqual(self.wake_calls, [(1, A)])
        self.assertEqual(self.told, [A])
        self.assertIsNotNone(self.c.execute("SELECT ended_at FROM sessions WHERE session_id=?", (A,)).fetchone()[0])

    def test_pull_leaves_the_local_row_when_laptop_present(self):
        self.away(False)
        did, _ = bus.delivery_add(self.c, A, 'hello')
        with self.c:
            self.c.execute("UPDATE deliveries SET created_at=? WHERE id=?", (bus.ago_s(300), did))
        self.assertEqual(bus.pull(self.c), [])
        self.assertEqual((self.wake_calls, self.told), ([], []))

    def test_pull_leaves_a_new_local_row_when_away(self):
        did, _ = bus.delivery_add(self.c, A, 'hello')
        self.assertEqual(bus.pull(self.c), [])
        self.assertEqual(self.wake_calls, [])

    def test_laptop_not_away(self):
        self.away(False)
        self.assertStays(self.queue())

    def test_no_machines_row(self):
        with self.c:
            self.c.execute("DELETE FROM machines")
        self.assertStays(self.queue())

    def test_not_staged(self):
        self.set_session(A, stage=None)
        self.assertStays(self.queue())

    def test_activity_after_stage(self):
        self.set_session(A, stage=json.dumps(dict(json.loads(self.STAGE), seen='2000-01-01T00:00:00Z')))
        self.assertStays(self.queue())

    def test_row_too_new(self):
        self.assertStays(self.queue(age_s=bus.TAKEOVER_AFTER_S - 60))

    def test_live_only_row(self):
        self.assertStays(self.queue(live_only=True))

    def test_laptop_role_does_not_take_over(self):
        os.environ['AGENT_BUS_ROLE'] = 'local'
        with mock.patch.object(bus, 'runs_here', lambda h: h != 'server'):
            out = self.queue()
        self.assertEqual(self.told, [])
        self.assertEqual(self.wake_calls, [])
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='taken-over'").fetchone()[0], 0)

    def test_parked_session_is_not_taken_over(self):
        self.set_session(A, parked_at=minutes_ago(5))
        self.queue()
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='taken-over'").fetchone()[0], 0)


class CanWakeTest(BusBase):
    def test_server_role(self):
        os.environ['AGENT_BUS_ROLE'] = 'server'
        self.addCleanup(os.environ.__setitem__, 'AGENT_BUS_ROLE', 'local')
        staged = json.dumps({'ok': True, 'seen': '9999'})
        with self.c:
            self.c.execute("UPDATE sessions SET stage=? WHERE session_id=?", (staged, A))
        a = self.c.execute("SELECT * FROM sessions WHERE session_id=?", (A,)).fetchone()
        b = self.c.execute("SELECT * FROM sessions WHERE session_id=?", (B,)).fetchone()
        self.assertTrue(bus.can_wake('local', a))
        self.assertFalse(bus.can_wake('local', b))
        self.assertFalse(bus.can_wake('local'))
        self.assertTrue(bus.can_wake('server', b))
        self.assertTrue(bus.can_wake('server'))
        os.environ['AGENT_BUS_ROLE'] = 'local'
        self.assertTrue(bus.can_wake('local', b))


class PullClientRoleStepsTest(BusBase):
    def setUp(self):
        super().setUp()
        os.environ['AGENT_BUS_ROLE'] = 'client'
        self.addCleanup(os.environ.__setitem__, 'AGENT_BUS_ROLE', 'local')
        self.calls = []
        for name, f in (('laptop_heartbeat', lambda c, *a: self.calls.append('heartbeat')),
                        ('reap_taken_over', lambda c, *a, **k: self.calls.append('reap') or [A]),
                        ('stage_idle', lambda c, *a, **k: self.calls.append('idle') or []),
                        ('harness_follow', lambda c, *a, **k: self.calls.append('follow') or False),
                        ('apply_done_journal', lambda c: set())):
            p = mock.patch.object(bus, name, f)
            p.start()
            self.addCleanup(p.stop)

    def test_client_pull_runs_the_four_steps_in_order(self):
        out = bus.pull(self.c)
        self.assertEqual(self.calls, ['heartbeat', 'reap', 'idle', 'follow'])
        self.assertEqual(out, [f'closed laptop copy of {A[:8]}: server took it over'])

    def test_a_failing_step_does_not_stop_pull(self):
        with mock.patch.object(bus, 'stage_idle', side_effect=RuntimeError('x')):
            self.assertEqual(len(bus.pull(self.c)), 1)
        self.assertEqual(self.calls[-1], 'follow')  # the step after the failing one still ran

    def test_a_bad_herdr_answer_still_runs_the_steps(self):
        for answer in ([], {'agents': 'x'}, {'agents': [1, None]}):
            self.calls.clear()
            with mock.patch.object(bus, 'herdr_json', lambda *a: answer):
                bus.pull(self.c)
            self.assertEqual(self.calls, ['heartbeat', 'reap', 'idle', 'follow'], answer)

    def test_other_roles_skip_the_steps(self):
        for role in ('server', 'local'):
            os.environ['AGENT_BUS_ROLE'] = role
            self.calls.clear()
            bus.pull(self.c)
            self.assertEqual(self.calls, [], role)


class LaptopHookOfTakenOverSessionTest(BusBase):
    def setUp(self):
        super().setUp()
        with self.c:
            self.c.execute("UPDATE sessions SET host='server', last_seen='2026-01-01T00:00:00Z', ended_at=NULL "
                           "WHERE session_id=?", (A,))

    def s(self):
        return self.c.execute("SELECT * FROM sessions WHERE session_id=?", (A,)).fetchone()

    def fire(self, ev, **kw):
        bus.hook(json.dumps({'hook_event_name': ev, 'session_id': A, 'cwd': self.tmp.name}), c=self.c, **kw)

    def test_laptop_end_and_stop_are_ignored(self):
        for ev in ('SessionEnd', 'Stop', 'UserPromptSubmit', 'PostToolUse'):
            for pre in ({}, {'cwd': '/x', 'pane': 'w1:p1'}):
                self.fire(ev, pre=pre, at='2026-06-01T00:00:00Z')
                s = self.s()
                self.assertIsNone(s['ended_at'], ev)
                self.assertEqual(s['last_seen'], '2026-01-01T00:00:00Z', ev)
                self.assertEqual(s['host'], 'server')

    def test_laptop_session_start_without_takeover_applies(self):
        self.fire('SessionStart', pre={'cwd': '/x', 'pane': 'w1:p1'}, at='2026-06-01T00:00:00Z')
        self.assertEqual(self.s()['last_seen'], '2026-06-01T00:00:00Z')

    def test_laptop_session_start_after_takeover_is_ignored(self):
        with self.c:
            bus.event(self.c, A, 'taken-over', {})
        self.fire('SessionStart', pre={'cwd': '/x', 'pane': 'w1:p1'}, at='2026-06-01T00:00:00Z')
        self.assertEqual(self.s()['last_seen'], '2026-01-01T00:00:00Z')
        self.assertEqual(self.s()['host'], 'server')

    def test_own_hook_pre_none_still_works(self):
        self.fire('SessionEnd', at='2026-06-01T00:00:00Z')
        self.assertEqual(self.s()['ended_at'], '2026-06-01T00:00:00Z')

    def test_laptop_hook_of_a_local_session_still_ends_it(self):
        with self.c:
            self.c.execute("UPDATE sessions SET host='local' WHERE session_id=?", (A,))
        self.fire('SessionEnd', pre={}, at='2026-06-01T00:00:00Z')
        self.assertEqual(self.s()['ended_at'], '2026-06-01T00:00:00Z')


class PolarNoticeTest(BusBase):
    def test_notice_used_by_tell_functions(self):
        sent = []
        with mock.patch.object(bus, 'polar_notice', lambda t, b, sid, silent=False: sent.append((t, b, sid, silent)) or True):
            with self.c:
                self.c.execute("UPDATE sessions SET title='Mi tarea' WHERE session_id=?", (A,))
            self.assertTrue(bus.tell_taken_over(self.c, A))
        self.assertEqual(len(sent), 1)
        self.assertIn('Mi tarea', sent[0][0])
        self.assertEqual(sent[0][2], A)
        self.assertTrue(sent[0][3])   # «Sigue en server» is information only
        ev = self.c.execute("SELECT data FROM events WHERE type='taken-over-told'").fetchone()
        self.assertEqual(json.loads(ev[0]), {'sent': True})

    def test_notice_command_is_silent_by_default(self):
        cmds = []
        run = lambda argv, **kw: cmds.append(argv[-1]) or subprocess.CompletedProcess(argv, 0, '', '')
        with mock.patch.object(bus.subprocess, 'run', run):
            self.assertTrue(bus.polar_notice('t', 'b', A))
            self.assertTrue(bus.polar_notice('t', 'b', A, silent=False))
        self.assertTrue(cmds[0].endswith(' ' + bus.POLAR_SILENT))  # a bus notice is not a session report
        self.assertNotIn(bus.POLAR_SILENT, cmds[1])

    def test_laptop_notice_is_silent(self):
        cmds = []
        run = lambda argv, **kw: cmds.append(argv) or subprocess.CompletedProcess(argv, 0, '', '')
        with mock.patch.object(bus.subprocess, 'run', run):
            self.assertTrue(bus.laptop_polar_notice('t', 'b', A))
        self.assertEqual(cmds[0][-1], bus.POLAR_SILENT)

    def test_notice_failure(self):
        with mock.patch.object(bus.subprocess, 'run', side_effect=OSError):
            self.assertFalse(bus.polar_notice('t', 'b', A))

    def _fail(self, rc, err):
        alarms, streaks = [], []
        run = lambda argv, **kw: subprocess.CompletedProcess(argv, rc, '', err)
        with mock.patch.object(bus.subprocess, 'run', run), \
                mock.patch.object(bus, 'harness_alarm', lambda k, t, x='': alarms.append((k, t, x)) or True), \
                mock.patch.object(bus, 'fail_streak', lambda *a, **k: streaks.append(a) or 1):
            ok = bus.polar_notice('t', 'b', A)
        return ok, alarms, streaks

    def test_refusal_alarms_with_true_title_and_keeps_stderr(self):
        ok, alarms, streaks = self._fail(1, 'ValueError: report has no checked section token=' + 'a' * 40 + '\n')
        self.assertFalse(ok)
        self.assertEqual(len(alarms), 1)
        self.assertTrue(alarms[0][1].startswith('Polar refused a bus notice: '))
        self.assertIn('no checked section', alarms[0][2])
        self.assertNotIn('a' * 40, alarms[0][2])
        self.assertEqual(streaks, [])  # a refusal is not "Polar does not receive"
        self.assertIn('no checked section', bus.polar_notice.last_error)

    def test_connection_error_keeps_the_streak_title(self):
        ok, alarms, streaks = self._fail(255, 'ssh: connect to host: Connection refused')
        self.assertFalse(ok)
        self.assertEqual(alarms, [])
        self.assertEqual(streaks[0][:4], ('polar-notice', False, 2, 'Polar does not take the bus notices'))
        self.assertIn('Connection refused', streaks[0][4])

    def test_laptop_wait_event_keeps_the_error(self):
        w = {'id': 1, 'about': 'x', 'kind': 'k', 'met_at': bus.now()}
        with mock.patch.object(bus.subprocess, 'run',
                               lambda argv, **kw: subprocess.CompletedProcess(argv, 1, '', 'ValueError: no')), \
                mock.patch.object(bus, 'harness_alarm', lambda *a, **k: True):
            self.assertFalse(bus.tell_laptop_wait(self.c, A, w))
        d = json.loads(self.c.execute("SELECT data FROM events WHERE type='laptop-wait'").fetchone()[0])
        self.assertFalse(d['sent'])
        self.assertIn('ValueError: no', d['error'])


class WakeHeartbeatTest(DeliverBase):
    def setUp(self):
        super().setUp()
        bus.wake = self.saved['wake']
        bus._wake_one = lambda c, sid, s, ws, *a, **k: (True, 'x')
        self.beats = []
        p = mock.patch.object(bus, 'laptop_heartbeat', lambda c: self.beats.append(1))
        p.start()
        self.addCleanup(p.stop)
        self.set_session(A, parked_at=minutes_ago(5), host='local', last_seen=minutes_ago(10))
        wid = self.add_wait(A, 'task', 't', met=True)

    def test_client_role_beats_per_session(self):
        os.environ['AGENT_BUS_ROLE'] = 'client'
        bus.wake(self.c)
        self.assertEqual(len(self.beats), 1)

    def test_other_roles_do_not(self):
        os.environ['AGENT_BUS_ROLE'] = 'local'
        bus.wake(self.c)
        self.assertEqual(self.beats, [])


class TrustFolderTest(unittest.TestCase):
    """A server resume pre-accepts Claude folder trust, only inside ~/work (owner, 2026-11-20)."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name
        self.repo = os.path.join(self.home, 'work', 'portal')
        os.makedirs(self.repo)
        self.cfg = os.path.join(self.home, '.claude.json')

    def tearDown(self):
        self.tmp.cleanup()

    def read(self):
        with open(self.cfg) as fh:
            return json.load(fh)

    def test_trusts_a_work_repo_and_keeps_other_keys(self):
        with open(self.cfg, 'w') as fh:
            json.dump({'keep': 1, 'projects': {'/other': {'x': 1}}}, fh)
        self.assertEqual(bus.trust_folder(self.repo, self.home), 'trusted')
        d = self.read()
        self.assertTrue(d['projects'][self.repo]['hasTrustDialogAccepted'])
        self.assertEqual((d['keep'], d['projects']['/other']), (1, {'x': 1}))
        self.assertEqual(bus.trust_folder(self.repo, self.home), 'already')

    def test_refuses_outside_work(self):
        self.assertEqual(bus.trust_folder(self.home, self.home), 'refused')
        self.assertEqual(bus.trust_folder('/tmp', self.home), 'refused')
        self.assertEqual(bus.trust_folder(os.path.join(self.home, 'work-evil'), self.home), 'refused')
        self.assertFalse(os.path.exists(self.cfg))

    def test_trusts_another_configured_root_and_inside_it_but_not_a_look_alike(self):
        # AGENT_BUS_TRUST_ROOTS adds folders in ~ (default: work only)
        extra = os.path.join(self.home, 'notes-area')
        inner = os.path.join(extra, 'sub')
        os.makedirs(inner)
        self.assertEqual(bus.trust_folder(extra, self.home), 'refused')  # not a root by default
        with mock.patch.object(bus, 'TRUST_ROOTS', ('work', 'notes-area')):
            self.assertEqual(bus.trust_folder(extra, self.home), 'trusted')
            self.assertEqual(bus.trust_folder(inner, self.home), 'trusted')
            self.assertTrue(self.read()['projects'][extra]['hasTrustDialogAccepted'])
            for bad in ('notes-area-evil', 'notes-areax'):
                os.makedirs(os.path.join(self.home, bad))
                self.assertEqual(bus.trust_folder(os.path.join(self.home, bad), self.home), 'refused')
            link = os.path.join(extra, 'up')
            os.symlink(self.home, link)
            self.assertEqual(bus.trust_folder(link, self.home), 'refused')
            self.assertEqual(bus.trust_folder(os.path.join(self.home, 'nope'), self.home), 'refused')

    def test_refuses_a_symlink_out_of_work(self):
        out = os.path.join(self.home, 'secret')
        os.makedirs(out)
        link = os.path.join(self.home, 'work', 'link')
        os.symlink(out, link)
        self.assertEqual(bus.trust_folder(link, self.home), 'refused')

    def test_unreadable_config_is_not_rewritten(self):
        with open(self.cfg, 'w') as fh:
            fh.write('{broken')
        self.assertEqual(bus.trust_folder(self.repo, self.home), 'failed')
        with open(self.cfg) as fh:
            self.assertEqual(fh.read(), '{broken')

    def test_wake_remote_trusts_before_new_session(self):
        cmds = []
        saved, saved_home = bus.ssh, os.environ.get('HOME')
        os.environ['HOME'] = os.path.realpath(self.home)  # trust only inside ~/work: this temp home is ~
        bus.ssh = lambda cmd, timeout=40: cmds.append(cmd) or ((1, '') if 'has-session' in cmd else (1, ''))
        try:
            s = {'cwd': os.path.realpath(self.repo)}
            ok, msg = bus.wake_remote(None, 'a' * 36, s, [], ready_timeout=0, poll=0)
        finally:
            bus.ssh = saved
            os.environ['HOME'] = saved_home
        self.assertFalse(ok)  # new-session failed in this fake: stops there
        trust = [i for i, c in enumerate(cmds) if ' trust ' in c]
        new = [i for i, c in enumerate(cmds) if 'new-session' in c]
        self.assertTrue(trust and new and trust[0] < new[0], cmds)


class FolderTrustStartTest(unittest.TestCase):
    """One trust step (prepare_start) for every start. The trust roots and the area roots are set per test."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.realpath(self.tmp.name)
        self.cfg = os.path.join(self.home, '.claude.json')
        self.saved = (bus.TRUST_ROOTS, bus.AREA_ROOTS)
        bus.TRUST_ROOTS = ('work', 'personal', 'extra')
        bus.AREA_ROOTS = ('work', 'personal')

    def tearDown(self):
        bus.TRUST_ROOTS, bus.AREA_ROOTS = self.saved
        self.tmp.cleanup()

    def keys(self):
        if not os.path.exists(self.cfg):
            return {}
        with open(self.cfg) as fh:
            return {k: v.get('hasTrustDialogAccepted') for k, v in json.load(fh).get('projects', {}).items()}

    def mk(self, *parts):
        p = os.path.join(self.home, *parts)
        os.makedirs(p, exist_ok=True)
        return p

    def git(self, cwd, *a):
        subprocess.run(['git', '-C', cwd, '-c', 'user.email=a@b', '-c', 'user.name=a', *a], check=True, capture_output=True)

    def test_a_folder_made_again_with_no_entry_is_trusted(self):
        d = self.mk('work', 'repo', '.worktrees', 'x')
        with open(self.cfg, 'w') as fh:
            json.dump({'keep': 1, 'projects': {'/other': {'a': 1}}}, fh)
        folder, note = bus.prepare_start(d, self.home)
        self.assertEqual((folder, note), (d, ''))
        self.assertTrue(self.keys()[d])
        with open(self.cfg) as fh:
            self.assertEqual(json.load(fh)['keep'], 1)

    def test_a_start_in_the_home_folder_goes_to_work(self):
        folder, note = bus.prepare_start(self.home, self.home)
        self.assertEqual(folder, os.path.join(self.home, 'work'))
        self.assertEqual(note, '')
        self.assertNotIn(self.home, self.keys())
        self.assertEqual(bus.prepare_start('/', self.home)[0], os.path.join(self.home, 'work'))
        self.assertEqual(bus.trust_folder(self.home, self.home), 'refused')

    def test_a_new_repo_is_trusted_by_its_git_root(self):
        repo = self.mk('work', 'newrepo')
        self.git(repo, 'init', '-q')
        sub = self.mk('work', 'newrepo', 'src')
        bus.prepare_start(sub, self.home)
        k = self.keys()
        self.assertTrue(k[repo] and k[sub])

    def test_other_trust_roots_are_trusted_and_others_never(self):
        for n in ('personal', 'extra'):
            d = self.mk(n)
            self.assertEqual(bus.prepare_start(d, self.home), (d, ''))
            self.assertTrue(self.keys()[d], n)
        out = self.mk('elsewhere', 'x')
        self.assertEqual(bus.prepare_start(out, self.home), (out, ''))
        self.assertEqual(bus.trust_folder(out, self.home), 'refused')
        self.assertNotIn(out, self.keys())

    def test_a_worktree_writes_both_keys(self):
        main = self.mk('work', 'repo')
        self.git(main, 'init', '-q')
        self.git(main, 'commit', '-q', '--allow-empty', '-m', 'x')
        wt = os.path.join(main, '.worktrees', 'feat')
        self.git(main, 'worktree', 'add', '-q', '-b', 'feat', wt)
        bus.prepare_start(wt, self.home)
        k = self.keys()
        self.assertTrue(k[wt] and k[main], k)

    def test_a_worktree_of_a_repo_outside_the_roots_does_not_trust_that_repo(self):
        main = self.mk('elsewhere', 'repo')
        self.git(main, 'init', '-q')
        self.git(main, 'commit', '-q', '--allow-empty', '-m', 'x')
        wt = self.mk('work', 'repo-wt')
        os.rmdir(wt)
        self.git(main, 'worktree', 'add', '-q', '-b', 'feat', wt)
        bus.prepare_start(wt, self.home)
        self.assertEqual(set(self.keys()), {wt})

    def test_a_missing_folder_starts_in_the_area_with_a_note(self):
        gone = os.path.join(self.home, 'personal', 'old', 'x')
        folder, note = bus.prepare_start(gone, self.home)
        self.assertEqual(folder, os.path.join(self.home, 'personal'))
        self.assertIn(gone, note)
        self.assertTrue(self.keys()[os.path.join(self.home, 'personal')])
        folder, note = bus.prepare_start(os.path.join(self.home, 'elsewhere', 'y'), self.home)
        self.assertEqual(folder, os.path.join(self.home, 'work'))
        self.assertTrue(note)

    def test_the_default_roots_are_work_only(self):
        self.assertEqual(self.saved, (('work',), ('work',)))


class TrustImportsTest(unittest.TestCase):
    def test_imports_are_accepted_only_when_asked(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = os.path.realpath(tmp)
            repo = os.path.join(home, 'work', 'x')
            os.makedirs(repo)
            self.assertEqual(bus.trust_folder(repo, home), 'trusted')
            with open(os.path.join(home, '.claude.json')) as fh:
                proj = json.load(fh)['projects'][repo]
            self.assertFalse(any(k in proj for k in bus.IMPORT_KEYS))
            self.assertEqual(bus.trust_folder(repo, home, imports=True), 'trusted')  # trusted before: imports now
            self.assertEqual(bus.trust_folder(repo, home, imports=True), 'already')
            with open(os.path.join(home, '.claude.json')) as fh:
                proj = json.load(fh)['projects'][repo]
            self.assertTrue(all(proj[k] is True for k in bus.TRUST_KEYS + bus.IMPORT_KEYS))
            self.assertEqual(bus.trust_folder(home, home, imports=True), 'refused')


class ServerStartDirTest(unittest.TestCase):
    """The folder of a server tmux start (owner, 2026-11-25): never the home folder, where Claude asks the trust
    question every time. A missing folder under ~/work (a removed worktree) is made again and trusted, so `--resume`
    finds its transcript. A folder outside ~/work that exists (for example ~/tools) is kept as is, not made
    and not trusted. A missing outside folder, the home folder, an empty or a relative cwd start in ~/work."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.realpath(self.tmp.name)  # macOS: /var is a link; ~ on the two hosts has no link
        self.work = os.path.join(self.home, 'work')
        os.makedirs(os.path.join(self.home, '.local', 'bin'))
        os.makedirs(self.work)
        os.symlink(str(PATH), os.path.join(self.home, '.local', 'bin', 'agent-bus'))  # the trust step runs it
        self.cfg = os.path.join(self.home, '.claude.json')
        self.saved = (os.environ.get('HOME'), bus.ssh)
        os.environ['HOME'] = self.home
        self.cmds = []
        bus.ssh = self.local_ssh

    def tearDown(self):
        os.environ['HOME'], bus.ssh = self.saved
        self.tmp.cleanup()

    def local_ssh(self, cmd, timeout=40):
        """the server is this temp home: the command runs here, as ssh() does with the server role."""
        self.cmds.append(cmd)
        p = subprocess.run(['/bin/sh', '-c', cmd], capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout

    def no_tmux(self, cmd, timeout=40):
        """local_ssh, but tmux new-session fails: a spawn stops right after it."""
        if 'new-session' in cmd:
            self.cmds.append(cmd)
            return 1, ''
        return self.local_ssh(cmd, timeout)

    def trusted(self, path):
        try:
            with open(self.cfg) as fh:
                return json.load(fh)['projects'][path]['hasTrustDialogAccepted'] is True
        except (OSError, ValueError, KeyError):
            return False

    def imports(self, path):
        try:
            with open(self.cfg) as fh:
                proj = json.load(fh)['projects'][path]
            return all(proj.get(k) is True for k in bus.IMPORT_KEYS)
        except (OSError, ValueError, KeyError):
            return False

    def test_a_missing_work_folder_is_made_again_and_trusted(self):
        gone = os.path.join(self.work, 'repo-a-wt', 'fix-x')
        self.assertEqual(bus.server_start_dir(gone), (shlex.quote(gone), 'empty'))
        self.assertTrue(self.imports(gone))  # an empty folder: its CLAUDE.md imports too
        self.assertTrue(os.path.isdir(gone))
        self.assertTrue(self.trusted(gone))

    # ---- a removed git worktree comes back as a worktree of its branch (2026-11-25) ----
    def git(self, *args):
        env = dict(os.environ, GIT_CONFIG_NOSYSTEM='1', GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@t',
                   GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@t')
        return subprocess.run(['git', *args], capture_output=True, text=True, check=True, env=env).stdout.strip()

    def repo(self, name='repo-b', branches=('claude/feat-x',)):
        """A checkout on staging whose CLAUDE.md imports its AGENTS.md (as repo-b), with feature branches."""
        repo = os.path.join(self.work, name)
        os.makedirs(repo)
        self.git('-C', repo, 'init', '-q', '-b', 'staging')
        for f, text in (('CLAUDE.md', '@AGENTS.md\n'), ('AGENTS.md', 'rules\n')):
            with open(os.path.join(repo, f), 'w') as fh:
                fh.write(text)
        self.git('-C', repo, 'add', '.')
        self.git('-C', repo, 'commit', '-q', '-m', 'base')
        for b in branches:
            self.git('-C', repo, 'branch', b)
        return repo

    def removed_worktree(self, repo, folder, branch):
        wt = os.path.join(repo, '.worktrees', folder)
        self.git('-C', repo, 'worktree', 'add', '-q', wt, branch)
        shutil.rmtree(wt)  # the cleanup took the folder; git lists it until a prune
        return wt

    def test_a_removed_worktree_comes_back_on_its_branch(self):
        """A session woke in an empty folder inside the repo-b checkout and sat 6 h at «Allow external
        CLAUDE.md file imports?». Its folder name gives the branch (claude-x is claude/x); the recorded branch was
        «staging» (the hook read it in the empty folder), so a main branch name is no hint."""
        repo = self.repo()
        wt = self.removed_worktree(repo, 'claude-feat-x', 'claude/feat-x')
        self.assertEqual(bus.server_start_dir(wt, 'staging'), (shlex.quote(wt), 'worktree claude/feat-x'))
        self.assertEqual(self.git('-C', wt, 'branch', '--show-current'), 'claude/feat-x')
        self.assertTrue(os.path.isfile(os.path.join(wt, 'CLAUDE.md')))  # its own CLAUDE.md: no outside import
        self.assertTrue(self.trusted(wt))
        self.assertFalse(self.imports(wt))  # a real worktree needs no import answer
        self.assertEqual(bus.server_start_dir(wt), (shlex.quote(wt), ''))  # the next wake: it is there

    def test_the_recorded_branch_wins_when_the_name_does_not_match(self):
        repo = self.repo(branches=('feat/y',))
        wt = self.removed_worktree(repo, 'some-folder', 'feat/y')
        self.assertEqual(bus.server_start_dir(wt, 'feat/y'), (shlex.quote(wt), 'worktree feat/y'))

    def test_a_branch_only_on_origin_comes_back_tracking_it(self):
        repo = self.repo(branches=())
        self.git('-C', repo, 'remote', 'add', 'origin', os.path.join(self.home, 'no-remote'))
        self.git('-C', repo, 'update-ref', 'refs/remotes/origin/claude/z', 'HEAD')
        wt = os.path.join(repo, '.worktrees', 'claude-z')
        self.assertEqual(bus.server_start_dir(wt), (shlex.quote(wt), 'worktree claude/z'))
        self.assertEqual(self.git('-C', wt, 'rev-parse', '--abbrev-ref', '@{upstream}'), 'origin/claude/z')

    def test_an_empty_folder_from_an_earlier_wake_becomes_the_worktree(self):
        repo = self.repo()
        wt = self.removed_worktree(repo, 'claude-feat-x', 'claude/feat-x')
        os.makedirs(wt)  # what the old bus made
        self.assertEqual(bus.server_start_dir(wt), (shlex.quote(wt), 'worktree claude/feat-x'))
        self.assertTrue(os.path.isfile(os.path.join(wt, 'CLAUDE.md')))

    def test_no_branch_gives_an_empty_folder_with_its_imports_accepted(self):
        """No branch, or a branch that is out in another worktree: an empty folder, and Claude must not stop at the
        import question of the checkout around it."""
        repo = self.repo(branches=('claude/feat-x',))
        self.git('-C', repo, 'worktree', 'add', '-q', os.path.join(self.work, 'other'), 'claude/feat-x')
        for folder in ('claude-feat-x', 'claude-gone'):
            wt = os.path.join(repo, '.worktrees', folder)
            self.assertEqual(bus.server_start_dir(wt), (shlex.quote(wt), 'empty'), folder)
            self.assertEqual(os.listdir(wt), [])
            self.assertTrue(self.trusted(wt) and self.imports(wt), folder)
        empty = os.path.join(repo, '.worktrees', 'claude-gone')
        self.assertEqual(bus.server_start_dir(empty), (shlex.quote(empty), ''))  # there now: no second note
        self.assertTrue(self.imports(empty))

    def test_a_subfolder_of_a_removed_worktree_is_not_rebuilt(self):
        """Review 11-25: a session that started in <worktree>/sub must not get a worktree rooted at sub."""
        repo = self.repo(branches=('feat/y',))
        wt = self.removed_worktree(repo, 'feat-y', 'feat/y')
        sub = os.path.join(wt, 'sub')
        self.assertEqual(bus.server_start_dir(sub, 'feat/y'), (shlex.quote(sub), 'empty'))
        self.assertTrue(self.imports(sub))

    def test_two_branches_with_the_folder_name_pick_none(self):
        repo = self.repo(branches=('claude/fix-x', 'claude-fix/x'))
        wt = os.path.join(repo, '.worktrees', 'claude-fix-x')
        self.assertEqual(bus.server_start_dir(wt), (shlex.quote(wt), 'empty'))
        self.assertEqual(bus.server_start_dir(os.path.join(repo, '.worktrees', 'x2'), 'claude-fix/x')[1],
                         'worktree claude-fix/x')  # the recorded branch still wins

    def test_an_empty_folder_outside_a_worktrees_folder_is_left_alone(self):
        repo = self.repo(branches=('docs',))
        empty = os.path.join(repo, 'docs')
        os.makedirs(empty)
        self.assertEqual(bus.server_start_dir(empty), (shlex.quote(empty), ''))
        self.assertEqual(os.listdir(empty), [])  # no worktree of «docs» inside the checkout
        self.assertTrue(self.imports(empty))

    def test_a_folder_with_files_is_kept_as_is(self):
        repo = self.repo()
        self.assertEqual(bus.server_start_dir(repo), (shlex.quote(repo), ''))
        self.assertEqual(self.git('-C', repo, 'worktree', 'list').count('\n'), 0)  # no worktree added
        self.assertTrue(self.trusted(repo))
        self.assertFalse(self.imports(repo))

    def test_folder_note_says_what_the_folder_is(self):
        self.assertEqual(bus.folder_note('/w/x', ''), '')
        wt = bus.folder_note('/w/x', 'worktree claude/x')
        self.assertIn('como worktree de la rama claude/x', wt)
        self.assertIn('haz un worktree nuevo desde staging', wt)
        self.assertIn('No es un worktree', bus.folder_note('/w/x', 'empty'))

    def test_an_existing_work_folder_is_trusted_not_remade(self):
        repo = os.path.join(self.work, 'repo-a')
        os.makedirs(repo)
        self.assertEqual(bus.server_start_dir(repo), (shlex.quote(repo), ''))
        self.assertTrue(self.trusted(repo))
        self.assertEqual(bus.server_start_dir(self.work), (shlex.quote(self.work), ''))

    def test_home_empty_and_relative_start_in_work(self):
        for cwd in (self.home, self.home + '/', '', None, 'work/x', 'other-dir'):
            self.assertEqual(bus.server_start_dir(cwd), ('"$HOME/work"', ''), cwd)
        self.assertEqual(self.cmds, [])  # no ssh: nothing checked, made or trusted
        self.assertFalse(os.path.exists(self.cfg))

    def test_root_starts_in_work_with_no_ssh(self):
        """"/" has no trust either: the daily `claude -p` rows start there. It is the home case, not an outside
        folder: "$HOME/work" with no `[ -d ]` check, nothing made and nothing trusted."""
        os.symlink('/', os.path.join(self.work, 'root-link'))  # a link under ~/work to "/" is "/"
        for cwd in ('/', '//', '/.', '/..', os.path.join(self.work, 'root-link')):
            self.assertEqual(bus.server_start_dir(cwd), ('"$HOME/work"', ''), cwd)
        self.assertEqual(self.cmds, [])
        self.assertFalse(os.path.exists(self.cfg))

    def test_an_outside_folder_needs_the_exact_answer(self):
        """Only the answer "here" (a trailing newline is fine) keeps an outside folder; any other text ending in
        "here" starts in ~/work."""
        outside = os.path.join(self.home, 'tools')
        os.makedirs(outside)
        for out in ('here', 'here\n', '  here  \n'):
            bus.ssh = lambda cmd, timeout=40, out=out: (0, out)
            self.assertEqual(bus.server_start_dir(outside), (shlex.quote(outside), ''), out)
        for out in ('nothere', 'not here', 'motd\nhere', 'here\nhere'):
            bus.ssh = lambda cmd, timeout=40, out=out: (0, out)
            self.assertEqual(bus.server_start_dir(outside), ('"$HOME/work"', ''), out)

    def test_an_existing_outside_folder_is_kept_as_is(self):
        """The session needs its own folder and CLAUDE.md. Only a `[ -d ]` check: nothing made, nothing trusted."""
        kept = [os.path.join(self.home, 'other-dir'), os.path.join(self.home, 'tools'),
                os.path.join(self.home, '.local', 'share', 'agent-tasks', 'task-a'),
                os.path.join(self.home, 'work-evil', 'x')]  # a name that only starts with "work" is outside
        for d in kept:
            os.makedirs(d)
            self.assertEqual(bus.server_start_dir(d), (shlex.quote(d), ''), d)
            self.assertEqual(bus.server_start_dir(d + '/'), (shlex.quote(d), ''), d)
        self.assertEqual(len(self.cmds), 2 * len(kept), self.cmds)
        self.assertTrue(all(c.startswith('[ -d ') for c in self.cmds), self.cmds)
        self.assertFalse(any('mkdir' in c or ' trust ' in c for c in self.cmds), self.cmds)
        self.assertFalse(os.path.exists(self.cfg))

    def test_an_existing_trusted_root_folder_is_kept_and_trusted(self):
        """A folder in another trusted root gets the trust call on a server start too."""
        saved, env = bus.TRUST_ROOTS, os.environ.get('AGENT_BUS_TRUST_ROOTS')
        bus.TRUST_ROOTS = ('work', 'extra')
        os.environ['AGENT_BUS_TRUST_ROOTS'] = 'work,extra'   # the trust command runs in a child process
        try:
            d = os.path.join(self.home, 'extra')
            os.makedirs(d)
            self.assertEqual(bus.server_start_dir(d), (shlex.quote(d), ''))
            self.assertTrue(self.trusted(d))
            self.assertEqual(self.cmds[-1], f'[ -d {shlex.quote(d)} ] && {{ "$HOME/.local/bin/agent-bus" trust '
                                            f'{shlex.quote(d)} >/dev/null 2>&1; echo here; }}')
            self.assertFalse(any('mkdir' in c for c in self.cmds), self.cmds)
        finally:
            bus.TRUST_ROOTS = saved
            if env is None:
                os.environ.pop('AGENT_BUS_TRUST_ROOTS', None)
            else:
                os.environ['AGENT_BUS_TRUST_ROOTS'] = env

    def test_a_missing_outside_folder_starts_in_work(self):
        gone = [os.path.join(self.home, 'gone'), os.path.join(self.home, 'work-evil', 'x'),
                os.path.join(self.home, '.local', 'share', 'agent-tasks', 'old-task')]
        for d in gone:
            self.assertEqual(bus.server_start_dir(d), ('"$HOME/work"', ''), d)
            self.assertFalse(os.path.exists(d), d)  # not made again: only a ~/work folder is
        self.assertEqual(len(self.cmds), len(gone), self.cmds)
        self.assertFalse(any('mkdir' in c or ' trust ' in c for c in self.cmds), self.cmds)
        self.assertFalse(os.path.exists(self.cfg))

    def test_a_link_out_of_work_starts_in_its_real_folder(self):
        """A link under ~/work to an outside folder is an outside folder: its real folder when it exists, not
        trusted; ~/work when the target is gone."""
        out = os.path.join(self.home, 'secret')
        os.makedirs(out)
        link = os.path.join(self.work, 'link')
        os.symlink(out, link)
        self.assertEqual(bus.server_start_dir(link), (shlex.quote(out), ''))
        os.rmdir(out)
        self.assertEqual(bus.server_start_dir(link), ('"$HOME/work"', ''))
        self.assertFalse(os.path.exists(out))
        os.symlink(self.home, os.path.join(self.work, 'home-link'))  # a link to home is the home folder
        self.assertEqual(bus.server_start_dir(os.path.join(self.work, 'home-link')), ('"$HOME/work"', ''))
        self.assertFalse(any('mkdir' in c or ' trust ' in c for c in self.cmds), self.cmds)
        self.assertFalse(os.path.exists(self.cfg))

    def test_a_failed_or_empty_answer_starts_in_work(self):
        outside = os.path.join(self.home, 'other-dir')
        os.makedirs(outside)
        for res in ((255, ''), (0, ''), (0, None), (1, 'here'), (255, 'here')):
            bus.ssh = lambda cmd, timeout=40, res=res: res
            self.assertEqual(bus.server_start_dir(os.path.join(self.work, 'x')), ('"$HOME/work"', ''), res)
            self.assertEqual(bus.server_start_dir(outside), ('"$HOME/work"', ''), res)

    def test_handoff_spawn_from_home_starts_in_work(self):
        bus.ssh = self.no_tmux
        ok, msg = bus.handoff_spawn_remote(None, A, 'c' * 36, {'cwd': self.home}, 'go on', model='opus')
        self.assertFalse(ok, msg)
        self.assertEqual(len(self.cmds), 1, self.cmds)  # no folder step for the home folder
        self.assertIn('new-session -d -s task-wcccccccc -c "$HOME/work" ', self.cmds[0])

    def test_handoff_spawn_into_a_missing_worktree_remakes_and_trusts_it(self):
        gone = os.path.join(self.work, 'repo-b-wt', 'feat-y')
        bus.ssh = self.no_tmux
        ok, msg = bus.handoff_spawn_remote(None, A, 'c' * 36, {'cwd': gone}, 'go on', model='opus')
        self.assertFalse(ok, msg)
        self.assertTrue(os.path.isdir(gone) and self.trusted(gone))
        self.assertIn(f'-c {shlex.quote(gone)} ', self.cmds[-1])

    def test_handoff_spawn_into_a_remade_folder_puts_the_bus_note_first(self):
        """As in wake_remote: the new session must know its folder is empty, before the handoff text."""
        gone = os.path.join(self.work, 'repo-b-wt', 'feat-y')
        bus.ssh = self.no_tmux
        bus.handoff_spawn_remote(None, A, 'c' * 36, {'cwd': gone}, 'go on', model='opus')
        new = self.cmds[-1]
        note = f'Nota del bus: tu carpeta {gone} ya no existía (worktree borrado) y no encontré su rama; '
        self.assertIn(note, new)
        self.assertIn('No es un worktree: haz uno antes de editar.', new)
        self.assertLess(new.index(note), new.index('go on'))
        self.assertIn('--session-id cccccccc', new)  # the note is in the text, not in the flags
        self.assertIn('--model opus ', new)

    def test_handoff_spawn_into_an_existing_folder_has_no_note(self):
        repo = os.path.join(self.work, 'repo-a')
        outside = os.path.join(self.home, 'other-dir')
        os.makedirs(repo)
        os.makedirs(outside)
        bus.ssh = self.no_tmux
        for cwd, start in ((repo, shlex.quote(repo)), (outside, shlex.quote(outside)),
                           (os.path.join(self.home, 'gone'), '"$HOME/work"')):
            self.cmds.clear()
            bus.handoff_spawn_remote(None, A, 'c' * 36, {'cwd': cwd}, 'go on', model='opus')
            new = self.cmds[-1]
            self.assertIn(f'new-session -d -s task-wcccccccc -c {start} ', new)
            self.assertNotIn('Nota del bus', new)
        self.assertFalse(self.trusted(outside))


class InitiativeTest(BusBase):
    def test_back_to_active_clears_the_wait(self):
        """An initiative that moves again must not keep a wait from a card that is long closed."""
        bus.initiative_set(self.c, 'demo-wait', None, title='Demo', state='waiting', waits_on='Alex: card x')
        bus.initiative_set(self.c, 'demo-wait', A, state='active', text='It moved again.')
        row = self.c.execute("SELECT state, waits_on FROM initiatives WHERE slug='demo-wait'").fetchone()
        self.assertEqual((row['state'], row['waits_on']), ('active', ''))
        bus.initiative_set(self.c, 'demo-wait', A, text='No state change.', waits_on='the answer from Sam')
        row = self.c.execute("SELECT waits_on FROM initiatives WHERE slug='demo-wait'").fetchone()
        self.assertEqual(row['waits_on'], 'the answer from Sam')  # an explicit --waits is kept

    def test_set_refuses_an_empty_title(self):
        with self.c:
            pass
        code, _ = bus.initiative_set(self.c, 'demo-vacio', None, title='Demo')
        self.assertEqual(code, 0)
        code, msg = bus.initiative_set(self.c, 'demo-vacio', None, title='  ')
        self.assertEqual(code, 2, msg)
        row = self.c.execute("SELECT title FROM initiatives WHERE slug='demo-vacio'").fetchone()
        self.assertEqual(row['title'], 'Demo')

    def test_set_join_note_and_list(self):
        self.cli('initiative', 'set', 'demand', '--title', 'Demand planning', '--pmo', 'task-1')
        self.cli('initiative', 'join', 'demand', '--session', A)
        self.cli('initiative', 'note', 'demand', '--session', B, '--text', 'Campaña enviada. Falta medir.',
                 '--state', 'waiting', '--waits', 'replies from vendors', '--next', 'leer respuestas el lunes')
        rows = json.loads(self.cli('initiatives', '--json'))
        self.assertEqual(len(rows), 1)
        d = rows[0]
        self.assertEqual((d['title'], d['pmo'], d['state'], d['waits_on'], d['next_step']),
                         ('Demand planning', 'task-1', 'waiting', 'replies from vendors', 'leer respuestas el lunes'))
        self.assertEqual(sorted(x['session_id'] for x in d['live']), [A, B])
        self.assertEqual(d['last_note']['text'], 'Campaña enviada. Falta medir.')
        roles = {x['session_id']: x['role'] for x in bus.owners(self.c, 'initiative', 'demand')}
        self.assertEqual(roles, {A: 'also', B: 'also'})  # sharing an initiative demotes nobody

    def test_ended_and_parked_sessions_are_not_live(self):
        self.cli('initiative', 'set', 'demand', '--title', 'Demanda')
        self.cli('initiative', 'join', 'demand', '--session', A)
        self.cli('initiative', 'join', 'demand', '--session', B)
        with self.c:
            self.c.execute('UPDATE sessions SET ended_at=? WHERE session_id=?', (bus.now(), A))
            self.c.execute('UPDATE sessions SET parked_at=?, ended_at=? WHERE session_id=?', (bus.now(), bus.now(), B))
        d = bus.initiative_list(self.c)[0]
        self.assertEqual(d['live'], [])
        self.assertEqual([x['session_id'] for x in d['parked']], [B])

    def test_done_initiatives_leave_the_default_list(self):
        self.cli('initiative', 'set', 'ci', '--title', 'CI rápido', '--state', 'done')
        self.assertEqual(json.loads(self.cli('initiatives', '--json')), [])
        self.assertEqual(len(json.loads(self.cli('initiatives', '--json', '--all'))), 1)

    def test_bad_input_is_refused(self):
        def run(*a):
            return subprocess.run([sys.executable, str(PATH), *a], capture_output=True, text=True, timeout=5)
        self.assertEqual(run('initiative', 'set', 'Bad Slug', '--title', 'x').returncode, 2)
        self.assertEqual(run('initiative', 'set', 'nuevo').returncode, 2)  # a new one needs a title
        self.assertEqual(run('initiative', 'join', 'nope', '--session', A).returncode, 2)  # join does not create
        self.assertEqual(run('initiative', 'note', 'nope', '--session', A, '--text', 'x').returncode, 2)
        self.cli('initiative', 'set', 'demand', '--title', 'Demanda')
        self.assertEqual(run('initiative', 'set', 'demand', '--state', 'weird').returncode, 2)
        self.assertEqual(run('initiative', 'note', 'demand', '--session', A, '--text', '  ').returncode, 2)
        self.assertNotEqual(run('initiative', 'note', 'demand', '--session', A).returncode, 0)
        self.assertEqual(self.c.execute('SELECT count(*) FROM initiative_notes').fetchone()[0], 0)

    def test_park_wants_a_fresh_initiative_note(self):
        d = os.path.join(self.tmp.name, 'wt')
        subprocess.run(['git', 'init', '-q', d], check=True)
        with self.c:
            self.c.execute('UPDATE sessions SET cwd=?, pane=? WHERE session_id=?', (d, '', A))
        self.cli('initiative', 'set', 'demand', '--title', 'Demanda')
        self.cli('initiative', 'join', 'demand', '--session', A)
        code, msg = bus.park(self.c, A, ['person:Alex'], 'x', 'note')
        self.assertEqual(code, 2)
        self.assertIn('agent-bus initiative note demand', msg)
        self.assertIsNone(self.c.execute('SELECT parked_at FROM sessions WHERE session_id=?', (A,)).fetchone()[0])
        # a note from another session does not count; an old one does not count either
        self.cli('initiative', 'note', 'demand', '--session', B, '--text', 'otra sesión')
        with self.c:
            self.c.execute('INSERT INTO initiative_notes(slug, at, session_id, text) VALUES(?,?,?,?)',
                           ('demand', bus.ago(2), A, 'vieja'))
        self.assertEqual(bus.initiative_note_due(self.c, A), ['demand'])
        self.cli('initiative', 'note', 'demand', '--session', A, '--text', 'Hecho X. Falta Y. Sigue Alex.')
        self.assertEqual(bus.initiative_note_due(self.c, A), [])
        # a done initiative asks for nothing
        self.cli('initiative', 'set', 'ci', '--title', 'CI', '--state', 'done')
        with self.c:
            bus.claim(self.c, 'initiative', 'ci', A, 'also')
        self.assertEqual(bus.initiative_note_due(self.c, A), [])

    def test_handoff_keeps_the_initiative(self):
        d = os.path.join(self.tmp.name, 'wt')
        subprocess.run(['git', 'init', '-q', d], check=True)
        with self.c:
            self.c.execute('UPDATE sessions SET cwd=? WHERE session_id=?', (d, A))
        self.cli('initiative', 'set', 'demand', '--title', 'Demanda')
        self.cli('initiative', 'join', 'demand', '--session', A)
        code, msg = bus.handoff(self.c, A, 'x', 'note', new_sid='n' * 8, spawn=False)
        self.assertEqual(code, 0, msg)
        self.assertEqual([x['session_id'] for x in bus.initiative_list(self.c)[0]['live']], ['n' * 8])


class FreshWakeTest(BusBase):
    """A session parked longer than AGENT_BUS_FRESH_AFTER_S continues as a new session from its note."""
    repo = ParkTest.repo
    fake_herdr = ParkTest.fake_herdr
    msg = ParkTest.msg
    PATCHED = ('herdr', 'schedule_tab_close', 'polar_trust_card', 'ssh', 'open_cloud_tab', 'time')
    ENV = ('AGENT_BUS_FRESH_AFTER_S', 'AGENT_TASK_MODEL')

    def setUp(self):
        super().setUp()
        self.with_transcripts()
        self.addCleanup(lambda full=dict(bus._FULL): (bus._FULL.clear(), bus._FULL.update(full)))
        self.saved = {k: getattr(bus, k) for k in self.PATCHED}
        self.saved_fresh = bus.FRESH_AFTER_S
        self.saved_env = {k: os.environ.pop(k, None) for k in self.ENV}
        bus.FRESH_AFTER_S = 3600
        bus.ssh = lambda cmd, timeout=40: (1 if 'has-session' in cmd else 0, '')

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(bus, k, v)
        bus.FRESH_AFTER_S = self.saved_fresh
        for k, v in self.saved_env.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v
        super().tearDown()

    def parked(self, minutes, note='next: apply tariff', host=None, fixed=False):
        """`fixed`: a message time that does not follow the wall clock (two runs must give one text)."""
        self.repo()
        self.calls = self.fake_herdr()
        with self.c:
            bus.claim(self.c, 'pr', 'app-db#1', A)
        code, msg = bus.park(self.c, A, ['person:Alex', 'polar:aaaaaaaaaaaa', 'time:+9h'], 'tariff reply', note or 'x')
        self.assertEqual(code, 0, msg)
        with self.c:
            self.c.execute('UPDATE sessions SET parked_at=?, host=COALESCE(?, host) WHERE session_id=?',
                           (minutes_ago(minutes), host, A))
            if not note:
                self.c.execute("UPDATE events SET data=json_set(data, '$.note', '') WHERE type='park'")
        bus.match_slack(self.c, [self.msg(text='approved', **({'ts': '4102444800.0'} if fixed else {}))])

    def runs(self):
        return [c[3] for c in self.calls if c[:2] == ('pane', 'run')]

    def test_two_hours_starts_a_new_session_from_the_note(self):
        self.parked(120)
        res = bus.wake(self.c, 2)
        self.assertTrue(res[0].startswith('ok'), res)
        run = self.runs()[0]
        self.assertNotIn('--resume', run)
        self.assertIn('--session-id', run)
        self.assertIn('--model opus ', run)
        new = shlex.split(run)[shlex.split(run).index('--session-id') + 1]
        sent = shlex.split(run)[-1]
        self.assertIn('Alex wrote in DM', sent)
        self.assertIn('approved', sent)
        self.assertIn('You were parked for 2 h, so this is a new session by design. Your handoff note has the state.', sent)
        self.assertIn(f'agent-bus note {A}', sent)
        self.assertIn(f'POLAR_SESSION_ID={new} claude --session-id {new}', run)  # Polar ties the report to it
        self.assertEqual({r['session_id'] for r in bus.owners(self.c, 'pr', 'app-db#1')}, {new})
        left = {(r['kind'], r['session_id']) for r in self.c.execute('SELECT * FROM waits WHERE met_at IS NULL '
                                                                     'AND cancelled_at IS NULL')}
        self.assertEqual(left, set())  # the other open waits of the park are cancelled, as after a resume
        old = self.c.execute('SELECT ended_at, parked_at FROM sessions WHERE session_id=?', (A,)).fetchone()
        self.assertIsNotNone(old['ended_at'])
        self.assertIsNone(old['parked_at'])
        ev = self.c.execute("SELECT data FROM events WHERE type='fresh_wake'").fetchall()
        self.assertEqual(len(ev), 1)
        d = json.loads(ev[0]['data'])
        self.assertEqual((d['old'], d['new']), (A, new))
        self.assertGreaterEqual(d['parked_s'], 7200)
        self.assertEqual(self.c.execute('SELECT handoff_from FROM sessions WHERE session_id=?', (new,)).fetchone()[0], A)
        self.assertEqual(self.c.execute("SELECT count(*) FROM waits WHERE woken_at IS NOT NULL").fetchone()[0], 1)
        self.assertEqual(self.cli('note', new).strip(), 'next: apply tariff')
        self.calls.clear()
        self.assertEqual(bus.wake(self.c, 2), [])  # no second session for one wake
        self.assertEqual(self.runs(), [])

    # The follow-up command of a time wait that ends: the last part of the typed text, whole or not at all.
    def sent_text(self, minutes, cap=None, pin=False):
        """Park (person, polar and time:+9h), meet the person wait, wake; returns (typed text, time key)."""
        if cap is not None:
            self.addCleanup(setattr, bus, 'WAKE_PROMPT_CAP', bus.WAKE_PROMPT_CAP)
            bus.WAKE_PROMPT_CAP = cap
        self.parked(minutes, fixed=pin)
        if pin:  # one fixed key and message time: two builds are compared, and the text names both
            with self.c:
                self.c.execute("UPDATE waits SET key='2030-01-01T00:00:00Z' WHERE kind='time'")
        key = self.c.execute("SELECT key FROM waits WHERE kind='time'").fetchone()[0]
        bus.wake(self.c, 2)
        return shlex.split(self.runs()[0])[-1], key

    def reset_bus(self):
        self.c.close()
        os.remove(os.environ['AGENT_BUS_DB'])
        self.c = bus.connect()
        for s in (A, B):
            with self.c:
                bus.touch(self.c, s)

    def commands(self, text):
        """Every printed follow-up command, split as a shell would (fails on a cut quote)."""
        return [shlex.split('agent-bus followup add' + part.split(' | ')[0])
                for part in text.split('agent-bus followup add')[1:]]

    def check_tail_fits(self, minutes, real_cap):
        extra = real_cap - bus.WAKE_PROMPT_CAP  # the fresh path's cap is WAKE_PROMPT_CAP + 500
        full, _ = self.sent_text(minutes, pin=True)
        body = full.index(' Use these follow-up commands')
        self.reset_bus()
        sent, _ = self.sent_text(minutes, cap=body + 200 - extra, pin=True)  # room: 200 chars
        self.assertEqual(sent, full[:body] + sent[body:])  # the body is the same, not cut
        self.assertNotIn("--text 'tariff reply'", sent)  # the ready command (about 230 chars) does not fit
        self.assertIn('A time wait of that park ends now too', sent)  # the short sentence stands in for it
        self.assertIn('approved', sent)  # the met wait
        self.assertIn('agent-bus note', sent)  # the note pointer
        self.assertNotIn('Run agent-bus note for the full handoff', sent)
        self.reset_bus()
        sent, _ = self.sent_text(minutes, cap=body + 60 - extra, pin=True)  # room: 60 chars
        self.assertEqual(sent, full[:body])  # no tail at all, and no cut command
        self.assertEqual(self.commands(sent), [])

    def test_resume_text_ends_with_the_follow_up_command(self):
        sent, key = self.sent_text(10)
        self.assertTrue(sent.endswith(shlex.quote('tariff reply')), sent)
        (cmd,) = self.commands(sent)
        self.assertEqual(cmd[cmd.index('--session') + 1], A)

    def test_resume_text_over_the_cap_drops_the_whole_command(self):
        self.check_tail_fits(10, bus.WAKE_PROMPT_CAP)

    def test_fresh_text_ends_with_the_follow_up_command_and_it_runs(self):
        sent, key = self.sent_text(120)
        self.assertIn('You were parked for 2 h', sent)
        self.assertTrue(sent.endswith(shlex.quote('tariff reply')), sent)  # nothing follows the last command
        (cmd,) = self.commands(sent)
        self.assertEqual(cmd[cmd.index('--session') + 1], A)  # the old id: the follow-up goes down its chain
        out = json.loads(self.cli(*cmd[1:]))
        self.assertNotIn('error', out)
        f = self.c.execute('SELECT * FROM followups').fetchone()
        self.assertEqual((f['session_id'], f['kind'], f['key'], f['text']), (A, 'time', key, 'tariff reply'))
        new = self.c.execute('SELECT session_id FROM sessions WHERE handoff_from=?', (A,)).fetchone()[0]
        self.assertEqual(bus.successor(self.c, A), new)  # a due follow-up is delivered to the new session

    def test_fresh_text_over_the_cap_drops_the_whole_command(self):
        self.check_tail_fits(120, bus.WAKE_PROMPT_CAP + 500)

    def test_ten_minutes_resumes(self):
        self.parked(10)
        bus.wake(self.c, 2)
        run = self.runs()[0]
        self.assertTrue(run.startswith(f'claude --resume {A} '))
        self.assertNotIn('--model', run)
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='fresh_wake'").fetchone()[0], 0)

    def write_transcript(self, text):
        p = bus.transcript_file(A)
        with open(p, 'w') as f:
            f.write(json.dumps({'type': 'user', 'message': {'content': 'hi'}}) + '\n')
            f.write(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'zzprev'}]}}) + '\n')
            f.write(json.dumps({'type': 'assistant', 'message': {'content': [
                {'type': 'text', 'text': text}, {'type': 'tool_use', 'name': 'Bash'}]}}) + '\n')
        return p

    def test_two_hours_with_an_empty_note_starts_fresh_with_an_automatic_note(self):
        self.parked(120, note='')
        tr = self.write_transcript('I wait for the tariff answer.')
        res = bus.wake(self.c, 2)
        self.assertTrue(res[0].startswith('ok'), res)
        run = self.runs()[0]
        self.assertNotIn('--resume', run)
        sent = shlex.split(run)[-1]
        self.assertIn('Automatic note: the session left no handoff note', sent)
        note = self.cli('note', A)
        self.assertIn('I wait for the tariff answer.', note)
        self.assertNotIn('zzprev', note)
        self.assertIn('aaaaaaaaaaaa', note)  # the open Polar card
        self.assertIn(tr, note)  # the old transcript path

    def test_auto_note_cuts_the_last_message_to_1500_chars(self):
        self.write_transcript('x' * 5000)
        note = bus.auto_note(self.c, A)
        self.assertIn('x' * 1500, note)
        self.assertNotIn('x' * 1501, note)

    def test_report_rule_goes_to_the_handoff_prompt_and_the_auto_note(self):
        self.write_transcript('work')
        rule = 'Reports start with the answer.'
        with mock.patch.object(bus, 'REPORT_RULE', ''):
            self.assertTrue(bus.handoff_prompt('t', A).endswith('Continue the task.'))
            self.assertNotIn(rule, bus.auto_note(self.c, A))
        with mock.patch.object(bus, 'REPORT_RULE', rule):
            self.assertTrue(bus.handoff_prompt('t', A).endswith('Continue the task. ' + rule))
            self.assertTrue(bus.auto_note(self.c, A).endswith(rule))

    def test_stale_note_from_before_an_earlier_wake_is_not_used(self):
        self.parked(120, note='old state')
        with self.c:  # the session woke, ran, and parked no more
            bus.event(self.c, A, 'wake', {})
        self.write_transcript('newer work')
        park, auto, built = bus.fresh_park(self.c, A)
        self.assertTrue(auto and built)
        self.assertIn('newer work', park['note'])
        self.assertNotIn('old state', park['note'])
        with self.c:  # a newer park brings a usable note again
            bus.event(self.c, A, 'park', {'note': 'fresh state', 'waits': []})
        park, auto, built = bus.fresh_park(self.c, A)
        self.assertEqual((park['note'], auto, built), ('fresh state', False, False))

    def test_meet_resume_parks_with_the_end_time_not_now(self):
        old = minutes_ago(300)
        with self.c:
            self.c.execute('UPDATE sessions SET ended_at=?, parked_at=NULL WHERE session_id=?', (old, A))
        self.assertEqual(bus.repark_time(self.c, A), old)
        self.assertEqual(bus.meet(self.c, 'task', 'k', 's', A, add=True, resume=True), 1)
        self.assertEqual(self.c.execute('SELECT parked_at FROM sessions WHERE session_id=?', (A,)).fetchone()[0], old)

    def test_switch_off_resumes(self):
        self.parked(120)
        bus.FRESH_AFTER_S = 0
        bus.wake(self.c, 2)
        run = self.runs()[0]
        self.assertTrue(run.startswith(f'claude --resume {A} '))
        self.assertNotIn('--model', run)

    def test_env_off_at_load(self):
        env = dict(os.environ, AGENT_BUS_FRESH_AFTER_S='0')
        out = subprocess.run([sys.executable, '-c', 'import importlib.machinery as m, sys; '
                              'mod = m.SourceFileLoader("b", sys.argv[1]).load_module(); print(mod.FRESH_AFTER_S)', str(PATH)],
                             capture_output=True, text=True, env=env).stdout
        self.assertEqual(out.strip(), '0')

    def test_failed_start_undoes_the_move_and_the_next_wake_tries_again(self):
        self.parked(120)
        bus.herdr = lambda *a, timeout=15: json.dumps({'result': {}})  # tab create gives no tab
        res = bus.wake(self.c, 2)
        self.assertTrue(res[0].startswith('failed'), res)
        self.assertEqual(bus.owners(self.c, 'pr', 'app-db#1')[0]['session_id'], A)
        row = self.c.execute('SELECT ended_at, parked_at FROM sessions WHERE session_id=?', (A,)).fetchone()
        self.assertIsNone(row['ended_at'])
        self.assertIsNotNone(row['parked_at'])
        self.assertEqual(self.c.execute("SELECT count(*) FROM waits WHERE woken_at IS NOT NULL").fetchone()[0], 0)
        self.assertEqual(self.c.execute("SELECT count(*) FROM sessions").fetchone()[0], 2)  # A and B only
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='fresh_wake'").fetchone()[0], 0)

    def fake_ssh(self, live=lambda cmd: False):
        """ssh: has-session answers rc 0 when `live(cmd)`; capture-pane shows a ready screen (no 60 s poll)."""
        def fn(cmd, timeout=40):
            self.cmds.append(cmd)
            if 'has-session' in cmd:
                return (0, '') if live(cmd) else (1, '')
            return 0, ('❯ ' if 'capture-pane' in cmd else '')
        return fn

    def remote(self, minutes, note='next: apply tariff'):
        self.parked(minutes, note, host='server')
        with self.c:
            self.c.execute("UPDATE sessions SET tmux='task-waaaaaaaa', cwd='/Users/x/w' WHERE session_id=?", (A,))
        self.cmds = []
        bus.ssh = self.fake_ssh()
        bus.open_cloud_tab = lambda *a, **k: ('w4:t9', 'w4:p9')
        self.tmux = []
        self.saved_dt = bus.deliver_tmux
        bus.deliver_tmux = lambda name, text, stash=False: self.tmux.append((name, text)) or 0

    def test_remote_two_hours_starts_a_new_tmux_session(self):
        self.remote(120)
        try:
            res = bus.wake(self.c, 2)
        finally:
            bus.deliver_tmux = self.saved_dt
        self.assertTrue(res[0].startswith('ok'), res)
        new_cmd = [c for c in self.cmds if 'new-session' in c]
        self.assertEqual(len(new_cmd), 1)
        self.assertIn('--session-id', new_cmd[0])
        self.assertIn('--model opus ', new_cmd[0])
        self.assertNotIn('--resume', new_cmd[0])
        self.assertIn('You were parked for 2 h', new_cmd[0])
        self.assertIn('Alex wrote in DM', new_cmd[0])
        self.assertEqual(self.tmux, [])
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='fresh_wake'").fetchone()[0], 1)
        self.cmds.clear()
        self.assertEqual(bus.wake(self.c, 2), [])
        self.assertEqual([c for c in self.cmds if 'new-session' in c], [])

    def test_remote_ten_minutes_resumes(self):
        self.remote(10)
        try:
            bus.wake(self.c, 2)
        finally:
            bus.deliver_tmux = self.saved_dt
        new_cmd = [c for c in self.cmds if 'new-session' in c][0]
        self.assertIn(f'--resume {A}', new_cmd)
        self.assertNotIn('--model', new_cmd)

    def test_remote_empty_note_with_a_transcript_starts_fresh_with_an_automatic_note(self):
        self.remote(120, note='')
        try:
            bus.wake(self.c, 2)
        finally:
            bus.deliver_tmux = self.saved_dt
        new_cmd = [c for c in self.cmds if 'new-session' in c][0]
        self.assertNotIn('--resume', new_cmd)
        self.assertIn('Automatic note', new_cmd)

    def test_remote_empty_note_resumes(self):
        self.remote(120, note='')
        try:
            with mock.patch.object(bus, 'transcript_file', lambda sid: None):  # it is on the other machine
                bus.wake(self.c, 2)
        finally:
            bus.deliver_tmux = self.saved_dt
        self.assertIn(f'--resume {A}', [c for c in self.cmds if 'new-session' in c][0])

    def test_park_made_during_a_resume_is_not_stale(self):
        self.parked(120, note='old state')
        t0 = minutes_ago(5)
        with self.c:  # the wake began at t0; its event is written after the resume ran, so after the new park
            bus.event(self.c, A, 'park', {'note': 'real note', 'waits': []})
            bus.event(self.c, A, 'wake', {'t0': minutes_ago(10)})
        park, auto, built = bus.fresh_park(self.c, A)
        self.assertEqual((park['note'], built), ('real note', False))
        with self.c:  # a park from before t0 is stale
            bus.event(self.c, A, 'wake', {'t0': bus.now()})
        self.c.execute("UPDATE events SET at=? WHERE type='park'", (minutes_ago(20),))
        self.assertTrue(bus.fresh_park(self.c, A)[2])

    def test_remote_running_tmux_keeps_the_old_path(self):
        self.remote(120)
        bus.ssh = self.fake_ssh(lambda cmd: True)  # has-session: it runs
        try:
            bus.wake(self.c, 2)
        finally:
            bus.deliver_tmux = self.saved_dt
        self.assertEqual([c for c in self.cmds if 'new-session' in c], [])
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='fresh_wake'").fetchone()[0], 0)

    def test_task_model_tier_precedence(self):
        """env > hard marker > tier routine (sonnet) > opus. An unknown tier or build is the default."""
        self.assertEqual(bus.task_model('x', tier='routine'), 'sonnet')
        self.assertEqual(bus.task_model('x', tier='Routine'), 'sonnet')
        for t in ('build', '', None, 'huge'):
            self.assertEqual(bus.task_model('x', tier=t), 'opus', t)
        self.assertEqual(bus.task_model('x [fable]', tier='routine'), 'fable')
        self.assertEqual(bus.task_model('x', use_env=False, tier='routine'), 'sonnet')
        os.environ['AGENT_TASK_MODEL'] = 'opus'
        self.assertEqual(bus.task_model('x', tier='routine'), 'opus')
        os.environ['AGENT_TASK_MODEL'] = ''
        self.assertEqual(bus.task_model('x', tier='routine'), '')

    def test_task_model(self):
        self.assertEqual(bus.task_model('plain'), 'opus')
        self.assertEqual(bus.task_model(''), 'opus')
        for m in ('[difícil]', '[dificil]', '[fable]', '[DIFÍCIL]', 'x [Fable] y'):
            self.assertEqual(bus.task_model('task ' + m), 'fable', m)
        os.environ['AGENT_TASK_MODEL'] = 'sonnet'
        self.assertEqual(bus.task_model('[fable]'), 'sonnet')
        self.assertEqual(bus.model_flag('x'), '--model sonnet ')
        os.environ['AGENT_TASK_MODEL'] = ''
        self.assertEqual(bus.task_model('x'), '')
        self.assertEqual(bus.model_flag('x'), '')

    # -- durable fresh start (findings of 2026-11-20) --------------------------------------------------------------
    def agents(self, sids):
        """Herdr `agent list` answers with these session ids (None: the default fake, no answer)."""
        inner = bus.herdr

        def fake(*a, timeout=15):
            if a[:2] == ('agent', 'list') and sids is not None:
                self.calls.append(a)
                return json.dumps({'result': {'agents': [{'agent_session': {'value': s}, 'pane_id': 'w4:p9'}
                                                         for s in sids]}})
            return inner(*a, timeout=timeout)
        bus.herdr = fake

    def expire_lease(self):
        with self.c:
            self.c.execute('UPDATE waits SET waking_at=? WHERE waking_at IS NOT NULL', (minutes_ago(30),))

    def pending(self):
        rows = self.c.execute("SELECT data FROM events WHERE session_id=? AND type='fresh-pending'", (A,)).fetchall()
        return json.loads(rows[-1]['data'])['new'] if rows else None

    def lease_held(self):
        return self.c.execute('SELECT count(*) FROM waits WHERE waking_at IS NOT NULL').fetchone()[0] > 0

    def assert_not_moved(self, new):
        """Before a confirmed start nothing of the old session moved: claims, waits, the park."""
        self.assertEqual(bus.owners(self.c, 'pr', 'app-db#1')[0]['session_id'], A)
        row = self.c.execute('SELECT ended_at, parked_at FROM sessions WHERE session_id=?', (A,)).fetchone()
        self.assertIsNone(row['ended_at'])
        self.assertIsNotNone(row['parked_at'])
        self.assertEqual(self.c.execute('SELECT count(*) FROM waits WHERE woken_at IS NOT NULL OR cancelled_at IS NOT NULL '
                                        'OR session_id<>?', (A,)).fetchone()[0], 0)
        n = self.c.execute('SELECT handoff_from, ended_at FROM sessions WHERE session_id=?', (new,)).fetchone()
        self.assertIsNone(n['handoff_from'])  # successor() still gives the old session
        self.assertIsNotNone(n['ended_at'])
        self.assertEqual(bus.successor(self.c, A), A)
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='fresh_wake'").fetchone()[0], 0)

    def assert_moved(self, new):
        self.assertEqual({r['session_id'] for r in bus.owners(self.c, 'pr', 'app-db#1')}, {new})
        self.assertEqual(self.c.execute('SELECT handoff_from FROM sessions WHERE session_id=?', (new,)).fetchone()[0], A)
        self.assertIsNotNone(self.c.execute('SELECT ended_at FROM sessions WHERE session_id=?', (A,)).fetchone()[0])
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='fresh_wake'").fetchone()[0], 1)
        self.assertFalse(self.lease_held())
        self.assertEqual(self.c.execute("SELECT count(*) FROM sessions").fetchone()[0], 3)  # A, B, new: one new session

    def new_of(self, run):
        parts = shlex.split(run)
        return parts[parts.index('--session-id') + 1]

    def test_process_dies_before_the_start_next_wake_starts_the_same_id(self):
        self.parked(120)
        real = bus.handoff_spawn
        bus.handoff_spawn = lambda *a, **k: (_ for _ in ()).throw(SystemExit(-9))  # killed here
        try:
            with self.assertRaises(SystemExit):
                bus.wake(self.c, 2)
        finally:
            bus.handoff_spawn = real
        new = self.pending()
        self.assertIsNotNone(new)
        self.assert_not_moved(new)
        self.assertTrue(self.lease_held())
        self.assertEqual(bus.wake(self.c, 2), [])  # the lease holds: no start before WAKE_LEASE
        self.expire_lease()
        self.agents([])  # Herdr answers: the new id does not run
        res = bus.wake(self.c, 2)
        self.assertTrue(res[0].startswith('ok'), res)
        self.assertEqual([self.new_of(r) for r in self.runs()], [new])  # the SAME id
        self.assert_moved(new)

    def test_unknown_start_then_the_new_id_runs_finishes_without_a_second_start(self):
        self.parked(120)
        real = bus.handoff_spawn
        bus.handoff_spawn = lambda *a, **k: (False, 'not known if claude started in tab w4:t9 (herdr did not answer)')
        try:
            res = bus.wake(self.c, 2)
        finally:
            bus.handoff_spawn = real
        self.assertTrue(res[0].startswith('failed'), res)
        new = self.pending()
        self.assert_not_moved(new)
        self.assertTrue(self.lease_held())  # kept: a slow start is not started twice
        self.assertEqual(bus.wake(self.c, 2), [])
        self.expire_lease()
        self.agents([new])
        self.calls.clear()
        res = bus.wake(self.c, 2)
        self.assertTrue(res[0].startswith('ok'), res)
        self.assertEqual(self.runs(), [])  # no second claude
        self.assert_moved(new)
        self.assertEqual(self.c.execute('SELECT pane FROM sessions WHERE session_id=?', (new,)).fetchone()[0], 'w4:p9')
        self.assertEqual(self.cli('note', new).strip(), 'next: apply tariff')

    def test_unknown_start_then_not_running_starts_the_same_id(self):
        self.parked(120)
        real = bus.handoff_spawn
        bus.handoff_spawn = lambda *a, **k: (False, 'not known if claude started in tab w4:t9 (herdr did not answer)')
        try:
            bus.wake(self.c, 2)
        finally:
            bus.handoff_spawn = real
        new = self.pending()
        self.expire_lease()
        self.agents(None)  # Herdr does not answer: not known, nothing starts, nothing moves
        res = bus.wake(self.c, 2)
        self.assertTrue(res[0].startswith('failed'), res)
        self.assertIn('not known', res[0])
        self.assertEqual(self.runs(), [])
        self.assert_not_moved(new)
        self.agents([])
        res = bus.wake(self.c, 2)
        self.assertTrue(res[0].startswith('ok'), res)
        self.assertEqual([self.new_of(r) for r in self.runs()], [new])
        self.assert_moved(new)

    def test_exception_after_a_real_start_keeps_the_pending_id(self):
        self.parked(120)
        real = bus.handoff_spawn

        def spawn(*a, **k):
            real(*a, **k)
            raise RuntimeError('bus write after the start')
        bus.handoff_spawn = spawn
        try:
            res = bus.wake(self.c, 2)
        finally:
            bus.handoff_spawn = real
        self.assertTrue(res[0].startswith('failed'), res)
        new = self.pending()
        self.assertEqual([self.new_of(r) for r in self.runs()], [new])
        self.assertTrue(self.lease_held())
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='fresh_wake'").fetchone()[0], 0)
        self.expire_lease()
        self.calls.clear()
        res = bus.wake(self.c, 2)  # its pane is in the row: it ran
        self.assertTrue(res[0].startswith('ok'), res)
        self.assertEqual(self.runs(), [])
        self.assert_moved(new)

    def test_undo_that_raises_keeps_the_pending_id_and_the_next_wake_uses_it(self):
        self.parked(120)
        inner = bus.herdr
        bus.herdr = lambda *a, timeout=15: json.dumps({'result': {}}) if a[:2] == ('tab', 'create') else inner(*a, timeout=timeout)
        with self.c:
            self.c.execute("CREATE TRIGGER no_del BEFORE DELETE ON sessions BEGIN SELECT RAISE(ABORT, 'locked'); END")
        res = bus.wake(self.c, 2)
        self.assertTrue(res[0].startswith('failed'), res)
        new = self.pending()
        self.assertIsNotNone(new)  # the undo failed: the pending id stays
        self.assert_not_moved(new)
        self.assertFalse(self.lease_held())  # the start certainly failed: the next wake may try now
        with self.c:
            self.c.execute('DROP TRIGGER no_del')
        bus.herdr = inner
        self.agents([])
        res = bus.wake(self.c, 2)
        self.assertTrue(res[0].startswith('ok'), res)
        self.assertEqual([self.new_of(r) for r in self.runs()], [new])
        self.assert_moved(new)

    def test_failed_final_write_keeps_the_lease_and_the_next_wake_finishes(self):
        self.parked(120)
        real = bus.write_retry
        bus.write_retry = lambda c, fn, tries=4: False
        try:
            with self.assertRaises(bus.BusOffline) as cm:
                bus.wake(self.c, 2)
        finally:
            bus.write_retry = real
        self.assertTrue(cm.exception.after_start)
        new = self.pending()
        self.assertEqual(len(self.runs()), 1)
        self.assert_not_moved(new)
        self.assertTrue(self.lease_held())
        self.expire_lease()
        self.calls.clear()
        res = bus.wake(self.c, 2)
        self.assertTrue(res[0].startswith('ok'), res)
        self.assertEqual(self.runs(), [])
        self.assert_moved(new)

    def test_old_open_waits_are_cancelled_not_moved(self):
        self.parked(120)
        res = bus.wake(self.c, 2)
        self.assertTrue(res[0].startswith('ok'), res)
        new = self.new_of(self.runs()[0])
        rows = self.c.execute('SELECT kind, session_id, cancelled_at FROM waits WHERE met_at IS NULL').fetchall()
        self.assertEqual({(r['kind'], r['session_id']) for r in rows}, {('polar', A), ('time', A)})
        self.assertTrue(all(r['cancelled_at'] for r in rows))
        self.assertEqual(self.c.execute('SELECT count(*) FROM waits WHERE session_id=?', (new,)).fetchone()[0], 0)

    def set_pane(self, pane):
        with self.c:
            self.c.execute('UPDATE sessions SET pane=? WHERE session_id=?', (pane, A))

    def test_fresh_wake_does_not_close_a_reused_old_pane(self):
        self.parked(120)
        self.set_pane('w4:p5')  # stale: Herdr now shows this pane in another tab
        self.calls.clear()  # the park closed the tab of its own time
        inner = bus.herdr

        def fake(*a, timeout=15):
            if a[:2] == ('pane', 'list'):
                self.calls.append(a)
                return json.dumps({'result': {'panes': [{'pane_id': 'w4:p5', 'tab_id': 'w4:t5'},
                                                        {'pane_id': 'w4:p9', 'tab_id': 'w4:t9'}]}})
            return inner(*a, timeout=timeout)
        bus.herdr = fake
        res = bus.wake(self.c, 2)
        self.assertTrue(res[0].startswith('ok'), res)
        self.assertEqual(len(self.runs()), 1)
        self.assertEqual([c for c in self.calls if c[0] == 'close'], [])
        # a normal handoff (close_old default) still closes the old tab
        self.calls.clear()
        with self.c:
            bus.touch(self.c, NEW)
        ok, msg = bus.handoff_spawn(self.c, A, NEW, delay=0, poll=0)
        self.assertTrue(ok, msg)
        self.assertIn(('close', 'w4:t5'), self.calls)

    def test_fresh_finish_keeps_the_new_sessions_own_note(self):
        self.parked(120)
        real = bus.handoff_spawn
        bus.handoff_spawn = lambda *a, **k: (False, 'not known if claude started in tab w4:t9 (herdr did not answer)')
        try:
            bus.wake(self.c, 2)
        finally:
            bus.handoff_spawn = real
        new = self.pending()
        with self.c:  # the new session registered and parked with its own note
            bus.event(self.c, new, 'park', {'note': 'own note', 'waits': [], 'about': 'x'})
        parks = lambda: self.c.execute("SELECT count(*) FROM events WHERE session_id=? AND type='park'", (new,)).fetchone()[0]
        self.assertEqual(parks(), 1)
        bus.fresh_finish(self.c, A, new, [], 7200, 'found running')
        self.assertEqual(parks(), 1)
        self.assertEqual(bus.last_park(self.c, new)['note'], 'own note')
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='fresh_wake'").fetchone()[0], 1)

    def test_fresh_finish_writes_the_old_note_when_the_new_session_has_none(self):
        self.parked(120)
        real = bus.handoff_spawn
        bus.handoff_spawn = lambda *a, **k: (False, 'not known if claude started in tab w4:t9 (herdr did not answer)')
        try:
            bus.wake(self.c, 2)
        finally:
            bus.handoff_spawn = real
        new = self.pending()
        self.assertEqual(bus.last_park(self.c, new), {})
        bus.fresh_finish(self.c, A, new, [], 7200, 'found running')
        self.assertEqual(bus.last_park(self.c, new)['note'], 'next: apply tariff')
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE session_id=? AND type='park'",
                                        (new,)).fetchone()[0], 1)

    def test_server_does_not_restart_a_pending_laptop_row(self):
        self.parked(120)
        real = bus.handoff_spawn
        bus.handoff_spawn = lambda *a, **k: (False, 'not known if claude started in tab w4:t9 (herdr did not answer)')
        try:
            bus.wake(self.c, 2)
        finally:
            bus.handoff_spawn = real
        new = self.pending()
        self.assertTrue(self.lease_held())
        self.expire_lease()
        self.cmds = []
        bus.ssh = self.fake_ssh()
        with self.c:  # the server may wake it: staged
            self.c.execute('UPDATE sessions SET stage=? WHERE session_id=?', (json.dumps({'ok': True, 'seen': '9999'}), A))
        self.calls.clear()
        saved_role = os.environ.get('AGENT_BUS_ROLE')
        os.environ['AGENT_BUS_ROLE'] = 'server'
        try:
            res = bus.wake(self.c, 2)
        finally:
            os.environ.pop('AGENT_BUS_ROLE', None)
            if saved_role is not None:
                os.environ['AGENT_BUS_ROLE'] = saved_role
        self.assertTrue(res[0].startswith('failed'), res)
        self.assertIn('not known', res[0])
        self.assertEqual([c for c in self.cmds if 'new-session' in c or '--session-id' in c], [])
        self.assertEqual([c for c in self.calls if c[:2] == ('tab', 'create')], [])
        self.assertEqual(self.runs(), [])
        self.assert_not_moved(new)

    def test_bad_fresh_pending_event_does_not_break_wake(self):
        self.parked(120)
        bus.FRESH_AFTER_S = 0
        with self.c:
            bus.event(self.c, A, 'fresh-pending', {})
            self.c.execute("UPDATE events SET data='{not json' WHERE type='fresh-pending'")
        self.assertIsNone(bus.fresh_pending(self.c, A))
        with self.c:
            self.c.execute("UPDATE events SET data='[1]' WHERE type='fresh-pending'")
        self.assertIsNone(bus.fresh_pending(self.c, A))
        res = bus.wake(self.c, 2)
        self.assertTrue(res[0].startswith('ok'), res)
        self.assertTrue(self.runs()[0].startswith(f'claude --resume {A} '))

    def test_no_pane_in_new_tab_closes_the_tab(self):
        self.parked(120)
        inner = bus.herdr

        def fake(*a, timeout=15):
            if a[:2] == ('pane', 'list'):
                self.calls.append(a)
                return json.dumps({'result': {'panes': [{'pane_id': 'w4:p1', 'tab_id': 'w4:t1'}]}})
            return inner(*a, timeout=timeout)
        bus.herdr = fake
        with self.c:
            bus.touch(self.c, NEW)
        ok, msg = bus.handoff_spawn(self.c, A, NEW, delay=0, poll=0)
        self.assertEqual((ok, msg), (False, 'no pane in new tab'))
        self.assertIn(('tab', 'close', 'w4:t9'), self.calls)
        self.assertEqual(self.runs(), [])

    def test_resume_with_no_pane_closes_the_tab(self):
        self.parked(10)  # under FRESH_AFTER_S: a resume, not a new session
        inner = bus.herdr

        def fake(*a, timeout=15):
            if a[:2] == ('pane', 'list'):
                self.calls.append(a)
                return json.dumps({'result': {'panes': [{'pane_id': 'w4:p1', 'tab_id': 'w4:t1'}]}})
            return inner(*a, timeout=timeout)
        bus.herdr = fake
        res = bus.wake(self.c, 2)
        self.assertTrue(res and 'no pane in new tab' in res[0], res)
        self.assertIn(('tab', 'close', 'w4:t9'), self.calls)
        self.assertEqual(self.runs(), [])

    def test_server_staged_laptop_session_takes_the_fresh_path(self):
        self.remote(120)
        bus.deliver_tmux = self.saved_dt
        with self.c:
            self.c.execute("UPDATE sessions SET host='local', tmux=NULL, stage=? WHERE session_id=?",
                           (json.dumps({'ok': True, 'seen': '9999'}), A))
        moves = []

        def move_staged(c, sid, s):
            moves.append(sid)
            with c:
                c.execute("UPDATE sessions SET host=?, cwd='/Users/x/w' WHERE session_id=?", (bus.SERVER_LABEL, sid))
            return True, '/Users/x/w'
        saved_ms, saved_role = bus.move_staged, os.environ.get('AGENT_BUS_ROLE')
        bus.move_staged = move_staged
        os.environ['AGENT_BUS_ROLE'] = 'server'
        try:
            res = bus.wake(self.c, 2)
        finally:
            bus.move_staged = saved_ms
            os.environ.pop('AGENT_BUS_ROLE', None)
            if saved_role is not None:
                os.environ['AGENT_BUS_ROLE'] = saved_role
        self.assertTrue(res[0].startswith('ok'), res)
        self.assertEqual(moves, [A])
        new_cmd = [c for c in self.cmds if 'new-session' in c]
        self.assertEqual(len(new_cmd), 1)
        self.assertIn('--session-id', new_cmd[0])
        self.assertNotIn('--resume', new_cmd[0])
        self.assertIn('You now run on server', new_cmd[0])
        self.assertIn('You were parked for 2 h', new_cmd[0])
        self.assertTrue(any('agent-bus" trust' in c and '/Users/x/w' in c for c in self.cmds))
        new = self.pending()
        self.assertEqual(self.c.execute('SELECT host, cwd FROM sessions WHERE session_id=?', (new,)).fetchone()[:],
                         (bus.SERVER_LABEL, '/Users/x/w'))
        self.assert_moved(new)

    def test_remote_old_session_live_in_task_id8_takes_the_old_path(self):
        self.remote(120)
        live = f"'=task-{A[:8]}'"
        bus.ssh = self.fake_ssh(lambda cmd: live in cmd)
        try:
            bus.wake(self.c, 2)
        finally:
            bus.deliver_tmux = self.saved_dt
        self.assertTrue(any(live in c for c in self.cmds))
        self.assertFalse(any('--session-id' in c for c in self.cmds))
        self.assertIsNone(self.pending())
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='fresh_wake'").fetchone()[0], 0)

    def test_remote_old_session_live_in_its_row_tmux_takes_the_old_path(self):
        self.remote(120)
        with self.c:
            self.c.execute("UPDATE sessions SET tmux='owner-x' WHERE session_id=?", (A,))
        bus.ssh = self.fake_ssh(lambda cmd: "'=owner-x'" in cmd)
        try:
            bus.wake(self.c, 2)
        finally:
            bus.deliver_tmux = self.saved_dt
        self.assertFalse(any('--session-id' in c for c in self.cmds))
        self.assertIsNone(self.pending())

    def test_recorded_model_survives_a_fresh_wake(self):
        self.parked(120)
        self.cli('register', '--session', A, '--model', 'fable')
        res = bus.wake(self.c, 2)
        self.assertTrue(res[0].startswith('ok'), res)
        run = self.runs()[0]
        self.assertIn('--model fable ', run)
        self.assertEqual(bus.recorded_model(self.c, self.new_of(run)), 'fable')
        os.environ['AGENT_TASK_MODEL'] = 'sonnet'  # the env still wins over the record
        self.assertEqual(bus.successor_model(self.c, A, 'x'), ('sonnet', 'fable'))

    def test_no_record_keeps_the_rule(self):
        self.parked(120)
        bus.wake(self.c, 2)
        run = self.runs()[0]
        self.assertIn('--model opus ', run)
        self.assertEqual(bus.recorded_model(self.c, self.new_of(run)), 'opus')

    # ---- the model a session really runs (transcript), not only the launcher's record ----
    def say(self, sid, *lines):
        """Append transcript lines of `sid`: ('model', extra dict) is an assistant line."""
        with open(bus.transcript_file(sid), 'a') as fh:
            for m, extra in lines:
                d = {'type': 'assistant', 'message': {'role': 'assistant', 'model': m}}
                d.update(extra)
                fh.write(json.dumps(d) + '\n')
            fh.write(json.dumps({'type': 'user', 'message': {'role': 'user', 'content': 'hi'}}) + '\n')

    def models(self, sid=A):
        return [json.loads(r['data'])['model'] for r in
                self.c.execute("SELECT data FROM events WHERE session_id=? AND type='model' ORDER BY rowid", (sid,))]

    def test_observed_model_ignores_sidechain_and_synthetic_lines(self):
        self.say(A, ('claude-fable-5-2', {}), ('claude-haiku-5', {'isSidechain': True}), ('<synthetic>', {}))
        self.assertEqual(bus.observed_model(bus.transcript_file(A)), 'claude-fable-5-2')
        self.assertIsNone(bus.observed_model(bus.transcript_file(B)) if os.path.exists(bus.transcript_file(B)) else None)
        self.assertIsNone(bus.observed_model(os.path.join(self.tmp.name, 'missing.jsonl')))
        open(bus.transcript_file(B), 'w').write('not json\n{"type": "user"}\n')
        self.assertIsNone(bus.observed_model(bus.transcript_file(B)))

    def test_observed_model_reads_the_tail_of_a_big_file(self):
        self.say(A, ('claude-opus-5-5', {}))
        with open(bus.transcript_file(A), 'a') as fh:  # far more than the first window, no assistant line
            fh.write(json.dumps({'type': 'user', 'message': {'role': 'user', 'content': 'x' * 400000}}) + '\n')
        self.assertEqual(bus.observed_model(bus.transcript_file(A)), 'claude-opus-5-5')
        self.say(A, ('claude-fable-5-2', {}))
        self.assertEqual(bus.observed_model(bus.transcript_file(A)), 'claude-fable-5-2')

    def test_803df235_observed_model_wins_over_the_stale_launcher_record(self):
        """2026-11-28: the bus said opus, the owner had switched to Fable with /model; the wake started on opus."""
        self.parked(120)
        self.cli('register', '--session', A, '--model', 'opus')
        self.say(A, ('claude-fable-5-2', {}))
        bus._FULL.clear(); bus._FULL['fable'] = False
        res = bus.wake(self.c, 2)
        self.assertTrue(res[0].startswith('ok'), res)
        run = self.runs()[0]
        self.assertIn('--model claude-fable-5-2 ', run)
        self.assertEqual(bus.recorded_model(self.c, self.new_of(run)), 'claude-fable-5-2')

    def test_hand_started_session_hands_off_on_its_transcript_model(self):
        self.say(A, ('claude-fable-5-2', {}))
        bus._FULL.clear(); bus._FULL['fable'] = False
        self.assertEqual(bus.successor_model(self.c, A, 'x'), ('claude-fable-5-2', 'claude-fable-5-2'))
        self.assertEqual(self.models(), ['claude-fable-5-2'])

    def test_a_sonnet_session_hands_off_on_sonnet(self):
        """A routine task starts on sonnet; its handoff or fresh wake keeps sonnet, not the opus rule."""
        bus._FULL.clear(); bus._FULL['fable'] = False
        bus.start_flag(self.c, A, 'plain', 'routine')
        self.assertEqual(bus.successor_model(self.c, A, 'plain'), ('sonnet', 'sonnet'))
        self.say(A, ('claude-sonnet-5-5', {}))
        self.assertEqual(bus.successor_model(self.c, A, 'plain'), ('sonnet', 'sonnet'))  # same family: the alias stays

    def test_no_transcript_model_keeps_the_old_fallback(self):
        self.assertEqual(bus.successor_model(self.c, A, 'x'), ('opus', 'opus'))
        self.assertEqual(bus.successor_model(self.c, A, 'x [fable]'), ('fable', 'fable'))
        self.assertEqual(self.models(), [])

    def test_no_duplicate_model_event_when_the_model_did_not_change(self):
        self.say(A, ('claude-fable-5-2', {}))
        bus.observe_model(self.c, A)
        bus.observe_model(self.c, A)
        self.assertEqual(self.models(), ['claude-fable-5-2'])
        self.say(A, ('claude-opus-5-5', {}))  # a /model change
        bus.observe_model(self.c, A)
        self.assertEqual(self.models(), ['claude-fable-5-2', 'claude-opus-5-5'])
        self.cli('register', '--session', B, '--model', 'fable')  # the alias and the id are the same model
        self.say(B, ('claude-fable-5-2', {}))
        bus.observe_model(self.c, B)
        self.assertEqual(self.models(B), ['fable'])

    def test_alias_and_id_are_the_same_model_in_the_weekly_limit_swap(self):
        self.assertTrue(bus.same_model('fable', 'claude-fable-5-2'))
        self.assertFalse(bus.same_model('fable', 'claude-opus-5-5'))
        self.assertFalse(bus.same_model('', 'fable'))
        bus._FULL.clear(); bus._FULL['fable'] = True
        self.assertEqual(bus.flag_of('claude-fable-5-2'), '--model opus ')
        self.assertEqual(bus.flag_of('claude-opus-5-5'), '--model claude-opus-5-5 ')
        bus._FULL['fable'] = False
        self.assertEqual(bus.flag_of('claude-fable-5-2'), '--model claude-fable-5-2 ')

    def test_swap_on_a_continuation_logs_both_session_ids(self):
        bus._FULL.clear(); bus._FULL['fable'] = True
        with mock.patch.object(bus, 'log_line') as ll:
            bus.log_swap('claude-fable-5-2', A, NEW)
        self.assertTrue(any(A[:8] in c.args[0] and NEW[:8] in c.args[0] and 'opus' in c.args[0] for c in ll.call_args_list))
        with mock.patch.object(bus, 'log_line') as ll:
            bus.log_swap('claude-opus-5-5', A, NEW)
        ll.assert_not_called()

    def test_stop_hook_records_the_model_once(self):
        self.say(A, ('claude-fable-5-2', {}))
        payload = {'hook_event_name': 'Stop', 'session_id': A, 'transcript_path': bus.transcript_file(A)}
        bus.hook(json.dumps(payload), c=self.c)
        bus.hook(json.dumps(payload), c=self.c)
        self.assertEqual(self.models(), ['claude-fable-5-2'])
        bus.hook(json.dumps(dict(payload, observed_model='claude-opus-5-5')), c=self.c)  # read on the laptop
        self.assertEqual(self.models(), ['claude-fable-5-2', 'claude-opus-5-5'])
        bus.hook(json.dumps(dict(payload, transcript_path='/nope/x.jsonl')), c=self.c)  # a bad path never fails
        self.assertEqual(len(self.models()), 2)

    def test_park_and_handoff_record_the_model(self):
        self.say(A, ('claude-fable-5-2', {}))
        self.repo()
        self.calls = self.fake_herdr()
        code, msg = bus.park(self.c, A, ['person:Gerry'], 'x', 'note')
        self.assertEqual(code, 0, msg)
        self.assertEqual(self.models(), ['claude-fable-5-2'])
        self.say(B, ('claude-opus-5-5', {}))
        code, msg = bus.handoff(self.c, B, 'x', 'note', new_sid='n' * 8, allow_dirty=True, spawn=False)
        self.assertEqual(code, 0, msg)
        self.assertEqual(self.models(B), ['claude-opus-5-5'])

    def test_a_plain_resume_has_no_model_flag(self):
        self.parked(10)
        self.cli('register', '--session', A, '--model', 'fable')
        bus._FULL.clear(); bus._FULL['fable'] = False
        bus.wake(self.c, 2)
        run = self.runs()[0]
        self.assertTrue(run.startswith(f"claude --resume {A} --permission-mode auto '"), run)
        self.assertEqual(run.count('--permission-mode auto'), 1)
        self.assertNotIn('--model', run)
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='fresh_wake'").fetchone()[0], 0)

    def test_resume_at_the_fable_limit_gets_opus(self):
        self.parked(10)
        self.cli('register', '--session', A, '--model', 'claude-fable-5-2')
        bus._FULL.clear(); bus._FULL['fable'] = True
        bus.wake(self.c, 2)
        run = self.runs()[0]
        self.assertTrue(run.startswith(f"claude --resume {A} --permission-mode auto --model opus '"), run)
        self.assertEqual(run.count('--permission-mode auto'), 1)

    def test_remote_plain_resume_has_no_model_flag(self):
        self.remote(10)
        self.cli('register', '--session', A, '--model', 'claude-fable-5-2')
        bus._FULL.clear(); bus._FULL['fable'] = False
        try:
            bus.wake(self.c, 2)
        finally:
            bus.deliver_tmux = self.saved_dt
        new_cmd = [c for c in self.cmds if 'new-session' in c][0]
        self.assertIn(f'--resume {A}', new_cmd)
        self.assertNotIn('--model', new_cmd)

    # ---- the Fable-limit swap keeps the wanted record (`ran` marker) ----
    def last_model(self, sid):
        return bus.model_event(self.c, sid)

    def test_handoff_with_an_env_override_writes_no_ran_marker(self):
        """A marker from an override would read as «Fable at its limit»: the first resume with the override gone
        would move the sonnet session to fable. The Stop hook records the real model; the resume has no flag."""
        self.parked(120)
        self.cli('register', '--session', A, '--model', 'fable')
        bus._FULL.clear(); bus._FULL['fable'] = False
        with mock.patch.dict(os.environ, {'AGENT_TASK_MODEL': 'sonnet'}):
            res = bus.wake(self.c, 2)
        self.assertTrue(res[0].startswith('ok'), res)
        run = self.runs()[0]
        self.assertIn('--model sonnet ', run)
        new = self.new_of(run)
        self.assertEqual(self.last_model(new), {'model': 'fable'})
        self.say(new, ('claude-sonnet-5-5', {}))
        payload = {'hook_event_name': 'Stop', 'session_id': new, 'transcript_path': bus.transcript_file(new)}
        bus.hook(json.dumps(payload), c=self.c)
        self.assertEqual(bus.recorded_model(self.c, new), 'claude-sonnet-5-5')
        self.assertEqual(bus.resume_flag(self.c, new), '')

    def test_handoff_with_an_empty_env_override_writes_no_ran_marker(self):
        self.parked(120)
        self.cli('register', '--session', A, '--model', 'fable')
        bus._FULL.clear(); bus._FULL['fable'] = True
        with mock.patch.dict(os.environ, {'AGENT_TASK_MODEL': ''}):
            res = bus.wake(self.c, 2)
        self.assertTrue(res[0].startswith('ok'), res)
        run = self.runs()[0]
        self.assertNotIn('--model', run)
        self.assertEqual(self.last_model(self.new_of(run)), {'model': 'fable'})

    def test_handoff_with_an_env_override_to_the_same_model_marks_the_limit(self):
        self.parked(120)
        self.cli('register', '--session', A, '--model', 'fable')
        bus._FULL.clear(); bus._FULL['fable'] = True
        with mock.patch.dict(os.environ, {'AGENT_TASK_MODEL': 'fable'}):
            res = bus.wake(self.c, 2)
        self.assertTrue(res[0].startswith('ok'), res)
        run = self.runs()[0]
        self.assertIn('--model opus ', run)
        self.assertEqual(self.last_model(self.new_of(run)), {'model': 'fable', 'ran': 'opus'})

    def test_handoff_at_the_fable_limit_keeps_fable_and_marks_ran(self):
        self.parked(120)
        self.cli('register', '--session', A, '--model', 'fable')
        bus._FULL.clear(); bus._FULL['fable'] = True
        res = bus.wake(self.c, 2)
        self.assertTrue(res[0].startswith('ok'), res)
        run = self.runs()[0]
        self.assertIn('--model opus ', run)
        new = self.new_of(run)
        self.assertEqual(self.last_model(new), {'model': 'fable', 'ran': 'opus'})
        self.say(new, ('claude-opus-5-5', {}))
        payload = {'hook_event_name': 'Stop', 'session_id': new, 'transcript_path': bus.transcript_file(new)}
        bus.hook(json.dumps(payload), c=self.c)
        self.assertEqual(bus.recorded_model(self.c, new), 'fable')
        self.say(new, ('claude-sonnet-5-5', {}))
        bus.hook(json.dumps(payload), c=self.c)
        self.assertEqual(bus.recorded_model(self.c, new), 'claude-sonnet-5-5')

    def test_resume_flag_stale_record_at_the_fable_limit_gives_opus_and_marks_fable(self):
        self.cli('register', '--session', A, '--model', 'opus')
        self.say(A, ('claude-fable-5-2', {}))
        bus._FULL.clear(); bus._FULL['fable'] = True
        self.assertEqual(bus.resume_flag(self.c, A), '--model opus ')
        self.assertEqual(bus.recorded_model(self.c, A), 'claude-fable-5-2')
        self.assertEqual(self.last_model(A).get('ran'), 'opus')

    def test_resume_flag_plain_at_the_limit_and_after(self):
        self.cli('register', '--session', A, '--model', 'fable')
        bus._FULL.clear(); bus._FULL['fable'] = False
        self.assertEqual(bus.resume_flag(self.c, A), '')
        bus._FULL['fable'] = True
        self.assertEqual(bus.resume_flag(self.c, A), '--model opus ')
        self.assertEqual(self.last_model(A), {'model': 'fable', 'ran': 'opus'})
        bus._FULL['fable'] = False
        self.assertEqual(bus.resume_flag(self.c, A), '--model fable ')
        self.assertEqual(self.last_model(A), {'model': 'fable'})
        self.assertEqual(bus.resume_flag(self.c, A), '')
        self.assertEqual(bus.resume_flag(self.c, B), '')

    def test_resume_flag_env_wins_and_writes_nothing(self):
        self.cli('register', '--session', A, '--model', 'fable')
        bus._FULL.clear(); bus._FULL['fable'] = False
        before = self.c.execute("SELECT count(*) FROM events WHERE type='model'").fetchone()[0]
        with mock.patch.dict(os.environ, {'AGENT_TASK_MODEL': 'sonnet'}):
            self.assertEqual(bus.resume_flag(self.c, A), '--model sonnet ')
        with mock.patch.dict(os.environ, {'AGENT_TASK_MODEL': ''}):
            self.assertEqual(bus.resume_flag(self.c, A), '')
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='model'").fetchone()[0], before)

    def test_resume_flag_cli_prints_the_flag(self):
        self.cli('register', '--session', A, '--model', 'fable', '--ran', 'opus')
        bus._FULL.clear(); bus._FULL['fable'] = False
        env = dict(os.environ, AGENT_TASK_MODEL='opus')
        r = subprocess.run([sys.executable, str(PATH), 'resume-flag', A], capture_output=True, text=True, env=env, timeout=5)
        self.assertEqual((r.returncode, r.stdout), (0, '--model opus\n'))
        self.assertEqual(self.cli('resume-flag', B), '\n')

    def test_start_flag_rule_and_record(self):
        bus._FULL.clear(); bus._FULL['fable'] = False
        self.assertEqual(bus.start_flag(self.c, 'SF1', 'plain'), '--model opus ')
        self.assertEqual(self.last_model('SF1'), {'model': 'opus'})
        for i, text in enumerate(('hard [difícil]', 'hard [dificil]', 'hard [FABLE]')):
            sid = f'SF2{i}'
            self.assertEqual(bus.start_flag(self.c, sid, text), '--model fable ')
            self.assertEqual(self.last_model(sid), {'model': 'fable'})

    def test_start_flag_tier_routine_starts_on_sonnet_and_records_it(self):
        bus._FULL.clear(); bus._FULL['fable'] = True  # the Fable limit does not touch sonnet
        self.assertEqual(bus.start_flag(self.c, 'SFT1', 'plain', 'routine'), '--model sonnet ')
        self.assertEqual(self.last_model('SFT1'), {'model': 'sonnet'})
        self.assertEqual(bus.start_flag(self.c, 'SFT2', 'plain', 'build'), '--model opus ')
        self.assertEqual(bus.start_flag(self.c, 'SFT3', 'plain'), '--model opus ')
        self.assertEqual(bus.start_flag(self.c, 'SFT4', '[fable] x', 'routine'), '--model opus ')  # fable at its limit
        self.assertEqual(self.last_model('SFT4'), {'model': 'fable', 'ran': 'opus'})
        self.assertEqual(bus.open_model('sonnet'), 'sonnet')

    def test_start_flag_cli_tier_and_an_old_caller(self):
        env = {k: v for k, v in os.environ.items() if k != 'AGENT_TASK_MODEL'}
        out = lambda *a: subprocess.run([sys.executable, str(PATH), 'start-flag', *a], capture_output=True, text=True,
                                         env=env, timeout=20).stdout
        self.assertEqual(out('--text=x', '--tier', 'routine'), '--model sonnet\n')
        self.assertEqual(out('--text=x', '--tier=routine'), '--model sonnet\n')
        self.assertEqual(out('--text=x', '--tier', 'build'), '--model opus\n')
        self.assertEqual(out('--text=x'), '--model opus\n')  # a caller that does not know the option
        self.assertEqual(out('--text=x', '--tier', 'nonsense'), '--model opus\n')

    def test_start_flag_at_the_fable_limit_starts_on_opus_and_records_fable(self):
        bus._FULL.clear(); bus._FULL['fable'] = True
        self.assertEqual(bus.start_flag(self.c, 'SF3', '[fable] x'), '--model opus ')
        self.assertEqual(self.last_model('SF3'), {'model': 'fable', 'ran': 'opus'})

    def test_start_flag_env_wins_and_writes_nothing(self):
        """An override must leave no record: a `ran` marker would read as «Fable at its limit», and the first resume
        after the override is gone would move the session to the rule's model."""
        bus._FULL.clear(); bus._FULL['fable'] = False
        with mock.patch.dict(os.environ, {'AGENT_TASK_MODEL': 'sonnet'}):
            self.assertEqual(bus.start_flag(self.c, 'SF4', 'hard [fable]'), '--model sonnet ')
        self.assertIsNone(bus.recorded_model(self.c, 'SF4'))
        self.assertEqual(bus.resume_flag(self.c, 'SF4'), '')  # env gone: the native resume keeps sonnet
        with mock.patch.dict(os.environ, {'AGENT_TASK_MODEL': ''}):
            self.assertEqual(bus.start_flag(self.c, 'SF5', 'plain'), '')
        self.assertIsNone(bus.recorded_model(self.c, 'SF5'))
        bus._FULL['fable'] = True  # the override names fable at its limit: opus, still no record
        with mock.patch.dict(os.environ, {'AGENT_TASK_MODEL': 'fable'}):
            self.assertEqual(bus.start_flag(self.c, 'SF8', 'plain'), '--model opus ')
        self.assertIsNone(bus.recorded_model(self.c, 'SF8'))

    def test_start_flag_without_session_records_nothing(self):
        bus._FULL.clear(); bus._FULL['fable'] = False
        q = "SELECT count(*) FROM events WHERE type='model'"
        before = self.c.execute(q).fetchone()[0]
        self.assertEqual(bus.start_flag(self.c, '', '[fable] x'), '--model fable ')
        self.assertEqual(self.c.execute(q).fetchone()[0], before)

    def test_start_flag_survives_a_record_error(self):
        bus._FULL.clear(); bus._FULL['fable'] = False
        with mock.patch.object(bus, 'record_model', side_effect=RuntimeError('db')):
            self.assertEqual(bus.start_flag(self.c, 'SF6', '[fable] x'), '--model fable ')

    def test_start_flag_cli(self):
        env = {k: v for k, v in os.environ.items() if k != 'AGENT_TASK_MODEL'}

        def run(*a, **e):
            return subprocess.run([sys.executable, str(PATH), 'start-flag', *a], capture_output=True, text=True,
                                  env=dict(env, **e), timeout=5)
        text = 'una tarea [fable]\ncon "comillas" y = signo'
        r = run('--session', 'SF7', '--text=' + text)
        self.assertEqual((r.returncode, r.stdout), (0, '--model fable\n'), r.stderr)
        self.assertEqual(bus.recorded_model(self.c, 'SF7'), 'fable')
        self.assertIsNone(self.c.execute("SELECT 1 FROM sessions WHERE session_id='SF7'").fetchone())
        r = run('--text=-plain')
        self.assertEqual((r.returncode, r.stdout), (0, '--model opus\n'), r.stderr)
        r = run('--text=x', AGENT_TASK_MODEL='')
        self.assertEqual((r.returncode, r.stdout), (0, '\n'), r.stderr)

    # ---- the reasoning effort of a session ----
    def efforts(self, sid=A):
        return [json.loads(r['data'])['effort'] for r in
                self.c.execute("SELECT data FROM events WHERE session_id=? AND type='effort' ORDER BY rowid", (sid,))]

    def flag_cli(self, *a, **e):
        env = {k: v for k, v in os.environ.items() if k != 'AGENT_TASK_MODEL'}
        r = subprocess.run([sys.executable, str(PATH), *a], capture_output=True, text=True, env=dict(env, **e), timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_start_flag_cli_with_effort(self):
        out = lambda *a, **e: self.flag_cli('start-flag', '--text=x', *a, **e)
        self.assertEqual(out('--session', 'E1', '--with-effort', '--effort', 'xhigh'), '--model opus --effort xhigh\n')
        self.assertEqual(self.efforts('E1'), ['xhigh'])
        self.assertEqual(out('--session', 'E2', '--tier', 'build', '--with-effort'), '--model opus --effort high\n')
        self.assertEqual(self.efforts('E2'), ['high'])
        self.assertEqual(out('--tier', 'routine', '--with-effort'), '--model sonnet --effort medium\n')
        self.assertEqual(out('--tier', 'routine', '--with-effort', '--effort=low'), '--model sonnet --effort low\n')
        self.assertEqual(out('--with-effort'), '--model opus\n')  # no tier: no effort flag
        self.assertEqual(out('--with-effort', '--effort', 'high; reboot'), '--model opus\n')
        self.assertEqual(out('--tier', 'build', '--with-effort', AGENT_TASK_MODEL=''), '--effort high\n')

    def test_flags_without_the_option_are_as_before(self):
        """An older Polar or server-tasks refuses a line with more than `--model M`."""
        self.assertEqual(self.flag_cli('start-flag', '--session', 'E3', '--text=x', '--tier', 'build', '--effort', 'max'),
                         '--model opus\n')
        self.assertEqual(self.efforts('E3'), [])
        bus.record_effort(self.c, B, 'max')
        self.assertEqual(self.flag_cli('resume-flag', B), '\n')

    def test_resume_flag_cli_with_effort(self):
        self.assertEqual(self.flag_cli('resume-flag', B, '--with-effort'), '\n')  # no known level
        bus.record_effort(self.c, B, 'max')
        self.assertEqual(self.flag_cli('resume-flag', B, '--with-effort'), '--effort max\n')
        self.assertEqual(self.flag_cli('resume-flag', B, '--with-effort', AGENT_TASK_MODEL='opus'),
                         '--model opus --effort max\n')
        self.assertEqual(json.loads(self.flag_cli('session', B))['effort'], 'max')

    def test_observed_effort_skips_subagents_and_wins_over_the_record(self):
        bus.record_effort(self.c, A, 'xhigh')
        self.say(A, ('claude-opus-5-5', {'effort': 'low'}), ('claude-opus-5-5', {'effort': 'max', 'isSidechain': True}))
        self.assertEqual(self.flags(A), '--effort low ')
        bus.record_model(self.c, A, 'fable')  # a model event does not erase it
        self.assertEqual(bus.recorded_effort(self.c, A), 'low')
        self.assertEqual(self.efforts(), ['xhigh', 'low'])
        self.say(B, ('claude-opus-5-5', {'effort': '$(reboot)'}), ('claude-opus-5-5', {'effort': {}}))
        self.assertEqual(self.flags(B), '')

    def test_observe_effort_skips_a_session_of_another_host(self):
        self.cli('register', '--session', A, '--host', 'elsewhere')
        bus.record_effort(self.c, A, 'max')
        self.say(A, ('claude-opus-5-5', {'effort': 'low'}))  # an old staged copy
        self.assertEqual(self.flags(A), '--effort max ')

    def test_stop_hook_records_the_effort(self):
        self.say(A, ('claude-opus-5-5', {'effort': 'high'}))
        payload = {'hook_event_name': 'Stop', 'session_id': A, 'transcript_path': bus.transcript_file(A)}
        bus.hook(json.dumps(payload), c=self.c)
        bus.hook(json.dumps(payload), c=self.c)
        self.assertEqual(self.efforts(), ['high'])
        bus.hook(json.dumps(dict(payload, observed_model='claude-opus-5-5', observed_effort='max')), c=self.c)  # laptop
        self.assertEqual(self.efforts(), ['high', 'max'])
        bus.hook(json.dumps(dict(payload, observed_model='claude-opus-5-5')), c=self.c)  # an older laptop hook
        self.assertEqual(self.efforts(), ['high', 'max'])

    def test_client_hook_sends_the_effort(self):
        self.say(A, ('claude-opus-5-5', {'effort': 'xhigh'}))
        raw = json.dumps({'hook_event_name': 'Stop', 'session_id': A, 'transcript_path': bus.transcript_file(A)})
        sent = []
        with mock.patch.object(sys, 'stdin', io.StringIO(raw)), mock.patch.object(bus, 'laptop_fields', lambda p: None), \
                mock.patch.object(bus, 'machine_label', lambda: None), mock.patch.object(bus, 'kick_flush', lambda: None), \
                mock.patch.object(bus, 'outbox_append', sent.append):
            bus.client_hook([])
        line = json.loads(sent[0]['raw'])
        self.assertEqual((line['observed_model'], line['observed_effort']), ('claude-opus-5-5', 'xhigh'))
        self.assertEqual(line['observed_effort_model'], 'opus')
        bus.hook(sent[0]['raw'], c=self.c)
        self.assertEqual(bus.effort_event(self.c, A), {'effort': 'xhigh', 'asked': False, 'model': 'opus'})

    def test_park_and_handoff_record_the_effort(self):
        self.say(A, ('claude-opus-5-5', {'effort': 'max'}))
        self.repo()
        self.calls = self.fake_herdr()
        code, msg = bus.park(self.c, A, ['person:Gerry'], 'x', 'note')
        self.assertEqual((code, self.efforts()), (0, ['max']), msg)
        self.say(B, ('claude-opus-5-5', {'effort': 'low'}))
        code, msg = bus.handoff(self.c, B, 'x', 'note', new_sid='n' * 8, allow_dirty=True, spawn=False)
        self.assertEqual((code, self.efforts(B)), (0, ['low']), msg)

    def test_fresh_wake_keeps_the_effort(self):
        self.parked(120)
        bus.record_effort(self.c, A, 'high')
        self.say(A, ('claude-opus-5-5', {'effort': 'xhigh'}))
        res = bus.wake(self.c, 2)
        self.assertTrue(res[0].startswith('ok'), res)
        run = self.runs()[0]
        self.assertIn(' --effort xhigh ', run)
        self.assertEqual(self.efforts(self.new_of(run)), ['xhigh'])

    def test_wake_with_no_known_effort_has_no_flag(self):
        self.parked(120)
        bus.wake(self.c, 2)
        self.assertNotIn('--effort', self.runs()[0])

    def test_native_resume_keeps_the_effort(self):
        self.parked(10)
        bus.record_effort(self.c, A, 'max')
        bus.wake(self.c, 2)
        self.assertTrue(self.runs()[0].startswith(f"claude --resume {A} --permission-mode auto --effort max '"), self.runs()[0])

    def test_remote_resume_and_remote_fresh_wake_keep_the_effort(self):
        for minutes, start in ((10, f'--resume {A}'), (120, '--session-id ')):
            if minutes == 120:
                self.tearDown(); self.setUp()
            self.remote(minutes)
            bus.record_effort(self.c, A, 'low')
            try:
                bus.wake(self.c, 2)
            finally:
                bus.deliver_tmux = self.saved_dt
            new_cmd = [c for c in self.cmds if 'new-session' in c][0]
            self.assertIn(start, new_cmd)
            self.assertIn('--effort low', new_cmd)

    def test_stuck_new_session_keeps_the_effort(self):
        self.cli('register', '--session', A, '--host', bus.SERVER_LABEL)
        bus.record_effort(self.c, A, 'xhigh')
        cmds = []
        s = self.c.execute('SELECT * FROM sessions WHERE session_id=?', (A,)).fetchone()
        with mock.patch.object(bus, 'ssh', lambda cmd, *a, **k: cmds.append(cmd) or (0, '')), \
                mock.patch.object(bus, 'open_cloud_tab', lambda *a, **k: ('t', 'p')):
            new, msg = bus.stuck_new_session(self.c, A, s, [])
        self.assertTrue(new, msg)
        self.assertEqual(self.efforts(new), ['xhigh'])
        self.assertIn('--effort xhigh ', [c for c in cmds if 'new-session' in c][0])

    def limit(self, full):
        bus._FULL.clear(); bus._FULL['fable'] = full
        self.addCleanup(bus._FULL.clear)

    def flags(self, sid=A):
        return bus.resume_flags(self.c, sid)

    def stop(self, sid=A):
        bus.hook(json.dumps({'hook_event_name': 'Stop', 'session_id': sid, 'transcript_path': bus.transcript_file(sid)}), c=self.c)

    def test_an_observed_effort_does_not_follow_to_another_model(self):
        """The settings have a level per model: Fable xhigh, Opus medium."""
        self.say(A, ('claude-fable-5-2', {'effort': 'xhigh'}))
        self.limit(False)
        self.assertEqual(self.flags(), '--effort xhigh ')
        self.limit(True)
        self.assertEqual(self.flags(), '--model opus ')
        self.say(A, ('claude-opus-5-5', {'effort': 'medium'}))
        self.stop()
        self.assertEqual(self.flags(), '--model opus --effort medium ')
        self.limit(False)
        self.assertEqual(self.flags(), bus.flag_of(bus.recorded_model(self.c, A)))
        self.assertEqual(bus.model_family(bus.recorded_model(self.c, A)), 'fable')

    def test_an_asked_effort_stays_across_models(self):
        bus.start_effort_flag(self.c, A, 'build')
        self.say(A, ('claude-fable-5-2', {'effort': 'high'}))
        self.limit(True)
        self.assertEqual(self.flags(), '--model opus --effort high ')
        self.say(A, ('claude-opus-5-5', {'effort': 'high'}))
        self.limit(False)
        self.assertTrue(self.flags().endswith(' --effort high '))

    def test_an_old_effort_row_has_no_known_model(self):
        for row in ({'effort': 'xhigh', 'observed': True}, {'effort': 'xhigh'}):
            self.tearDown(); self.setUp()
            bus.record_model(self.c, A, 'fable')
            with self.c:
                bus.event(self.c, A, 'effort', row)
            self.limit(False)
            self.assertEqual(self.flags(), '--effort xhigh ', row)
            self.tearDown(); self.setUp()
            bus.record_model(self.c, A, 'fable')
            with self.c:
                bus.event(self.c, A, 'effort', row)
            self.limit(True)
            self.assertEqual(self.flags(), '--model opus ', row)
            self.assertEqual(self.flags(), '--model opus ', row)  # again: the last start was on opus already

    def test_the_same_level_on_another_model_is_recorded(self):
        for m in ('fable', 'claude-opus-5-5', 'opus', ''):
            bus.record_effort(self.c, A, 'xhigh', m)
        self.assertEqual(self.efforts(), ['xhigh', 'xhigh'])
        self.assertEqual(bus.effort_event(self.c, A), {'effort': 'xhigh', 'asked': False, 'model': 'opus'})
        bus.record_effort(self.c, A, 'xhigh')  # asked now
        bus.record_effort(self.c, A, 'xhigh', 'fable')
        self.assertEqual(bus.effort_event(self.c, A), {'effort': 'xhigh', 'asked': True, 'model': ''})

    def test_fresh_wake_to_another_model_drops_an_observed_effort(self):
        for asked in (False, True):
            self.tearDown(); self.setUp()
            self.parked(120)
            if asked:
                bus.start_effort_flag(self.c, A, None, 'xhigh')
            self.say(A, ('claude-fable-5-2', {'effort': 'xhigh'}))
            self.limit(True)
            bus.wake(self.c, 2)
            run = self.runs()[0]
            self.assertIn('--model opus ', run)
            self.assertEqual('--effort xhigh ' in run, asked)

    def stuck(self):
        cmds = []
        s = self.c.execute('SELECT * FROM sessions WHERE session_id=?', (A,)).fetchone()
        with mock.patch.object(bus, 'ssh', lambda cmd, *a, **k: cmds.append(cmd) or (0, '')), \
                mock.patch.object(bus, 'open_cloud_tab', lambda *a, **k: ('t', 'p')):
            new, _ = bus.stuck_new_session(self.c, A, s, [])
        return new, [c for c in cmds if 'new-session' in c]

    def test_stuck_new_session_on_another_model_drops_an_observed_effort(self):
        self.cli('register', '--session', A, '--host', bus.SERVER_LABEL, '--model', 'fable')
        with self.c:
            bus.event(self.c, A, 'effort', {'effort': 'xhigh', 'asked': False, 'model': 'fable'})
        new, cmds = self.stuck()
        self.assertTrue(new)
        self.assertIn('--model opus ', cmds[0])
        self.assertNotIn('--effort', cmds[0])

    def turn(self, prompt, *levels, sid=A, **extra):
        """A turn: a prompt line, then for each level an assistant line and a tool result."""
        rows = [dict({'type': 'user', 'message': {'role': 'user', 'content': prompt}}, **extra)]
        for e in levels:
            rows += [{'type': 'assistant', 'effort': e, 'message': {'role': 'assistant', 'model': 'claude-opus-5-5'}},
                     {'type': 'user', 'message': {'role': 'user', 'content': [{'type': 'tool_result', 'content': 'the word ultrathink'}]}}]
        with open(bus.transcript_file(sid), 'a') as fh:
            fh.write(''.join(json.dumps(d) + '\n' for d in rows))

    def test_a_turn_with_ultrathink_is_not_the_level(self):
        def seen():
            self.stop()
            return bus.recorded_effort(self.c, A)
        self.turn('fix it', 'medium', 'medium')
        self.assertEqual(seen(), 'medium')
        self.turn('Please ULTRATHINK about it', 'max', 'max')
        self.assertEqual(seen(), 'medium')
        self.turn([{'type': 'text', 'text': 'and (ultrathink)'}], 'max')
        self.assertEqual(seen(), 'medium')
        self.turn('summary: go on', isCompactSummary=True)  # a compact inside the turn starts no turn
        self.turn('a skill text', 'max', isMeta=True)
        self.assertEqual(seen(), 'medium')
        self.turn('ultrathinking is not the word', 'low')
        self.assertEqual(seen(), 'low')
        self.turn('ultrathink', 'high', origin={'kind': 'task-notification'})  # not a person
        self.assertEqual(seen(), 'high')

    def test_a_queued_ultrathink_prompt_raises_the_rest_of_the_turn(self):
        for kind, want in (('human', 'medium'), ('peer', 'max')):
            self.tearDown(); self.setUp()
            self.turn('fix it', 'medium')
            rows = [{'type': 'attachment', 'attachment': {'type': 'queued_command', 'prompt': 'ultrathink now', 'origin': {'kind': kind}}},
                    {'type': 'assistant', 'effort': 'max', 'message': {'role': 'assistant', 'model': 'claude-opus-5-5'}}]
            with open(bus.transcript_file(A), 'a') as fh:
                fh.write(''.join(json.dumps(d) + '\n' for d in rows))
            self.stop()
            self.assertEqual(self.efforts(), [want], kind)

    def test_only_an_ultrathink_turn_records_nothing(self):
        self.turn('ultrathink', 'max')
        self.stop()
        self.assertEqual(self.efforts(), [])
        self.assertEqual(self.flags(), '')

    def test_a_turn_with_its_start_out_of_reach_records_nothing(self):
        self.turn('ultrathink', 'max')
        path = bus.transcript_file(A)
        with open(path, 'a') as fh:
            fh.write((json.dumps({'type': 'system', 'x': 'y' * 1000}) + '\n') * 20)
            fh.write(json.dumps({'type': 'assistant', 'effort': 'max', 'message': {'role': 'assistant', 'model': 'claude-opus-5-5'}}) + '\n')
        self.assertIsNone(bus.observed_effort(path, windows=(2000, 8000)))
        self.assertIsNone(bus.observed_effort(path, windows=(2000, 800000)))
        self.turn('go on', 'low')
        self.assertEqual(bus.observed_effort(path, windows=(2000, 8000)), ('low', 'opus'))

    def test_an_error_on_the_effort_does_not_stop_a_start(self):
        def locked(*a, **k):
            raise sqlite3.OperationalError('database is locked')
        for name in ('record_effort', 'effort_event'):
            for minutes in (10, 120):  # a native resume, a fresh wake (handoff_spawn)
                self.tearDown(); self.setUp()
                self.parked(minutes)
                bus.record_effort(self.c, A, 'max')
                with mock.patch.object(bus, name, locked), mock.patch.object(bus, 'log_line') as log:
                    res = bus.wake(self.c, 2)
                self.assertTrue(res[0].startswith('ok'), (name, minutes, res))
                self.assertEqual(len(self.runs()), 1)
                if name == 'effort_event' or minutes == 120:
                    self.assertTrue(any('database is locked' in str(x) for x in log.call_args_list), (name, minutes))
            self.tearDown(); self.setUp()
            self.cli('register', '--session', A, '--host', bus.SERVER_LABEL)
            bus.record_effort(self.c, A, 'max')
            with mock.patch.object(bus, name, locked):
                new, cmds = self.stuck()
            self.assertTrue(new, name)
            self.assertEqual(len(cmds), 1)

    def test_observe_model_skips_a_session_of_another_host(self):
        self.cli('register', '--session', A, '--model', 'fable', '--host', 'elsewhere')
        self.say(A, ('claude-sonnet-5-5', {}))  # an old staged copy on this machine
        bus._FULL.clear(); bus._FULL['fable'] = False
        self.assertEqual(bus.successor_model(self.c, A, 'x'), ('fable', 'fable'))
        self.assertEqual(bus.resume_flag(self.c, A), '')
        self.assertEqual(self.models(), ['fable'])

    def test_observed_model_never_raises_on_a_hostile_line(self):
        path = os.path.join(self.tmp.name, 'deep.jsonl')
        with open(path, 'w') as fh:
            fh.write('{"message": {"role": "assistant", "model": "claude-opus-5-5"}}\n')
            fh.write('[' * 200000 + ']' * 200000 + '\n')
        self.assertIn(bus.observed_model(path), (None, 'claude-opus-5-5'))
        self.assertIsNone(bus.observed_model(None))

    def test_session_json_has_the_recorded_model(self):
        self.cli('register', '--session', A, '--model', 'fable')
        self.cli('register', '--session', B)
        self.assertEqual(json.loads(self.cli('session', A))['model'], 'fable')
        self.assertIsNone(json.loads(self.cli('session', B))['model'])

    def test_register_ran_writes_the_marker_once(self):
        self.cli('register', '--session', A, '--model', 'fable', '--ran', 'opus')
        self.cli('register', '--session', A, '--model', 'fable', '--ran', 'opus')
        self.assertEqual(self.last_model(A), {'model': 'fable', 'ran': 'opus'})
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='model'").fetchone()[0], 1)
        self.cli('register', '--session', B, '--model', 'fable')
        self.cli('register', '--session', B, '--model', 'fable')
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE session_id=? AND type='model'", (B,)).fetchone()[0], 1)

    def test_register_model_records_once(self):
        self.cli('register', '--session', A, '--model', 'fable')
        self.cli('register', '--session', A, '--model', 'fable')
        self.cli('register', '--session', A)
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='model'").fetchone()[0], 1)
        self.assertEqual(bus.recorded_model(self.c, A), 'fable')





# ---- Claude Code start questions («Resume this conversation?») ----------------
# The texts and the option labels below are from the Claude Code 2.1.330 and 2.1.331 code. No real screen was
# captured: the question needs server flags, an expired prompt cache and a cost share that a test cannot set. So
# these screens are built from the code's texts, and the layout (indent, numbers, the «❯» cursor) is an assumption.
COLD_HEAD = [' Resume this conversation?', '',
             ' This conversation has been inactive for 57m and is 412k tokens long. Resuming it will use about 9% of',
             ' your 5-hour usage limit.']
COLD_330 = [('Resume', ''),
            ('Start a new conversation', 'Claude can look this one up if you refer to it later'),
            ('Resume from summary', 'Claude writes a summary now, and you continue from it')]
COLD_331 = COLD_330[:2]
OLD_HEAD = [' This session is 3h 2m old and 412k tokens.', '',
            ' Resuming the full session uses a lot of your usage limits. Resuming from a summary uses less.']
OLD_OPTS = [('Resume from summary (instant, recommended)', ''), ('Resume full session as-is', ''),
            ("Don't ask again", '')]
INPUT_BOX = '─' * 40 + '\n❯ \n' + '─' * 40 + '\n  ? for shortcuts'


PERMISSION_MENU = '\n'.join(['', '', '─' * 40, ' Bash command', '', '   rm -rf build', '   Remove the build folder', '',
                             ' Do you want to proceed?', ' ❯ 1. Yes', "   2. Yes, and don't ask again for rm commands",
                             '   3. No, and tell Claude what to do differently (esc)'])


class QuestionScreen:
    """A start question as the bus reads it: read() gives the screen."""

    def __init__(self, head, options, cursor=0, numbered=True, glyph='❯', below=''):
        self.head, self.options, self.cursor, self.numbered = head, options, cursor, numbered
        self.glyph, self.below = glyph, below

    def read(self):
        rows = []
        for i, (label, desc) in enumerate(self.options):
            rows.append(f" {self.glyph if i == self.cursor else ' '} {f'{i + 1}. ' if self.numbered else ''}{label}")
            if desc:
                rows.append(f'      {desc}')
        return '\n'.join(self.head + [''] + rows + ['', ' Enter to confirm · Esc to cancel']) + self.below


class Seq:
    """Screens in order: each read() gives the next one, and the last one stays."""

    def __init__(self, *screens):
        self.screens = list(screens)

    def read(self):
        return self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]


class QuestionHelpers:
    """The bus presses no key at a question. `keys` collects every send-keys call that a fake Herdr or ssh gets."""

    @property
    def keys(self):
        return self.__dict__.setdefault('_keys', [])

    def events(self, typ):
        return self.c.execute('SELECT * FROM events WHERE type=?', (typ,)).fetchall()

    def age(self, typ, minutes):
        """Event times have a resolution of 1 s and the compare is strict: set the time by hand."""
        with self.c:
            self.c.execute('UPDATE events SET at=? WHERE type=?', (minutes_ago(minutes), typ))

    def add_event(self, typ, minutes, sid=A):
        with self.c:
            self.c.execute('INSERT INTO events VALUES(?,?,?,?)', (minutes_ago(minutes), sid, typ, '{}'))

    def screen_on_pane(self, scr, procs=None):
        """`procs`: the foreground processes of the pane for `herdr pane process-info`. None: this Herdr does not
        know that command, and pane_claude gives None."""
        base = bus.herdr
        def fake(*a, timeout=15):
            if a[:2] == ('pane', 'read'):
                return scr.read()
            if a[:2] == ('pane', 'send-keys'):
                self.keys.append(a)
                return ''
            if a[:2] == ('pane', 'process-info') and procs is not None:
                return proc_info(procs)
            return base(*a, timeout=timeout)
        bus.herdr = fake

    def remote_wake(self, scr, ready_timeout=5, existed=False):
        self.set_session(parked_at=minutes_ago(5), host='server', tmux='task-wa', cwd=self.tmp.name)
        if not self.c.execute('SELECT 1 FROM waits').fetchone():
            self.add_wait(A, 'task', 'one', met=True)
        ws = self.c.execute('SELECT * FROM waits').fetchall()
        marked = []
        started = [existed]
        def ssh(cmd, timeout=40):
            if 'has-session' in cmd:
                return (0 if started[0] else 1), ''
            if 'new-session' in cmd:
                started[0] = True
            if 'capture-pane' in cmd:
                return 0, scr.read()
            if 'send-keys' in cmd:
                self.keys.append(cmd)
            return 0, ''
        saved = (bus.open_cloud_tab, bus.mark_woken, bus.time.sleep, bus.ssh)
        self.tabs = getattr(self, 'tabs', [])
        bus.open_cloud_tab = lambda *a, **k: self.tabs.append(a) or ('w4:t9', 'w4:p9')
        bus.mark_woken = lambda c, sid, rows, sets, ev, t0=None: marked.append([r['id'] for r in rows])
        bus.time.sleep = lambda n: None
        bus.ssh = ssh
        try:
            s = self.c.execute('SELECT * FROM sessions WHERE session_id=?', (A,)).fetchone()
            res = bus.wake_remote(self.c, A, s, ws, ready_timeout=ready_timeout, poll=2)
        finally:
            bus.open_cloud_tab, bus.mark_woken, bus.time.sleep, bus.ssh = saved
        return res, marked

def proc_info(names):
    """The answer of `herdr pane process-info` for these foreground processes (its shape on 2026-11-23: the name of
    a Claude Code process is its version)."""
    return json.dumps({'result': {'process_info': {
        'foreground_process_group_id': 70, 'pane_id': 'w4:p1', 'shell_pid': 60,
        'foreground_processes': [{'argv': [n, '--resume', 'x'], 'argv0': n, 'cmdline': n + ' --resume x', 'cwd': '/x',
                                  'name': '2.1.330' if n == 'claude' else n, 'pid': 71 + i}
                                 for i, n in enumerate(names)]}}})


def polar_stub(calls, stdout=''):
    from unittest import mock
    return mock.patch.object(bus.subprocess, 'run',
                             lambda cmd, *a, **k: calls.append(cmd) or mock.Mock(returncode=0, stdout=stdout, stderr=''))


class StartQuestionTest(BusBase, QuestionHelpers):
    repo, fake_herdr, park, msg = ParkTest.repo, ParkTest.fake_herdr, ParkTest.park, ParkTest.msg

    def setUp(self):
        super().setUp()
        self.with_transcripts()
        saved = (bus.herdr, bus.schedule_tab_close, bus.time)
        self.addCleanup(lambda: [setattr(bus, k, v) for k, v in zip(('herdr', 'schedule_tab_close', 'time'), saved)])


    # The real screen, read on the server (Claude Code 2.1.33x), in an empty folder inside a repo checkout.
    IMPORTS_SCREEN = '\n'.join([
        '─' * 80, '  Allow external CLAUDE.md file imports?', '',
        "  This project's CLAUDE.md or .claude/rules imports files outside the current",
        '  working directory. Never allow this for third-party repositories.', '', '  External imports:',
        '    /Users/me/work/repo-b/AGENTS.md', '',
        '  Important: Only use Claude Code with files you trust. Accessing untrusted',
        '  files may pose security risks https://code.claude.com/docs/en/security', '',
        '  ❯ No, disable external imports', '    Yes, allow external imports', '', '  Enter to confirm · Esc to disable'])

    def test_the_external_imports_question_is_a_start_question(self):
        """11-25: the bus did not know it and typed «box is not free» for 6 h. Now the owner gets the card."""
        self.assertEqual(bus.start_question(self.IMPORTS_SCREEN), 'Allow external CLAUDE.md file imports?')
        self.assertEqual(bus.question_kind(self.IMPORTS_SCREEN), 'question')
        self.assertEqual(bus.question_rows(self.IMPORTS_SCREEN),
                         [('No, disable external imports', True), ('Yes, allow external imports', False)])
        quoted = 'Claude asked «Allow external CLAUDE.md file imports?» earlier.\n' + INPUT_BOX
        self.assertIsNone(bus.start_question(quoted))

    def test_both_questions_are_seen_and_are_not_ready(self):
        for head, opts in ((COLD_HEAD, COLD_330), (COLD_HEAD, COLD_331), (OLD_HEAD, OLD_OPTS)):
            out = QuestionScreen(head, opts).read()
            self.assertTrue(bus.start_question(out), out)
            self.assertEqual(bus.question_kind(out), 'question')
            self.assertFalse(bus.claude_ready(out), out)  # the cursor «❯» alone made it «ready» on 2026-11-23
        self.assertIsNone(bus.start_question(INPUT_BOX))
        self.assertIsNone(bus.question_kind(INPUT_BOX))
        self.assertTrue(bus.claude_ready(INPUT_BOX))
        self.assertTrue(bus.claude_ready('❯ '))

    def test_a_question_whose_long_line_wraps_is_seen(self):
        head = [' Resuming the full session uses a lot of', ' your usage limits. Resuming from a summary uses less.']
        self.assertTrue(bus.start_question(QuestionScreen(head, OLD_OPTS).read()))

    def test_a_quoted_question_is_not_an_open_question(self):
        quoted = QuestionScreen(COLD_HEAD, COLD_330).read()
        self.assertIsNone(bus.start_question(quoted + '\n\n' + INPUT_BOX))  # a resumed session that shows old text
        self.assertTrue(bus.claude_ready(quoted + '\n\n' + INPUT_BOX))
        self.assertIsNone(bus.start_question('The screen said «Resume this conversation?» and then waited.'))
        self.assertIsNone(bus.start_question('Resume'))

    def test_a_quoted_question_above_another_menu_is_not_an_open_question(self):
        for head, opts in ((COLD_HEAD, COLD_330), (OLD_HEAD, OLD_OPTS)):
            out = QuestionScreen(head, opts, below=PERMISSION_MENU).read()
            self.assertIsNone(bus.start_question(out), out)  # the cursor of the menu under it is not its cursor
            self.assertIsNone(bus.question_kind(out))
        self.assertIsNone(bus.start_question(QuestionScreen(COLD_HEAD, COLD_330, below='\n\n❯ ').read()))  # a prompt

    def test_an_open_question_with_more_text_under_its_rows_is_still_a_question(self):
        # This screen was never read from a real one. A question that the bus does not see reads as a started Claude
        # (the cursor of its rows is «❯»): the waits count as woken and the owner gets no card.
        for below in ('\n one\n two', '\n one\n two\n three\n four\n five\n six',
                      '\n Your unsent message will still be there after you answer.\n\n status ❯ main'):
            out = QuestionScreen(COLD_HEAD, COLD_330, below=below).read()
            with self.subTest(below=below):
                self.assertEqual(bus.question_kind(out), 'question')
                self.assertFalse(bus.claude_ready(out))

    def test_rows_have_the_labels_and_the_cursor(self):
        rows = bus.question_rows(QuestionScreen(COLD_HEAD, COLD_330, cursor=1).read())
        self.assertEqual(rows, [('Resume', False), ('Start a new conversation', True), ('Resume from summary', False)])
        rows = bus.question_rows(QuestionScreen(OLD_HEAD, OLD_OPTS, numbered=False).read())
        self.assertEqual(rows, [('Resume from summary', True), ('Resume full session as-is', False),
                                ("Don't ask again", False)])

    def test_a_cursor_that_is_not_seen_is_still_a_question(self):
        scr = QuestionScreen(COLD_HEAD, COLD_330, glyph='>')
        self.assertTrue(bus.start_question(scr.read()))  # the owner gets a card

    def screens_in_pane(self, *screens, cmd=None):
        """Run start_in_pane against these screens in order. Returns (result, send-keys calls)."""
        import types
        seq, keys = Seq(*screens), []
        def fake(*a, timeout=15):
            if a[:2] == ('pane', 'read'):
                return seq.read()
            if a[:2] == ('pane', 'send-keys'):
                keys.append(a)
            return ''
        bus.herdr = fake
        bus.time = types.SimpleNamespace(time=bus.time.time, sleep=lambda s: None)
        got = bus.start_in_pane('w1:p1', cmd or f'claude --resume {A} x', f'--resume {A}', ready_timeout=5, poll=0)
        return got, keys

    def test_start_in_pane_returns_question_on_two_looks_and_presses_no_key(self):
        got, keys = self.screens_in_pane('$ ', QuestionScreen(COLD_HEAD, COLD_330).read())
        self.assertEqual(got, 'question')
        self.assertEqual(keys, [])

    def test_start_in_pane_returns_trust_on_two_looks_and_presses_no_key(self):
        got, keys = self.screens_in_pane('$ ', TRUST_SCREEN)
        self.assertEqual(got, 'trust')
        self.assertEqual(keys, [])

    def test_start_in_pane_is_ready_when_the_question_is_gone_on_the_second_look(self):
        got, keys = self.screens_in_pane('$ ', QuestionScreen(COLD_HEAD, COLD_330).read(), INPUT_BOX)
        self.assertEqual(got, 'ready')
        self.assertEqual(keys, [])

    def test_the_echo_of_the_command_is_not_a_question(self):
        text = QuestionScreen(COLD_HEAD, COLD_330).read()  # a wake text that quotes the question
        cmd = f"claude --resume {A} '{text}'"
        got, keys = self.screens_in_pane('$ ', '$ ' + cmd, '$ ' + cmd, INPUT_BOX, cmd=cmd)
        self.assertEqual(got, 'ready')
        self.assertEqual(keys, [])  # no arrow key and no Enter into the shell

    def test_a_multi_line_echo_that_holds_the_trust_rows_is_not_the_trust_question(self):
        cmd = f"claude --resume {A} '{TRUST_SCREEN}'"  # the wake text quotes the whole screen
        got, keys = self.screens_in_pane('$ ', '$ ' + cmd, '$ ' + cmd, INPUT_BOX, cmd=cmd)
        self.assertEqual(got, 'ready')
        self.assertEqual(keys, [])

    def wake_at(self, scr):
        calls = self.park(['person:Alex'])
        bus.match_slack(self.c, [self.msg(text='approved')])
        base = bus.herdr
        def fake(*a, timeout=15):
            if a[:2] == ('pane', 'read'):
                return scr.read()
            if a[:2] == ('pane', 'send-keys'):
                calls.append(a)
                self.keys.append(a)
                return ''
            return base(*a, timeout=timeout)
        bus.herdr = fake
        polar = []
        with polar_stub(polar):
            res = bus.wake(self.c, 2)
        return calls, polar, res

    def woken(self):
        return self.c.execute('SELECT woken_at FROM waits WHERE session_id=?', (A,)).fetchone()[0]

    def test_wake_at_a_start_question_sends_one_card_and_presses_no_key(self):
        scr = QuestionScreen(COLD_HEAD, COLD_330)
        calls, polar, res = self.wake_at(scr)
        self.assertEqual(self.keys, [])
        self.assertEqual([c for c in calls if c[:2] == ('pane', 'send-text')], [])  # the text is the prompt argument
        self.assertEqual(len(polar), 1)
        card = polar[0]
        self.assertEqual([os.path.basename(card[0])] + card[1:3], ['polar', 'ask', 'decision'])
        self.assertTrue(card[card.index('--title') + 1].startswith('Contesta la pregunta de Claude en la pestaña '))
        self.assertLessEqual(len(card[card.index('--context') + 1]), 280)
        self.assertIsNotNone(self.woken(), res)  # it runs and keeps the wake text; the owner's answer starts it
        with polar_stub(polar):
            self.assertEqual(bus.tell_start_question(self.c, A, 'la pestaña 9', 'tariff reply'), 'had')
        self.assertEqual(len(polar), 1)  # one card per session and question

    def test_wake_with_a_cursor_that_is_not_seen_sends_a_card(self):
        calls, polar, res = self.wake_at(QuestionScreen(COLD_HEAD, COLD_330, glyph='>'))
        self.assertEqual(self.keys, [])
        self.assertEqual(len(polar), 1)

    def test_wake_at_a_start_question_records_its_card_after_the_wake_and_a_delivery_sends_no_second(self):
        calls, polar, res = self.wake_at(QuestionScreen(COLD_HEAD, COLD_330))
        card, wake = self.events('start-question-card'), self.events('wake')
        self.assertEqual((len(card), len(wake)), (1, 1))
        self.assertGreaterEqual(card[0]['at'], wake[0]['at'])  # not earlier: the wake does not end its own card
        with polar_stub(polar):
            got = bus.question_on_place(self.c, A, 'local', 'w4:p1', 'tariff reply')
        self.assertEqual(got, ('question', 'had'))
        self.assertEqual(len(polar), 1)

    def test_wake_at_the_trust_question_records_its_card_after_the_wake_and_a_delivery_sends_no_second(self):
        calls, polar, res = self.wake_at(StillScreen(TRUST_SCREEN))
        self.assertEqual(len(polar), 1)
        self.assertTrue(polar[0][polar[0].index('--title') + 1].startswith('Confirma la carpeta en la pestaña '))
        self.assertEqual(self.keys, [])
        card, wake = self.events('trust-question-card'), self.events('wake')
        self.assertEqual((len(card), len(wake)), (1, 1))
        self.assertGreaterEqual(card[0]['at'], wake[0]['at'])
        with polar_stub(polar):
            got = bus.question_on_place(self.c, A, 'local', 'w4:p1', 'tariff reply')
        self.assertEqual(got, ('trust', 'had'))
        self.assertEqual(len(polar), 1)

    def test_the_account_card_of_a_wake_comes_after_the_wake_event(self):
        from unittest import mock
        dialog = ("  This session belongs to another account\n  Started as    a@x.mx\n  Logged in as  b@x.mx\n"
                  "  ❯ 1. Continue as b@x.mx\n    2. Exit Claude Code\n\n  Enter to confirm · Esc to exit\n")
        with mock.patch.object(bus, 'start_in_pane', lambda *a, **k: 'account'):
            calls, polar, res = self.wake_at(StillScreen(dialog))
        self.assertEqual([r['type'] for r in self.c.execute(
            "SELECT type FROM events WHERE type IN ('wake', 'account-move-card') ORDER BY rowid")], ['wake', 'account-move-card'])
        self.assertIsNotNone(bus.told_at(self.c, A, 'account-move-card'))  # the next look: the same stop, no new card

    def test_the_settings_card_of_a_wake_comes_after_the_wake_event(self):
        from unittest import mock
        with mock.patch.object(bus, 'start_in_pane', lambda *a, **k: 'settings'):
            self.wake_at(StillScreen('Settings Error'))
        self.assertIsNotNone(bus.told_at(self.c, A, 'settings-error-card'))

    def test_a_refused_card_does_not_stop_the_wake(self):
        from unittest import mock
        with mock.patch.object(bus.subprocess, 'run', side_effect=OSError('no polar')):
            bus.polar_question_card('la pestaña 3', 'x')  # never raises

    def test_a_session_that_quotes_the_trust_question_is_ready(self):
        scr = QuestionScreen([], [])
        scr.read = lambda: TRUST_SCREEN + '\n' + INPUT_BOX  # its last messages show the text; the box is there
        calls, polar, res = self.wake_at(scr)
        self.assertEqual(polar, [])
        self.assertIsNotNone(self.woken(), res)


class StartQuestionDeliverTest(DeliverBase, QuestionHelpers):
    def queued_at_a_question(self, scr, text='the text', title='tariff work'):
        self.set_session(host='local', pane='w4:p1', title=title)
        self.rc = 5
        self.screen_on_pane(scr)
        return bus.deliver(self.c, A, text)

    def test_no_box_at_a_start_question_is_one_card_and_no_key(self):
        polar = []
        with polar_stub(polar):
            out = self.queued_at_a_question(QuestionScreen(OLD_HEAD, OLD_OPTS))
            bus.pull(self.c, 5, 60)
        self.assertIn('a start question holds it; the owner has a Polar card for it', out)
        self.assertIn('next try soon', out)
        self.assertEqual(self.keys, [])
        self.assertEqual(len(polar), 1)
        self.assertIn('tariff work', polar[0][polar[0].index('--title') + 1])
        self.assertIsNone(self.rows()[0]['done_at'])
        self.assertEqual(self.inbox, [])
        self.assertEqual(len(self.events('start-question-card')), 1)  # one event, not one on every pull

    def test_a_second_pull_sends_no_second_card(self):
        polar = []
        with polar_stub(polar):
            self.queued_at_a_question(QuestionScreen(COLD_HEAD, COLD_330))
            bus.pull(self.c, 5, 60)
            bus.pull(self.c, 5, 60)
        self.assertEqual(len(polar), 1)

    def test_a_second_question_after_a_typed_delivery_gets_a_new_card(self):
        polar = []
        with polar_stub(polar):
            self.queued_at_a_question(QuestionScreen(COLD_HEAD, COLD_330), 'one')
            self.age('start-question-card', 10)
            self.rc = 0
            bus.pull(self.c, 5, 60)  # the box was free: 'one' is typed
            self.assertIsNotNone(self.rows()[0]['done_at'])
            self.rc = 5
            out = bus.deliver(self.c, A, 'two')  # a new message meets the question again
        self.assertIn('the owner has a Polar card for it', out)
        self.assertEqual(len(polar), 2)
        self.assertEqual(self.keys, [])

    def test_a_second_question_after_a_wake_gets_a_new_card(self):
        polar = []
        with polar_stub(polar):
            self.queued_at_a_question(QuestionScreen(COLD_HEAD, COLD_330))
            self.age('start-question-card', 10)
            self.add_event('wake', 5)  # the session ran again after card 1
            bus.pull(self.c, 5, 60)
        self.assertEqual(len(polar), 2)

    def test_the_same_question_with_nothing_in_between_keeps_one_card(self):
        polar = []
        with polar_stub(polar):
            self.queued_at_a_question(QuestionScreen(COLD_HEAD, COLD_330))
            self.age('start-question-card', 10)
            bus.pull(self.c, 5, 60)
        self.assertEqual(len(polar), 1)

    def test_a_delivery_with_its_resume_text_does_not_end_the_question(self):
        polar = []
        with polar_stub(polar):  # without it, each run sent a real card to the owner
            self.queued_at_a_question(QuestionScreen(COLD_HEAD, COLD_330))
        self.assertEqual(len(polar), 1)
        with self.c:
            self.c.execute('UPDATE deliveries SET done_at=?, outcome=?', (bus.now(), f'delivered to {A[:8]} with its resume text (task:x)'))
        self.assertFalse(bus.passed_since(self.c, A, minutes_ago(10)))
        with self.c:
            self.c.execute('UPDATE deliveries SET outcome=?', (f'left in the input box of {A[:8]} in w4:p1 (Enter did not submit it)',))
        self.assertTrue(bus.passed_since(self.c, A, minutes_ago(10)))

    def forget_backoff(self):
        try:
            os.remove(bus._backoff_path())
        except OSError:
            pass

    def test_a_card_that_polar_refuses_is_said_in_the_outcome_and_the_router_knows_once(self):
        polar = []
        with polar_rec(polar, [2, 2]):  # the first card (two tries, the second in plain words) is refused
            out = self.queued_at_a_question(QuestionScreen(COLD_HEAD, COLD_330))
            self.assertIn('no Polar card went out for it', out)
            self.assertEqual(len(polar), 2)
            with self.c:
                self.c.execute('UPDATE deliveries SET created_at=?', (minutes_ago(45),))
            bus.pull(self.c, 5, 60)
            bus.pull(self.c, 5, 60)
            self.assertEqual(len(polar), 2)  # too soon to try the card again
            self.assertEqual(len(self.inbox), 1)
            self.assertIn('a start question holds it; no Polar card went out for it', self.inbox[0])
            self.assertEqual(len(self.events('delivery-no-box')), 1)
            self.assertIsNone(self.rows()[0]['done_at'])
            self.age('start-question-card', 11)  # CARD_RETRY_S has passed
            self.forget_backoff()  # the row waited out its back-off step
            bus.pull(self.c, 5, 60)
        self.assertEqual(len(polar), 3)  # tried again, and Polar took it
        self.assertEqual(len(self.inbox), 1)
        self.assertEqual(len(self.events('start-question-card')), 2)
        self.assertEqual(self.keys, [])

    def test_an_old_row_at_a_start_question_stays_queued_and_the_router_knows_once(self):
        polar = []
        with polar_stub(polar):
            self.queued_at_a_question(QuestionScreen(COLD_HEAD, COLD_331))
            with self.c:
                self.c.execute('UPDATE deliveries SET created_at=?', (minutes_ago(45),))
            out = bus.pull(self.c, 5, 60)
            bus.pull(self.c, 5, 60)
        self.assertIn('the router knows', out[0])
        self.assertIsNone(self.rows()[0]['done_at'])
        self.assertEqual(len(polar), 1)
        self.assertEqual(len(self.inbox), 1)
        self.assertIn('a start question holds it; the owner has a Polar card for it', self.inbox[0])
        self.assertIn('the text', self.inbox[0])
        self.assertEqual(len(self.events('delivery-no-box')), 1)
        self.assertEqual(self.keys, [])

    def test_an_old_row_at_a_question_with_no_claude_in_herdr_is_not_closed(self):
        from unittest import mock
        self.agents = []  # Herdr does not list the session: it may not have started yet
        with polar_stub([]):
            self.queued_at_a_question(QuestionScreen(COLD_HEAD, COLD_330))
            with self.c:
                self.c.execute('UPDATE deliveries SET created_at=?', (minutes_ago(45),))
            with mock.patch.object(bus.time, 'sleep', lambda n: None):
                bus.pull(self.c, 5, 60)
        self.assertIsNone(self.rows()[0]['done_at'])
        self.assertEqual(len(self.inbox), 1)
        self.assertNotIn('no Claude runs there', self.inbox[0])

    def test_an_old_row_in_a_live_place_stays_queued_and_the_router_knows_once(self):
        self.set_session(host='local', pane='w4:p1')
        self.rc = 5
        bus.deliver(self.c, A, 'the text')
        did = self.rows()[0]['id']
        with self.c:
            self.c.execute('UPDATE deliveries SET created_at=? WHERE id=?', (minutes_ago(45), did))
        out = bus.pull(self.c, 5, 60)
        bus.pull(self.c, 5, 60)
        self.assertIn('the router knows', out[0])
        self.assertEqual(len(self.inbox), 1)
        self.assertIn('stays queued', self.inbox[0])
        self.assertIn('the text', self.inbox[0])
        self.assertIsNone(self.row(did)['done_at'])
        self.rc = 0  # the menu went away
        self.forget_backoff()  # the row waited out its back-off step
        bus.pull(self.c, 5, 60)
        self.assertIsNotNone(self.row(did)['done_at'])
        self.assertEqual(self.pane_calls[-1], ('w4:p1', 'the text'))
        self.assertEqual(len(self.inbox), 1)

    def test_a_new_row_with_no_known_question_keeps_the_old_words(self):
        self.set_session(host='local', pane='w4:p1')
        self.rc = 5
        out = bus.deliver(self.c, A, 'the text')
        self.assertIn('(a menu or a question?); next try soon', out)

    def test_an_old_row_in_a_live_tmux_stays_queued(self):
        self.set_session(host='server', tmux='task-wa')
        self.rc_tmux = 5
        bus.deliver(self.c, A, 'the text')
        with self.c:
            self.c.execute('UPDATE deliveries SET created_at=?', (minutes_ago(45),))
        bus.pull(self.c, 5, 60)
        self.assertIsNone(self.rows()[0]['done_at'])
        self.assertEqual(len(self.inbox), 1)

    def test_a_quoted_question_above_a_permission_menu_gets_no_key_and_no_card(self):
        polar = []
        with polar_stub(polar):
            out = self.queued_at_a_question(QuestionScreen(COLD_HEAD, COLD_330, below=PERMISSION_MENU))
            bus.pull(self.c, 5, 60)
        self.assertEqual(self.keys, [])  # an Enter here would confirm the permission
        self.assertEqual(polar, [])      # no start question is open: a card would send the owner to the wrong thing
        self.assertIn('(a menu or a question?); next try soon', out)
        self.assertEqual(self.events('start-question-card'), [])
        self.assertIsNone(self.rows()[0]['done_at'])

    def test_an_old_row_for_a_pane_where_no_claude_runs_goes_to_the_router(self):
        from unittest import mock
        self.set_session(host='local', pane='w4:p1')
        self.rc, self.agents = 5, []  # the pane lives, but Claude ended and left a shell
        bus.deliver(self.c, A, 'the text')
        did = self.rows()[0]['id']
        self.assertIsNone(self.row(did)['done_at'])  # a new row: Claude may still start
        with self.c:
            self.c.execute('UPDATE deliveries SET created_at=? WHERE id=?', (minutes_ago(45), did))
        with mock.patch.object(bus.time, 'sleep', lambda n: None):
            bus.pull(self.c, 5, 60)
        self.assertIsNotNone(self.row(did)['done_at'])
        self.assertEqual(len(self.inbox), 1)
        self.assertIn('no Claude runs there', self.inbox[0])
        self.assertIn('the text', self.inbox[0])

    def test_an_old_if_live_row_goes_to_the_router(self):
        self.set_session(host='local', pane='w4:p1')
        self.rc = 5
        bus.deliver(self.c, A, 'the text', live_only=True)
        did = self.rows()[0]['id']
        self.assertIsNone(self.row(did)['done_at'])
        with self.c:
            self.c.execute('UPDATE deliveries SET created_at=? WHERE id=?', (minutes_ago(45), did))
        bus.pull(self.c, 5, 60)
        self.assertIsNotNone(self.row(did)['done_at'])  # not kept for days and not dropped in silence
        self.assertEqual(len(self.inbox), 1)
        self.assertIn('--if-live', self.inbox[0])
        self.assertIn('the text', self.inbox[0])

    def test_an_old_if_live_row_at_a_start_question_goes_to_the_router(self):
        self.set_session(host='local', pane='w4:p1')
        self.rc = 5
        self.screen_on_pane(QuestionScreen(COLD_HEAD, COLD_331))
        with polar_stub([]):
            bus.deliver(self.c, A, 'the text', live_only=True)
            with self.c:
                self.c.execute('UPDATE deliveries SET created_at=?', (minutes_ago(45),))
            bus.pull(self.c, 5, 60)
        self.assertIsNotNone(self.rows()[0]['done_at'])
        self.assertEqual(len(self.inbox), 1)

    def test_a_pull_takes_a_new_message_before_the_stuck_rows(self):
        sids = [f'{i:08d}-0000-4000-8000-000000000000' for i in range(1, 7)]
        self.panes = [f'w4:p{i}' for i in range(1, 7)]
        for i, sid in enumerate(sids, 1):
            with self.c:
                bus.touch(self.c, sid)
            self.set_session(sid, host='local', pane=f'w4:p{i}')
        tried = []
        bus.deliver_pane = lambda pane, text, stash=False: tried.append(text) or (0 if text == 'new' else 5)
        ids = [bus.delivery_add(self.c, sid, f'stuck {i}')[0] for i, sid in enumerate(sids[:5], 1)]
        bus.delivery_add(self.c, sids[0], 'second of 1')
        new = bus.delivery_add(self.c, sids[5], 'new')[0]
        with self.c:
            for n, did in zip((30, 29, 28, 27, 26), ids):
                self.c.execute('UPDATE deliveries SET tries=? WHERE id=?', (n, did))
        bus.pull(self.c, 5, 60)  # five slots, six sessions: the stuck rows held all five (2026-11-23: four of five)
        self.assertEqual(tried, ['new', 'stuck 5', 'stuck 4', 'stuck 3', 'stuck 2'])  # then the least tried first
        self.assertIsNotNone(self.row(new)['done_at'])
        bus.pull(self.c, 9, 60)
        self.assertIn('stuck 1', tried)
        self.assertNotIn('second of 1', tried)  # the rows of one session keep their order

    def test_a_session_with_a_row_under_lease_is_skipped_whole_in_a_pull(self):
        self.panes = ['w4:p1', 'w4:p2']
        self.set_session(A, host='local', pane='w4:p1')
        self.set_session(B, host='local', pane='w4:p2')
        a1, a2 = bus.delivery_add(self.c, A, 'a1')[0], bus.delivery_add(self.c, A, 'a2')[0]
        b1 = bus.delivery_add(self.c, B, 'b1')[0]
        with self.c:
            self.c.execute('UPDATE deliveries SET lease_at=? WHERE id=?', (bus.now(), a1))  # a try runs on it now
        bus.pull(self.c, 5, 60)
        self.assertEqual(self.pane_calls, [('w4:p2', 'b1')])  # nothing is typed for A
        self.assertEqual(self.row(a2)['tries'] or 0, 0)
        self.assertIsNone(self.row(a2)['done_at'])
        self.assertIsNotNone(self.row(b1)['done_at'])
        with self.c:
            self.c.execute('UPDATE deliveries SET lease_at=NULL WHERE id=?', (a1,))
        bus.pull(self.c, 5, 60)
        self.assertEqual(self.pane_calls[1:], [('w4:p1', 'a1'), ('w4:p1', 'a2')])  # id order

    def test_a_bus_that_goes_away_after_the_text_is_typed_does_not_type_it_twice(self):
        from unittest import mock
        self.set_session(host='local', pane='w4:p1')
        self.screen_on_pane(QuestionScreen(COLD_HEAD, COLD_331, numbered=False))
        with mock.patch.object(bus, 'event', side_effect=bus.BusOffline('away')):
            out = bus.deliver(self.c, A, 'the text')
        self.assertTrue(out.startswith('delivered'), out)
        self.assertIsNotNone(self.rows()[0]['done_at'])
        bus.pull(self.c, 5, 60)
        self.assertEqual(len(self.pane_calls), 1)

    def test_a_question_after_a_delivery_is_counted(self):
        self.set_session(host='local', pane='w4:p1')
        self.screen_on_pane(QuestionScreen(COLD_HEAD, COLD_331, numbered=False))
        out = bus.deliver(self.c, A, 'the text')
        self.assertTrue(out.startswith('delivered'), out)
        self.assertEqual(len(self.events('start-question-after-deliver')), 1)

    def test_a_delivery_with_no_question_counts_nothing(self):
        self.set_session(host='local', pane='w4:p1')
        out = bus.deliver(self.c, A, 'the text')
        self.assertTrue(out.startswith('delivered'), out)
        self.assertEqual(self.events('start-question-after-deliver'), [])

    def test_wake_remote_at_a_start_question_types_nothing_and_opens_one_tab_for_the_owner(self):
        scr = QuestionScreen(COLD_HEAD, COLD_330)
        polar = []
        with polar_stub(polar):
            (ok, msg), marked = self.remote_wake(scr, existed=True)
            (ok2, msg2), marked2 = self.remote_wake(scr, existed=True)  # the next wake: no second card, no second tab
        self.assertFalse(ok, msg)
        self.assertFalse(ok2, msg2)
        want = f'{A} runs in task-w{A[:8]} on server at a start question; the owner has a card'
        self.assertEqual((msg, msg2), (want, want))
        self.assertEqual(self.keys, [])
        self.assertEqual(self.tmux_calls, [])
        self.assertEqual(marked + marked2, [])
        self.assertEqual(len(polar), 1)
        self.assertEqual(len(self.tabs), 1)

    def test_wake_remote_with_a_card_that_polar_refuses_says_so_and_the_router_knows_once(self):
        self.add_wait(A, 'task', 'one', met=True)
        with self.c:
            self.c.execute('UPDATE waits SET met_at=?', (minutes_ago(45),))
        polar = []
        with polar_rec(polar, [2, 2]):
            (ok, msg), _ = self.remote_wake(QuestionScreen(COLD_HEAD, COLD_330))
            (ok2, msg2), _ = self.remote_wake(QuestionScreen(COLD_HEAD, COLD_330))
        self.assertFalse(ok, msg)
        self.assertTrue(msg.endswith('at a start question; no card went out'), msg)
        self.assertTrue(msg2.endswith('no card went out'), msg2)  # too soon to try the card again
        self.assertEqual(len(polar), 2)
        self.assertEqual(len(self.inbox), 1)
        self.assertEqual(len(self.events('wake-no-box')), 1)
        self.assertIn('no input box', self.inbox[0])

    def test_wake_remote_types_the_text_when_the_question_is_gone_on_the_second_look(self):
        scr = Seq(QuestionScreen(COLD_HEAD, COLD_330).read(), INPUT_BOX)
        polar = []
        with polar_stub(polar):
            (ok, msg), marked = self.remote_wake(scr)
        self.assertTrue(ok, msg)  # a quoted question before the box: a resumed session
        self.assertEqual(len(self.tmux_calls), 1)
        self.assertEqual(len(marked[0]), 1)
        self.assertEqual((polar, self.keys), ([], []))

    def test_wake_remote_after_a_wake_event_gives_the_next_question_a_new_card(self):
        scr = QuestionScreen(COLD_HEAD, COLD_330)
        polar = []
        with polar_stub(polar):
            self.remote_wake(scr, existed=True)
            self.age('start-question-card', 10)
            self.add_event('wake', 5)  # the session ran again after card 1
            self.remote_wake(scr, existed=True)
        self.assertEqual(len(polar), 2)


# ---- the folder trust question -------------------------------------------------
# A real screen: tmux capture-pane of a resumed server session on 2026-11-23. Three sessions sat at it for 3 hours
# and the bus tried to type into each one 440 times. The cursor «❯» starts on «No, exit».
TRUST_SCREEN = '\n'.join([
    '',
    '─' * 80,
    ' Accessing workspace:',
    '',
    ' /Users/me/career-ops',
    '',
    ' Quick safety check: Is this a project you created or one you trust? (Like your',
    ' own code, a well-known open source project, or work from your team). If not,',
    " take a moment to review what's in this folder first.",
    '',
    " Claude Code'll be able to read, edit, and execute files here.",
    '',
    ' Security guide',
    '',
    ' ❯ No, exit',
    '   Yes, I trust this folder',
    '',
    ' Enter to confirm · Esc to cancel',
    '', '', ''])


class StillScreen:
    """A screen that does not change."""

    def __init__(self, text):
        self.text = text

    def read(self):
        return self.text


def polar_rec(calls, rcs=()):
    """Like polar_stub, and it keeps each card's body. rcs: the exit codes of the first calls (then 0)."""
    from unittest import mock
    rcs = list(rcs)
    def run(cmd, *a, **k):
        calls.append((cmd, k.get('input')))
        return mock.Mock(returncode=rcs.pop(0) if rcs else 0, stdout='', stderr='refused')
    return mock.patch.object(bus.subprocess, 'run', run)


class TrustQuestionTest(DeliverBase, QuestionHelpers):
    def opt(self, card, name):
        return card[0][card[0].index(name) + 1]

    def test_the_real_screen_is_the_trust_question_and_is_not_ready(self):
        self.assertTrue(bus.trust_question(TRUST_SCREEN))
        self.assertFalse(bus.claude_ready(TRUST_SCREEN))  # «❯ No, exit» made it «ready»
        self.assertIsNone(bus.start_question(TRUST_SCREEN))
        self.assertEqual(bus.trust_folder_on_screen(TRUST_SCREEN), '/Users/me/career-ops')
        self.assertEqual(bus.trust_folder_on_screen(INPUT_BOX), '')

    def test_a_quoted_trust_question_above_the_input_box_is_not_open(self):
        out = TRUST_SCREEN + '\n' + INPUT_BOX
        self.assertFalse(bus.trust_question(out))
        self.assertTrue(bus.claude_ready(out))

    def test_the_real_screen_is_a_trust_question(self):
        self.assertTrue(bus.trust_question(TRUST_SCREEN))
        self.assertEqual(bus.question_kind(TRUST_SCREEN), 'trust')

    def test_the_other_row_order_with_numbers_is_a_trust_question(self):
        out = TRUST_SCREEN.replace(' ❯ No, exit\n   Yes, I trust this folder',
                                   ' ❯ 1. Yes, I trust this folder\n   2. No, exit')
        self.assertNotEqual(out, TRUST_SCREEN)
        self.assertTrue(bus.trust_question(out))

    def test_the_two_rows_quoted_above_a_permission_menu_are_not_a_trust_question(self):
        self.assertFalse(bus.trust_question(TRUST_SCREEN + '\n' + PERMISSION_MENU))
        self.assertFalse(bus.trust_question(TRUST_SCREEN.rstrip('\n') + '\n\n' + PERMISSION_MENU))

    def test_the_real_screen_followed_by_a_shell_prompt_is_not_a_trust_question(self):
        self.assertFalse(bus.trust_question(TRUST_SCREEN.rstrip('\n') + '\n❯ '))  # a dead frame: Claude ended

    def test_rows_with_no_cursor_or_only_the_sentence_are_not_a_trust_question(self):
        self.assertFalse(bus.trust_question(TRUST_SCREEN.replace('❯', ' ')))
        self.assertFalse(bus.trust_question(' Quick safety check: Do you trust this folder?'))
        self.assertFalse(bus.trust_question('We talked about «trust this folder» before.'))

    def test_wake_remote_at_the_trust_question_presses_no_key_and_the_owner_has_one_card(self):
        scr = StillScreen(TRUST_SCREEN)
        polar = []
        with polar_rec(polar):
            (ok, msg), marked = self.remote_wake(scr)
            (ok2, msg2), marked2 = self.remote_wake(scr)  # the next wake: no second card, no second tab
        self.assertFalse(ok, msg)
        self.assertFalse(ok2, msg2)
        want = f'{A} runs in task-w{A[:8]} on server at the folder trust question; the owner has a card'
        self.assertEqual((msg, msg2), (want, want))
        self.assertEqual(self.keys, [])       # to trust a folder is the owner's decision
        self.assertEqual(self.tmux_calls, [])  # no text is typed into the question
        self.assertEqual(marked + marked2, [])
        self.assertEqual(len(polar), 1)
        self.assertEqual([os.path.basename(polar[0][0][0])] + polar[0][0][1:3], ['polar', 'ask', 'decision'])
        self.assertEqual(self.opt(polar[0], '--title'), 'Confirma la carpeta de una sesión en server')
        self.assertLessEqual(len(self.opt(polar[0], '--context')), 280)
        body = polar[0][1]
        self.assertIn('`/Users/me/career-ops`', body)
        self.assertIn('tmux attach -t task-w' + A[:8], body)
        self.assertIn('agent-bus unpark ' + A, body)
        self.assertEqual(len(self.tabs), 1)

    def test_a_context_that_polar_refuses_goes_again_in_plain_words(self):
        polar = []
        with polar_rec(polar, [2]):
            self.assertEqual(bus.tell_trust_question(self.c, A, 'fix pricing_rule', '/x/y', 'task-wa'), 'new')
        ctx = [self.opt(c, '--context') for c in polar]
        self.assertEqual(len(ctx), 2)
        self.assertIn('pricing_rule', ctx[0])
        self.assertNotIn('pricing_rule', ctx[1])

    def test_a_card_that_polar_did_not_take_is_tried_again_after_ten_minutes(self):
        polar = []
        with polar_rec(polar, [2, 2]):
            self.assertEqual(bus.tell_trust_question(self.c, A, 'x', '/x/y', 'task-wa'), '')
        with polar_rec(polar):
            self.assertEqual(bus.tell_trust_question(self.c, A, 'x', '/x/y', 'task-wa'), '')  # too soon
            with self.c:
                self.c.execute("UPDATE events SET at=? WHERE type='trust-question-card'", (minutes_ago(11),))
            self.assertEqual(bus.tell_trust_question(self.c, A, 'x', '/x/y', 'task-wa'), 'new')
            self.assertEqual(bus.tell_trust_question(self.c, A, 'x', '/x/y', 'task-wa'), 'had')  # sent: one in 6 hours
        self.assertEqual(len(polar), 3)

    def test_no_box_at_the_trust_question_is_one_card_and_no_key(self):
        self.set_session(host='local', pane='w4:p1', title='tariff work')
        self.rc = 5
        self.screen_on_pane(StillScreen(TRUST_SCREEN))
        polar = []
        with polar_rec(polar):
            out = bus.deliver(self.c, A, 'the text')
            with self.c:
                self.c.execute('UPDATE deliveries SET created_at=?', (minutes_ago(45),))
            bus.pull(self.c, 5, 60)
        self.assertIn('the folder trust question holds it; the owner has a Polar card for it', out)
        self.assertEqual(self.keys, [])
        self.assertEqual(len(polar), 1)
        self.assertEqual(self.opt(polar[0], '--title'), 'Confirma la carpeta de la sesión «tariff work»')
        self.assertIn('`/Users/me/career-ops`', polar[0][1])
        self.assertNotIn('tmux attach', polar[0][1])
        self.assertIsNone(self.rows()[0]['done_at'])
        self.assertEqual(len(self.inbox), 1)  # the row is old: the router knows it once, and says the owner has the card
        self.assertIn('the folder trust question holds it; the owner has a Polar card for it', self.inbox[0])

    def test_wake_remote_at_an_unknown_screen_tells_the_router_once(self):
        scr = StillScreen(' A new notice of Claude Code\n\n   Press a key to go on')
        self.rc_tmux = 5
        (ok, msg), marked = self.remote_wake(scr, ready_timeout=0)
        self.assertFalse(ok, msg)
        self.assertEqual(self.inbox, [])  # the wait was met just now: a slow start is not news
        with self.c:
            self.c.execute('UPDATE waits SET met_at=?', (minutes_ago(45),))
        self.remote_wake(scr, ready_timeout=0)
        self.remote_wake(scr, ready_timeout=0)
        self.assertEqual(len(self.inbox), 1)
        self.assertIn('Press a key to go on', self.inbox[0])
        self.assertIn('tmux attach -t task-w' + A[:8], self.inbox[0])
        self.assertEqual(self.keys, [])


# ---- a frame is not a process: the review of 2026-11-23 -------------------------
class QuestionReviewTest(DeliverBase, QuestionHelpers):
    """A question on the screen of a laptop pane counts only while a `claude` process runs there. And a session that
    waits for the owner at a question does not take the wake tries of the other sessions."""
    SHELL_PROMPTS = ('➜  career-ops git:(main) ', 'cris@laptop career-ops % ', '$ ')
    FRAMES = {'trust': TRUST_SCREEN, 'cold': QuestionScreen(COLD_HEAD, COLD_330).read(),
              'old': QuestionScreen(OLD_HEAD, OLD_OPTS).read()}

    def test_pane_claude_reads_the_foreground_processes(self):
        for names, want in ((['railway', 'node', 'mcp-server', 'claude'], True), (['/Users/x/.local/bin/claude'], True),
                            (['zsh'], False), (['-zsh'], False), (['/bin/bash', 'zsh'], False),
                            (['ssh'], None), (['claude-helper'], None), (['zsh', 'vim'], None), (['node'], None)):
            bus.herdr = lambda *a, timeout=15, n=names: proc_info(n)
            self.assertIs(bus.pane_claude('w4:p1'), want, names)
        bus.herdr = lambda *a, timeout=15: json.dumps({'result': {'process_info': {'foreground_processes': [
            {'argv': ['node', '/opt/lib/node_modules/@anthropic-ai/claude-code/cli.js'], 'argv0': 'node'}]}}})
        self.assertIs(bus.pane_claude('w4:p1'), True)  # a Claude Code that runs on node
        bus.herdr = lambda *a, timeout=15: json.dumps({'result': {'process_info': {'foreground_processes': [
            {'argv': ['node', '~/.claude/hooks/notify.js'], 'argv0': 'node'}]}}})
        self.assertIsNone(bus.pane_claude('w4:p1'))  # a hook script of the owner is not Claude Code
        bus.herdr = lambda *a, timeout=15: json.dumps({'result': {'process_info': {'foreground_processes': [
            {'argv': ['claude', '--resume', 'x'], 'name': '2.1.330'}]}}})
        self.assertIs(bus.pane_claude('w4:p1'), True)  # no argv0: the first word of argv
        for raw in ('', 'not json', '{"error":{"code":"pane_not_found","message":"pane not found"}}', proc_info([]),
                    '{"result":{"process_info":{"foreground_processes":"zsh"}}}', '{"result":{"panes":[]}}'):
            bus.herdr = lambda *a, timeout=15, r=raw: r
            self.assertIsNone(bus.pane_claude('w4:p1'), raw)
        def broken(*a, timeout=15):
            raise OSError('no herdr')
        bus.herdr = broken
        self.assertIsNone(bus.pane_claude('w4:p1'))

    def old_row_on(self, screen, procs):
        """One row for a laptop pane with this screen and these processes, where Herdr lists no agent of the session:
        a first try, then two pulls of the row at 45 min. Returns (first outcome, Polar calls)."""
        base = bus.herdr
        with self.c:
            self.c.execute('DELETE FROM deliveries')
            self.c.execute('DELETE FROM events')
        del self.inbox[:], self.keys[:]
        self.set_session(host='local', pane='w4:p1', title='tariff work')
        self.rc, self.agents = 5, []
        self.screen_on_pane(StillScreen(screen), procs)
        polar = []
        try:
            with polar_stub(polar), mock.patch.object(bus.time, 'sleep', lambda n: None):
                first = bus.deliver(self.c, A, 'the text')
                with self.c:
                    self.c.execute('UPDATE deliveries SET created_at=?', (minutes_ago(45),))
                bus.pull(self.c, 5, 60)
                bus.pull(self.c, 5, 60)
        finally:
            bus.herdr = base
        return first, polar

    def test_a_frame_that_claude_left_above_a_shell_prompt_gets_no_card_and_its_row_goes_to_the_router(self):
        for name, frame in self.FRAMES.items():
            for prompt in self.SHELL_PROMPTS:
                screen = frame.rstrip('\n') + '\n' + prompt
                with self.subTest(frame=name, prompt=prompt):
                    self.assertTrue(bus.question_kind(screen))  # the text alone cannot tell: it reads as open
                    first, polar = self.old_row_on(screen, ['zsh'])
                    self.assertIn('(a menu or a question?); next try soon', first)
                    self.assertEqual(polar, [])  # no card every 6 hours for a question that nobody can answer
                    self.assertEqual(self.events('trust-question-card') + self.events('start-question-card'), [])
                    self.assertIsNotNone(self.rows()[0]['done_at'])  # not tried for 3 days
                    self.assertEqual(len(self.inbox), 1)
                    self.assertIn('no Claude runs there', self.inbox[0])
                    self.assertIn('the text', self.inbox[0])
                    self.assertEqual(self.keys, [])

    def test_an_open_question_of_a_claude_that_herdr_does_not_list_keeps_its_card_and_its_row(self):
        for name, frame in self.FRAMES.items():
            with self.subTest(frame=name):
                first, polar = self.old_row_on(frame, ['node', 'claude'])
                self.assertIn('holds it; the owner has a Polar card for it', first)
                self.assertEqual(len(polar), 1)
                self.assertIsNone(self.rows()[0]['done_at'])
                self.assertEqual(len(self.inbox), 1)
                self.assertNotIn('no Claude runs there', self.inbox[0])
                self.assertEqual(self.keys, [])

    def test_a_herdr_that_does_not_tell_the_processes_keeps_the_card(self):
        first, polar = self.old_row_on(TRUST_SCREEN.rstrip('\n') + '\n$ ', None)  # not known: as before the check
        self.assertEqual(len(polar), 1)
        self.assertIsNone(self.rows()[0]['done_at'])

    def test_a_screen_the_bus_does_not_know_keeps_its_row_while_a_claude_process_runs(self):
        notice = ' A new notice of Claude Code\n\n   Press a key to go on'
        first, polar = self.old_row_on(notice, ['node', 'claude'])
        self.assertEqual(polar, [])
        self.assertIsNone(self.rows()[0]['done_at'])  # the text is typed when the box is free
        self.assertEqual(len(self.inbox), 1)
        self.assertIn('stays queued', self.inbox[0])
        first, polar = self.old_row_on(notice, ['zsh'])  # only a shell: no box will come
        self.assertIsNotNone(self.rows()[0]['done_at'])
        self.assertIn('no Claude runs there', self.inbox[0])

    def live_wake(self, rc, scr, procs):
        self.set_session(parked_at=minutes_ago(5), host='local', title='tariff work')
        if not self.c.execute('SELECT 1 FROM waits').fetchone():
            self.add_wait(A, 'task', 'k', met=True)
        ws = self.c.execute('SELECT * FROM waits').fetchall()
        self.rc = rc
        base = bus.herdr
        self.screen_on_pane(scr, procs)
        try:
            with mock.patch.object(bus, 'live_agent_panes', lambda: {A: 'w4:p5'}):
                s = self.c.execute('SELECT * FROM sessions WHERE session_id=?', (A,)).fetchone()
                return self.saved['_wake_one'](self.c, A, s, ws)
        finally:
            bus.herdr = base

    def test_a_wake_into_a_running_laptop_session_at_a_question_sends_its_one_card(self):
        polar = []
        with polar_stub(polar):
            ok, msg = self.live_wake(5, QuestionScreen(COLD_HEAD, COLD_330), ['node', 'claude'])
            ok2, msg2 = self.live_wake(5, QuestionScreen(COLD_HEAD, COLD_330), ['node', 'claude'])
        self.assertFalse(ok, msg)
        self.assertIn('a start question holds it, the owner has a card', msg)
        self.assertEqual(msg, msg2)
        self.assertEqual(len(polar), 1)
        self.assertIn('task k', polar[0][polar[0].index('--context') + 1])
        self.assertEqual(self.keys, [])
        self.assertEqual(len(bus.met_waits(self.c, A)), 1)  # not woken: the next wake types the text
        self.assertTrue(self.c.execute('SELECT parked_at FROM sessions WHERE session_id=?', (A,)).fetchone()[0])

    def test_a_wake_into_a_running_laptop_session_with_a_busy_box_sends_no_card(self):
        polar = []
        with polar_stub(polar):
            ok, msg = self.live_wake(3, QuestionScreen(COLD_HEAD, COLD_330), ['node', 'claude'])  # the owner types
            self.assertFalse(ok, msg)
            self.assertNotIn('holds it', msg)
            ok, msg = self.live_wake(5, StillScreen(PERMISSION_MENU), ['node', 'claude'])  # a menu: no known question
            self.assertFalse(ok, msg)
            self.assertNotIn('holds it', msg)
        self.assertEqual(polar, [])

    def wake_order(self, held, n=2, pick=0, fail=()):
        """Three parked sessions with a met wait, the oldest first: A, B, NEW. `held`: {session: event type}.
        `pick`: which held session chance gives the try. `fail`: other sessions whose wake fails.
        Returns the sessions that the real wake tried, in order."""
        with self.c:
            bus.touch(self.c, NEW)
        for i, sid in enumerate((A, B, NEW)):
            self.set_session(sid, parked_at=minutes_ago(50), host='server', tmux='task-w' + sid[:8])
            wid = self.add_wait(sid, 'task', 'k' + sid[:1], met=True)
            with self.c:
                self.c.execute('UPDATE waits SET met_at=? WHERE id=?', (minutes_ago(40 - 10 * i), wid))
        for sid, typ in held.items():
            self.add_event(typ, 5, sid)
        tried = []
        def wake_one(c, sid, ws, **kw):
            tried.append(sid)
            return (sid not in held and sid not in fail), 'x'
        with mock.patch.object(bus, 'wake_one', wake_one), \
                mock.patch.object(bus.random, 'choice', lambda seq: seq[pick]):
            self.saved['wake'](self.c, n)
        return tried

    def test_sessions_held_at_a_question_do_not_take_the_wake_tries_of_the_others(self):
        tried = self.wake_order({A: 'trust-question-card', B: 'start-question-card'})
        self.assertEqual(tried, [NEW, A])  # before: [A, B] on every run, and NEW never woke

    def test_chance_picks_the_held_session_that_gets_the_try(self):
        held = {A: 'trust-question-card', B: 'start-question-card'}
        self.assertEqual(self.wake_order(held, pick=1), [NEW, B])  # so a third held session is not left out for hours
        self.assertEqual(self.wake_order(held, n=1, pick=1), [NEW, B])

    def test_a_held_session_gets_its_try_when_the_others_take_every_try(self):
        # The owner's answer writes no event: only a try can tell that the question is gone. Two sessions that fail
        # for another reason must not hold that try back for hours.
        self.assertEqual(self.wake_order({A: 'start-question-card'}, fail=(B, NEW)), [B, NEW, A])
        self.assertEqual(self.wake_order({A: 'start-question-card'}, n=1, fail=(B, NEW)), [B, A])

    def test_one_held_session_alone_is_tried_as_before(self):
        self.set_session(A, parked_at=minutes_ago(50), host='server', tmux='task-w' + A[:8])
        self.add_wait(A, 'task', 'k', met=True)
        self.add_event('trust-question-card', 5, A)
        tried = []
        with mock.patch.object(bus, 'wake_one', lambda c, sid, ws, **kw: (tried.append(sid), (False, 'x'))[1]):
            self.saved['wake'](self.c, 2)
        self.assertEqual(tried, [A])

    def test_a_session_at_a_screen_with_no_box_goes_last_too(self):
        self.assertEqual(self.wake_order({A: 'wake-no-box'}), [B, NEW, A])

    def test_with_no_held_session_the_oldest_met_wait_goes_first(self):
        self.assertEqual(self.wake_order({}), [A, B])

    def test_a_held_session_that_got_a_text_since_is_first_again(self):
        self.add_event('wake', 2, A)  # it ran after the card: the question of the card is gone
        self.assertEqual(self.wake_order({A: 'trust-question-card', B: 'start-question-card'}), [A, NEW, B])


class NoTranscriptWakeTest(BusBase):
    """session da5f09e6 ran in a VM (cwd /home/me.guest) and its hooks registered it as a laptop
    session. Its transcript is only in the VM, so a resume here opened a tab with the trust question (a card to the
    owner) and then «No conversation found». Now the laptop opens no tab and sends no card: the waits close, a
    delivery that met one goes to the router at its next try, and a met wait with no delivery (Slack) gets its own
    router line."""
    repo, fake_herdr, park, msg = ParkTest.repo, ParkTest.fake_herdr, ParkTest.park, ParkTest.msg
    VM = '/home/me.guest'

    def setUp(self):
        super().setUp()
        self.cards = []
        for name, f in (('transcript_file', lambda sid: None),
                        ('polar_trust_card', lambda *a, **k: self.cards.append(('trust', a)) or True),
                        ('polar_question_card', lambda *a, **k: self.cards.append(('question', a)) or True)):
            p = mock.patch.object(bus, name, f)
            p.start()
            self.addCleanup(p.stop)
        saved = (bus.herdr, bus.schedule_tab_close, bus.time)
        self.addCleanup(lambda: [setattr(bus, k, v) for k, v in zip(('herdr', 'schedule_tab_close', 'time'), saved)])
        self.inbox = os.path.join(self.tmp.name, 'inbox.md')  # this test's own router inbox
        p = mock.patch.dict(os.environ, {'AGENT_BUS_INBOX': self.inbox})
        p.start()
        self.addCleanup(p.stop)

    def router_lines(self):
        if not os.path.exists(self.inbox):
            return []
        with open(self.inbox) as fh:
            return [l for l in fh.read().splitlines() if l.strip()]

    def in_vm(self):
        with self.c:
            self.c.execute("UPDATE sessions SET cwd=? WHERE session_id=?", (self.VM, A))

    def started(self, calls):
        return [c for c in calls if c[:2] in (('tab', 'create'), ('pane', 'run'))]

    def test_wake_opens_no_tab_sends_no_card_and_closes_the_waits(self):
        calls = self.park(['person:Alex', 'time:+3h'])
        self.in_vm()
        bus.match_slack(self.c, [self.msg(text='approved')])
        res = bus.wake(self.c, 2)
        self.assertEqual(len(res), 1, res)
        self.assertTrue(res[0].startswith('failed: '), res)
        self.assertIn('no transcript on this machine', res[0])
        self.assertEqual(self.started(calls), [])
        self.assertEqual(self.cards, [])
        self.assertEqual(self.c.execute("SELECT count(*) FROM waits WHERE session_id=? AND cancelled_at IS NULL",
                                        (A,)).fetchone()[0], 0)
        ev = self.c.execute("SELECT data FROM events WHERE session_id=? AND type='wake-no-transcript'", (A,)).fetchall()
        self.assertEqual([json.loads(r['data']) for r in ev], [{'cwd': self.VM, 'cancelled': 2}])
        self.assertIsNone(self.c.execute("SELECT parked_at FROM sessions WHERE session_id=?", (A,)).fetchone()[0])
        lines = self.router_lines()  # the met Slack wait only; the open time wait carries no message
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(f'session {A} has no transcript on this machine', lines[0])
        self.assertIn('met wait person:alex is cancelled', lines[0])
        self.assertIn('approved', lines[0])
        self.assertEqual(bus.wake(self.c, 2), [])  # nothing is due: no second try, no second event
        self.assertEqual(len(self.router_lines()), 1)

    def test_a_slack_message_whose_delivery_closed_still_reaches_the_router(self):
        calls = self.park(['person:Alex'])
        self.in_vm()
        m = self.msg(text='please merge it')
        bus.match_slack(self.c, [m])
        did, _ = bus.delivery_add(self.c, A, 'Alex: please merge it', ref=f"slack:{m['channel']}:{m['ts']}",
                                  source='slack')
        out = bus.delivery_try(self.c, dict(self.c.execute('SELECT * FROM deliveries WHERE id=?', (did,)).fetchone()))
        self.assertTrue(out[0], out)
        self.assertIn('its resume will have it', out[1])  # the delivery is closed before any wake runs
        res = bus.wake(self.c, 2)
        self.assertTrue(res[0].startswith('failed: '), res)
        lines = self.router_lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn('please merge it', lines[0])
        self.assertEqual(self.started(calls), [])
        self.assertEqual(self.cards, [])

    def test_a_running_session_still_gets_the_text(self):
        calls = self.park(['person:Alex'])
        bus.match_slack(self.c, [self.msg(text='approved')])
        with mock.patch.object(bus, 'live_agent_panes', lambda: {A: 'w4:p5'}), \
                mock.patch.object(bus, 'deliver_pane', lambda pane, text, stash=False: 0):
            res = bus.wake(self.c, 2)
        self.assertTrue(res[0].startswith('ok: '), res)
        self.assertIn('typed the resume text', res[0])
        self.assertEqual(self.started(calls), [])
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='wake-no-transcript'").fetchone()[0], 0)

    def test_a_polar_answer_for_it_goes_to_the_router_and_sends_no_card(self):
        self.repo()
        calls = self.fake_herdr()
        self.in_vm()
        with self.c:  # the incident: the session had ended in the VM, then its Polar card got an answer
            self.c.execute("UPDATE sessions SET ended_at=? WHERE session_id=?", (bus.now(), A))
        did, _ = bus.delivery_add(self.c, A, 'Polar (info): your request d5197c860bf4', ref='polar:d5197c860bf4',
                                  wait='polar:d5197c860bf4', source='polar')
        row = lambda: dict(self.c.execute('SELECT * FROM deliveries WHERE id=?', (did,)).fetchone())
        first = bus.delivery_try(self.c, row())
        self.assertFalse(first[0], first)
        self.assertIsNone(row()['done_at'])
        second = bus.delivery_try(self.c, row())
        self.assertTrue(second[0], second)
        self.assertIn('no transcript on this machine', second[1])
        self.assertIsNotNone(row()['done_at'])
        lines = self.router_lines()  # one line: the delivery's own, not a second one from the wake
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(f'agent-bus deliver {did} (polar) for session {A}', lines[0])
        self.assertIn('d5197c860bf4', lines[0])
        self.assertEqual(self.started(calls), [])
        self.assertEqual(self.cards, [])
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE session_id=? AND type='wake-no-transcript'",
                                        (A,)).fetchone()[0], 1)
        parked = lambda: self.c.execute("SELECT parked_at FROM sessions WHERE session_id=?", (A,)).fetchone()[0]
        self.assertIsNone(parked())  # the stop leaves it closed, not «parked» with no wait
        # a second answer later: the same way to the router, and the row is not left parked
        did2, _ = bus.delivery_add(self.c, A, 'Polar (info): your request 0f1e2d3c4b5a', ref='polar:0f1e2d3c4b5a',
                                   wait='polar:0f1e2d3c4b5a', source='polar')
        row2 = lambda: dict(self.c.execute('SELECT * FROM deliveries WHERE id=?', (did2,)).fetchone())
        for _ in range(3):
            if row2()['done_at']:
                break
            bus.delivery_try(self.c, row2())
        self.assertIsNotNone(row2()['done_at'])
        lines = self.router_lines()
        self.assertEqual(len(lines), 2, lines)
        self.assertIn(f'agent-bus deliver {did2} (polar) for session {A}', lines[1])
        self.assertIsNone(parked())
        self.assertEqual((self.started(calls), self.cards), ([], []))


class SessionStateTest(BusBase):
    def test_session_cli_has_state(self):
        d = json.loads(self.cli('session', A))
        self.assertEqual(d['state'], 'live')
        with self.c:
            self.c.execute("UPDATE sessions SET ended_at='2026-01-01T00:00:00Z' WHERE session_id=?", (A,))
        self.assertEqual(json.loads(self.cli('session', A))['state'], 'closed')
        self.assertEqual(json.loads(self.cli('session', 'zzzzzzzz-nope'))  , {})


class DeadSweepTest(BusBase):
    OLD = '2026-01-01T00:00:00Z'

    def setUp(self):
        super().setUp()
        names = ('dead_server_names', 'dead_server_ps', 'dead_laptop_panes', 'dead_laptop_agents', 'dead_ps')
        saved = {n: getattr(bus, n) for n in names}
        self.addCleanup(lambda: [setattr(bus, n, v) for n, v in saved.items()])
        self.tmux, self.sps, self.panes, self.agents, self.ps = {'other'}, 'proc a\nproc b', {'w1:p9'}, set(), 'zsh\nvim'
        bus.dead_server_names = lambda: self.tmux
        bus.dead_server_ps = lambda: self.sps
        bus.dead_laptop_panes = lambda: self.panes
        bus.dead_laptop_agents = lambda: self.agents
        bus.dead_ps = lambda: self.ps
        self.role = os.environ.get('AGENT_BUS_ROLE')
        self.addCleanup(lambda: os.environ.pop('AGENT_BUS_ROLE', None) if self.role is None
                        else os.environ.__setitem__('AGENT_BUS_ROLE', self.role))

    def row(self, sid=A, host='local', pane=None, tmux=None, seen=None, **kw):
        with self.c:
            self.c.execute("UPDATE sessions SET host=?, pane=?, tmux=?, last_seen=?, ended_at=?, parked_at=? "
                           "WHERE session_id=?", (host, pane, tmux, seen or self.OLD, kw.get('ended'), kw.get('parked'), sid))

    def ended(self, sid=A):
        return self.c.execute("SELECT ended_at FROM sessions WHERE session_id=?", (sid,)).fetchone()[0]

    def set_role(self, role):
        os.environ['AGENT_BUS_ROLE'] = role

    # a: successor
    def succ(self, started):
        with self.c:
            self.c.execute("UPDATE sessions SET handoff_from=?, started_at=? WHERE session_id=?", (A, started, B))

    def test_a_successor_older_than_10_min_closes_any_role(self):
        for role in ('local', 'server', 'client'):
            self.set_role(role)
            self.row(A, host='server', tmux='x')
            self.succ(self.OLD)
            self.assertEqual([x[0] for x in bus.dead_sweep(self.c)], [A], role)
            self.assertTrue(self.ended())
            self.assertEqual(len(self.c.execute("SELECT 1 FROM events WHERE type='dead-closed' AND session_id=?", (A,)).fetchall()), 1)
            with self.c:
                self.c.execute("DELETE FROM events"); self.c.execute("UPDATE sessions SET ended_at=NULL")

    def test_a_fresh_last_seen_keeps_a_row_with_an_old_successor(self):
        self.row(A, seen=bus.now())
        self.succ(self.OLD)
        self.assertEqual(bus.dead_sweep(self.c), [])
        self.assertIsNone(self.ended())

    def test_a_bad_time_keeps_the_row(self):
        self.row(A, seen=bus.now())
        self.succ('garbage')
        self.assertEqual(bus.dead_sweep(self.c), [])
        self.succ(self.OLD)
        with self.c:
            self.c.execute("UPDATE sessions SET last_seen='garbage' WHERE session_id=?", (A,))
        self.assertEqual(bus.dead_sweep(self.c), [])

    def test_b_tmux_name_with_the_id8_keeps_it(self):
        self.set_role('server')
        self.row(A, host='server', tmux='task-gone')
        self.tmux = {'task-w' + A[:8]}
        self.assertEqual(bus.dead_sweep(self.c), [])

    def test_a_young_successor_keeps_it(self):
        self.row(A, seen=bus.now())
        self.succ(bus.now())
        self.assertEqual(bus.dead_sweep(self.c), [])
        self.assertIsNone(self.ended())

    # b: server
    def test_b_server_gone_tmux_closes(self):
        self.set_role('server')
        self.row(A, host='server', tmux='task-wa')
        self.assertEqual([x[0] for x in bus.dead_sweep(self.c)], [A])
        self.assertTrue(self.ended())

    def test_b_server_keep_cases(self):
        self.set_role('server')
        cases = [
            ('tmux present', dict(tmux='task-wa'), lambda: setattr(self, 'tmux', {'task-wa'})),
            ('process has id', dict(tmux='task-wa'), lambda: setattr(self, 'sps', 'claude --resume ' + A)),
            ('recent', dict(tmux='task-wa', seen=bus.now()), lambda: None),
            ('no tmux, recent', dict(tmux=None, seen=bus.now()), lambda: None),
            ('empty tmux, recent', dict(tmux='', seen=bus.now()), lambda: None),
            ('tmux call failed', dict(tmux='task-wa'), lambda: setattr(self, 'tmux', None)),
            ('ps failed', dict(tmux='task-wa'), lambda: setattr(self, 'sps', None)),
            ('parked', dict(tmux='task-wa', parked='2026-01-01T00:00:00Z'), lambda: None),
            ('other host', dict(host='local', pane='w1:p1', tmux='task-wa'), lambda: None),
        ]
        for name, kw, prep in cases:
            self.tmux, self.sps = {'other'}, 'proc'
            kw.setdefault('host', 'server')
            self.row(A, **kw)
            prep()
            self.assertEqual(bus.dead_sweep(self.c), [], name)
            self.assertIsNone(self.ended(), name)

    # c: laptop
    def test_c_laptop_gone_pane_closes(self):
        self.set_role('client')
        self.row(A, pane='w1:p1')
        self.assertEqual([x[0] for x in bus.dead_sweep(self.c)], [A])
        self.assertTrue(self.ended())

    # d: no pane and no tmux, silent for a day
    def test_d_no_place_silent_for_a_day_closes_on_both_roles(self):
        for role, host in (('client', 'local'), ('server', 'server')):
            self.set_role(role)
            self.panes, self.agents, self.ps, self.sps, self.tmux = {'w1:p9'}, {B}, 'zsh', 'proc', {'other'}
            self.row(A, host=host, pane='', tmux=None)
            got = bus.dead_sweep(self.c)
            self.assertEqual([x[0] for x in got], [A], role)
            self.assertIn('silent for a day', got[0][2])
            self.assertTrue(self.ended())
            with self.c:
                self.c.execute("UPDATE sessions SET ended_at=NULL")

    def test_d_keep_cases(self):
        self.set_role('client')
        cases = [
            ('recent', dict(seen=bus.now()), lambda: None),
            ('twelve hours', dict(seen=(__import__('datetime').datetime.now(__import__('datetime').timezone.utc) - __import__('datetime').timedelta(hours=12)).strftime('%Y-%m-%dT%H:%M:%SZ')), lambda: None),
            ('process has id', dict(), lambda: setattr(self, 'ps', 'claude --resume ' + A)),
            ('agent has id', dict(), lambda: setattr(self, 'agents', {A})),
            ('ps failed', dict(), lambda: setattr(self, 'ps', None)),
            ('agent call failed', dict(), lambda: setattr(self, 'agents', None)),
            ('parked', dict(parked='2026-01-01T00:00:00Z'), lambda: None),
            ('ended', dict(ended='2026-01-01T00:00:00Z'), lambda: None),
            ('other host', dict(host='server'), lambda: None),
            ('has a pane that lives', dict(pane='w1:p1'), lambda: setattr(self, 'panes', {'w1:p1'})),
        ]
        for name, kw, prep in cases:
            self.panes, self.agents, self.ps = {'w1:p9'}, {B}, 'zsh'
            self.row(A, **kw)
            prep()
            self.assertEqual(bus.dead_sweep(self.c), [], name)

    def test_d_row_with_an_open_wait_or_a_pending_delivery_is_left_to_it(self):
        self.set_role('client')
        self.row(A, pane='', tmux=None)
        with self.c:
            self.c.execute("INSERT INTO waits(session_id, kind, key, created_at) VALUES(?,?,?,?)", (A, 'time', 'x', self.OLD))
        self.assertEqual(bus.dead_sweep(self.c), [])
        with self.c:
            self.c.execute("UPDATE waits SET cancelled_at=?", (self.OLD,))
            self.c.execute("INSERT INTO deliveries(session_id, text, created_at) VALUES(?,?,?)", (A, 't', self.OLD))
        self.assertEqual(bus.dead_sweep(self.c), [])
        with self.c:
            self.c.execute("UPDATE deliveries SET done_at=?", (self.OLD,))
        self.assertEqual([x[0] for x in bus.dead_sweep(self.c)], [A])

    def test_d_the_canary_stand_in_is_not_listed(self):
        """harness-canary registers the stand-in with the server host and tmux «canary»: rule d needs no tmux, rule b
        keeps a row whose tmux lives. No id is written in the code."""
        canary = 'ca4a2e00-0000-4000-8000-0000000000c1'
        with self.c:
            self.c.execute("INSERT INTO sessions (session_id, host, tmux, cwd, started_at, last_seen) VALUES (?,?,?,?,?,?)",
                           (canary, 'server', 'canary', '/x', self.OLD, self.OLD))
        self.row(A, host='nowhere')  # keep A out
        self.set_role('server')
        self.tmux = {'canary'}
        self.assertEqual(bus.dead_sweep(self.c), [])
        self.assertIsNone(self.c.execute("SELECT ended_at FROM sessions WHERE session_id=?", (canary,)).fetchone()[0])

    def test_d_plain_terminal_session_idle_for_a_day_is_closed_and_reopens_at_its_next_hook(self):
        """`claude` by hand in a plain terminal: no pane, no tmux, no id in the command line. Rule d closes its row
        after a day. Its next hook reopens it (touch: ended_at=NULL), keeping its id and cwd."""
        self.set_role('client')
        self.panes, self.agents, self.ps = {'w1:p9'}, {B}, 'claude'  # the command line has no session id
        self.row(A, pane='', tmux=None)
        self.assertEqual([x[0] for x in bus.dead_sweep(self.c)], [A])
        self.assertTrue(self.ended())
        with self.c:
            bus.touch(self.c, A)
        self.assertIsNone(self.ended())
        self.assertEqual(bus.dead_sweep(self.c), [])  # live and fresh again

    def test_c_laptop_keep_cases(self):
        self.set_role('client')
        cases = [
            ('pane present', dict(pane='w1:p1'), lambda: setattr(self, 'panes', {'w1:p1'})),
            ('agent has id', dict(pane='w1:p1'), lambda: setattr(self, 'agents', {A})),
            ('process has id', dict(pane='w1:p1'), lambda: setattr(self, 'ps', 'claude --resume ' + A)),
            ('recent', dict(pane='w1:p1', seen=bus.now()), lambda: None),
            ('no pane, recent', dict(pane=None, seen=bus.now()), lambda: None),
            ('no panes listed', dict(pane='w1:p1'), lambda: setattr(self, 'panes', None)),
            ('agent call failed', dict(pane='w1:p1'), lambda: setattr(self, 'agents', None)),
            ('ps failed', dict(pane='w1:p1'), lambda: setattr(self, 'ps', None)),
            ('parked', dict(pane='w1:p1', parked='2026-01-01T00:00:00Z'), lambda: None),
            ('other host', dict(host='server', pane='w1:p1'), lambda: None),
        ]
        for name, kw, prep in cases:
            self.panes, self.agents, self.ps = {'w1:p9'}, set(), 'zsh'
            self.row(A, **kw)
            prep()
            self.assertEqual(bus.dead_sweep(self.c), [], name)
            self.assertIsNone(self.ended(), name)

    def test_cap_of_five(self):
        self.set_role('client')
        with self.c:
            for i in range(7):
                sid = f'{i:08d}-0000-0000-0000-' + '0' * 12
                bus.touch(self.c, sid)
                self.c.execute("UPDATE sessions SET host='local', pane='w1:p1', last_seen=? WHERE session_id=?", (self.OLD, sid))
            self.c.execute("UPDATE sessions SET last_seen=? WHERE session_id IN (?,?)", (bus.now(), A, B))
        self.assertEqual(len(bus.dead_sweep(self.c)), 5)

    def test_dry_run_changes_nothing(self):
        self.set_role('client')
        self.row(A, pane='w1:p1')
        self.assertEqual([x[0] for x in bus.dead_sweep(self.c, dry=True)], [A])
        self.assertIsNone(self.ended())
        self.assertEqual(self.c.execute("SELECT 1 FROM events WHERE type='dead-closed'").fetchall(), [])

    def test_cli_dead_sweep_dry_run_prints_json(self):
        with self.c:
            self.c.execute("UPDATE sessions SET handoff_from=?, started_at=? WHERE session_id=?", (A, self.OLD, B))
            self.c.execute("UPDATE sessions SET last_seen=? WHERE session_id=?", (self.OLD, A))
        out = [json.loads(l) for l in self.cli('dead-sweep', '--dry-run').splitlines()]
        self.assertEqual([o['session_id'] for o in out], [A])
        self.assertIsNone(self.ended())
        self.cli('dead-sweep')
        self.assertTrue(self.ended())


class ParkedEmptySweepTest(BusBase):
    """2026-11-26 bus review: a failed resume and a cancelled wait stayed «parked» with no open
    wait. Nothing could wake them; the sweep gives them the `unpark` write."""
    OLD = '2026-01-01T00:00:00Z'

    def row(self, sid=A, parked=OLD, ended=OLD):
        with self.c:
            self.c.execute("UPDATE sessions SET parked_at=?, ended_at=? WHERE session_id=?", (parked, ended, sid))

    def wait(self, sid=A, created=OLD, met=None, woken=None, cancelled=None, key='b836309e6ed5'):
        with self.c:
            self.c.execute("INSERT INTO waits(session_id, kind, key, about, created_at, met_at, woken_at, cancelled_at) "
                           "VALUES(?,?,?,?,?,?,?,?)", (sid, 'polar', key, 'x', created, met, woken, cancelled))

    def parked(self, sid=A):
        return self.c.execute("SELECT parked_at FROM sessions WHERE session_id=?", (sid,)).fetchone()[0]

    def events(self, sid=A):
        return self.c.execute("SELECT data FROM events WHERE type='unpark-empty' AND session_id=?", (sid,)).fetchall()

    def test_a_closed_row_with_only_woken_or_cancelled_waits_is_unparked_once(self):
        self.row(A)
        self.wait(A, met=self.OLD, woken=self.OLD, cancelled=self.OLD)  # met, woken, the resume failed
        self.wait(A, key="alex", cancelled=self.OLD)  # a cancelled person wait
        self.assertEqual(bus.parked_empty_sweep(self.c), [A])
        self.assertIsNone(self.parked())
        self.assertEqual(json.loads(self.events()[0][0]), {'parked_at': self.OLD})
        self.assertEqual(bus.parked_empty_sweep(self.c), [])
        self.assertEqual(len(self.events()), 1)

    def test_a_closed_parked_row_with_no_wait_at_all_is_unparked(self):
        self.row(A)
        self.assertEqual(bus.parked_empty_sweep(self.c), [A])
        self.assertIsNone(self.parked())

    def test_keep_cases(self):
        now = bus.now()
        cases = [
            ('open wait', dict(), dict(wait=dict())),
            ('met, not woken (wake runs)', dict(), dict(wait=dict(met=self.OLD))),
            ('live: not ended', dict(ended=None), dict()),
            ('parked just now', dict(parked=now), dict()),
            ('ended just now', dict(ended=now), dict()),
            ('a wait cancelled just now', dict(), dict(wait=dict(cancelled=now))),
            ('a wait woken just now', dict(), dict(wait=dict(met=self.OLD, woken=now))),
            ('bad park time', dict(parked='garbage'), dict()),
        ]
        for name, r, extra in cases:
            with self.subTest(name):
                with self.c:
                    self.c.execute("DELETE FROM waits")
                self.row(A, **r)
                if 'wait' in extra:
                    self.wait(A, **extra['wait'])
                self.assertEqual(bus.parked_empty_sweep(self.c), [], name)
                self.assertEqual(self.parked(), r.get('parked', self.OLD), name)
                self.assertEqual(self.events(), [], name)

    def test_an_unfinished_fresh_start_keeps_the_row(self):
        self.row(A)
        with self.c:
            bus.event(self.c, A, 'fresh-pending', {'new': B, 'waits': [], 'parked_s': 9, 'moved': False})
        self.assertIsNotNone(bus.fresh_pending(self.c, A))
        self.assertEqual(bus.parked_empty_sweep(self.c), [])
        self.assertEqual(self.parked(), self.OLD)

    def test_a_wait_that_comes_in_after_the_read_keeps_the_row(self):
        self.row(A)
        real = bus.fresh_pending

        def race(c, sid):  # runs between the read and the write
            self.wait(sid, met=bus.now())
            return real(c, sid)
        with mock.patch.object(bus, 'fresh_pending', race):
            self.assertEqual(bus.parked_empty_sweep(self.c), [])
        self.assertEqual(self.parked(), self.OLD)
        self.assertEqual(self.events(), [])

    def test_dry_run_changes_nothing_and_a_run_has_a_cap(self):
        ids = [f'{i:08x}-0000-0000-0000-000000000000' for i in range(bus.DEAD_MAX_PER_RUN + 2)]
        for sid in ids:
            with self.c:
                bus.touch(self.c, sid)
            self.row(sid)
        self.assertEqual(sorted(bus.parked_empty_sweep(self.c, dry=True)), sorted(ids))
        self.assertTrue(all(self.parked(sid) for sid in ids))
        self.assertEqual(len(bus.parked_empty_sweep(self.c)), bus.DEAD_MAX_PER_RUN)
        self.assertEqual(len(bus.parked_empty_sweep(self.c)), 2)

    def test_a_later_message_still_resumes_the_unparked_row(self):
        self.row(A)
        self.wait(A, cancelled=self.OLD)
        bus.parked_empty_sweep(self.c)
        self.assertIsNone(self.parked())
        n = bus.meet(self.c, 'task', 'deliver-9', 'hello', A, add=True, resume=True, delivery=9)
        self.assertEqual(n, 1)
        self.assertIsNotNone(self.parked())
        w = self.c.execute("SELECT met_at, woken_at, cancelled_at FROM waits WHERE session_id=? AND key='deliver-9'",
                           (A,)).fetchone()
        self.assertTrue(w[0])
        self.assertIsNone(w[1])
        self.assertIsNone(w[2])

    def test_a_resume_after_the_sweep_gets_the_old_park_time_so_a_long_park_starts_fresh(self):
        self.row(A)
        self.wait(A, cancelled=self.OLD)
        bus.parked_empty_sweep(self.c)
        bus.meet(self.c, 'task', 'deliver-9', 'hello', A, add=True, resume=True, delivery=9)
        self.assertEqual(self.parked(), self.OLD)  # not now(): parked_seconds stays above FRESH_AFTER_S
        s = self.c.execute("SELECT * FROM sessions WHERE session_id=?", (A,)).fetchone()
        self.assertGreater(bus.parked_seconds(s), bus.FRESH_AFTER_S)

    def test_a_session_that_ran_after_the_sweep_gets_a_new_park_time(self):
        self.row(A)
        bus.parked_empty_sweep(self.c)
        later = '2099-01-01T00:00:00Z'  # it ran again and ended after the sweep event
        with self.c:
            self.c.execute("UPDATE sessions SET ended_at=? WHERE session_id=?", (later, A))
        bus.meet(self.c, 'task', 'deliver-9', 'hello', A, add=True, resume=True, delivery=9)
        self.assertNotEqual(self.parked(), self.OLD)
        self.assertIsNotNone(self.parked())

    def test_a_row_that_holds_an_initiative_stays_parked_and_gets_its_text(self):
        self.row(A)
        self.cli("initiative", "set", "demand", "--title", "Demand")
        self.cli("initiative", "join", "demand", '--session', A)
        self.row(A)  # join may touch the row; park it again as closed
        self.assertEqual(bus.parked_empty_sweep(self.c), [])
        self.assertEqual(self.parked(), self.OLD)
        # the row ended long ago, so its wake is a fresh start: no Polar trust card in this test
        with mock.patch.object(bus, 'polar_trust_card', lambda *a, **k: None):
            code, out = bus.initiative_deliver(self.c, "demand", "hello")
        self.assertEqual((code, out['route'], out['session']), (0, 'parked', A))
        self.cli("initiative", "join", "demand", '--session', B)  # a released claim does not keep the row
        self.row(B)
        self.c.execute("UPDATE claims SET released_at=? WHERE kind='initiative' AND session_id=?", (self.OLD, B))
        self.c.commit()
        self.assertEqual(bus.parked_empty_sweep(self.c), [B])

    def test_pull_runs_it_on_the_owner_of_the_bus_only(self):
        for role, want in (('local', True), ('server', True), ('client', False)):
            with self.subTest(role):
                self.row(A)
                seen = []
                with mock.patch.dict(os.environ, {'AGENT_BUS_ROLE': role}), \
                        mock.patch.object(bus, 'dead_sweep', lambda c: seen.append('dead') or []), \
                        mock.patch.object(bus, 'parked_empty_sweep', lambda c: seen.append('empty') or []):
                    try:
                        bus.pull(self.c)
                    except Exception:
                        pass  # a client or server pull reaches for other machines; only the sweeps count here
                if role != 'local':
                    self.assertIn('dead', seen, role)  # pull got as far as the sweeps
                self.assertEqual('empty' in seen, want, role)
        with mock.patch.dict(os.environ, {'AGENT_BUS_ROLE': 'local'}):
            self.row(A)
            bus.pull(self.c)  # the real sweep in a real pull
        self.assertIsNone(self.parked())

    def test_cli_dry_run_then_run(self):
        self.row(A)
        self.assertEqual(self.cli('unpark-sweep', '--dry-run').split(), [A])
        self.assertEqual(self.parked(), self.OLD)
        self.assertEqual(self.cli('unpark-sweep').split(), [A])
        self.assertIsNone(self.parked())
        self.assertEqual(json.loads(self.cli('session', A))['state'], 'closed')


class DeadHelperFailureTest(BusBase):
    """The real helpers: a failed or empty answer is None, so the sweep closes nothing."""
    def patch(self, **kw):
        for k, v in kw.items():
            m = mock.patch.object(bus, k, v)
            m.start()
            self.addCleanup(m.stop)

    def test_server_helpers(self):
        for res in ((1, ''), (1, 'task-wa\n'), (0, '')):
            self.patch(ssh=lambda cmd, timeout=40, r=res: r)
            self.assertIsNone(bus.dead_server_names(), res)
            self.assertIsNone(bus.dead_server_ps(), res)
        self.patch(ssh=lambda cmd, timeout=40: (0, 'task-wa\n'))
        self.assertEqual(bus.dead_server_names(), {'task-wa'})

    def test_laptop_helpers(self):
        for res in ({}, {'panes': []}, {'panes': 'x'}):
            self.patch(herdr_json=lambda *a, r=res: r)
            self.assertIsNone(bus.dead_laptop_panes(), res)
        for res in ({}, {'agents': []}, {'agents': [{'agent_session': {}}]}):
            self.patch(herdr_json=lambda *a, r=res: r)
            self.assertIsNone(bus.dead_laptop_agents(), res)
        self.patch(herdr_json=lambda *a: {'agents': [{'agent_session': {'value': A}}], 'panes': [{'pane_id': 'p'}]})
        self.assertEqual(bus.dead_laptop_agents(), {A})
        self.assertEqual(bus.dead_laptop_panes(), {'p'})

    def test_ps_failure(self):
        self.patch(**{'subprocess': mock.Mock(run=mock.Mock(side_effect=OSError('x')), PIPE=-1)})
        self.assertIsNone(bus.dead_ps())

    def test_sweep_closes_nothing_on_real_helper_failure(self):
        old = '2026-01-01T00:00:00Z'
        with self.c:
            self.c.execute("UPDATE sessions SET host='local', pane='w1:p1', last_seen=? WHERE session_id=?", (old, A))
            self.c.execute("UPDATE sessions SET host='server', tmux='task-wb', last_seen=? WHERE session_id=?", (old, B))
        for role, helpers in (('client', dict(herdr_json=lambda *a: {'panes': [{'pane_id': 'w9:p9'}]})),
                              ('client', dict(herdr_json=lambda *a: {'panes': [{'pane_id': 'w9:p9'}], 'agents': []})),
                              ('server', dict(ssh=lambda cmd, timeout=40: (1, '')))):
            os.environ['AGENT_BUS_ROLE'] = role
            self.addCleanup(os.environ.pop, 'AGENT_BUS_ROLE', None)
            self.patch(dead_ps=lambda: 'zsh', **helpers)
            self.assertEqual(bus.dead_sweep(self.c), [], role)




class MachineLabelTest(unittest.TestCase):
    def label(self, env, home=None, platform='darwin', node='agent-box'):
        env = {'AGENT_BUS_ROLE': 'client', **env}
        with mock.patch.dict(os.environ, env), mock.patch.object(sys, 'platform', platform), \
                mock.patch.object(bus.os, 'uname', lambda: types.SimpleNamespace(nodename=node)), \
                mock.patch.object(bus.os.path, 'expanduser', lambda p: p.replace('~', home or '/nonexistent')):
            if 'AGENT_BUS_HOST' not in env:
                os.environ.pop('AGENT_BUS_HOST', None)
            return bus.machine_label()

    def test_env_wins_and_bad_values_mean_none(self):
        self.assertEqual(self.label({'AGENT_BUS_HOST': 'agent-box'}), 'agent-box')
        for v in ('', 'local', 'server', 'two words', '-x', 'a/b', 'x' * 64):
            self.assertIsNone(self.label({'AGENT_BUS_HOST': v}), v)
        self.assertIsNone(self.label({'AGENT_BUS_HOST': 'agent-box', 'AGENT_BUS_ROLE': 'server'}))
        self.assertIsNone(self.label({'AGENT_BUS_HOST': 'agent-box', 'AGENT_BUS_ROLE': 'local'}))

    def test_host_file_then_hostname_of_a_linux_client(self):
        with tempfile.TemporaryDirectory() as home:
            os.makedirs(os.path.join(home, '.config/agent-bus'))
            with open(os.path.join(home, '.config/agent-bus/host'), 'w') as fh:
                fh.write('runner-1\n')
            self.assertEqual(self.label({}, home=home, platform='linux'), 'runner-1')
            with open(os.path.join(home, '.config/agent-bus/host'), 'w') as fh:
                fh.write('local\n')  # said on purpose: the laptop, no hostname
            self.assertIsNone(self.label({}, home=home, platform='linux'))
        self.assertEqual(self.label({}, platform='linux', node='agent-box.local'), 'agent-box')
        self.assertIsNone(self.label({}, platform='darwin'))  # the laptop has no host file

    def test_this_host_on_an_agent_machine(self):
        with mock.patch.dict(os.environ, {'AGENT_BUS_ROLE': 'client', 'AGENT_BUS_HOST': 'agent-box'}):
            self.assertEqual(bus.this_host(), 'agent-box')
            self.assertFalse(bus.runs_here('local'))
            self.assertFalse(bus.can_wake('local'))
            self.assertFalse(bus.can_type('local'))  # a laptop session: the laptop types it
        self.assertTrue(bus.bus_machine(None) and bus.bus_machine('local') and bus.bus_machine('server'))
        self.assertFalse(bus.bus_machine('agent-box'))


class AgentMachineTest(BusBase):
    """Root fix: a session of the VM agent-box has host 'agent-box'. Neither the laptop nor
    server can type into it or resume it, also when a transcript of the same id is there. Its messages go to the
    router inbox at once (no queue, no 30-min alarm card) and its waits close."""
    repo, fake_herdr, park, msg = ParkTest.repo, ParkTest.fake_herdr, ParkTest.park, ParkTest.msg
    VM, LABEL = '/home/me.guest', 'agent-box'

    def setUp(self):
        super().setUp()
        self.with_transcripts()  # a transcript is here: only the host can stop the resume
        self.cards, self.remote, self.typed = [], [], []
        for name, f in (('polar_trust_card', lambda *a, **k: self.cards.append(('trust', a)) or True),
                        ('polar_question_card', lambda *a, **k: self.cards.append(('question', a)) or True),
                        ('wake_remote', lambda c, sid, *a, **k: self.remote.append(sid) or (True, 'tmux')),
                        ('deliver_pane', lambda place, text, stash=False: self.typed.append(place) or 0),
                        ('deliver_tmux', lambda place, text, stash=False: self.typed.append(place) or 0)):
            p = mock.patch.object(bus, name, f)
            p.start()
            self.addCleanup(p.stop)
        saved = (bus.herdr, bus.schedule_tab_close, bus.time)
        self.addCleanup(lambda: [setattr(bus, k, v) for k, v in zip(('herdr', 'schedule_tab_close', 'time'), saved)])
        self.inbox = os.path.join(self.tmp.name, 'inbox.md')
        p = mock.patch.dict(os.environ, {'AGENT_BUS_INBOX': self.inbox})
        p.start()
        self.addCleanup(p.stop)

    def router_lines(self):
        """Inbox lines written here, plus router notes queued for the router's machine (on server in these tests:
        the router host is the laptop)."""
        out = []
        if os.path.exists(self.inbox):
            with open(self.inbox) as fh:
                out = [l for l in fh.read().splitlines() if l.strip()]
        return out + [r[0] for r in self.c.execute("SELECT text FROM deliveries WHERE source='router-note' ORDER BY id")]

    def on_vm(self, sid=A, **cols):
        cols = {'host': self.LABEL, 'cwd': self.VM, 'pane': 'w4:p1', **cols}
        with self.c:
            self.c.execute("UPDATE sessions SET %s WHERE session_id=?" % ", ".join(f"{k}=?" for k in cols),
                           (*cols.values(), sid))

    def started(self, calls):
        return [c for c in calls if c[:2] in (('tab', 'create'), ('pane', 'run'))]

    def open_waits(self):
        return self.c.execute("SELECT count(*) FROM waits WHERE session_id=? AND cancelled_at IS NULL", (A,)).fetchone()[0]

    def check_wake(self, role):
        calls = self.park(['person:Alex', 'time:+3h'])  # parked before the fix, as a laptop row
        self.on_vm()
        bus.match_slack(self.c, [self.msg(text='approved')])
        with mock.patch.object(bus, 'bus_role', lambda: role):
            res = bus.wake(self.c, 2)
        self.assertEqual(len(res), 1, res)
        self.assertTrue(res[0].startswith('failed: '), res)
        self.assertIn(f'runs on agent machine {self.LABEL}', res[0])
        self.assertEqual((self.started(calls), self.remote, self.typed, self.cards), ([], [], [], []))
        self.assertEqual(self.open_waits(), 0)
        ev = self.c.execute("SELECT data FROM events WHERE session_id=? AND type='wake-agent-machine'", (A,)).fetchall()
        self.assertEqual([json.loads(r['data']) for r in ev], [{'cwd': self.VM, 'cancelled': 2, 'host': self.LABEL}])
        # no wait is left to wake it: the row is not «parked» any more
        self.assertIsNone(self.c.execute("SELECT parked_at FROM sessions WHERE session_id=?", (A,)).fetchone()[0])
        lines = self.router_lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn('met wait person:alex is cancelled', lines[0])
        self.assertIn('approved', lines[0])
        with mock.patch.object(bus, 'bus_role', lambda: role):
            self.assertEqual(bus.wake(self.c, 2), [])

    def test_laptop_wake_opens_no_tab(self):
        self.check_wake('local')

    def test_server_wake_opens_no_tmux(self):
        self.check_wake('server')

    def test_a_message_for_a_live_vm_session_goes_to_the_router_at_once(self):
        self.on_vm()
        with self.c:
            self.c.execute("INSERT INTO waits(session_id, kind, key, created_at) VALUES(?, 'polar', 'abc123', ?)",
                           (A, bus.now()))
        did, _ = bus.delivery_add(self.c, A, 'Polar (decision): the owner chose «go»', ref='polar:abc123',
                                  wait='polar:abc123', source='polar')
        ok, out = bus.delivery_try(self.c, dict(self.c.execute('SELECT * FROM deliveries WHERE id=?', (did,)).fetchone()))
        self.assertTrue(ok, out)
        self.assertIn(f'runs on agent machine {self.LABEL}', out)
        self.assertEqual(self.typed, [])
        self.assertIsNotNone(self.c.execute('SELECT done_at FROM deliveries WHERE id=?', (did,)).fetchone()[0])
        lines = self.router_lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(f'agent-bus deliver {did} (polar) for session {A}', lines[0])
        self.assertIn('the owner chose «go»', lines[0])
        self.assertEqual(self.open_waits(), 0)
        with mock.patch.object(bus, 'polar_wake_card', lambda *a, **k: self.cards.append(a) or True):
            self.assertEqual(bus.delivery_alarm(self.c, now_s=__import__('time').time() + 7200), [])
        self.assertEqual(self.cards, [])  # nothing stays open: no «message not delivered» card

    def test_a_slack_message_its_parked_wait_took_reaches_the_router_once(self):
        self.park(['person:Alex'])
        self.on_vm()
        m = self.msg(text='please merge it')
        bus.match_slack(self.c, [m])
        did, _ = bus.delivery_add(self.c, A, 'Alex: please merge it', ref=f"slack:{m['channel']}:{m['ts']}",
                                  source='slack')
        ok, out = bus.delivery_try(self.c, dict(self.c.execute('SELECT * FROM deliveries WHERE id=?', (did,)).fetchone()))
        self.assertTrue(ok, out)
        self.assertNotIn('its resume will have it', out)  # no resume will come
        self.assertEqual(self.open_waits(), 0)
        self.assertEqual(bus.wake(self.c, 2), [])
        lines = self.router_lines()
        self.assertEqual(len(lines), 1, lines)  # the delivery's own line, not a second one for the wait
        self.assertIn('please merge it', lines[0])

    def test_an_if_live_message_is_not_delivered(self):
        self.on_vm()
        did, _ = bus.delivery_add(self.c, A, 'FYI', source='cli', live_only=True)
        ok, out = bus.delivery_try(self.c, dict(self.c.execute('SELECT * FROM deliveries WHERE id=?', (did,)).fetchone()))
        self.assertTrue(ok, out)
        self.assertIn('not delivered', out)
        self.assertEqual((self.router_lines(), self.typed), ([], []))

    def test_server_pull_takes_a_vm_row_that_missed_its_first_try(self):
        self.on_vm()
        did, _ = bus.delivery_add(self.c, A, 'late text', source='cli')
        with mock.patch.object(bus, 'bus_role', lambda: 'server'), mock.patch.object(bus, 'dead_sweep', lambda c: None), \
                mock.patch.object(bus, 'laptop_away', lambda c: False):
            out = bus.pull(self.c)
        self.assertEqual(len(out), 1, out)
        self.assertIsNotNone(self.c.execute('SELECT done_at FROM deliveries WHERE id=?', (did,)).fetchone()[0])
        self.assertIn('late text', self.router_lines()[0])

    def test_park_and_handoff_refuse(self):
        self.repo()
        self.on_vm()
        code, msg = bus.park(self.c, A, ['person:Alex'], 'x', 'n', allow_dirty=True, polar_fn=lambda sid: [])
        self.assertEqual(code, 3)
        self.assertIn(f'runs on agent machine {self.LABEL}', msg)
        self.assertIsNone(self.c.execute('SELECT parked_at FROM sessions WHERE session_id=?', (A,)).fetchone()[0])
        code, msg = bus.handoff(self.c, A, 'x', 'note', allow_dirty=True, spawn=False)
        self.assertEqual(code, 3)
        self.assertIn('agent machine', msg)
        self.assertIsNone(self.c.execute('SELECT ended_at FROM sessions WHERE session_id=?', (A,)).fetchone()[0])

    def test_on_the_vm_park_wake_and_pull_refuse_for_an_old_laptop_row(self):
        self.repo()  # host 'local': registered before the fix
        beats = []
        with mock.patch.dict(os.environ, {'AGENT_BUS_ROLE': 'client', 'AGENT_BUS_HOST': self.LABEL}), \
                mock.patch.object(bus, 'laptop_heartbeat', beats.append):
            code, msg = bus.park(self.c, A, ['person:Alex'], 'x', 'n', allow_dirty=True, polar_fn=lambda sid: [])
            self.assertEqual(code, 3, msg)
            self.assertIn(f'runs on agent machine {self.LABEL}', msg)
            self.assertIn('agent machine', bus.pull(self.c)[0])
            self.assertIn('agent machine', bus.wake(self.c, 2)[0])
        self.assertEqual(beats, [])  # no laptop heartbeat from the VM


class TimeWaitFollowupTest(BusBase):
    """A time wait ends when another wait wakes the session: the wake text and the park give the follow-up command."""
    repo = ParkTest.repo
    fake_herdr = ParkTest.fake_herdr

    def setUp(self):
        super().setUp()
        self.with_transcripts()
        self.real_long_wait_card = bus.long_wait_card
        p = mock.patch.object(bus, 'long_wait_card', lambda *a, **k: None)  # no Polar card from a test
        p.start()
        self.addCleanup(p.stop)

    def park(self, specs, about='tariff for Acme: «revisar» it\'s due'):
        self.repo()
        self.fake_herdr()
        code, msg = bus.park(self.c, A, specs, about, 'next: apply tariff')
        self.assertEqual(code, 0, msg)
        return msg

    def final(self, rows, fresh=False):
        """The text as a wake types it: the body, then the follow-up commands in the room left."""
        return bus.with_date_tail(self.c, A, bus.wake_text(self.c, rows, fresh)[0], bus.WAKE_PROMPT_CAP)

    def wake_for(self, kind):
        with self.c:
            self.c.execute('UPDATE waits SET met_at=? WHERE session_id=? AND kind=?', (bus.now(), A, kind))
        rows = self.c.execute('SELECT * FROM waits WHERE session_id=? AND kind=?', (A, kind)).fetchall()
        return self.final(rows)

    def run_cmd(self, text):
        """Run the first printed follow-up command on the temp bus; returns the stored follow-up row."""
        cmd = text.split('agent-bus followup add', 1)[1].split(' | ')[0]
        args = shlex.split('followup add' + cmd)
        self.assertIn(A, args)  # the full id of the parked session
        out = json.loads(self.cli(*args))
        self.assertNotIn('error', out)
        return self.c.execute('SELECT * FROM followups ORDER BY id DESC').fetchone()

    def time_key(self):
        return self.c.execute("SELECT key FROM waits WHERE session_id=? AND kind='time'", (A,)).fetchone()[0]

    def test_prod_and_future_time_wake_has_a_command_with_the_same_moment(self):
        self.park(['prod:repo#12', 'time:+20d'])
        key = self.time_key()
        text = self.wake_for('prod')
        self.assertIn('Your other waits of that park end now', text)
        self.assertIn('only when the date is its own task', text)
        self.assertFalse(text.endswith('.'), text)
        self.assertIn(f'--session {A}', text)
        self.assertIn(bus.followup_spec(key), text)
        f = self.run_cmd(text)
        self.assertEqual((f['session_id'], f['kind'], f['key']), (A, 'time', key))
        self.assertEqual(f['text'], 'tariff for Acme: «revisar» it\'s due')

    def test_spec_round_trip_keeps_seconds_and_minutes(self):
        for key in ('2026-12-01T15:00:00Z', '2026-12-01T15:07:00Z', '2026-12-01T15:07:42Z', '2026-12-02T05:59:00Z'):
            with mock.patch.object(bus, 'now', lambda: '2026-11-28T12:00:00Z'):
                self.assertEqual(bus.parse_when(bus.followup_spec(key)), ('time', key))

    def test_time_only_park_has_no_line(self):
        msg = self.park(['time:+20d'])
        self.assertNotIn('followup add', msg)
        self.park(['time:+2h', 'time:+20d'])
        with self.c:
            self.c.execute("UPDATE waits SET met_at=? WHERE id=(SELECT min(id) FROM waits)", (bus.now(),))
        rows = self.c.execute("SELECT * FROM waits WHERE met_at IS NOT NULL").fetchall()
        self.assertIn('followup add', self.final(rows))  # the time waits that end still get one
        with self.c:
            self.c.execute("UPDATE waits SET cancelled_at=? WHERE met_at IS NULL", (bus.now(),))
        self.assertNotIn('followup add', self.final(rows))

    def test_a_wake_with_no_unmet_time_wait_has_no_line(self):
        self.park(['prod:repo#12', 'person:Ana'])
        self.assertNotIn('followup add', self.wake_for('prod'))

    def test_a_past_due_time_wait_gets_a_line_too(self):
        self.park(['prod:repo#12', 'time:+2h'])
        with self.c:
            self.c.execute("UPDATE waits SET key=? WHERE kind='time'", (minutes_ago(30),))
        text = self.wake_for('prod')
        self.assertIn('has passed', text)
        self.assertIn("--when +1h", text)
        f = self.run_cmd(text)
        self.assertEqual(f['session_id'], A)

    def test_a_wait_past_the_limit_names_the_limit(self):
        self.park(['prod:repo#12', 'time:+90d'])
        text = self.wake_for('prod')
        self.assertIn('more than 60 days ahead', text)

    def test_a_full_chain_gets_one_sentence_and_no_command(self):
        self.park(['prod:repo#12', 'time:+20d'])
        for n in range(bus.FOLLOWUP_MAX_OPEN):
            bus.followup_add(self.c, A, f'+{n + 1}d', f'check {n}')
        text = self.wake_for('prod')
        self.assertIn('already has 3 open follow-ups', text)
        self.assertNotIn('followup add', text)

    def test_fresh_text_has_the_line(self):
        self.park(['prod:repo#12', 'time:+20d'])
        with self.c:
            self.c.execute("UPDATE waits SET met_at=? WHERE kind='prod'", (bus.now(),))
        rows = self.c.execute("SELECT * FROM waits WHERE kind='prod'").fetchall()
        text = self.final(rows, fresh=True)
        self.assertIn(f'--session {A}', text)

    def test_four_time_waits_show_three_commands(self):
        self.park(['prod:repo#12', 'time:+10d', 'time:+11d', 'time:+12d', 'time:+13d'])
        text = self.wake_for('prod')
        self.assertIn('(1 more not shown', text)
        self.assertEqual(text.count('agent-bus followup add --session'), 3)

    def fake_polar(self, card='abcdef012345'):
        d = os.path.join(self.tmp.name, 'polar-bin')
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, 'polar'), 'w') as fh:
            fh.write(f'#!/bin/sh\ncat >/dev/null\necho \'{{"id": "{card}"}}\'\n')
        os.chmod(os.path.join(d, 'polar'), 0o755)
        p = mock.patch.dict(os.environ, PATH=d + os.pathsep + os.environ['PATH'])
        p.start()
        self.addCleanup(p.stop)

    def test_park_hint_for_a_time_only_park_with_a_real_long_wait_card(self):
        self.fake_polar()
        open(os.path.join(bus.state_dir(), 'ask-owner-waits'), 'w').close()  # the owner's rule is off: the card is back
        with mock.patch.object(bus, 'long_wait_card', self.real_long_wait_card):
            msg = self.park(['time:+20d'])
        self.assertIn('task longwait:abcdef012345', msg.replace(bus.LONGWAIT, 'longwait:'))
        self.assertIn(f'time:{self.time_key()} ends too', msg)  # the card's answer wakes the session too
        self.assertIn('agent-bus followup add --session', msg)

    def test_a_park_for_a_date_asks_the_owner_nothing(self):
        asked = []
        with mock.patch.object(bus, 'long_wait_card', lambda *x: asked.append(x)):
            self.park(['time:+20d'])
        self.assertEqual(asked, [])
        self.assertEqual([r[0] for r in self.c.execute("SELECT kind FROM waits WHERE session_id=?", (A,))], ['time'])
        rule = json.loads(self.c.execute("SELECT data FROM events WHERE type='auto-rule'").fetchone()[0])
        self.assertEqual((rule['rule'], rule['until']), ('date-wait', self.time_key()))

    def test_park_hint_past_the_limit_has_no_command(self):
        msg = self.park(['person:Ana', 'time:+70d'])
        self.assertIn('more than 60 days ahead', msg)
        self.assertNotIn('followup add --session', msg)

    def test_park_hint_with_a_full_chain_has_no_command(self):
        for n in range(bus.FOLLOWUP_MAX_OPEN):
            bus.followup_add(self.c, A, f'+{n + 1}d', f'check {n}')
        msg = self.park(['person:Ana', 'time:+20d'])
        self.assertIn('already has 3 open follow-ups', msg)
        self.assertNotIn('followup add --session', msg)

    def test_a_hint_error_does_not_stop_the_park(self):
        self.repo()
        calls = self.fake_herdr()
        with mock.patch.object(bus, 'long_time_hint', mock.Mock(side_effect=RuntimeError('x'))):
            code, msg = bus.park(self.c, A, ['person:Ana', 'time:+20d'], 'x', 'n')
        self.assertEqual(code, 0, msg)
        self.assertIn(('close', 'w4:t1'), calls)

    def test_park_hint_for_another_kind_and_a_far_time(self):
        msg = self.park(['person:Ana', 'time:+8d'])
        key = self.time_key()
        self.assertIn(f'time:{key} ends too', msg)
        self.assertIn(f"agent-bus followup add --session {A} --when '{bus.followup_spec(key)}'", msg)
        self.assertTrue(self.c.execute('SELECT parked_at FROM sessions WHERE session_id=?', (A,)).fetchone()[0])
        self.assertEqual([tuple(r) for r in self.c.execute('SELECT kind, about FROM waits ORDER BY id')],
                         [('person', 'tariff for Acme: «revisar» it\'s due'), ('time', 'tariff for Acme: «revisar» it\'s due')])
        self.assertEqual(self.c.execute('SELECT count(*) FROM followups').fetchone()[0], 0)

    def test_no_park_hint_for_a_near_time_or_a_time_only_park(self):
        for specs in (['person:Ana', 'time:+7d'], ['person:Ana', 'time:+2h'], ['time:+20d'], ['time:+20d', 'time:+30d']):
            with self.subTest(specs=specs):
                msg = self.park(specs)
                self.assertNotIn('followup add', msg)
                self.assertNotIn('ends too', msg)
                with self.c:
                    self.c.execute('DELETE FROM waits')
                    self.c.execute('UPDATE sessions SET parked_at=NULL')


class ProgressBase(BusBase):
    """Helpers for the progress tests."""
    COLS = ('progress_done', 'progress_doing', 'progress_total', 'progress_at', 'progress_by')

    def setUp(self):
        super().setUp()
        bus.initiative_set(self.c, 'demo-prog', None, title='Demo')

    def run_cli(self, *a):
        r = subprocess.run([sys.executable, str(PATH), *a], capture_output=True, text=True, env=dict(os.environ), timeout=5)
        return r

    def row(self):
        return dict(self.c.execute('SELECT * FROM initiatives WHERE slug=?', ('demo-prog',)).fetchone())

    def prog(self, *extra, sub='set'):
        args = ['initiative', sub, 'demo-prog', '--session', A, *extra]
        if sub == 'note':
            args += ['--text', 'Hecho.']
        return self.run_cli(*args)



class InitiativeProgressTest(ProgressBase):
    """The progress count of an initiative (`--progress <done>/<total> [--doing <n>]`)."""
    def test_set_progress(self):
        r = self.prog('--progress', '5/16')
        self.assertEqual(r.returncode, 0, r.stderr)
        d = self.row()
        self.assertEqual((d['progress_done'], d['progress_total'], d['progress_doing']), (5, 16, None))
        self.assertEqual(d['progress_by'], A)
        self.assertRegex(d['progress_at'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')

    def test_doing_and_new_count_clears_it(self):
        self.prog('--progress', '5/16', '--doing', '6')
        self.assertEqual(self.row()['progress_doing'], 6)
        self.prog('--progress', '6/16')
        d = self.row()
        self.assertEqual((d['progress_done'], d['progress_doing']), (6, None))

    def test_invalid_forms_exit_2_and_change_nothing(self):
        self.prog('--progress', '2/4', '--doing', '1')
        before = self.row()
        for extra in (('--progress', '5'), ('--progress', '5/'), ('--progress', 'a/b'), ('--progress', '-1/3'),
                      ('--progress', '5/4'), ('--progress', '1/4', '--doing', '4'), ('--progress', '1/4', '--doing', '-1'),
                      ('--progress', '1/4', '--doing', 'x'), ('--doing', '1')):
            r = self.prog(*extra)
            self.assertEqual(r.returncode, 2, extra)
            self.assertIn('--progress is <done>/<total>', r.stderr)
            self.assertEqual(self.row(), before, extra)
        r = self.prog('--progress', '5/4', sub='note')
        self.assertEqual(r.returncode, 2)
        self.assertEqual(self.c.execute('SELECT COUNT(*) FROM initiative_notes').fetchone()[0], 0)

    def test_zero_of_zero(self):
        self.assertEqual(self.prog('--progress', '0/0').returncode, 0)
        d = self.row()
        self.assertEqual((d['progress_done'], d['progress_total']), (0, 0))
        out = self.run_cli('initiatives').stdout
        self.assertIn('0/0', out)

    def test_set_does_not_claim(self):
        self.prog('--progress', '1/2')
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM claims WHERE kind='initiative'").fetchone()[0], 0)

    def test_note_with_progress(self):
        r = self.prog('--progress', '3/8', '--doing', '2', sub='note')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn('progress:', r.stdout)
        self.assertEqual(self.row()['progress_doing'], 2)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM claims WHERE kind='initiative'").fetchone()[0], 1)

    def test_reminder(self):
        with self.c:
            self.c.execute("UPDATE initiatives SET pmo='t1'")
        r = self.prog(sub='note')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('progress: no count for demo-prog yet', r.stdout)
        with self.c:
            self.c.execute("UPDATE initiatives SET progress_done=1, progress_total=2, progress_at='2026-01-02T03:04:05Z'")
        self.assertIn('progress: the count for demo-prog is', self.prog(sub='note').stdout)
        self.prog('--progress', '1/2')  # fresh now
        self.assertNotIn('progress:', self.prog(sub='note').stdout)

    def test_list_text_and_json(self):
        bus.initiative_set(self.c, 'demo-two', None, title='Two')
        self.prog('--progress', '5/16', '--doing', '6')
        out = self.run_cli('initiatives').stdout.splitlines()
        self.assertEqual(out[0].split()[:3], ['slug', 'state', 'progress'])
        self.assertIn('5/16 (6)', out[1])
        self.assertRegex(out[2], r'demo-two\s+active\s+-\s')
        rows = json.loads(self.run_cli('initiatives', '--json').stdout)
        for k in self.COLS:
            self.assertIn(k, rows[0])
        self.assertEqual(rows[0]['progress_total'], 16)
        self.assertIn('progress_by', json.loads(self.run_cli('initiative', 'show', 'demo-prog').stdout))

    def test_migration_adds_columns(self):
        p = os.path.join(self.tmp.name, 'old.db')
        o = sqlite3.connect(p)
        o.execute('CREATE TABLE initiatives(slug TEXT PRIMARY KEY, title TEXT, pmo TEXT, state TEXT, next_step TEXT, '
                  'waits_on TEXT, created_at TEXT, updated_at TEXT, updated_by TEXT)')
        o.execute("INSERT INTO initiatives(slug, title, state) VALUES('old','Old','active')")
        o.commit()
        o.close()
        os.environ['AGENT_BUS_DB'] = p
        c = bus.connect()
        try:
            d = dict(c.execute("SELECT * FROM initiatives WHERE slug='old'").fetchone())
        finally:
            c.close()
        for k in self.COLS:
            self.assertIn(k, d)
            self.assertIsNone(d[k])


class InitiativeProgressHardeningTest(ProgressBase):
    """Review fixes: input limits, flags, old schema, the reminder text."""

    def pmo(self, state=None):
        with self.c:
            self.c.execute("UPDATE initiatives SET pmo='t1'" + (f", state='{state}'" if state else ''))

    def unchanged(self, *argv):
        before = (self.row(), self.c.execute('SELECT COUNT(*) FROM initiative_notes').fetchone()[0])
        r = self.run_cli('initiative', *argv)
        self.assertEqual(r.returncode, 2, argv)
        self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)
        self.assertNotIn('Traceback', r.stderr)
        self.assertEqual((self.row(), self.c.execute('SELECT COUNT(*) FROM initiative_notes').fetchone()[0]), before)

    def test_bad_digits_and_spaces(self):
        for extra in (('--progress', '99999999999999999999/99999999999999999999'), ('--progress', '５/１６'),
                      ('--progress', ' 5/16'), ('--progress', '5/16 '), ('--progress', '1/16', '--doing', '３'),
                      ('--progress', '1/16', '--doing', ' 2')):
            self.unchanged('set', 'demo-prog', '--session', A, *extra)

    def test_doing_zero(self):
        self.assertEqual(self.prog('--progress', '2/4', '--doing', '0').returncode, 0)
        self.assertEqual(self.row()['progress_doing'], 0)
        self.assertIn('2/4 (0)', self.run_cli('initiatives').stdout)

    def test_flag_without_value_or_twice(self):
        for flag_ in ('--progress', '--doing'):
            self.unchanged('note', 'demo-prog', '--session', A, '--text', 'hi', flag_)
        self.unchanged('note', 'demo-prog', '--session', A, '--text', 'hi', '--progress', '1/4', '--progress', '2/4')
        self.unchanged('set', 'demo-prog', '--session', A, '--progress', '1/4', '--doing', '1', '--doing', '2')
        self.unchanged('note', 'demo-prog', '--session', A, '--text', 'hi', '--progress', '1/4', '--doing')

    def test_only_on_set_and_note(self):
        for sub in ('join', 'show', 'deliver'):
            self.unchanged(sub, 'demo-prog', '--session', A, '--progress', '1/4')
            self.unchanged(sub, 'demo-prog', '--session', A, '--doing', '1')
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM claims WHERE kind='initiative'").fetchone()[0], 0)

    def test_reminder_text(self):
        self.pmo()
        out = self.prog(sub='note').stdout.splitlines()
        self.assertEqual(out[0], 'ok')
        self.assertEqual(out[1], 'progress: no count for demo-prog yet')
        self.assertEqual(out[2], 'count the subtasks of its PMO task (pmo_get_task: subtaskDoneCount / subtaskCount; '
                                 '--doing = the ones in progress) and run: agent-bus initiative set demo-prog '
                                 '--progress <done>/<total> --doing <n>')
        self.assertEqual(len(out), 3)

    def test_no_reminder_without_pmo_or_when_closed(self):
        self.assertNotIn('progress:', self.prog(sub='note').stdout)  # no pmo value
        for st in ('paused', 'done'):
            self.pmo(st)
            self.assertNotIn('progress:', self.prog(sub='note').stdout, st)
        self.pmo('waiting')
        self.assertIn('progress: no count', self.prog(sub='note').stdout)

    def test_24_hour_boundary(self):
        self.pmo()
        for hours, expect in ((23, False), (25, True)):
            at = (bus.datetime.now(bus.timezone.utc) - bus.timedelta(hours=hours)).strftime('%Y-%m-%dT%H:%M:%SZ')
            with self.c:
                self.c.execute('UPDATE initiatives SET progress_done=1, progress_total=2, progress_at=?', (at,))
            out = self.prog(sub='note').stdout
            self.assertEqual('is 1 days old' in out, expect, hours)
            if expect:
                self.assertIn('progress: the count for demo-prog is 1 days old', out)

    def test_second_connect_keeps_the_count(self):
        self.prog('--progress', '5/16', '--doing', '2')
        before = self.row()
        bus.connect().close()
        self.assertEqual(self.row(), before)

    def old_schema_run(self, *argv):
        """Run the CLI on a bus whose initiatives table has no progress columns (an old server)."""
        p = os.path.join(self.tmp.name, 'oldserver.db')
        if not os.path.exists(p):
            real = os.environ['AGENT_BUS_DB']
            os.environ['AGENT_BUS_DB'] = p
            c = bus.connect()
            with c:
                for col in self.COLS:
                    c.execute(f'ALTER TABLE initiatives DROP COLUMN {col}')
                c.execute("INSERT INTO initiatives(slug, title, pmo, state) VALUES('demo-prog','Demo','t1','active')")
                bus.touch(c, A)
            c.close()
            os.environ['AGENT_BUS_DB'] = real
        code = ("import sys, sqlite3, importlib.machinery as m, importlib.util as u\n"
                "l = m.SourceFileLoader('ab', sys.argv[1]); s = u.spec_from_loader('ab', l); b = u.module_from_spec(s)\n"
                "l.exec_module(b)\n"
                "def conn():\n    c = sqlite3.connect(sys.argv[2]); c.row_factory = sqlite3.Row; return c\n"
                "b.connect = conn\nb.cli(sys.argv[3:])\n")
        return p, subprocess.run([sys.executable, '-c', code, str(PATH), p, 'initiative', *argv],
                                 capture_output=True, text=True, timeout=10)

    def test_old_schema_flag_and_reminder(self):
        p, r = self.old_schema_run('set', 'demo-prog', '--session', A, '--progress', '1/2')
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual(r.stderr.strip(), 'agent-bus: this bus has no progress columns yet (update the server first)')
        p, r = self.old_schema_run('note', 'demo-prog', '--session', A, '--text', 'hi')
        self.assertEqual((r.returncode, r.stdout.strip()), (0, 'ok'), r.stderr)
        self.assertNotIn('Traceback', r.stderr)
        n = sqlite3.connect(p).execute('SELECT COUNT(*) FROM initiative_notes').fetchone()[0]
        self.assertEqual(n, 1)  # the note is saved, and the flag run above saved nothing


BG_EXIT_MENU = """  Background work is running
  The following will stop when you exit:

  shell · Wait up to one hour for both PRs to reach main
  shell · tail -f build.log

  ❯ 1. Exit and stop tasks
    2. Move to background and exit
    3. Stay

  Enter to confirm · Esc to cancel
"""
BG_EXIT_CURSOR_3 = BG_EXIT_MENU.replace('❯ 1.', '  1.').replace('  3. Stay', '❯ 3. Stay')


class BackgroundExitMenuTest(DeliverBase):
    """Claude Code answers /exit with a menu when a background shell runs (a session sat there for hours)."""
    PATCHED = DeliverBase.PATCHED + ('place_screen', 'press_key', 'deliver', 'last_start')

    def setUp(self):
        super().setUp()
        self.keys, self.texts = [], []
        self.screen = [BG_EXIT_MENU]
        bus.place_screen = lambda host, place: self.screen[-1]
        bus.press_key = lambda host, place, key: self.keys.append(key) or True
        bus.deliver = lambda c, sid, text, **kw: self.texts.append(text) or 'ok: delivered'
        self.set_session(host='server', tmux='task-wa')
        self.t_r = bus.ago_s(1000)
        self.add_event('refused', {'error': 'old_account_limit'}, at=self.t_r)
        self.add_event('refused-exit', {'refused_at': self.t_r, 'place': 'task-wa', 'rc': 0}, at=bus.ago_s(30))

    def add_event(self, typ, data, at=None, sid=A):
        with self.c:
            self.c.execute('INSERT INTO events VALUES(?,?,?,?)', (at or bus.now(), sid, typ, json.dumps(data)))

    def events(self, typ):
        return [json.loads(r['data']) for r in self.c.execute('SELECT data FROM events WHERE type=?', (typ,))]

    def test_detector(self):
        self.assertTrue(bus.background_exit_menu(BG_EXIT_MENU))
        self.assertTrue(bus.background_exit_menu(BG_EXIT_CURSOR_3))
        self.assertTrue(bus.background_exit_menu(BG_EXIT_MENU.replace('1. Exit', '1.   Exit')))
        self.assertFalse(bus.background_exit_menu(BG_EXIT_MENU.replace('Esc to cancel', '')))
        self.assertFalse(bus.background_exit_menu(BG_EXIT_MENU.replace('Background work is running', 'Other')))
        self.assertFalse(bus.background_exit_menu(BG_EXIT_MENU.replace('Exit and stop tasks', 'Quit')))
        self.assertFalse(bus.background_exit_menu(LIMIT_MENU))
        self.assertFalse(bus.background_exit_menu(None))
        self.assertFalse(bus.background_exit_menu(BG_EXIT_MENU + LIMIT_MENU_GONE))  # quoted above a live box

    def test_tasks_are_the_lines_before_the_options(self):
        self.assertEqual(bus.background_exit_tasks(BG_EXIT_MENU),
                         ['shell · Wait up to one hour for both PRs to reach main', 'shell · tail -f build.log'])

    def test_sweep_picks_row_one_then_enter_once_and_records_the_tasks(self):
        bus.refused_restart_sweep(self.c)
        self.assertEqual(self.keys, ['Enter'])  # the cursor is on row 1
        ev = self.events('refused-exit-menu')
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]['place'], 'task-wa')
        self.assertIn('shell · tail -f build.log', ev[0]['tasks'])
        bus.refused_restart_sweep(self.c)  # the menu is still there: no second answer
        self.assertEqual(self.keys, ['Enter'])
        self.assertEqual(len(self.events('refused-exit-menu')), 1)

    def test_sweep_moves_the_cursor_to_row_one_first(self):
        self.screen = [BG_EXIT_CURSOR_3]
        moved = BG_EXIT_CURSOR_3.replace('❯ 3. Stay', '  3. Stay').replace('❯ 2.', '  2.')

        def press(host, place, key):  # the fake screen follows the cursor: Up moves it one row
            self.keys.append(key)
            if key == 'Up':
                n = 3 - self.keys.count('Up')
                self.screen.append(moved.replace(f'    {n}. ', f'  ❯ {n}. ', 1))
            return True
        bus.press_key = press
        bus.refused_restart_sweep(self.c)
        self.assertEqual(self.keys, ['Up', 'Up', 'Enter'])

    def test_sweep_gives_no_enter_when_the_cursor_did_not_reach_row_one(self):
        self.screen = [BG_EXIT_CURSOR_3]  # the fake screen does not follow the Up keys
        bus.refused_restart_sweep(self.c)
        self.assertEqual(self.keys, ['Up', 'Up'])
        self.assertEqual(self.events('refused-exit-menu'), [])

    def test_sweep_presses_nothing_when_no_cursor_is_visible(self):
        self.screen = [BG_EXIT_MENU.replace('❯ 1.', '  1.')]
        bus.refused_restart_sweep(self.c)
        self.assertEqual(self.keys, [])

    def test_sweep_presses_nothing_without_the_menu(self):
        self.screen = [LIMIT_MENU_GONE]
        bus.refused_restart_sweep(self.c)
        self.assertEqual(self.keys, [])

    def test_menu_still_there_after_the_wait_is_the_no_close_skip(self):
        with self.c:
            self.c.execute("UPDATE events SET at=? WHERE type='refused-exit'", (bus.ago_s(bus.REFUSED_EXIT_WAIT + 60),))
        self.add_event('refused-exit-menu', {'refused_at': self.t_r, 'place': 'task-wa', 'tasks': []})
        bus.refused_restart_sweep(self.c)
        self.assertEqual(self.keys, [])
        self.assertEqual(self.events('refused-skip')[0]['why'], 'no-close')

    def test_restart_text_names_the_stopped_shells(self):
        bus.refused_restart_sweep(self.c)  # answers the menu
        self.set_session(ended_at=bus.now())
        bus.ssh = lambda cmd, timeout=40: (1, '')  # the tmux is gone
        self.screen = [LIMIT_MENU_GONE]
        bus.refused_restart_sweep(self.c)
        self.assertEqual(len(self.texts), 1)
        self.assertIn('Wait up to one hour for both PRs to reach main', self.texts[0])
        self.assertIn('detuvo', self.texts[0])

    def test_restart_text_is_unchanged_without_a_menu(self):
        self.set_session(ended_at=bus.now())
        bus.ssh = lambda cmd, timeout=40: (1, '')
        bus.refused_restart_sweep(self.c)
        self.assertEqual(self.texts, [bus.OLD_LIMIT_WAKE_TEXT])

    def test_question_kind_names_the_menu(self):
        self.assertEqual(bus.question_on_place(self.c, A, 'server', 'task-wa', 'x'), ('exit-menu', ''))
        self.assertEqual(bus.QUESTION_WORDS['exit-menu'], 'the exit menu (background work)')

    def test_delivery_cancels_an_unplanned_menu_once_then_falls_back(self):
        self.c.execute('DELETE FROM events')
        self.c.commit()
        self.rc_tmux = 5
        out = self.saved['deliver'](self.c, A, 'hello')
        self.assertEqual(self.keys, ['Escape'])
        self.assertEqual(len(self.events('exit-menu-cancelled')), 1)
        self.assertTrue(out.startswith('queued'), out)
        out = self.saved['deliver'](self.c, A, 'again')
        self.assertEqual(self.keys, ['Escape'])  # not twice
        self.assertIn('the exit menu (background work) holds it', out)

    def test_delivery_leaves_the_menu_of_a_planned_exit_to_the_sweep(self):
        self.rc_tmux = 5
        out = self.saved['deliver'](self.c, A, 'hello')
        self.assertEqual(self.keys, [])
        self.assertIn('the exit menu (background work) holds it', out)


BG_PERMISSION = ("\n Bash command\n\n   rm -rf build\n\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n\n"
                 " Esc to cancel\n")


class ExitMenuStrictTest(BackgroundExitMenuTest):
    """Escape (cancel_exit_menu) and Up/Enter (answer_exit_menu) only for the exit menu at the bottom of the screen,
    with no permission words below its title, and only when a second capture gives the same menu (third review of
    0102b66: a QUOTED exit menu above an open «Do you want to proceed? 1. Yes / 2. No» got Escape or Enter)."""

    def setUp(self):
        super().setUp()
        self.reads = []  # the captures in order; then self.screen[-1]
        bus.place_screen = lambda host, place: self.reads.pop(0) if self.reads else self.screen[-1]

    HOSTILE = (
        BG_EXIT_MENU + BG_PERMISSION,  # a quoted menu above a live permission prompt
        ''.join('  ⎿ ' + l + '\n' for l in BG_EXIT_MENU.splitlines()) + BG_PERMISSION,  # quoted in tool output
        BG_EXIT_MENU + BG_PERMISSION.replace(' Esc to cancel', ' Enter to confirm · Esc to cancel'),
        BG_EXIT_MENU + '  something else\n',  # the menu is not at the bottom of the screen
        BG_EXIT_MENU.replace('  shell · tail -f build.log', '  Do you want to proceed?'),  # permission words
        BG_EXIT_MENU.replace('    3. Stay', '    3. Yes, allow all edits'),
        BG_EXIT_MENU.replace('    2. Move', '  ❯ 2. Move'),  # two cursors
        BG_EXIT_MENU.replace('    3. Stay\n', '    3. Stay\n    4. Other\n    5. More\n'),  # rows not known
        BG_EXIT_MENU.replace('  ❯ 1. Exit and stop tasks\n    2.', '  ❯ 1. Stay\n    2.'),  # row 1 is not exit
    )

    def cancel(self):
        with mock.patch.object(bus, 'exit_planned', lambda c, sid: False):
            return bus.cancel_exit_menu(self.c, A, bus.SERVER_LABEL, 'task-wa', 1)

    def test_true_menu_still_gets_its_one_key(self):
        self.assertTrue(self.cancel())
        self.assertEqual(self.keys, ['Escape'])
        self.keys.clear()
        bus.refused_restart_sweep(self.c)
        self.assertEqual(self.keys, ['Enter'])

    def test_hostile_screens_are_not_the_menu(self):
        for out in self.HOSTILE:
            self.assertFalse(bus.background_exit_menu(out), out)
            self.assertIsNone(bus.background_exit_view(out), out)

    def test_cancel_presses_nothing_on_a_hostile_screen(self):
        for out in self.HOSTILE:
            self.screen = [out]
            self.assertFalse(self.cancel(), out)
            self.assertEqual(self.keys, [], out)
        self.assertEqual(self.events('exit-menu-cancelled'), [])

    def test_sweep_presses_nothing_on_a_hostile_screen(self):
        for out in self.HOSTILE:
            self.screen = [out]
            bus.refused_restart_sweep(self.c)
            self.assertEqual(self.keys, [], out)
        self.assertEqual(self.events('refused-exit-menu'), [])

    def test_delivery_presses_nothing_on_a_quoted_menu_above_a_permission_prompt(self):
        self.c.execute('DELETE FROM events')
        self.c.commit()
        self.rc_tmux = 5
        self.screen = [BG_EXIT_MENU + BG_PERMISSION]
        out = self.saved['deliver'](self.c, A, 'hello')
        self.assertEqual(self.keys, [])
        self.assertTrue(out.startswith('queued'), out)

    def test_screen_that_changes_between_the_two_captures(self):
        later = (BG_PERMISSION, BG_EXIT_MENU + BG_PERMISSION, BG_EXIT_CURSOR_3, '',
                 BG_EXIT_MENU.replace('shell · tail -f build.log', 'shell · npm test'))
        for second in later:
            self.reads = [BG_EXIT_MENU, second]
            self.assertFalse(self.cancel(), second)
            self.assertEqual(self.keys, [], second)
            self.reads = [BG_EXIT_MENU, second]
            bus.refused_restart_sweep(self.c)
            self.assertEqual(self.keys, [], second)
        self.assertEqual(self.events('exit-menu-cancelled') + self.events('refused-exit-menu'), [])

    def test_screen_that_changes_after_the_up_keys_gets_no_enter(self):
        self.screen = [BG_EXIT_CURSOR_3]
        self.reads = [BG_EXIT_CURSOR_3, BG_EXIT_CURSOR_3, BG_PERMISSION]  # look, second look, after the Up keys
        bus.refused_restart_sweep(self.c)
        self.assertEqual(self.keys, ['Up', 'Up'])
        self.assertEqual(self.events('refused-exit-menu'), [])


class WakeNoBoxScreenTest(DeliverBase):
    """The first «resume text was not typed» of a session records the end of its screen."""
    PATCHED = DeliverBase.PATCHED + ('place_screen', 'open_cloud_tab', 'mark_woken', 'wake_no_box_note', 'time',
                                     'log_change')

    def setUp(self):
        super().setUp()
        bus.wake_remote = self.saved['wake_remote']
        bus.open_cloud_tab = lambda label, name, poll=2: ('t1', 'p1')
        bus.mark_woken = lambda *a, **k: None
        bus.wake_no_box_note = lambda *a, **k: None
        self.logged = []
        bus.log_change = lambda key, msg: self.logged.append(msg)
        clock = [1000.0]
        class T:
            @staticmethod
            def time():
                clock[0] += 1
                return clock[0]
            @staticmethod
            def sleep(s):
                clock[0] += s
        bus.time = T
        self.screen = '\n'.join(f'line {i}   ' if i % 2 else '' for i in range(60)) + '\nChrome blocks start\n'
        bus.place_screen = lambda host, place: self.screen
        self.rc_tmux = 5
        self.s = {'cwd': None, 'title': 'x'}
        self.w = [{'id': 1, 'about': 'a', 'kind': 'time', 'key': 'k'}]

    def test_first_failure_adds_the_last_15_lines(self):
        ok, line = bus.wake_remote(self.c, A, self.s, self.w, poll=0)
        self.assertFalse(ok)
        ev = [json.loads(r['data']) for r in self.c.execute("SELECT data FROM events WHERE type='wake-nobox-screen'")]
        self.assertEqual(len(ev), 1)
        lines = ev[0]['screen'].splitlines()
        self.assertEqual(len(lines), 15)
        self.assertEqual(lines[-1], 'Chrome blocks start')
        self.assertTrue(lines[-2].startswith('line 59'))
        self.assertIn('Chrome blocks start', self.logged[0])
        self.assertLessEqual(len(ev[0]['screen']), 1500)

    def test_settings_error_screen_gives_the_same_line_and_event_as_main(self):
        # finding 4: a Settings Error screen is not a wake «question»; wake_remote logs and records it as on main
        self.screen = ("\n Settings Error\n\n ~/.claude/settings.json\n Invalid or malformed JSON\n"
                       " Files with errors are skipped entirely\n\n ❯ 1. Fix with Claude\n  2. Exit and fix manually\n"
                       "  3. Continue without these settings\n")
        self.assertIsNone(bus.question_kind(self.screen))
        ok, line = bus.wake_remote(self.c, A, self.s, self.w, poll=0)
        self.assertFalse(ok)
        ev = [json.loads(r['data']) for r in self.c.execute("SELECT data FROM events WHERE type='wake-nobox-screen'")]
        self.assertEqual(len(ev), 1)
        self.assertIn('Settings Error', ev[0]['screen'])
        self.assertTrue(any('Continue without these settings' in m for m in self.logged), self.logged)

    def test_second_failure_adds_nothing(self):
        bus.wake_remote(self.c, A, self.s, self.w, poll=0)
        self.logged.clear()
        bus.wake_remote(self.c, A, self.s, self.w, poll=0)
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='wake-nobox-screen'").fetchone()[0], 1)
        self.assertNotIn('Chrome blocks start', self.logged[0])

    def test_a_screen_that_stays_30_min_closes_the_tmux_once_and_then_the_router_knows(self):
        notes = []
        bus.wake_no_box_note = lambda *a, **k: notes.append(a[1])
        self.set_session(A, host=bus.SERVER_LABEL, last_seen=bus.ago_s(3600))
        wid = self.add_wait(A, 'time', 'k', met=True)
        with self.c:
            self.c.execute('UPDATE waits SET met_at=? WHERE id=?', (bus.ago_s(31 * 60), wid))
        bus.ssh = lambda cmd, timeout=40: self.ssh_calls.append(cmd) or ((1, '0\n') if 'list-clients' in cmd else (0, 'Y'))
        ok, line = bus.wake_remote(self.c, A, self.s, self.w, poll=0)
        self.assertFalse(ok)
        self.assertIn('closed that tmux', line)
        self.assertEqual(len([x for x in self.ssh_calls if 'kill-session' in x]), 1)
        self.assertEqual(notes, [])
        ok, line = bus.wake_remote(self.c, A, self.s, self.w, poll=0)  # the new start shows the same screen
        self.assertIn('box is not free', line)
        self.assertEqual(len([x for x in self.ssh_calls if 'kill-session' in x]), 1)
        self.assertEqual(notes, [A])

    def test_a_box_with_text_or_a_deliver_that_did_not_run_never_closes_the_tmux(self):
        wid = self.add_wait(A, 'time', 'k', met=True)
        with self.c:
            self.c.execute('UPDATE waits SET met_at=? WHERE id=?', (bus.ago_s(31 * 60), wid))
        bus.ssh = lambda cmd, timeout=40: self.ssh_calls.append(cmd) or ((1, '0\n') if 'list-clients' in cmd else (0, 'Y'))
        for rc in (1, 3, 6):
            self.rc_tmux = rc
            ok, line = bus.wake_remote(self.c, A, self.s, self.w, poll=0)
            self.assertIn('box is not free', line)
        self.assertEqual([x for x in self.ssh_calls if 'kill-session' in x], [])



class RestartStuckPlaceTest(DeliverBase):
    """A wake closes a tmux that shows no input box 30 min after the wait was met: once for a wait, and only when
    the session is idle and nobody looks at it (2026-12-03: two sessions sat 17 h at a start menu)."""
    PATCHED = DeliverBase.PATCHED + ('place_screen',)

    def setUp(self):
        super().setUp()
        bus.place_screen = lambda host, place: '\n A start menu\n\n ❯ No\n   Yes\n'
        self.clients, self.kill_rc = '0\n', 0

        def ssh(cmd, timeout=40):
            self.ssh_calls.append(cmd)
            if 'list-clients' in cmd:
                return 1, self.clients
            return (self.kill_rc, '') if 'kill-session' in cmd else (0, 'Y')
        bus.ssh = ssh
        self.set_session(A, host=bus.SERVER_LABEL, last_seen=bus.ago_s(3600))
        self.wid = self.add_wait(A, 'time', 'k', met=True)
        self.met(31)

    def met(self, minutes):
        with self.c:
            self.c.execute('UPDATE waits SET met_at=? WHERE id=?', (bus.ago_s(minutes * 60), self.wid))

    def restart(self):
        s = self.c.execute('SELECT * FROM sessions WHERE session_id=?', (A,)).fetchone()
        return bus.restart_stuck_place(self.c, A, s, 'task-waaaaaaaa', bus.met_waits(self.c, A))

    def kills(self):
        return [x for x in self.ssh_calls if 'kill-session' in x]

    def test_closes_the_tmux_once_for_a_wait(self):
        self.assertTrue(self.restart())
        self.assertEqual(len(self.kills()), 1)
        self.assertIn("'=task-waaaaaaaa'", self.kills()[0])
        ev = [json.loads(r['data']) for r in self.c.execute("SELECT data FROM events WHERE type='wake-place-restart'")]
        self.assertEqual(ev, [{'place': 'task-waaaaaaaa', 'screen': 'A start menu / ❯ No / Yes'}])
        self.assertFalse(self.restart())
        self.assertEqual(len(self.kills()), 1)

    def test_a_restart_for_an_earlier_wait_does_not_count(self):
        with self.c:
            self.c.execute('INSERT INTO events VALUES(?,?,?,?)', (bus.ago_s(7200), A, 'wake-place-restart', '{}'))
        self.assertTrue(self.restart())

    def test_not_before_30_min(self):
        self.met(29)
        self.assertFalse(self.restart())
        self.assertEqual(self.ssh_calls, [])

    def test_not_when_the_session_did_something_since_the_wait_was_met(self):
        self.set_session(A, last_seen=bus.ago_s(60))
        self.assertFalse(self.restart())
        self.assertEqual(self.kills(), [])

    def test_the_start_of_the_resumed_process_is_not_work(self):
        # The SessionStart hook sets last_seen and leaves a start event with the same time.
        t = bus.ago_s(600)
        self.set_session(A, last_seen=t)
        with self.c:
            self.c.execute('INSERT INTO events VALUES(?,?,?,?)', (t, A, 'start', '{}'))
        self.assertTrue(self.restart())

    def test_work_after_the_start_keeps_the_tmux(self):
        self.set_session(A, last_seen=bus.ago_s(300))
        with self.c:
            self.c.execute('INSERT INTO events VALUES(?,?,?,?)', (bus.ago_s(600), A, 'start', '{}'))
        self.assertFalse(self.restart())
        self.assertEqual(self.kills(), [])

    def test_not_at_a_screen_with_an_input_box_or_a_start_question(self):
        rule = '─' * 40
        for screen in (f'{rule}\n❯ a draft of the owner\n{rule}\n', TRUST_SCREEN):
            bus.place_screen = lambda host, place, screen=screen: screen
            self.assertTrue(bus.has_input_box(screen) or bus.start_screen_kind(screen), screen)
            self.assertFalse(self.restart())
        self.assertEqual(self.kills(), [])

    def test_not_when_someone_looks_at_the_tmux_or_ssh_does_not_answer(self):
        for out in ('1\n', '', None):
            self.clients = out
            self.assertFalse(self.restart())
        self.assertEqual(self.kills(), [])

    def test_a_failed_close_leaves_no_event(self):
        self.kill_rc = 1
        self.assertFalse(self.restart())
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='wake-place-restart'").fetchone()[0], 0)


class StartCardAnswerTest(BusBase):
    """The start question card names the agent, has the screen's options, and its answer is pressed."""
    SCREEN = StartQuestionTest.IMPORTS_SCREEN
    OTHER = SCREEN.replace('/repo-b/AGENTS.md', '/other/AGENTS.md')

    def setUp(self):
        super().setUp()
        self.keys, self.discarded, self.screens = [], [], [self.SCREEN]
        for name, target, fn in (
                ('place_screen', bus, lambda h, p: self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]),
                ('press_key', bus, lambda h, p, k: self.keys.append(k) or True),
                ('polar_discard', bus, lambda cid: self.discarded.append(cid))):
            m = mock.patch.object(target, name, fn)
            m.start()
            self.addCleanup(m.stop)

    def card(self, about='Claude Code'):
        calls = []
        with self.c:
            self.c.execute("INSERT OR REPLACE INTO session_names VALUES(?,?,?)", (A, 'Agent One', bus.now()))
            self.c.execute("INSERT INTO initiatives(slug,title,state,created_at) VALUES('d','Form-free availability','open',?)",
                           (bus.now(),))
            self.c.execute("INSERT INTO claims VALUES('initiative','d',?,'owner',?,NULL)", (A, bus.now()))
            self.c.execute("INSERT INTO deliveries(session_id,host,text,ref,created_at) VALUES(?,?,?,?,?)",
                           (A, bus.SERVER_LABEL, 'design comment ' + 'x' * 300, 'r1', bus.now()))
        with polar_stub(calls, '{"id": "card1"}'):
            got = bus.tell_start_question(self.c, A, 'a session', about, 'task-w1', self.SCREEN, bus.SERVER_LABEL, 'task-w1')
        return got, calls[0]

    def events(self, typ):
        return self.c.execute('SELECT * FROM events WHERE type=?', (typ,)).fetchall()

    def arg(self, cmd, flag):
        return cmd[cmd.index(flag) + 1]

    def answer(self, choice, status='chosen'):
        with mock.patch.object(bus, 'polar_card_choice', lambda card: (status, choice)):
            return bus.start_question_answers(self.c)

    def test_title_uses_name_and_initiative_not_claude_code(self):
        got, cmd = self.card()
        self.assertEqual(got, 'new')
        self.assertEqual(self.arg(cmd, '--title'),
                         'Agent One (Form-free availability): ¿le permito leer AGENTS.md de repo-b?')

    def test_title_falls_back_to_repo_folder(self):
        with self.c:
            self.c.execute("UPDATE sessions SET cwd='/w/my-repo' WHERE session_id=?", (B,))
        self.assertEqual(bus.agent_label(self.c, B, 'Claude Code'), ('', 'my-repo'))

    def test_body_has_file_waiting_text_and_options(self):
        got, cmd = self.card()
        opts = [cmd[i + 1] for i, x in enumerate(cmd) if x == '--option']
        self.assertEqual(opts, ['allow:Permitir', 'deny:No permitir'])
        title, ctx, plain, text, options, mapping = bus.start_card_texts(self.c, A, 'Claude Code', 'task-w1', self.SCREEN)
        self.assertIn('/Users/me/work/repo-b/AGENTS.md', text)
        self.assertIn('1 mensaje(s)', text)
        self.assertIn('design comment', text)
        self.assertNotIn('x' * 250, text)
        self.assertNotRegex(ctx, r'/|\.md')
        self.assertEqual(mapping, {'allow': 'Yes, allow external imports', 'deny': 'No, disable external imports'})

    def test_allow_presses_down_then_enter_on_the_same_question(self):
        self.card()
        after = self.SCREEN.replace('❯ No, disable', '  No, disable').replace('  Yes, allow', '❯ Yes, allow')
        self.screens[:] = [self.SCREEN, after]
        self.answer('allow')
        self.assertEqual(self.keys, ['Down', 'Enter'])
        self.assertEqual(self.events('start-question-answer')[0]['data'].count('pressed'), 1)

    def test_deny_presses_only_enter(self):
        self.card()
        self.answer('deny')
        self.assertEqual(self.keys, ['Enter'])

    def test_a_changed_screen_gets_no_key_and_the_card_is_discarded(self):
        self.card()
        self.screens[:] = [self.OTHER]
        self.answer('allow')
        self.assertEqual(self.keys, [])
        self.assertEqual(self.discarded, ['card1'])

    def test_a_gone_question_is_discarded_before_he_answers(self):
        self.card()
        self.screens[:] = ['$ ']
        self.answer(None, status='open')
        self.assertEqual((self.keys, self.discarded), ([], ['card1']))

    def test_an_open_sending_card_is_left_alone_while_the_question_stays(self):
        self.card()
        self.answer(None, status='sending')
        self.assertEqual((self.keys, self.discarded, self.events('start-question-closed')), ([], [], []))

    def test_an_unknown_answer_such_as_later_presses_nothing(self):
        self.card()
        self.answer('later')
        self.assertEqual(self.keys, [])
